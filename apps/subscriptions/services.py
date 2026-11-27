from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.core.exceptions import BusinessError, LimitReached

from .models import Plan, Subscription, SubscriptionInvoice


def default_plan():
    return Plan.objects.filter(is_active=True, is_default=True).first() or Plan.objects.filter(is_active=True).first()


def start_trial(restaurant, plan=None):
    plan = plan or default_plan()
    if plan is None:
        raise BusinessError("No subscription plans are configured. Ask the platform admin to create one.")
    now = timezone.now()
    sub, _ = Subscription.objects.update_or_create(
        restaurant=restaurant,
        defaults=dict(plan=plan, status=Subscription.Status.TRIAL, started_at=now,
                      trial_ends_at=now + timedelta(days=plan.trial_days), current_period_start=now,
                      current_period_end=now + timedelta(days=plan.trial_days)),
    )
    return sub


def get_subscription(restaurant):
    try:
        return restaurant.subscription
    except Subscription.DoesNotExist:
        return None


def has_feature(restaurant, code):
    sub = get_subscription(restaurant)
    if sub is None or not sub.is_usable:
        return False
    return sub.plan.has_feature(code) or code in (sub.custom_limits or {}).get("features", [])


def require_feature(restaurant, code, label=None):
    if not has_feature(restaurant, code):
        raise LimitReached(f"{label or code.replace('_', ' ').title()} is not included in your current plan. "
                           "Upgrade to enable it.")


def check_limit(restaurant, limit_name, current_count, label):
    sub = get_subscription(restaurant)
    if sub is None:
        raise LimitReached("No active subscription.")
    limit = sub.limit(limit_name)
    if limit and current_count >= limit:
        raise LimitReached(f"Your plan allows {limit} {label}. Upgrade to add more.")


def usage(restaurant):
    from apps.accounts.models import StaffMembership
    from apps.menu.models import MenuItem
    from apps.ordering.models import Order
    from apps.tables.models import Table
    from apps.tenants.models import Branch

    now = timezone.localtime()
    return {
        "branches": Branch.objects.filter(restaurant=restaurant).count(),
        "staff": StaffMembership.objects.filter(restaurant=restaurant, is_active=True).count(),
        "tables": Table.objects.for_tenant(restaurant).count(),
        "menu_items": MenuItem.objects.for_tenant(restaurant).count(),
        "orders_this_month": Order.objects.for_tenant(restaurant).filter(
            business_date__year=now.year, business_date__month=now.month).count(),
    }


def _invoice_number():
    stamp = timezone.now().strftime("%Y%m")
    count = SubscriptionInvoice.objects.filter(number__startswith=f"INV-{stamp}").count() + 1
    return f"INV-{stamp}-{count:05d}"


@transaction.atomic
def create_invoice(subscription, plan=None, cycle=None):
    plan = plan or subscription.plan
    cycle = cycle or subscription.billing_cycle
    amount = plan.annual_price if cycle == Subscription.Cycle.ANNUAL else plan.monthly_price
    start = max(subscription.current_period_end or timezone.now(), timezone.now())
    end = start + (timedelta(days=365) if cycle == Subscription.Cycle.ANNUAL else timedelta(days=30))
    return SubscriptionInvoice.objects.create(
        restaurant=subscription.restaurant, subscription=subscription, plan=plan, number=_invoice_number(),
        billing_cycle=cycle, amount=amount, currency=plan.currency, period_start=start, period_end=end,
        due_date=timezone.now() + timedelta(days=7),
    )


@transaction.atomic
def submit_invoice_payment(invoice, method, transaction_id):
    if invoice.status == SubscriptionInvoice.Status.PAID:
        raise BusinessError("Invoice already paid.")
    if not transaction_id:
        raise BusinessError("Transaction ID is required for verification.")
    invoice.payment_method = method
    invoice.transaction_id = transaction_id
    invoice.status = SubscriptionInvoice.Status.PENDING_VERIFICATION
    invoice.save()
    return invoice


@transaction.atomic
def mark_invoice_paid(invoice, verified_by=None, method=None, transaction_id=None):
    invoice = SubscriptionInvoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.status == SubscriptionInvoice.Status.PAID:
        return invoice
    invoice.status = SubscriptionInvoice.Status.PAID
    invoice.paid_at = timezone.now()
    invoice.verified_by = verified_by
    if method:
        invoice.payment_method = method
    if transaction_id:
        invoice.transaction_id = transaction_id
    invoice.save()
    sub = Subscription.objects.select_for_update().get(pk=invoice.subscription_id)
    sub.plan = invoice.plan
    sub.billing_cycle = invoice.billing_cycle
    sub.status = Subscription.Status.ACTIVE
    sub.current_period_start = invoice.period_start
    sub.current_period_end = invoice.period_end
    sub.trial_ends_at = None
    sub.pending_plan = None
    sub.save()
    r = sub.restaurant
    if r.status == r.Status.SUSPENDED and r.suspended_reason == "subscription_expired":
        r.status = r.Status.ACTIVE
        r.suspended_reason = ""
        r.save(update_fields=["status", "suspended_reason"])
    return invoice


@transaction.atomic
def change_plan(subscription, new_plan, cycle=None):
    """Upgrade: invoice now, applied when paid. Downgrade: applied at period end (validated vs usage)."""
    cycle = cycle or subscription.billing_cycle
    u = usage(subscription.restaurant)
    if u["branches"] > new_plan.branch_limit or u["staff"] > new_plan.staff_limit:
        raise BusinessError(f"Current usage exceeds {new_plan.name} limits (branches {u['branches']}/"
                            f"{new_plan.branch_limit}, staff {u['staff']}/{new_plan.staff_limit}).")
    current_price = subscription.plan.monthly_price
    if subscription.status == Subscription.Status.TRIAL or new_plan.monthly_price >= current_price:
        if new_plan.monthly_price == Decimal("0"):
            subscription.plan = new_plan
            subscription.status = Subscription.Status.ACTIVE
            subscription.save()
            return None
        return create_invoice(subscription, new_plan, cycle)
    subscription.pending_plan = new_plan
    subscription.save(update_fields=["pending_plan", "updated_at"])
    return None


def cancel_subscription(subscription):
    subscription.cancel_at_period_end = True
    subscription.cancelled_at = timezone.now()
    subscription.save(update_fields=["cancel_at_period_end", "cancelled_at", "updated_at"])


def process_lifecycle(now=None):
    """Daily: trial expiry, grace period, expiry, pending downgrades, renewal invoices."""
    from apps.notifications.services import send_message

    now = now or timezone.now()
    stats = {"expired": 0, "grace": 0, "renewal_invoices": 0, "downgraded": 0}
    for sub in Subscription.objects.select_related("restaurant", "plan").filter(
            status__in=[Subscription.Status.TRIAL, Subscription.Status.ACTIVE, Subscription.Status.PAST_DUE]):
        end = sub.trial_ends_at if sub.status == Subscription.Status.TRIAL else sub.current_period_end
        if end is None:
            continue
        if sub.status == Subscription.Status.ACTIVE and sub.pending_plan_id and now >= end:
            sub.plan = sub.pending_plan
            sub.pending_plan = None
            sub.save()
            stats["downgraded"] += 1
        if sub.status == Subscription.Status.ACTIVE and now >= end - timedelta(days=7) and not sub.cancel_at_period_end:
            if not sub.invoices.filter(status__in=["due", "pending"], period_start__gte=end - timedelta(days=1)).exists():
                create_invoice(sub)
                stats["renewal_invoices"] += 1
        if now < end:
            continue
        if sub.status in (Subscription.Status.TRIAL, Subscription.Status.ACTIVE):
            if sub.cancel_at_period_end:
                sub.status = Subscription.Status.CANCELLED
            else:
                sub.status = Subscription.Status.PAST_DUE
                stats["grace"] += 1
            sub.save()
        elif sub.status == Subscription.Status.PAST_DUE and now >= end + timedelta(days=sub.grace_period_days):
            sub.status = Subscription.Status.EXPIRED
            sub.save()
            r = sub.restaurant
            r.status = r.Status.SUSPENDED
            r.suspended_reason = "subscription_expired"
            r.save(update_fields=["status", "suspended_reason"])
            stats["expired"] += 1
            send_message(r, event="subscription", channel="email", recipient=r.owner.email,
                         context={"message": f"Your {sub.plan.name} subscription expired. Renew to restore access."},
                         dedup_key=f"sub-expired-{sub.pk}-{end:%Y%m%d}")
    return stats

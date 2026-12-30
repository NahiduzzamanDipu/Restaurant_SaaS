"""SaaS Super Admin – platform-wide management. Superusers only."""

import json
from datetime import timedelta
from decimal import Decimal
from functools import wraps

from django import forms
from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.core.paginator import Paginator
from django.db.models import Count, Q, Sum
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from apps.audit.models import AuditLog
from apps.audit.services import audit
from apps.core.exceptions import BusinessError
from apps.ordering.models import Order
from apps.subscriptions import services as subs
from apps.subscriptions.models import FEATURES, Plan, Subscription, SubscriptionInvoice
from apps.tenants.models import Branch, Restaurant


def superuser_required(view):
    @wraps(view)
    def wrapper(request, *a, **kw):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not request.user.is_superuser:
            return HttpResponseForbidden("Platform administrators only.")
        return view(request, *a, **kw)

    return wrapper


class PlanForm(forms.ModelForm):
    features = forms.MultipleChoiceField(choices=FEATURES, required=False, widget=forms.CheckboxSelectMultiple)

    class Meta:
        model = Plan
        fields = ["name", "slug", "description", "monthly_price", "annual_price", "currency", "trial_days",
                  "branch_limit", "staff_limit", "table_limit", "menu_item_limit", "monthly_order_limit", "storage_mb",
                  "support_level", "features", "is_active", "is_public", "is_default", "sort_order"]


def _system_health():
    from django.core.cache import cache
    from django.db import connection

    health = {}
    try:
        connection.ensure_connection()
        health["database"] = (True, connection.vendor)
    except Exception as e:  # pragma: no cover
        health["database"] = (False, str(e)[:80])
    try:
        cache.set("health", 1, 5)
        health["cache"] = (cache.get("health") == 1, cache.__class__.__name__)
    except Exception as e:
        health["cache"] = (False, str(e)[:80])
    from django.conf import settings

    health["realtime"] = (True, "Redis channel layer" if settings.REDIS_URL else "In-memory (dev only)")
    health["celery"] = (True, "Eager (dev)" if settings.CELERY_TASK_ALWAYS_EAGER else "Broker queue")
    from apps.notifications.models import NotificationLog

    failed = NotificationLog.objects.filter(status="failed", created_at__gte=timezone.now() - timedelta(days=1)).count()
    health["notifications"] = (failed < 20, f"{failed} failed in 24h")
    from apps.integrations.models import WebhookDelivery

    dead = WebhookDelivery.objects.filter(status__in=["failed", "dead"],
                                          created_at__gte=timezone.now() - timedelta(days=1)).count()
    health["webhooks"] = (dead < 20, f"{dead} failing in 24h")
    return health


@superuser_required
def overview(request):
    now = timezone.now()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    rs = Restaurant.objects.all()
    subs_qs = Subscription.objects.all()
    paid = SubscriptionInvoice.objects.filter(status="paid")
    days = [timezone.localdate() - timedelta(days=i) for i in range(29, -1, -1)]
    signups = dict(rs.filter(created_at__gte=now - timedelta(days=30)).extra(
        select={"d": "DATE(created_at)"}).values_list("d").annotate(n=Count("id")))
    orders_daily = dict(Order.objects.filter(business_date__gte=days[0]).values_list("business_date").annotate(
        n=Count("id")))
    cancelled_30 = subs_qs.filter(status__in=["cancelled", "expired"], updated_at__gte=now - timedelta(days=30)).count()
    active_total = subs_qs.filter(status__in=["active", "trial", "past_due"]).count()
    ctx = {
        "total": rs.count(), "active": rs.filter(status="active").count(),
        "trial": subs_qs.filter(status="trial").count(), "expired": subs_qs.filter(status="expired").count(),
        "past_due": subs_qs.filter(status="past_due").count(), "suspended": rs.filter(status="suspended").count(),
        "branches": Branch.objects.count(), "orders": Order.objects.count(),
        "orders_month": Order.objects.filter(created_at__gte=month_start).count(),
        "saas_revenue": paid.aggregate(s=Sum("amount"))["s"] or Decimal("0"),
        "saas_month": paid.filter(paid_at__gte=month_start).aggregate(s=Sum("amount"))["s"] or Decimal("0"),
        "mrr": sum((s.plan.monthly_price if s.billing_cycle == "monthly" else s.plan.annual_price / 12)
                   for s in subs_qs.filter(status="active").select_related("plan")),
        "new_regs": rs.filter(created_at__gte=now - timedelta(days=30)).count(),
        "churn": round(cancelled_30 * 100 / (active_total + cancelled_30), 1) if active_total + cancelled_30 else 0,
        "pending_invoices": SubscriptionInvoice.objects.filter(status="pending").select_related("restaurant", "plan")[:10],
        "by_plan": subs_qs.values("plan__name").annotate(n=Count("id")).order_by("-n"),
        "health": _system_health(),
        "chart": json.dumps({"labels": [d.strftime("%d %b") for d in days],
                             "signups": [signups.get(str(d), signups.get(d, 0)) for d in days],
                             "orders": [orders_daily.get(d, 0) for d in days]}),
        "recent": rs.select_related("owner").order_by("-created_at")[:8],
    }
    return render(request, "platform/overview.html", ctx)


@superuser_required
def restaurants(request):
    qs = Restaurant.objects.select_related("owner", "subscription__plan").annotate(
        n_branches=Count("branches", distinct=True))
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(slug__icontains=q) | Q(owner__email__icontains=q))
    if request.GET.get("status"):
        qs = qs.filter(status=request.GET["status"])
    if request.GET.get("sub"):
        qs = qs.filter(subscription__status=request.GET["sub"])
    page = Paginator(qs.order_by("-created_at"), 25).get_page(request.GET.get("page"))
    return render(request, "platform/restaurants.html", {"page_obj": page, "statuses": Restaurant.Status.choices,
                                                         "sub_statuses": Subscription.Status.choices})


@superuser_required
def restaurant_detail(request, pk):
    r = get_object_or_404(Restaurant.objects.select_related("owner"), pk=pk)
    sub = subs.get_subscription(r)
    return render(request, "platform/restaurant_detail.html", {
        "r": r, "sub": sub, "usage": subs.usage(r), "branches": Branch.objects.filter(restaurant=r),
        "invoices": SubscriptionInvoice.objects.filter(restaurant=r)[:20], "plans": Plan.objects.filter(is_active=True),
        "activity": AuditLog.objects.filter(restaurant=r).select_related("user")[:20],
        "orders": Order.objects.filter(restaurant=r).aggregate(n=Count("id"), total=Sum("total"))})


@require_POST
@superuser_required
def restaurant_action(request, pk, name):
    r = get_object_or_404(Restaurant, pk=pk)
    sub = subs.get_subscription(r)
    try:
        if name == "suspend":
            r.status, r.suspended_reason = Restaurant.Status.SUSPENDED, request.POST.get("reason", "Suspended by admin")
            r.save(update_fields=["status", "suspended_reason"])
        elif name == "activate":
            r.status, r.suspended_reason = Restaurant.Status.ACTIVE, ""
            r.save(update_fields=["status", "suspended_reason"])
        elif name == "plan":
            plan = get_object_or_404(Plan, pk=request.POST.get("plan"))
            if sub is None:
                sub = subs.start_trial(r, plan)
            sub.plan = plan
            req_status = request.POST.get("status")
            if req_status:
                if req_status not in Subscription.Status.values:
                    raise BusinessError("Invalid subscription status.")
                sub.status = req_status
            if request.POST.get("extend_days"):
                days = int(request.POST["extend_days"])
                if days <= 0 or days > 3650:
                    raise BusinessError("Extend days must be between 1 and 3650.")
                base = max(sub.current_period_end or timezone.now(), timezone.now())
                sub.current_period_end = base + timedelta(days=days)
                if sub.status == "trial":
                    sub.trial_ends_at = sub.current_period_end
            limits = {}
            for k in ("branch_limit", "staff_limit", "table_limit", "menu_item_limit"):
                if request.POST.get(k):
                    val = int(request.POST[k])
                    if val < 0:
                        raise BusinessError(f"{k} cannot be negative.")
                    limits[k] = val
            if limits:
                sub.custom_limits = {**(sub.custom_limits or {}), **limits}
            sub.save()
        elif name == "invoice":
            if sub is None:
                raise BusinessError("Restaurant has no subscription yet.")
            subs.create_invoice(sub)
        else:
            raise BusinessError("Unknown action.")
    except (BusinessError, ValueError) as e:
        messages.error(request, getattr(e, "message", str(e)))
        return redirect("platform:restaurant_detail", pk=pk)
    audit(f"platform.{name}", request=request, restaurant=r, obj=r, changes=dict(request.POST.items()))
    messages.success(request, "Updated.")
    return redirect("platform:restaurant_detail", pk=pk)


@superuser_required
def plans(request):
    return render(request, "platform/plans.html", {"plans": Plan.objects.annotate(n=Count("subscriptions"))})


@superuser_required
def plan_form(request, pk=None):
    obj = get_object_or_404(Plan, pk=pk) if pk else None
    form = PlanForm(request.POST or None, instance=obj)
    if request.method == "POST" and form.is_valid():
        p = form.save()
        if p.is_default:
            Plan.objects.exclude(pk=p.pk).update(is_default=False)
        messages.success(request, "Plan saved.")
        return redirect("platform:plans")
    return render(request, "platform/form.html", {"form": form, "object": obj, "title": "Plan"})


@superuser_required
def invoices(request):
    qs = SubscriptionInvoice.objects.select_related("restaurant", "plan")
    if request.GET.get("status"):
        qs = qs.filter(status=request.GET["status"])
    page = Paginator(qs, 30).get_page(request.GET.get("page"))
    return render(request, "platform/invoices.html", {"page_obj": page,
                                                      "statuses": SubscriptionInvoice.Status.choices})


@require_POST
@superuser_required
def invoice_action(request, pk, name):
    inv = get_object_or_404(SubscriptionInvoice, pk=pk)
    if name == "paid":
        subs.mark_invoice_paid(inv, verified_by=request.user, method=request.POST.get("method") or None,
                               transaction_id=request.POST.get("transaction_id") or None)
        messages.success(request, f"{inv.number} marked paid; subscription activated.")
    elif name == "void":
        inv.status = "void"
        inv.save(update_fields=["status"])
        messages.success(request, "Invoice voided.")
    else:
        messages.error(request, "Unknown invoice action.")
        return redirect("platform:invoices")
    audit(f"platform.invoice.{name}", request=request, restaurant=inv.restaurant, obj=inv)
    nxt = request.POST.get("next")
    if nxt and url_has_allowed_host_and_scheme(nxt, {request.get_host()}, request.is_secure()):
        return redirect(nxt)
    return redirect("platform:invoices")


@superuser_required
def activity(request):
    qs = AuditLog.objects.select_related("restaurant", "user")
    if request.GET.get("q"):
        qs = qs.filter(Q(action__icontains=request.GET["q"]) | Q(restaurant__name__icontains=request.GET["q"]))
    page = Paginator(qs, 50).get_page(request.GET.get("page"))
    return render(request, "platform/activity.html", {"page_obj": page})

import secrets
from decimal import Decimal

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from apps.core.exceptions import BusinessError
from apps.core.utils import hash_value, money, rate_limited, short_code

from .models import Customer, CustomerOTP, LoyaltyTransaction

TIER_THRESHOLDS = [(5000, Customer.Tier.PLATINUM), (2000, Customer.Tier.GOLD), (500, Customer.Tier.SILVER)]


def normalize_phone(phone):
    phone = "".join(c for c in (phone or "") if c.isdigit() or c == "+")
    if len(phone.lstrip("+")) < 8:
        raise BusinessError("Enter a valid phone number.")
    return phone


def get_or_create_customer(restaurant, phone, name=""):
    phone = normalize_phone(phone)
    try:
        customer, created = Customer.objects.get_or_create(
            restaurant=restaurant, phone=phone, defaults={"name": name, "referral_code": short_code(8)})
    except IntegrityError:
        customer, created = Customer.objects.get(restaurant=restaurant, phone=phone), False
    if name and not customer.name:
        customer.name = name
        customer.save(update_fields=["name", "updated_at"])
    return customer


def request_otp(restaurant, phone, ip=""):
    from apps.notifications.services import send_message

    phone = normalize_phone(phone)
    if rate_limited(f"otp:{restaurant.pk}:{phone}", "3/m") or rate_limited(f"otp-ip:{ip}", "10/m"):
        raise BusinessError("Too many code requests. Please wait a minute.")
    code = f"{secrets.randbelow(10 ** 6):06d}"
    CustomerOTP.objects.filter(restaurant=restaurant, phone=phone, consumed=False).update(consumed=True)
    CustomerOTP.objects.create(restaurant=restaurant, phone=phone, code_hash=hash_value(f"{phone}:{code}"),
                               expires_at=timezone.now() + settings.OTP_TTL)
    send_message(restaurant, event="otp", channel="sms", recipient=phone, context={"code": code}, force=True)
    return code if settings.DEBUG else None


def verify_otp(restaurant, phone, code):
    phone = normalize_phone(phone)
    otp = (CustomerOTP.objects.filter(restaurant=restaurant, phone=phone, consumed=False,
                                      expires_at__gte=timezone.now()).order_by("-created_at").first())
    if otp is None:
        raise BusinessError("Code expired. Request a new one.")
    if otp.attempts >= 5:
        raise BusinessError("Too many attempts. Request a new code.")
    if otp.code_hash != hash_value(f"{phone}:{(code or '').strip()}"):
        otp.attempts += 1
        otp.save(update_fields=["attempts"])
        raise BusinessError("Incorrect code.")
    otp.consumed = True
    otp.save(update_fields=["consumed"])
    customer = get_or_create_customer(restaurant, phone)
    if not customer.phone_verified:
        customer.phone_verified = True
        customer.save(update_fields=["phone_verified"])
    return customer


def _tier_for(lifetime_points):
    for threshold, tier in TIER_THRESHOLDS:
        if lifetime_points >= threshold:
            return tier
    return Customer.Tier.BRONZE


@transaction.atomic
def award_points_for_order(order):
    """Idempotent: one 'earn' row per order (unique constraint)."""
    if order.customer_id is None:
        return 0
    rs = order.restaurant.settings
    if not rs.loyalty_enabled:
        return 0
    from apps.subscriptions.services import has_feature

    if not has_feature(order.restaurant, "loyalty"):
        return 0
    points = int((order.total / Decimal("100")) * rs.loyalty_points_per_100)
    customer = Customer.objects.select_for_update().get(pk=order.customer_id)
    if points > 0:
        try:
            with transaction.atomic():
                LoyaltyTransaction.objects.create(restaurant=order.restaurant, customer=customer, order=order,
                                                  kind="earn", points=points,
                                                  balance_after=customer.points_balance + points,
                                                  note=f"Order #{order.number}")
        except IntegrityError:
            return 0
        customer.points_balance += points
        customer.lifetime_points += points
    customer.total_spent = F("total_spent") + order.total
    customer.visit_count = F("visit_count") + 1
    customer.last_visit_at = timezone.now()
    customer.tier = _tier_for(customer.lifetime_points)
    customer.save()
    if points > 0:
        from apps.notifications.services import send_message

        send_message(order.restaurant, event="loyalty_reward", channel="sms", recipient=customer.phone,
                     context={"points": points, "balance": customer.points_balance},
                     dedup_key=f"loyalty-{order.pk}")
    return points


def redemption_value(restaurant, points):
    return money(Decimal(points) * restaurant.settings.loyalty_point_value)


@transaction.atomic
def redeem_points(order, customer, points):
    rs = order.restaurant.settings
    if points <= 0:
        return Decimal("0")
    if points < rs.loyalty_min_redeem:
        raise BusinessError(f"Minimum {rs.loyalty_min_redeem} points to redeem.")
    customer = Customer.objects.select_for_update().get(pk=customer.pk)
    if customer.points_balance < points:
        raise BusinessError("Not enough loyalty points.")
    value = redemption_value(order.restaurant, points)
    customer.points_balance -= points
    customer.save(update_fields=["points_balance"])
    LoyaltyTransaction.objects.create(restaurant=order.restaurant, customer=customer, order=order, kind="redeem",
                                      points=-points, balance_after=customer.points_balance,
                                      note=f"Redeemed on #{order.number}")
    return value


@transaction.atomic
def reverse_redemption(order):
    tx = LoyaltyTransaction.objects.filter(order=order, kind="redeem").first()
    if not tx:
        return
    customer = Customer.objects.select_for_update().get(pk=tx.customer_id)
    customer.points_balance += abs(tx.points)
    customer.save(update_fields=["points_balance"])
    try:
        with transaction.atomic():
            LoyaltyTransaction.objects.create(restaurant=order.restaurant, customer=customer, order=order,
                                              kind="reversal", points=abs(tx.points),
                                              balance_after=customer.points_balance, note="Order cancelled")
    except IntegrityError:
        pass


def adjust_points(customer, points, note, kind="adjust"):
    with transaction.atomic():
        c = Customer.objects.select_for_update().get(pk=customer.pk)
        c.points_balance = max(0, c.points_balance + points)
        if points > 0:
            c.lifetime_points += points
        c.tier = _tier_for(c.lifetime_points)
        c.save()
        LoyaltyTransaction.objects.create(restaurant=c.restaurant, customer=c, kind=kind, points=points,
                                          balance_after=c.points_balance, note=note)
    return c

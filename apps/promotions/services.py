from decimal import Decimal

from django.utils import timezone

from apps.core.exceptions import BusinessError
from apps.core.utils import ZERO, money, pct

from .models import Coupon, Promotion


def live_promotions(restaurant, branch=None, at=None):
    qs = (Promotion.objects.for_tenant(restaurant).filter(is_active=True)
          .prefetch_related("items", "categories", "branches"))
    return [p for p in qs if p.is_live(branch, at)]


def line_promotion_discount(promotions, menu_item, unit_price, quantity):
    """Best single promotion discount for a line. Returns (discount, promotion_name)."""
    best, best_name = ZERO, ""
    for p in promotions:
        if p.kind == Promotion.Kind.COMBO:
            continue
        item_ids = {i.pk for i in p.items.all()}
        cat_ids = {c.pk for c in p.categories.all()}
        if (item_ids or cat_ids) and menu_item.pk not in item_ids and menu_item.category_id not in cat_ids:
            continue
        if p.kind in (Promotion.Kind.PERCENT, Promotion.Kind.HAPPY_HOUR):
            d = pct(unit_price * quantity, p.value)
        elif p.kind == Promotion.Kind.FIXED:
            d = money(min(p.value, unit_price) * quantity)
        elif p.kind == Promotion.Kind.BOGO:
            d = money(unit_price * (quantity // 2))
        else:
            d = ZERO
        if d > best:
            best, best_name = d, p.name
    return best, best_name


def validate_coupon(restaurant, code, *, branch=None, subtotal=Decimal("0"), customer=None, at=None):
    """Return (coupon, discount) or raise BusinessError with a clear message."""
    code = (code or "").strip().upper()
    if not code:
        raise BusinessError("Enter a coupon code.")
    coupon = Coupon.objects.for_tenant(restaurant).filter(code=code, is_active=True).first()
    if coupon is None:
        raise BusinessError("This coupon code is not valid.")
    now = at or timezone.now()
    if coupon.starts_at and now < coupon.starts_at:
        raise BusinessError("This coupon is not active yet.")
    if coupon.ends_at and now > coupon.ends_at:
        raise BusinessError("This coupon has expired.")
    if coupon.usage_limit and coupon.used_count >= coupon.usage_limit:
        raise BusinessError("This coupon has reached its usage limit.")
    if branch is not None:
        ids = [b.pk for b in coupon.branches.all()]
        if ids and branch.pk not in ids:
            raise BusinessError("This coupon is not valid at this branch.")
    if subtotal < coupon.min_order_amount:
        raise BusinessError(f"Minimum order for this coupon is {coupon.min_order_amount}.")
    if customer is not None and coupon.per_customer_limit:
        from apps.ordering.models import Order

        used = Order.objects.filter(coupon=coupon, customer=customer).exclude(
            status__in=["cancelled", "rejected"]).count()
        if used >= coupon.per_customer_limit:
            raise BusinessError("You have already used this coupon.")
    return coupon, coupon_discount(coupon, subtotal)


def coupon_discount(coupon, subtotal):
    if coupon.kind == Coupon.Kind.PERCENT:
        d = pct(subtotal, coupon.value)
    else:
        d = money(coupon.value)
    if coupon.max_discount:
        d = min(d, coupon.max_discount)
    return min(d, subtotal)

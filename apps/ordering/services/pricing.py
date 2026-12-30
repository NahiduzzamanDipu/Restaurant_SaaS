"""Server-side pricing. The frontend never supplies prices – only ids and quantities."""

from dataclasses import dataclass, field
from decimal import Decimal

from apps.core.exceptions import BusinessError, NotAvailable
from apps.core.utils import ZERO, money, pct
from apps.menu.models import MenuItem
from apps.promotions.services import coupon_discount, line_promotion_discount

MAX_LINE_QTY = 50


@dataclass
class LineQuote:
    menu_item: MenuItem
    variation: object
    addons: list
    quantity: int
    notes: str
    unit_price: Decimal
    addons_price: Decimal
    discount: Decimal = ZERO
    promotion_name: str = ""
    groups: dict = field(default_factory=dict)

    @property
    def unit_total(self):
        return self.unit_price + self.addons_price

    @property
    def gross(self):
        return money(self.unit_total * self.quantity)

    @property
    def line_total(self):
        return money(self.gross - self.discount)


def rates_from_settings(rs):
    return {
        "vat": str(rs.vat_rate),
        "tax": str(rs.tax_rate),
        "sc": str(rs.service_charge_rate),
        "sc_dine_in_only": rs.service_charge_dine_in_only,
        "tax_inclusive": rs.tax_inclusive,
    }


def menu_queryset(restaurant):
    return (MenuItem.objects.for_tenant(restaurant)
            .select_related("category", "category__station", "station")
            .prefetch_related("variations", "addon_groups__addons", "branches"))


def quote_line(restaurant, branch, *, item_id=None, item=None, variation_id=None, addon_ids=(), quantity=1, notes="",
               promotions=None, check_availability=True):
    if isinstance(quantity, bool):
        raise BusinessError("Invalid quantity.")
    try:
        quantity = int(quantity)
    except (TypeError, ValueError):
        raise BusinessError("Invalid quantity.")
    if quantity < 1 or quantity > MAX_LINE_QTY:
        raise BusinessError(f"Quantity must be between 1 and {MAX_LINE_QTY}.")
    if item is None:
        item = menu_queryset(restaurant).filter(pk=item_id).first()
    if item is None or item.restaurant_id != restaurant.pk:
        raise BusinessError("This item no longer exists.", code="item_missing", data={"item_id": item_id})
    if check_availability:
        reason = item.availability_reason(branch)
        if reason:
            raise NotAvailable(reason, data={"item_id": item.pk})

    variations = list(item.variations.all())
    variation = None
    if variations:
        if variation_id:
            variation = next((v for v in variations if str(v.pk) == str(variation_id)), None)
            if variation is None:
                raise BusinessError(f"Choose a valid size for {item.name}.")
        else:
            variation = next((v for v in variations if v.is_default and v.is_available), None) or next(
                (v for v in variations if v.is_available), None)
        if variation is None or not variation.is_available:
            raise NotAvailable(f"{item.name} ({variation.name if variation else 'size'}) is unavailable.",
                               data={"item_id": item.pk})
        unit_price = variation.price
    else:
        if variation_id:
            raise BusinessError(f"{item.name} has no size options.")
        unit_price = item.effective_price

    groups = list(item.addon_groups.all())
    valid = {}
    for g in groups:
        for a in g.addons.all():
            valid[a.pk] = (a, g)
    chosen = []
    per_group = {g.pk: [] for g in groups}
    if isinstance(addon_ids, (str, bytes)):
        raise BusinessError("Invalid option selected.")
    for raw in dict.fromkeys(addon_ids or []):  # de-duplicate, keep order
        if isinstance(raw, bool):
            raise BusinessError("Invalid option selected.")
        try:
            aid = int(raw)
        except (TypeError, ValueError):
            raise BusinessError("Invalid option selected.")
        if aid not in valid:
            raise BusinessError(f"An option is not valid for {item.name}.")
        addon, group = valid[aid]
        if not addon.is_available:
            raise NotAvailable(f"{addon.name} is currently unavailable.", data={"item_id": item.pk})
        chosen.append((addon, group))
        per_group[group.pk].append(addon)
    for g in groups:
        n = len(per_group[g.pk])
        if n < g.effective_min:
            raise BusinessError(f"Please choose {g.effective_min} option(s) for “{g.name}”.")
        if g.effective_max and n > g.effective_max:
            raise BusinessError(f"Choose at most {g.effective_max} option(s) for “{g.name}”.")

    addons_price = money(sum((a.price for a, _ in chosen), ZERO))
    notes = (notes or "").strip()[:255] if item.allow_special_instructions else ""
    discount, promo_name = line_promotion_discount(promotions or [], item, unit_price, quantity)
    return LineQuote(menu_item=item, variation=variation, addons=chosen, quantity=quantity, notes=notes,
                     unit_price=money(unit_price), addons_price=addons_price, discount=discount,
                     promotion_name=promo_name)


def compute_totals(*, gross, item_discount, rates, order_type, coupon=None, manual_discount=ZERO,
                   loyalty_discount=ZERO, delivery_fee=ZERO):
    gross = max(ZERO, money(gross))
    item_discount = max(ZERO, money(min(item_discount, gross)))
    net_items = gross - item_discount
    c_disc = coupon_discount(coupon, net_items) if coupon else ZERO
    extra_disc = max(ZERO, money(manual_discount)) + max(ZERO, money(loyalty_discount))
    other = money(min(extra_disc, max(ZERO, net_items - c_disc)))
    discount_total = item_discount + c_disc + other
    taxable = max(ZERO, gross - discount_total)
    delivery_fee = max(ZERO, money(delivery_fee))
    vat_rate, tax_rate, sc_rate = Decimal(rates["vat"]), Decimal(rates["tax"]), Decimal(rates["sc"])
    sc_applies = order_type == "dine_in" or not rates.get("sc_dine_in_only", True)
    service_charge = pct(taxable, sc_rate) if sc_applies else ZERO
    if rates.get("tax_inclusive"):
        combined = vat_rate + tax_rate
        if combined:
            portion = money(taxable - taxable * Decimal("100") / (Decimal("100") + combined))
            vat = money(portion * vat_rate / combined)
            tax = portion - vat
        else:
            vat = tax = ZERO
        total = taxable + service_charge + delivery_fee
    else:
        vat = pct(taxable, vat_rate)
        tax = pct(taxable, tax_rate)
        total = taxable + service_charge + vat + tax + delivery_fee
    return {
        "subtotal": gross,
        "item_discount_total": item_discount,
        "coupon_discount": c_disc,
        "discount_total": money(discount_total),
        "service_charge_total": service_charge,
        "vat_total": vat,
        "tax_total": tax,
        "delivery_fee": delivery_fee,
        "total": money(total),
    }


def update_payment_status(order):
    from apps.ordering.models import Order

    net = order.paid_amount - order.refunded_amount
    if order.refunded_amount > 0 and net <= 0:
        order.payment_status = Order.PaymentStatus.REFUNDED
    elif net <= 0:
        order.payment_status = Order.PaymentStatus.UNPAID
    elif net < order.total:
        order.payment_status = Order.PaymentStatus.PARTIAL
    elif net == order.total:
        order.payment_status = Order.PaymentStatus.PAID
    else:
        order.payment_status = Order.PaymentStatus.OVERPAID


def recalculate_order(order, save=True):
    """Recompute totals from live items using the rates snapshotted at order creation."""
    from apps.ordering.models import LIVE_ITEM_STATUSES

    items = [i for i in order.items.all() if i.status in LIVE_ITEM_STATUSES]
    gross = sum(((i.unit_price + i.addons_price) * i.quantity for i in items), ZERO)
    item_discount = sum((i.discount_amount for i in items), ZERO)
    coupon = order.coupon
    if coupon and (gross - item_discount) < coupon.min_order_amount:
        order.coupon = coupon = None
    totals = compute_totals(gross=gross, item_discount=item_discount, rates=order.rates_snapshot,
                            order_type=order.order_type, coupon=coupon, manual_discount=order.manual_discount,
                            loyalty_discount=order.loyalty_discount, delivery_fee=order.delivery_fee)
    for k, v in totals.items():
        setattr(order, k, v)
    order.tax_inclusive = bool(order.rates_snapshot.get("tax_inclusive"))
    update_payment_status(order)
    if save:
        order.save()
    return totals

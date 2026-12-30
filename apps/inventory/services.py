"""Stock movements. Every change goes through ``_move`` which row-locks the BranchStock
and writes an immutable StockTransaction with the resulting balance."""

from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from apps.core.exceptions import BusinessError

from .models import BranchStock, PurchaseOrder, RecipeLine, StockBatch, StockTransaction, SupplierPayment


def _decimal(value, label="Quantity") -> Decimal:
    if isinstance(value, bool):
        raise BusinessError(f"Invalid {label.lower()}.")
    try:
        d = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError, AttributeError):
        raise BusinessError(f"Invalid {label.lower()}.")
    if not d.is_finite():
        raise BusinessError(f"Invalid {label.lower()}.")
    return d


def _locked_stock(branch, ingredient):
    stock, _ = BranchStock.objects.get_or_create(
        restaurant_id=ingredient.restaurant_id, branch=branch, ingredient=ingredient)
    return BranchStock.objects.select_for_update().get(pk=stock.pk)


@transaction.atomic
def _move(branch, ingredient, quantity, kind, *, user=None, note="", order_item=None, purchase_order=None,
          unit_cost=None, allow_negative=True):
    quantity = Decimal(quantity)
    stock = _locked_stock(branch, ingredient)
    new_qty = stock.quantity + quantity
    if new_qty < 0 and not allow_negative:
        raise BusinessError(f"Not enough {ingredient.name} in stock ({stock.quantity} {ingredient.unit}).")
    stock.quantity = new_qty
    if not stock.is_low:
        stock.low_stock_alerted_at = None
    stock.save(update_fields=["quantity", "low_stock_alerted_at", "updated_at"])
    tx = StockTransaction.objects.create(
        restaurant_id=ingredient.restaurant_id, branch=branch, ingredient=ingredient, kind=kind, quantity=quantity,
        balance_after=new_qty, unit_cost=unit_cost if unit_cost is not None else ingredient.cost_per_unit,
        order_item=order_item, purchase_order=purchase_order, note=note[:255], user=user,
    )
    if quantity < 0 and stock.is_low and stock.low_stock_alerted_at is None:
        stock.low_stock_alerted_at = timezone.now()
        stock.save(update_fields=["low_stock_alerted_at"])
        transaction.on_commit(lambda: _alert_low_stock(stock.pk))
    return tx


def _alert_low_stock(stock_id):
    from apps.notifications.services import notify_staff

    s = BranchStock.objects.select_related("ingredient", "branch", "restaurant").filter(pk=stock_id).first()
    if s:
        notify_staff(s.restaurant, event="low_stock", branch=s.branch, level="warning", perm="inventory.manage",
                     title=f"Low stock: {s.ingredient.name}",
                     body=f"{s.quantity} {s.ingredient.unit} left (minimum {s.ingredient.min_stock}).",
                     link="/dashboard/inventory/")


def recipe_lines_for(order_item):
    lines = RecipeLine.objects.filter(menu_item_id=order_item.menu_item_id).select_related("ingredient")
    specific = [rl for rl in lines if rl.variation_id and rl.variation_id == order_item.variation_id]
    generic = [rl for rl in lines if rl.variation_id is None]
    return specific or generic


def deduct_for_order_item(order_item, user=None):
    """Deduct recipe ingredients once per order item (idempotent via stock_deducted flag)."""
    if order_item.stock_deducted or order_item.menu_item_id is None:
        return 0
    branch = order_item.order.branch
    lines = recipe_lines_for(order_item)
    for rl in lines:
        _move(branch, rl.ingredient, -(rl.quantity * order_item.quantity), StockTransaction.Kind.RECIPE, user=user,
              order_item=order_item, note=f"Order #{order_item.order.number}: {order_item.quantity} x {order_item.name}")
    order_item.stock_deducted = True
    order_item.save(update_fields=["stock_deducted"])
    return len(lines)


def adjust_for_quantity_change(order_item, old_qty, new_qty, user=None):
    if not order_item.stock_deducted or old_qty == new_qty:
        return
    branch = order_item.order.branch
    diff = new_qty - old_qty
    for rl in recipe_lines_for(order_item):
        _move(branch, rl.ingredient, -(rl.quantity * diff),
              StockTransaction.Kind.RECIPE if diff > 0 else StockTransaction.Kind.RETURN, user=user,
              order_item=order_item, note=f"Order #{order_item.order.number}: qty {old_qty}→{new_qty}")


def restore_for_order_item(order_item, user=None, reason="Order item cancelled"):
    """Return ingredients when an item is cancelled *before* preparation started."""
    if not order_item.stock_deducted:
        return
    branch = order_item.order.branch
    for rl in recipe_lines_for(order_item):
        _move(branch, rl.ingredient, rl.quantity * order_item.quantity, StockTransaction.Kind.RETURN, user=user,
              order_item=order_item, note=f"{reason} (#{order_item.order.number})")
    order_item.stock_deducted = False
    order_item.save(update_fields=["stock_deducted"])


def manual_movement(branch, ingredient, quantity, kind, user, note="", unit_cost=None, batch_no="", expiry=None):
    if ingredient.restaurant_id != branch.restaurant_id:
        raise BusinessError("Ingredient does not belong to this restaurant.")
    quantity = _decimal(quantity)
    if kind in (StockTransaction.Kind.STOCK_OUT, StockTransaction.Kind.WASTE):
        if quantity == 0:
            raise BusinessError("Quantity must be greater than zero.")
        quantity = -abs(quantity)
    elif kind in (StockTransaction.Kind.STOCK_IN,):
        if quantity == 0:
            raise BusinessError("Quantity must be greater than zero.")
        quantity = abs(quantity)
    if unit_cost is not None:
        unit_cost = _decimal(unit_cost, "Unit cost")
        if unit_cost < 0:
            raise BusinessError("Unit cost cannot be negative.")
    with transaction.atomic():
        tx = _move(branch, ingredient, quantity, kind, user=user, note=note or "", unit_cost=unit_cost,
                   allow_negative=kind != StockTransaction.Kind.WASTE)
        if quantity > 0 and (batch_no or expiry):
            StockBatch.objects.create(restaurant_id=branch.restaurant_id, branch=branch, ingredient=ingredient,
                                      batch_no=(batch_no or "")[:60], quantity=quantity, remaining=quantity,
                                      expiry_date=expiry)
    return tx


def set_stock_level(branch, ingredient, counted, user, note="Stock count"):
    counted_qty = _decimal(counted, "Counted stock")
    if counted_qty < 0:
        raise BusinessError("Stock count cannot be negative.")
    stock = BranchStock.objects.filter(branch=branch, ingredient=ingredient).first()
    current = stock.quantity if stock else Decimal("0")
    return _move(branch, ingredient, counted_qty - current, StockTransaction.Kind.ADJUSTMENT, user=user,
                 note=note or "Stock count")


def next_po_number(restaurant):
    count = PurchaseOrder.objects.for_tenant(restaurant).count() + 1
    return f"PO-{count:05d}"


def recalc_po_total(po):
    po.total = sum((i.line_total for i in po.items.all()), Decimal("0"))
    po.save(update_fields=["total", "updated_at"])


@transaction.atomic
def receive_purchase_order(po, quantities: dict, user, expiry_dates: dict | None = None):
    """quantities: {po_item_id: received_qty_now}. Supports partial deliveries."""
    po = PurchaseOrder.objects.select_for_update().get(pk=po.pk)
    if po.status in (PurchaseOrder.Status.RECEIVED, PurchaseOrder.Status.CANCELLED):
        raise BusinessError("This purchase order is already closed.")
    received_any = False
    for item in po.items.select_related("ingredient"):
        raw_qty = quantities.get(item.pk)
        qty = _decimal(raw_qty) if raw_qty not in (None, "") else Decimal("0")
        if qty < 0:
            raise BusinessError("Received quantity cannot be negative.")
        if qty == 0:
            continue
        if qty > item.outstanding:
            raise BusinessError(f"Cannot receive more {item.ingredient.name} than ordered "
                                f"({item.outstanding} outstanding).")
        _move(po.branch, item.ingredient, qty, StockTransaction.Kind.PURCHASE, user=user, purchase_order=po,
              unit_cost=item.unit_cost, note=f"{po.number} from {po.supplier.name}")
        expiry = (expiry_dates or {}).get(item.pk)
        StockBatch.objects.create(restaurant_id=po.restaurant_id, branch=po.branch, ingredient=item.ingredient,
                                  batch_no=po.number, quantity=qty, remaining=qty, expiry_date=expiry or None)
        item.received_quantity += qty
        item.save(update_fields=["received_quantity"])
        ing = item.ingredient
        ing.cost_per_unit = item.unit_cost  # last purchase price costing
        ing.save(update_fields=["cost_per_unit", "updated_at"])
        received_any = True
    if not received_any:
        raise BusinessError("Enter at least one received quantity.")
    po.status = (PurchaseOrder.Status.RECEIVED if all(i.outstanding == 0 for i in po.items.all())
                 else PurchaseOrder.Status.PARTIAL)
    po.save(update_fields=["status", "updated_at"])
    return po


@transaction.atomic
def pay_supplier(po, amount, method, reference, user):
    po = PurchaseOrder.objects.select_for_update().get(pk=po.pk)
    amount = _decimal(amount, "Amount")
    if amount <= 0:
        raise BusinessError("Amount must be positive.")
    if amount > po.due:
        raise BusinessError(f"Amount exceeds the outstanding balance ({po.due}).")
    SupplierPayment.objects.create(restaurant_id=po.restaurant_id, supplier=po.supplier, purchase_order=po,
                                   amount=amount, method=method, reference=reference, paid_at=timezone.localdate(),
                                   user=user)
    po.paid_amount += amount
    po.save(update_fields=["paid_amount", "updated_at"])
    return po


def inventory_valuation(restaurant, branch=None):
    qs = BranchStock.objects.for_tenant(restaurant).select_related("ingredient")
    if branch:
        qs = qs.filter(branch=branch)
    return sum((s.value for s in qs), Decimal("0"))

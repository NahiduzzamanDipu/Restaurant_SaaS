"""Customer & staff order modification with item-level rules.

Rules (customer):
  pending item   → edit / remove / change qty / options / notes
  accepted item  → same, if RestaurantSettings.allow_edit_accepted_items
  preparing item → no direct edit; customer may *request* a change (OrderChangeRequest)
  ready/served   → locked

Every change: validated, re-priced server-side, stock adjusted, history stored, financial
adjustment recorded when the order already holds money, all screens notified.
"""

from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.core.exceptions import BusinessError, PermissionDenied
from apps.ordering.events import publish
from apps.ordering.models import (ItemStatus, Order, OrderChangeRequest, OrderEditHistory, OrderItem, OrderItemAddon,
                                  OrderStatus)
from apps.payments.models import FinancialAdjustment
from apps.promotions.services import live_promotions

from .pricing import quote_line, recalculate_order

I = ItemStatus
CUSTOMER_LOCKED_ORDER = (OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.COMPLETED, OrderStatus.REFUNDED,
                         OrderStatus.REFUND_PENDING)


def customer_can_edit_item(item, settings):
    if item.status == I.PENDING:
        return True
    if item.status == I.ACCEPTED and settings.allow_edit_accepted_items and item.preparing_at is None:
        return True
    return False


def customer_can_request_change(item):
    return item.status in (I.PREPARING, I.ACCEPTED)


def item_edit_state(item, settings):
    if customer_can_edit_item(item, settings):
        return "editable"
    if item.status in (I.PREPARING, I.ACCEPTED):
        return "request"
    return "locked"


def assert_customer_access(order, device_key, session_orders=()):
    if order.access_token in (session_orders or ()):
        return
    if device_key and order.device_key and device_key == order.device_key:
        return
    raise PermissionDenied("You can only modify orders placed from this device.")


def record_edit(order, item, action, old, new, old_total, new_total, *, actor=None, actor_type="customer", reason="",
                adjustment=None, approved_by=None):
    return OrderEditHistory.objects.create(
        order=order, order_item=item, action=action, old_data=old or {}, new_data=new or {}, old_total=old_total,
        new_total=new_total, actor=actor if actor_type == "staff" else None, actor_type=actor_type,
        reason=(reason or "")[:255], financial_adjustment=adjustment, approved_by=approved_by,
    )


def _financial_adjustment(order, old_total, actor, actor_type, reason):
    """Paid order changed value → explicit adjustment (approval needed for credits when configured)."""
    if order.net_paid <= 0:
        return None
    delta = order.total - old_total
    if delta == 0:
        return None
    rs = order.restaurant.settings
    if delta > 0:
        kind, status = FinancialAdjustment.Kind.EDIT_INCREASE, FinancialAdjustment.Status.APPROVED
    else:
        kind = FinancialAdjustment.Kind.EDIT_DECREASE
        status = (FinancialAdjustment.Status.PENDING if rs.require_approval_for_paid_edits and actor_type != "staff"
                  else FinancialAdjustment.Status.APPROVED)
    return FinancialAdjustment.objects.create(
        restaurant=order.restaurant, order=order, kind=kind, amount=delta, reason=(reason or "")[:255], status=status,
        created_by=actor if actor_type == "staff" else None,
        approved_by=actor if status == FinancialAdjustment.Status.APPROVED and actor_type == "staff" else None,
        resolved_at=timezone.now() if status == FinancialAdjustment.Status.APPROVED else None,
    )


def _bump_ticket(item):
    if item.ticket_id:
        t = item.ticket
        t.version += 1
        t.modified_flag = True
        t.save(update_fields=["version", "modified_flag", "updated_at"])


def _lock_order_item(order, item_id):
    order = Order.objects.select_for_update().select_related("restaurant", "branch", "table").get(pk=order.pk)
    item = OrderItem.objects.select_for_update().filter(pk=item_id, order=order).first()
    if item is None:
        raise BusinessError("Item not found on this order.")
    return order, item


def update_item(order, item_id, *, quantity=None, variation_id=None, addon_ids=None, notes=None, actor=None,
                actor_type="customer", reason=""):
    """Modify an order item. Customer calls are restricted by item status; staff may edit until preparation."""
    from apps.inventory.services import adjust_for_quantity_change

    from .orders import _reserve_menu_stock, release_menu_stock
    from .status import sync_order_status

    with transaction.atomic():
        order, item = _lock_order_item(order, item_id)
        rs = order.restaurant.settings
        if order.status in CUSTOMER_LOCKED_ORDER:
            raise BusinessError("This order can no longer be changed.")
        if actor_type == "customer":
            if not customer_can_edit_item(item, rs):
                raise BusinessError(f"{item.name} is {I(item.status).label.lower()} and can't be edited. "
                                    "You can request a change instead.", code="item_locked")
        elif item.status not in (I.PENDING, I.ACCEPTED, I.PREPARING):
            raise BusinessError(f"{item.name} is {I(item.status).label.lower()} and can't be edited.")
        if item.menu_item is None:
            raise BusinessError("This menu item no longer exists; remove it instead.")
        old = item.snapshot()
        old_total, old_qty = order.total, item.quantity
        if quantity is None:
            new_qty = item.quantity
        elif isinstance(quantity, bool):
            raise BusinessError("Invalid quantity.")
        else:
            try:
                new_qty = int(quantity)
            except (TypeError, ValueError):
                raise BusinessError("Invalid quantity.")
        addon_ids = [a.addon_id for a in item.addons.all() if a.addon_id] if addon_ids is None else addon_ids
        variation_id = item.variation_id if variation_id is None else variation_id
        q = quote_line(order.restaurant, order.branch, item_id=item.menu_item_id, variation_id=variation_id,
                       addon_ids=addon_ids, quantity=new_qty, notes=item.notes if notes is None else notes,
                       promotions=live_promotions(order.restaurant, order.branch),
                       check_availability=new_qty > old_qty or str(variation_id) != str(item.variation_id))
        if q.menu_item.track_stock and new_qty > old_qty:
            from types import SimpleNamespace

            _reserve_menu_stock([SimpleNamespace(menu_item=q.menu_item, quantity=new_qty - old_qty)])
        elif q.menu_item.track_stock and new_qty < old_qty:
            release_menu_stock(SimpleNamespaceItem(item.menu_item, old_qty - new_qty))
        item.variation = q.variation
        item.variation_name = q.variation.name if q.variation else ""
        item.unit_price, item.addons_price = q.unit_price, q.addons_price
        item.discount_amount, item.promotion_name = q.discount, q.promotion_name
        item.quantity, item.line_total, item.notes = q.quantity, q.line_total, q.notes
        item.save()
        item.addons.all().delete()
        OrderItemAddon.objects.bulk_create([
            OrderItemAddon(order_item=item, addon=a, group_name=g.name, name=a.name, price=a.price, kind=g.kind)
            for a, g in q.addons])
        adjust_for_quantity_change(item, old_qty, new_qty, user=actor if actor_type == "staff" else None)
        _bump_ticket(item)
        recalculate_order(order, save=False)
        order.version += 1
        order.save()
        sync_order_status(order, save=True)
        adj = _financial_adjustment(order, old_total, actor, actor_type, reason or f"{item.name} modified")
        action = (OrderEditHistory.Action.CHANGE_QTY if old_qty != new_qty and old["addons"] == item.snapshot()["addons"]
                  else OrderEditHistory.Action.MODIFY_ITEM)
        record_edit(order, item, action, old, item.snapshot(), old_total, order.total, actor=actor,
                    actor_type=actor_type, reason=reason, adjustment=adj)
    _broadcast_edit(order, item, actor_type, f"{item.name} updated")
    return order


class SimpleNamespaceItem:
    """Adapter so release_menu_stock can release a partial quantity."""

    def __init__(self, menu_item, quantity):
        self.menu_item = menu_item
        self.menu_item_id = menu_item.pk if menu_item else None
        self.quantity = quantity


def remove_item(order, item_id, *, actor=None, actor_type="customer", reason=""):
    from apps.inventory.services import restore_for_order_item

    from .orders import release_menu_stock
    from .status import sync_order_status, transition

    with transaction.atomic():
        order, item = _lock_order_item(order, item_id)
        rs = order.restaurant.settings
        if order.status in CUSTOMER_LOCKED_ORDER:
            raise BusinessError("This order can no longer be changed.")
        if actor_type == "customer" and not customer_can_edit_item(item, rs):
            raise BusinessError(f"{item.name} is already {I(item.status).label.lower()}. Request a cancellation "
                                "instead.", code="item_locked")
        if actor_type == "staff" and item.status in (I.SERVED, I.CANCELLED, I.REJECTED):
            raise BusinessError("This item can't be removed.")
        started = item.status in (I.PREPARING, I.READY)
        old = item.snapshot()
        old_total = order.total
        item.status = I.CANCELLED
        item.cancelled_reason = (reason or ("Removed by customer" if actor_type == "customer" else "Removed"))[:200]
        item.save(update_fields=["status", "cancelled_reason", "updated_at"])
        if not started:
            restore_for_order_item(item, user=actor if actor_type == "staff" else None, reason="Item removed")
            release_menu_stock(item)
        _bump_ticket(item)
        recalculate_order(order, save=False)
        order.version += 1
        order.save()
        if not order.live_items():
            transition(order, OrderStatus.CANCELLED, actor=actor, actor_type=actor_type,
                       note="All items removed", force=True)
            from .status import _after_close_money

            _after_close_money(order, actor)
        else:
            sync_order_status(order)
        adj = _financial_adjustment(order, old_total, actor, actor_type, reason or f"{item.name} removed")
        record_edit(order, item, OrderEditHistory.Action.REMOVE_ITEM, old, {"status": "cancelled"}, old_total,
                    order.total, actor=actor, actor_type=actor_type, reason=reason, adjustment=adj)
        if order.table_id:
            from apps.tables.services import refresh_table_status

            refresh_table_status(order.table)
    _broadcast_edit(order, item, actor_type, f"{item.name} removed")
    return order


def update_order_notes(order, notes, *, actor=None, actor_type="customer"):
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        if order.is_closed:
            raise BusinessError("This order is closed.")
        old = order.notes
        order.notes = (notes or "").strip()[:500]
        order.version += 1
        order.save(update_fields=["notes", "version", "updated_at"])
        record_edit(order, None, OrderEditHistory.Action.ORDER_NOTE, {"notes": old}, {"notes": order.notes},
                    order.total, order.total, actor=actor, actor_type=actor_type)
    publish("order.updated", restaurant_id=order.restaurant_id, branch_id=order.branch_id, order=order,
            data={"change": "notes", "message": "Order note updated"})
    return order


def request_change(order, *, item_id=None, kind=OrderChangeRequest.Kind.MODIFY, quantity=None, message=""):
    if kind not in OrderChangeRequest.Kind.values:
        raise BusinessError("Invalid request.")
    with transaction.atomic():
        order = Order.objects.select_for_update().select_related("restaurant", "branch", "table").get(pk=order.pk)
        if order.status in CUSTOMER_LOCKED_ORDER:
            raise BusinessError("This order can no longer be changed.")
        item = None
        if kind != OrderChangeRequest.Kind.CANCEL_ORDER:
            item = order.items.filter(pk=item_id).first()
            if item is None:
                raise BusinessError("Item not found on this order.")
            if item.status in (I.READY, I.SERVED, I.CANCELLED, I.REJECTED):
                raise BusinessError(f"{item.name} is already {I(item.status).label.lower()}.")
        if OrderChangeRequest.objects.filter(order=order, order_item=item,
                                             status=OrderChangeRequest.Status.PENDING).exists():
            raise BusinessError("A request for this item is already waiting for the restaurant.")
        message = (message or "").strip()
        if quantity is not None:
            if isinstance(quantity, bool):
                raise BusinessError("Invalid quantity.")
            try:
                quantity = int(quantity)
            except (TypeError, ValueError):
                raise BusinessError("Invalid quantity.")
            if quantity < 1 or quantity > 50:
                raise BusinessError("Quantity must be between 1 and 50.")
        if kind == OrderChangeRequest.Kind.MODIFY and not (message or quantity):
            raise BusinessError("Describe the change you need.")
        cr = OrderChangeRequest.objects.create(order=order, order_item=item, kind=kind,
                                               requested_quantity=quantity or None, message=message[:255])
    publish("change_request.created", restaurant_id=order.restaurant_id, branch_id=order.branch_id, order=order,
            data={"request_id": cr.pk, "item_id": item.pk if item else None,
                  "message": "Change request sent to the restaurant"})
    from apps.notifications.services import notify_staff

    where = f"Table {order.table.number}" if order.table_id else f"#{order.number}"
    transaction.on_commit(lambda: notify_staff(
        order.restaurant, event="change_request", branch=order.branch, level="warning", perm="orders.manage",
        title=f"Change request · {where}",
        body=f"{cr.get_kind_display()}{': ' + item.name if item else ''} {cr.message}".strip(),
        link=f"/dashboard/orders/{order.pk}/"))
    return cr


def resolve_change_request(cr, *, approve, actor, note=""):
    from .status import cancel_order, set_item_status

    with transaction.atomic():
        cr = OrderChangeRequest.objects.select_for_update().select_related("order", "order_item").get(pk=cr.pk)
        if cr.status != OrderChangeRequest.Status.PENDING:
            raise BusinessError("This request was already handled.")
        cr.status = OrderChangeRequest.Status.APPROVED if approve else OrderChangeRequest.Status.REJECTED
        cr.resolved_by, cr.resolved_at, cr.resolution_note = actor, timezone.now(), note[:255]
        cr.save()
    order = cr.order
    if approve:
        if cr.kind == OrderChangeRequest.Kind.CANCEL_ORDER:
            cancel_order(order, actor=actor, reason=f"Customer request approved. {note}".strip(), allow_started=True)
        elif cr.kind == OrderChangeRequest.Kind.CANCEL_ITEM and cr.order_item:
            if cr.order_item.status in (I.PENDING, I.ACCEPTED):
                remove_item(order, cr.order_item_id, actor=actor, actor_type="staff",
                            reason=f"Customer request approved. {note}".strip())
            else:
                set_item_status(cr.order_item, I.CANCELLED, actor=actor, reason="Customer request approved")
                o = Order.objects.get(pk=order.pk)
                recalculate_order(o)
        elif cr.kind == OrderChangeRequest.Kind.MODIFY and cr.order_item and cr.requested_quantity:
            update_item(order, cr.order_item_id, quantity=cr.requested_quantity, actor=actor, actor_type="staff",
                        reason=f"Customer request approved. {note}".strip())
    order.refresh_from_db()
    publish("change_request.resolved", restaurant_id=order.restaurant_id, branch_id=order.branch_id, order=order,
            data={"request_id": cr.pk, "message": f"Your change request was {cr.status}"
                                                  + (f": {note}" if note else "")})
    return cr


def customer_cancel_order(order, *, device_key, session_orders=(), reason=""):
    from .status import cancel_order

    assert_customer_access(order, device_key, session_orders)
    rs = order.restaurant.settings
    started = order.items.filter(status__in=[I.PREPARING, I.READY, I.SERVED]).exists()
    if rs.allow_customer_cancel and not started and order.status in (
            OrderStatus.PENDING, OrderStatus.SUBMITTED, OrderStatus.CONFIRMED, OrderStatus.ACCEPTED):
        return cancel_order(order, actor_type="customer", reason=reason or "Cancelled by customer"), None
    cr = request_change(order, kind=OrderChangeRequest.Kind.CANCEL_ORDER, message=reason or "Please cancel my order")
    return order, cr


def approve_adjustment(adj, *, actor, approve=True):
    with transaction.atomic():
        adj = FinancialAdjustment.objects.select_for_update().get(pk=adj.pk)
        if adj.status != FinancialAdjustment.Status.PENDING:
            raise BusinessError("Already handled.")
        adj.status = FinancialAdjustment.Status.APPROVED if approve else FinancialAdjustment.Status.REJECTED
        adj.approved_by, adj.resolved_at = actor, timezone.now()
        adj.save()
    return adj


def _broadcast_edit(order, item, actor_type, message):
    order.refresh_from_db()
    publish("order.updated", restaurant_id=order.restaurant_id, branch_id=order.branch_id, order=order,
            data={"change": "edit", "item_id": item.pk, "item_status": item.status, "by": actor_type,
                  "message": message})
    if actor_type == "customer":
        from apps.notifications.services import notify_staff

        where = f"Table {order.table.number}" if order.table_id else f"#{order.number}"
        transaction.on_commit(lambda: notify_staff(
            order.restaurant, event="change_request", branch=order.branch, level="warning", perm="orders.view",
            title=f"Customer edited order · {where}", body=message, link=f"/dashboard/orders/{order.pk}/"))


def staff_balance_hint(order):
    """For cashier UI: what the customer owes or is owed after edits."""
    return {"due": order.due_amount, "credit": order.credit_amount,
            "pending_adjustments": order.adjustments.filter(status="pending").count(),
            "delta": sum((a.amount for a in order.adjustments.filter(status__in=["approved", "pending"])),
                         Decimal("0"))}

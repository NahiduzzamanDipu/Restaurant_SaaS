"""Order and item lifecycle with explicit transition rules."""

from django.db import transaction
from django.utils import timezone

from apps.core.exceptions import BusinessError
from apps.kitchen.models import KitchenTicket
from apps.ordering.events import publish
from apps.ordering.models import (ACTIVE_ORDER_STATUSES, LIVE_ITEM_STATUSES, ItemStatus, Order, OrderItem,
                                  OrderStatus, OrderStatusHistory)

S = OrderStatus
ORDER_TRANSITIONS = {
    S.SUBMITTED: {S.PENDING, S.CONFIRMED, S.ACCEPTED, S.REJECTED, S.CANCELLED},
    S.PENDING: {S.CONFIRMED, S.ACCEPTED, S.REJECTED, S.CANCELLED, S.PREPARING},
    S.CONFIRMED: {S.ACCEPTED, S.PREPARING, S.CANCELLED, S.REJECTED},
    S.ACCEPTED: {S.PREPARING, S.PARTIALLY_READY, S.READY, S.SERVED, S.CANCELLED, S.COMPLETED},
    S.PREPARING: {S.PARTIALLY_READY, S.READY, S.SERVED, S.CANCELLED, S.ACCEPTED},
    S.PARTIALLY_READY: {S.PREPARING, S.READY, S.SERVED, S.CANCELLED, S.ACCEPTED},
    S.READY: {S.SERVED, S.COMPLETED, S.PARTIALLY_READY, S.PREPARING, S.ACCEPTED},
    S.SERVED: {S.COMPLETED, S.PREPARING, S.ACCEPTED, S.PENDING, S.PARTIALLY_READY, S.READY},
    S.COMPLETED: {S.REFUND_PENDING, S.REFUNDED},
    S.CANCELLED: {S.REFUND_PENDING, S.REFUNDED},
    S.REJECTED: {S.REFUND_PENDING, S.REFUNDED},
    S.REFUND_PENDING: {S.REFUNDED, S.COMPLETED, S.CANCELLED},
    S.REFUNDED: set(),
}

I = ItemStatus
ITEM_TRANSITIONS = {
    I.PENDING: {I.ACCEPTED, I.PREPARING, I.READY, I.CANCELLED, I.REJECTED},
    I.ACCEPTED: {I.PREPARING, I.READY, I.CANCELLED, I.REJECTED, I.PENDING},
    I.PREPARING: {I.READY, I.CANCELLED, I.ACCEPTED},
    I.READY: {I.SERVED, I.PREPARING},
    I.SERVED: set(),
    I.CANCELLED: set(),
    I.REJECTED: set(),
}

TIMESTAMP_FIELDS = {S.ACCEPTED: "accepted_at", S.PREPARING: "preparing_at", S.READY: "ready_at",
                    S.SERVED: "served_at", S.COMPLETED: "completed_at", S.CANCELLED: "cancelled_at",
                    S.REJECTED: "cancelled_at"}


def _lock(order):
    return Order.objects.select_for_update().select_related("restaurant", "branch", "table").get(pk=order.pk)


def _record(order, frm, to, actor=None, actor_type="staff", note="", item=None):
    OrderStatusHistory.objects.create(order=order, order_item=item, from_status=frm, to_status=to,
                                      actor=actor if actor_type == "staff" else None, actor_type=actor_type,
                                      note=(note or "")[:255])


def transition(order, to, *, actor=None, actor_type="staff", note="", force=False):
    frm = order.status
    if frm == to:
        return order
    if not force and to not in ORDER_TRANSITIONS.get(frm, set()):
        raise BusinessError(f"Cannot change order from {order.get_status_display()} to {S(to).label}.")
    order.status = to
    field = TIMESTAMP_FIELDS.get(to)
    if field and getattr(order, field) is None:
        setattr(order, field, timezone.now())
    order.version += 1
    order.save()
    _record(order, frm, to, actor, actor_type, note)
    return order


def sync_tickets(order):
    for t in KitchenTicket.objects.filter(order=order):
        statuses = [i.status for i in t.items.all() if i.status in LIVE_ITEM_STATUSES]
        if not statuses:
            new = KitchenTicket.Status.CANCELLED
        elif all(s in (I.READY, I.SERVED) for s in statuses):
            new = KitchenTicket.Status.DONE if all(s == I.SERVED for s in statuses) else KitchenTicket.Status.READY
        elif any(s in (I.PREPARING, I.READY) for s in statuses):
            new = KitchenTicket.Status.IN_PROGRESS
        else:
            new = KitchenTicket.Status.NEW
        if new != t.status:
            t.status = new
            if new == KitchenTicket.Status.IN_PROGRESS and not t.started_at:
                t.started_at = timezone.now()
            if new == KitchenTicket.Status.READY:
                t.ready_at = timezone.now()
            t.save()


def derive_status(order):
    items = [i for i in order.items.all() if i.status in LIVE_ITEM_STATUSES]
    if not items:
        return None
    st = [i.status for i in items]
    if all(s == I.SERVED for s in st):
        return S.SERVED
    if all(s in (I.READY, I.SERVED) for s in st):
        return S.READY
    if any(s in (I.READY, I.SERVED) for s in st):
        return S.PARTIALLY_READY
    if any(s == I.PREPARING for s in st):
        return S.PREPARING
    if any(s == I.PENDING for s in st):
        return S.PENDING if order.accepted_at is None else S.ACCEPTED
    return S.ACCEPTED


def sync_order_status(order, *, actor=None, save=True):
    """Derive order status from item statuses (only while the order is active)."""
    if order.status not in ACTIVE_ORDER_STATUSES:
        return order
    new = derive_status(order)
    if new and new != order.status:
        frm = order.status
        order.status = new
        field = TIMESTAMP_FIELDS.get(new)
        if field and getattr(order, field) is None:
            setattr(order, field, timezone.now())
        _record(order, frm, new, actor, "system" if actor is None else "staff", "Derived from item statuses")
    if save:
        order.save()
    sync_tickets(order)
    return order


def accept_order(order, *, actor):
    with transaction.atomic():
        order = _lock(order)
        if order.status not in (S.PENDING, S.SUBMITTED, S.CONFIRMED):
            raise BusinessError("Only pending orders can be accepted.")
        now = timezone.now()
        order.items.filter(status=I.PENDING).update(status=I.ACCEPTED, accepted_at=now)
        transition(order, S.ACCEPTED, actor=actor, note="Accepted")
        sync_tickets(order)
        _refresh_table(order)
    publish("order.status", restaurant_id=order.restaurant_id, branch_id=order.branch_id, order=order,
            data={"message": "Restaurant confirmed your order"})
    _sms(order, "order_confirmed")
    return order


def reject_order(order, *, actor, reason=""):
    from apps.inventory.services import restore_for_order_item

    from .orders import release_menu_stock

    reason = (reason or "").strip()
    with transaction.atomic():
        order = _lock(order)
        if order.status not in (S.PENDING, S.SUBMITTED, S.CONFIRMED, S.ACCEPTED):
            raise BusinessError("Only orders that have not started preparation can be rejected.")
        if order.items.filter(status__in=[I.PREPARING, I.READY, I.SERVED]).exists():
            raise BusinessError("Some items are already being prepared. Cancel the order instead.")
        for it in order.items.filter(status__in=LIVE_ITEM_STATUSES):
            it.status = I.REJECTED
            it.cancelled_reason = reason[:200]
            it.save(update_fields=["status", "cancelled_reason", "updated_at"])
            restore_for_order_item(it, user=actor, reason="Order rejected")
            release_menu_stock(it)
        order.cancel_reason = reason[:255]
        transition(order, S.REJECTED, actor=actor, note=reason or "Rejected")
        _after_close_money(order, actor)
        sync_tickets(order)
        _refresh_table(order)
    publish("order.status", restaurant_id=order.restaurant_id, branch_id=order.branch_id, order=order,
            data={"message": "Order rejected" + (f": {reason}" if reason else "")})
    _sms(order, "order_rejected")
    return order


def cancel_order(order, *, actor=None, actor_type="staff", reason="", allow_started=False):
    from apps.customers.services import reverse_redemption
    from apps.inventory.services import restore_for_order_item

    from .orders import release_menu_stock

    reason = (reason or "").strip()
    with transaction.atomic():
        order = _lock(order)
        if order.is_closed:
            raise BusinessError("This order is already closed.")
        started = order.items.filter(status__in=[I.PREPARING, I.READY, I.SERVED]).exists()
        if started and not allow_started:
            raise BusinessError("Some items are already being prepared and cannot be cancelled directly.")
        for it in order.items.filter(status__in=LIVE_ITEM_STATUSES):
            was_started = it.status in (I.PREPARING, I.READY, I.SERVED)
            it.status = I.CANCELLED
            it.cancelled_reason = reason[:200]
            it.save(update_fields=["status", "cancelled_reason", "updated_at"])
            if not was_started:
                restore_for_order_item(it, user=actor, reason="Order cancelled")
                release_menu_stock(it)
        if order.coupon_id:
            from django.db.models import F

            type(order.coupon).objects.filter(pk=order.coupon_id, used_count__gt=0).update(
                used_count=F("used_count") - 1)
        reverse_redemption(order)
        order.cancel_reason = reason[:255]
        transition(order, S.CANCELLED, actor=actor, actor_type=actor_type, note=reason or "Cancelled", force=True)
        _after_close_money(order, actor)
        sync_tickets(order)
        _refresh_table(order)
    publish("order.status", restaurant_id=order.restaurant_id, branch_id=order.branch_id, order=order,
            data={"message": "Order cancelled"})
    return order


def _after_close_money(order, actor):
    """A cancelled/rejected order that holds money moves to refund pending – never silently kept."""
    if order.net_paid > 0:
        transition(order, S.REFUND_PENDING, actor=actor, note="Payment must be refunded", force=True)


ITEM_TS = {I.ACCEPTED: "accepted_at", I.PREPARING: "preparing_at", I.READY: "ready_at", I.SERVED: "served_at"}


def set_item_status(item, to, *, actor=None, actor_type="staff", reason=""):
    from apps.inventory.services import restore_for_order_item

    from .orders import release_menu_stock

    reason = (reason or "").strip()
    with transaction.atomic():
        order = _lock(item.order)
        item = OrderItem.objects.select_for_update().get(pk=item.pk, order=order)
        if order.status in (S.CANCELLED, S.REJECTED, S.COMPLETED, S.REFUNDED, S.REFUND_PENDING):
            raise BusinessError("This order is closed.")
        frm = item.status
        if to == frm:
            return item
        if to not in ITEM_TRANSITIONS.get(frm, set()):
            raise BusinessError(f"Cannot move {item.name} from {I(frm).label} to {I(to).label}.")
        item.status = to
        field = ITEM_TS.get(to)
        if field and getattr(item, field) is None:
            setattr(item, field, timezone.now())
        if to in (I.CANCELLED, I.REJECTED):
            item.cancelled_reason = reason[:200]
        item.save()
        if to in (I.CANCELLED, I.REJECTED) and frm in (I.PENDING, I.ACCEPTED):
            restore_for_order_item(item, user=actor, reason=f"Item {to}")
            release_menu_stock(item)
        _record(order, frm, to, actor, actor_type, reason or f"{item.name}: {I(to).label}", item=item)
        if order.status in (S.PENDING, S.SUBMITTED, S.CONFIRMED) and to in (I.ACCEPTED, I.PREPARING, I.READY):
            order.accepted_at = order.accepted_at or timezone.now()
            order.items.filter(status=I.PENDING).exclude(pk=item.pk).update(status=I.ACCEPTED,
                                                                             accepted_at=timezone.now())
        if to in (I.CANCELLED, I.REJECTED):
            from .pricing import recalculate_order

            recalculate_order(order, save=False)
        order.version += 1
        sync_order_status(order, actor=actor)
        if not order.live_items() and order.status in ACTIVE_ORDER_STATUSES:
            transition(order, S.CANCELLED, actor=actor, note="All items cancelled", force=True)
            _after_close_money(order, actor)
        _refresh_table(order)
    publish("item.status", restaurant_id=order.restaurant_id, branch_id=order.branch_id, order=order,
            data={"item_id": item.pk, "item_status": item.status, "item_name": item.display_name,
                  "station_id": item.station_id, "message": f"{item.name}: {I(item.status).label}"})
    if to == I.READY:
        from apps.notifications.services import notify_staff

        where = f"Table {order.table.number}" if order.table_id else f"#{order.number}"
        transaction.on_commit(lambda: notify_staff(
            order.restaurant, event="order_ready", branch=order.branch, perm="waiter.use", level="success",
            title=f"Ready to serve · {where}", body=f"{item.quantity} x {item.display_name}",
            link=f"/dashboard/orders/{order.pk}/"))
        if order.status == S.READY:
            _sms(order, "order_ready")
    return item


def set_ticket_status(ticket, to_item_status, *, actor):
    """Bulk action from KDS: move every live item on a ticket forward."""
    moved = 0
    for it in ticket.items.filter(status__in=[I.PENDING, I.ACCEPTED, I.PREPARING, I.READY]):
        if to_item_status in ITEM_TRANSITIONS.get(it.status, set()):
            set_item_status(it, to_item_status, actor=actor)
            moved += 1
    return moved


def mark_served(order, *, actor):
    with transaction.atomic():
        order = _lock(order)
        ready = list(order.items.filter(status=I.READY))
        if not ready:
            raise BusinessError("No ready items to serve.")
    for it in ready:
        set_item_status(it, I.SERVED, actor=actor)
    order.refresh_from_db()
    return order


def complete_order(order, *, actor, force=False):
    from apps.customers.services import award_points_for_order

    with transaction.atomic():
        order = _lock(order)
        if order.status == S.COMPLETED:
            return order
        if order.due_amount > 0 and not force:
            raise BusinessError(f"{order.due_amount} is still due. Record payment first.")
        if order.status not in (S.SERVED, S.READY, S.ACCEPTED, S.PARTIALLY_READY, S.PREPARING, S.REFUND_PENDING):
            raise BusinessError("Order cannot be completed in its current state.")
        if order.order_type == Order.Type.DINE_IN or order.status == S.READY:
            order.items.filter(status=I.READY).update(status=I.SERVED, served_at=timezone.now())
        transition(order, S.COMPLETED, actor=actor, note="Completed", force=True)
        sync_tickets(order)
        _refresh_table(order)
        award_points_for_order(order)
    publish("order.status", restaurant_id=order.restaurant_id, branch_id=order.branch_id, order=order,
            data={"message": "Order completed"})
    return order


def set_priority(order, priority, *, actor):
    if priority not in Order.Priority.values:
        raise BusinessError("Invalid priority.")
    Order.objects.filter(pk=order.pk).update(priority=priority, version=order.version + 1)
    order.refresh_from_db()
    _record(order, order.status, order.status, actor, "staff", f"Priority → {priority}")
    publish("order.updated", restaurant_id=order.restaurant_id, branch_id=order.branch_id, order=order,
            data={"change": "priority"}, customer=False)
    return order


def assign_staff(order, user, *, actor):
    order.assigned_to = user
    order.version += 1
    order.save(update_fields=["assigned_to", "version", "updated_at"])
    publish("order.updated", restaurant_id=order.restaurant_id, branch_id=order.branch_id, order=order,
            data={"change": "assigned"}, customer=False)
    return order


def _refresh_table(order):
    if order.table_id:
        from apps.tables.services import refresh_table_status

        refresh_table_status(order.table)


def _sms(order, event):
    if order.customer_phone:
        from apps.notifications.services import send_message

        transaction.on_commit(lambda: send_message(
            order.restaurant, event=event, channel="sms", recipient=order.customer_phone,
            context={"order": order}, dedup_key=f"{event}-{order.pk}"))

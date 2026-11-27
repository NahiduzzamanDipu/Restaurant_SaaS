from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.core.exceptions import BusinessError
from apps.core.utils import hash_value, rate_limited
from apps.ordering.events import publish

from .models import QRScan, ServiceRequest, Table, TableSession

MANUAL_STATUSES = {Table.Status.RESERVED, Table.Status.CLEANING, Table.Status.OUT_OF_SERVICE}


def resolve_qr(token, *, ip="", user_agent="", track=True):
    """Validate a QR token → (table, error). Checks token, table, branch, tenant, subscription."""
    from apps.subscriptions.services import get_subscription, has_feature

    if not token or len(token) > 64:
        return None, "Invalid QR code."
    if ip and rate_limited(f"qr:{hash_value(ip)}", "60/m"):
        return None, "Too many requests. Please wait a moment and try again."
    table = (Table.objects.select_related("branch", "restaurant", "restaurant__settings")
             .filter(qr_token=token).first())
    if table is None:
        return None, "This QR code is not valid. Please ask staff for help."
    if not table.qr_enabled or not table.is_active or table.status == Table.Status.OUT_OF_SERVICE:
        return None, "This table is not taking orders right now. Please ask staff for help."
    if not table.branch.is_active or table.branch.restaurant_id != table.restaurant_id:
        return None, "This branch is currently closed."
    r = table.restaurant
    if not r.is_operational:
        return None, "This restaurant is not accepting orders right now."
    sub = get_subscription(r)
    if sub is None or not sub.is_usable or not has_feature(r, "qr_ordering"):
        return None, "Online ordering is unavailable at this restaurant right now."
    if track:
        QRScan.objects.create(table=table, ip_hash=hash_value(ip)[:64], user_agent=user_agent[:200])
        Table.objects.filter(pk=table.pk).update(qr_scan_count=table.qr_scan_count + 1)
    return table, None


def get_or_open_session(table, *, opened_by=None, guest_count=0):
    with transaction.atomic():
        t = Table.objects.select_for_update().get(pk=table.pk)
        session = TableSession.objects.filter(table=t, status=TableSession.Status.OPEN).order_by("-opened_at").first()
        if session:
            return session, False
        session = TableSession.objects.create(restaurant=t.restaurant, branch=t.branch, table=t,
                                              opened_by=opened_by, guest_count=guest_count,
                                              waiter=t.assigned_waiter)
        if t.status in (Table.Status.AVAILABLE, Table.Status.RESERVED, Table.Status.CLEANING):
            t.status = Table.Status.OCCUPIED
            t.save(update_fields=["status", "updated_at"])
    _broadcast_table(t)
    return session, True


def refresh_table_status(table):
    from apps.ordering.models import ACTIVE_ORDER_STATUSES, Order, OrderStatus

    table = Table.objects.get(pk=table.pk)
    session = table.active_session
    if session is None:
        if table.status not in MANUAL_STATUSES and table.status != Table.Status.AVAILABLE:
            table.status = Table.Status.AVAILABLE
            table.save(update_fields=["status", "updated_at"])
            _broadcast_table(table)
        return table
    orders = list(Order.objects.filter(table_session=session).exclude(status__in=["cancelled", "rejected"]))
    active = [o for o in orders if o.status in ACTIVE_ORDER_STATUSES]
    st = [o.status for o in active]
    due = sum((o.due_amount for o in orders), 0)
    if session.bill_requested_at or (orders and not active and due > 0):
        new = Table.Status.AWAITING_PAYMENT
    elif any(s in (OrderStatus.PENDING, OrderStatus.SUBMITTED) for s in st):
        new = Table.Status.ORDERING
    elif any(s in (OrderStatus.READY, OrderStatus.PARTIALLY_READY) for s in st):
        new = Table.Status.READY
    elif any(s in (OrderStatus.ACCEPTED, OrderStatus.PREPARING, OrderStatus.CONFIRMED) for s in st):
        new = Table.Status.PREPARING
    elif active and due > 0 and all(s == OrderStatus.SERVED for s in st):
        new = Table.Status.OCCUPIED
    else:
        new = Table.Status.OCCUPIED
    if table.status != new and table.status != Table.Status.OUT_OF_SERVICE:
        table.status = new
        table.save(update_fields=["status", "updated_at"])
        _broadcast_table(table)
    return table


def session_balance(session):
    from apps.ordering.models import Order

    orders = Order.objects.filter(table_session=session).exclude(status__in=["cancelled", "rejected"])
    return sum((o.due_amount for o in orders), 0)


def close_session(session, *, actor=None, force=False):
    from apps.ordering.models import ACTIVE_ORDER_STATUSES, Order
    from apps.ordering.services.status import complete_order

    with transaction.atomic():
        session = TableSession.objects.select_for_update().get(pk=session.pk)
        if session.status == TableSession.Status.CLOSED:
            return session
        due = session_balance(session)
        if due > 0 and not force:
            raise BusinessError(f"{due} is still due on this table. Take payment before closing.")
        for o in Order.objects.filter(table_session=session, status__in=ACTIVE_ORDER_STATUSES):
            try:
                complete_order(o, actor=actor, force=force)
            except BusinessError:
                if not force:
                    raise
        session.status = TableSession.Status.CLOSED
        session.closed_at = timezone.now()
        session.closed_by = actor
        session.save()
        t = session.table
        t.status = Table.Status.CLEANING
        t.save(update_fields=["status", "updated_at"])
    _broadcast_table(t)
    return session


def mark_cleaned(table):
    table.status = Table.Status.AVAILABLE
    table.save(update_fields=["status", "updated_at"])
    _broadcast_table(table)


def set_manual_status(table, status):
    if status not in Table.Status.values:
        raise BusinessError("Invalid status.")
    table.status = status
    table.save(update_fields=["status", "updated_at"])
    _broadcast_table(table)


def transfer_session(session, to_table, *, actor=None):
    """Move a sitting (and its orders) to another table."""
    from apps.ordering.models import Order

    if to_table.branch_id != session.branch_id:
        raise BusinessError("Tables must be in the same branch.")
    with transaction.atomic():
        if TableSession.objects.filter(table=to_table, status=TableSession.Status.OPEN).exists():
            raise BusinessError(f"{to_table.label} already has guests. Use merge instead.")
        old_table = session.table
        session.table = to_table
        session.save(update_fields=["table", "updated_at"])
        Order.objects.filter(table_session=session).update(table=to_table)
        old_table.status = Table.Status.CLEANING
        old_table.save(update_fields=["status", "updated_at"])
    refresh_table_status(to_table)
    _broadcast_table(old_table)
    publish("table.transfer", restaurant_id=session.restaurant_id, branch_id=session.branch_id, customer=False,
            data={"from": old_table.number, "to": to_table.number})
    return session


def merge_sessions(source, target, *, actor=None):
    """Merge source session's orders into target (bills combine)."""
    from apps.ordering.models import Order

    if source.pk == target.pk or source.branch_id != target.branch_id:
        raise BusinessError("Choose two different tables in the same branch.")
    with transaction.atomic():
        Order.objects.filter(table_session=source).update(table_session=target)
        source.status = TableSession.Status.CLOSED
        source.closed_at = timezone.now()
        source.merged_into = target
        source.closed_by = actor
        source.save()
        source.table.status = Table.Status.CLEANING
        source.table.save(update_fields=["status", "updated_at"])
    refresh_table_status(target.table)
    _broadcast_table(source.table)
    return target


def transfer_order(order, to_table, *, actor=None):
    from apps.ordering.models import Order

    if to_table.branch_id != order.branch_id:
        raise BusinessError("Tables must be in the same branch.")
    session, _ = get_or_open_session(to_table, opened_by=actor)
    old_table = order.table
    Order.objects.filter(pk=order.pk).update(table=to_table, table_session=session)
    if old_table:
        refresh_table_status(old_table)
    refresh_table_status(to_table)
    return session


def request_bill(session, *, by_customer=True):
    session.bill_requested_at = timezone.now()
    session.save(update_fields=["bill_requested_at", "updated_at"])
    refresh_table_status(session.table)
    create_service_request(session.table, session, ServiceRequest.Kind.BILL, "", enforce_cooldown=False)


def create_service_request(table, session, kind, note="", *, enforce_cooldown=True):
    if kind not in ServiceRequest.Kind.values:
        raise BusinessError("Invalid request type.")
    rs = table.restaurant.settings
    if enforce_cooldown:
        recent = ServiceRequest.objects.filter(
            table=table, kind=kind, status__in=[ServiceRequest.Status.REQUESTED, ServiceRequest.Status.ACCEPTED],
            created_at__gte=timezone.now() - timedelta(seconds=rs.service_request_cooldown_seconds),
        ).exists()
        if recent or rate_limited(f"sr:{table.pk}", "6/m"):
            raise BusinessError("We've already notified the staff. Someone will be with you shortly.")
    sr = ServiceRequest.objects.create(restaurant=table.restaurant, branch=table.branch, table=table, session=session,
                                       kind=kind, note=(note or "")[:200])
    publish("service.request", restaurant_id=table.restaurant_id, branch_id=table.branch_id, customer=False,
            data={"id": sr.pk, "table": table.number, "kind": sr.get_kind_display(), "note": sr.note})
    from apps.notifications.services import notify_staff

    transaction.on_commit(lambda: notify_staff(
        table.restaurant, event="bill_requested" if kind == "bill" else "service_request", branch=table.branch,
        level="warning", perm="service_requests.handle", title=f"{table.label}: {sr.get_kind_display()}",
        body=sr.note, link="/dashboard/service-requests/"))
    return sr


def update_service_request(sr, status, user):
    if status not in ServiceRequest.Status.values:
        raise BusinessError("Invalid status.")
    sr.status = status
    sr.handled_by = user
    sr.handled_at = timezone.now()
    sr.save(update_fields=["status", "handled_by", "handled_at", "updated_at"])
    publish("service.updated", restaurant_id=sr.restaurant_id, branch_id=sr.branch_id, customer=False,
            data={"id": sr.pk, "status": status})
    return sr


def _broadcast_table(table):
    publish("table.status", restaurant_id=table.restaurant_id, branch_id=table.branch_id, customer=False,
            data={"table_id": table.pk, "number": table.number, "status": table.status,
                  "status_label": table.get_status_display()})

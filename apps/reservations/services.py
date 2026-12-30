from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from apps.core.exceptions import BusinessError
from apps.ordering.events import publish
from apps.tables.models import Table

from .models import Reservation


def _window(date, time, minutes):
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(date, time), tz)
    return start, start + timedelta(minutes=minutes)


def table_conflicts(table, starts_at, ends_at, exclude_id=None):
    qs = Reservation.objects.filter(table=table, status__in=Reservation.BLOCKING,
                                    starts_at__lt=ends_at, ends_at__gt=starts_at)
    if exclude_id:
        qs = qs.exclude(pk=exclude_id)
    return qs.exists()


def available_tables(branch, party_size, starts_at, ends_at, exclude_id=None):
    tables = (Table.objects.filter(branch=branch, is_active=True, capacity__gte=party_size)
              .exclude(status=Table.Status.OUT_OF_SERVICE).order_by("capacity", "number"))
    return [t for t in tables if not table_conflicts(t, starts_at, ends_at, exclude_id)]


def _parse_party_size(value):
    if isinstance(value, bool):
        raise BusinessError("Party size must be between 1 and 50.")
    try:
        party_size = int(value)
    except (TypeError, ValueError):
        raise BusinessError("Party size must be between 1 and 50.")
    if party_size < 1 or party_size > 50:
        raise BusinessError("Party size must be between 1 and 50.")
    return party_size


def create_reservation(*, branch, name, phone, party_size, date, time, email="", special_request="", table=None,
                       customer=None, source="website", user=None, auto_confirm=False, preferred_section=""):
    from apps.subscriptions.services import require_feature

    require_feature(branch.restaurant, "reservations", "Reservations")
    name = (name or "").strip()
    phone = (phone or "").strip()
    if not name or not phone:
        raise BusinessError("Guest name and phone number are required.")
    party_size = _parse_party_size(party_size)
    rs = branch.restaurant.settings
    starts_at, ends_at = _window(date, time, rs.reservation_slot_minutes)
    if starts_at < timezone.now() - timedelta(minutes=5):
        raise BusinessError("Choose a time in the future.")
    if not branch.is_open_at(timezone.localtime(starts_at)):
        raise BusinessError("The restaurant is closed at that time.")
    with transaction.atomic():
        candidates = list(Table.objects.select_for_update().filter(branch=branch, is_active=True))  # serialize
        if table is not None:
            if table.branch_id != branch.pk:
                raise BusinessError("Invalid table.")
            if table.capacity < party_size:
                raise BusinessError(f"{table.label} seats only {table.capacity}.")
            if table_conflicts(table, starts_at, ends_at):
                raise BusinessError(f"{table.label} is already booked at that time.")
        else:
            free = available_tables(branch, party_size, starts_at, ends_at)
            if not free and candidates:
                raise BusinessError("No table is available for that time and party size. Try another time.")
            if auto_confirm and free:
                table = free[0]
        r = Reservation(restaurant=branch.restaurant, branch=branch, table=table, customer=customer, name=name[:120],
                        phone=phone[:20], email=(email or "").strip(), party_size=party_size, date=date, time=time,
                        duration_minutes=rs.reservation_slot_minutes, starts_at=starts_at, ends_at=ends_at,
                        special_request=(special_request or "")[:500], source=source, handled_by=user,
                        deposit_amount=rs.reservation_deposit, preferred_section=(preferred_section or "")[:60],
                        status=Reservation.Status.CONFIRMED if auto_confirm else Reservation.Status.PENDING)
        r.save()
    publish("reservation.created", restaurant_id=branch.restaurant_id, branch_id=branch.pk, customer=False,
            data={"id": r.pk, "name": r.name, "party": r.party_size, "when": f"{r.date} {r.time:%H:%M}"})
    from apps.notifications.services import notify_staff, send_message

    transaction.on_commit(lambda: notify_staff(
        branch.restaurant, event="reservation_received", branch=branch, perm="reservations.manage",
        title=f"New reservation · {r.name}", body=f"{r.party_size} guests · {r.date} {r.time:%H:%M}",
        link="/dashboard/reservations/"))
    send_message(branch.restaurant, event="reservation_confirmed" if auto_confirm else "reservation_received",
                 channel="sms", recipient=r.phone, context={"reservation": r}, dedup_key=f"resv-new-{r.pk}")
    return r


def update_reservation(r, *, date=None, time=None, party_size=None, special_request=None):
    if r.status not in (Reservation.Status.PENDING, Reservation.Status.CONFIRMED):
        raise BusinessError("This reservation can no longer be modified.")
    parsed_party = _parse_party_size(party_size) if party_size is not None else None
    with transaction.atomic():
        r = Reservation.objects.select_for_update().get(pk=r.pk)
        r.date = date or r.date
        r.time = time or r.time
        if parsed_party is not None:
            r.party_size = parsed_party
        if special_request is not None:
            r.special_request = (special_request or "")[:500]
        r.starts_at, r.ends_at = _window(r.date, r.time, r.duration_minutes)
        if r.starts_at < timezone.now() - timedelta(minutes=5):
            raise BusinessError("Choose a time in the future.")
        if r.table_id and (r.table.capacity < r.party_size or table_conflicts(r.table, r.starts_at, r.ends_at, r.pk)):
            r.table = None
            r.status = Reservation.Status.PENDING
        r.save()
    _broadcast(r)
    return r


def assign_table(r, table, *, user):
    with transaction.atomic():
        Table.objects.select_for_update().get(pk=table.pk)
        if table.branch_id != r.branch_id:
            raise BusinessError("Invalid table.")
        if table.capacity < r.party_size:
            raise BusinessError(f"{table.label} seats only {table.capacity}.")
        if table_conflicts(table, r.starts_at, r.ends_at, exclude_id=r.pk):
            raise BusinessError(f"{table.label} is already booked for that time.")
        r.table = table
        r.handled_by = user
        r.save(update_fields=["table", "handled_by", "updated_at"])
    _broadcast(r)
    return r


def set_status(r, status, *, user, note=""):
    allowed = {
        Reservation.Status.PENDING: {"confirmed", "rejected", "cancelled"},
        Reservation.Status.CONFIRMED: {"seated", "cancelled", "no_show", "pending"},
        Reservation.Status.SEATED: {"completed"},
    }
    if status not in allowed.get(r.status, set()):
        raise BusinessError(f"Cannot change reservation from {r.get_status_display()} to {status}.")
    if status == "confirmed" and not r.table_id:
        free = available_tables(r.branch, r.party_size, r.starts_at, r.ends_at, exclude_id=r.pk)
        if not free:
            raise BusinessError("No free table for this slot – assign one manually or reject.")
        r.table = free[0]
    r.status = status
    r.handled_by = user
    if note:
        r.internal_note = note[:255]
    r.save()
    if status == "seated" and r.table_id:
        from apps.tables.services import get_or_open_session

        session, _ = get_or_open_session(r.table, opened_by=user, guest_count=r.party_size)
        if r.customer_id and not session.customer_id:
            session.customer = r.customer
            session.save(update_fields=["customer"])
    if status in ("confirmed", "cancelled", "rejected"):
        from apps.notifications.services import send_message

        event = "reservation_confirmed" if status == "confirmed" else "reservation_cancelled"
        send_message(r.restaurant, event=event, channel="sms", recipient=r.phone, context={"reservation": r},
                     dedup_key=f"resv-{status}-{r.pk}")
    _broadcast(r)
    return r


def cancel_by_customer(r):
    if r.status not in (Reservation.Status.PENDING, Reservation.Status.CONFIRMED):
        raise BusinessError("This reservation can no longer be cancelled online.")
    r.status = Reservation.Status.CANCELLED
    r.save(update_fields=["status", "updated_at"])
    _broadcast(r)
    return r


def _broadcast(r):
    publish("reservation.updated", restaurant_id=r.restaurant_id, branch_id=r.branch_id, customer=False,
            data={"id": r.pk, "status": r.status})

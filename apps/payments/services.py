"""Payments, split bills, refunds and cash drawer shifts.

Guarantees:
  * order row is locked (SELECT … FOR UPDATE) for every money movement
  * idempotency keys prevent double-submits creating duplicate payments
  * (method, transaction_id) is unique per restaurant – a TxID can't be reused
  * overpayment is impossible except cash, where the excess is returned as change
  * failed gateway payments are stored as FAILED and never touch order balances
"""

import uuid
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.core.exceptions import BusinessError
from apps.core.utils import ZERO, money
from apps.ordering.events import publish
from apps.ordering.models import LIVE_ITEM_STATUSES, Order, OrderStatus
from apps.ordering.services.pricing import update_payment_status

from .models import CashShift, Payment, Refund

TXN_REQUIRED = {"bkash", "nagad", "rocket", "bank", "online"}


def open_shift_for(user, branch):
    return CashShift.objects.filter(user=user, branch=branch, status=CashShift.Status.OPEN).first()


def record_payment(order, *, method, amount, user=None, idempotency_key=None, transaction_id=None, tendered=None,
                   split_items=None, split_group="", notes="", status=Payment.Status.COMPLETED, verified=True,
                   gateway_response=None):
    amount = money(amount)
    if amount <= 0:
        raise BusinessError("Payment amount must be greater than zero.")
    if method == "loyalty":
        raise BusinessError("Redeem loyalty points as a discount, not a payment.")
    restaurant = order.restaurant
    enabled = {m for m, _ in restaurant.settings.payment_methods}
    if method not in enabled:
        raise BusinessError("This payment method is not enabled.")
    if method in TXN_REQUIRED and not (transaction_id or "").strip() and status == Payment.Status.COMPLETED:
        raise BusinessError("Transaction ID is required for this payment method.")
    if idempotency_key:
        existing = Payment.objects.for_tenant(restaurant).filter(idempotency_key=idempotency_key).first()
        if existing:
            return existing
    try:
        with transaction.atomic():
            order = Order.objects.select_for_update().select_related("restaurant", "branch", "table").get(pk=order.pk)
            if order.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.REFUNDED):
                raise BusinessError("Cannot take payment for a cancelled order.")
            due = order.due_amount
            if due <= 0 and status == Payment.Status.COMPLETED:
                raise BusinessError("This order is already fully paid.")
            tendered = money(tendered if tendered not in (None, "") else amount)
            change = ZERO
            if amount > due and status == Payment.Status.COMPLETED:
                if method != "cash":
                    raise BusinessError(f"Amount exceeds the due balance ({due}).")
                change = amount - due
                tendered = max(tendered, amount)
                amount = due
            shift = open_shift_for(user, order.branch) if user is not None else None
            payment = Payment.objects.create(
                restaurant=restaurant, branch=order.branch, order=order, method=method, amount=amount,
                tendered=tendered, change_given=change, status=status, transaction_id=transaction_id,
                idempotency_key=idempotency_key or None, split_group=split_group, split_items=split_items or [],
                received_by=user, shift=shift, verified=verified, notes=notes[:255],
                gateway_response=gateway_response or {},
                failure_reason="" if status != Payment.Status.FAILED else (notes or "Gateway failure")[:255],
            )
            if status == Payment.Status.COMPLETED:
                order.paid_amount = money(order.paid_amount + amount)
                update_payment_status(order)
                order.version += 1
                order.save(update_fields=["paid_amount", "payment_status", "version", "updated_at"])
                _maybe_autocomplete(order, user)
    except IntegrityError as exc:
        if idempotency_key:
            existing = Payment.objects.for_tenant(restaurant).filter(idempotency_key=idempotency_key).first()
            if existing:
                return existing
        raise BusinessError("This transaction ID was already used for another payment.") from exc
    if status == Payment.Status.COMPLETED:
        publish("payment.received", restaurant_id=order.restaurant_id, branch_id=order.branch_id, order=order,
                data={"amount": str(amount), "method": method, "message": f"Payment of {amount} received"})
        if order.customer_phone:
            from apps.notifications.services import send_message

            transaction.on_commit(lambda: send_message(
                restaurant, event="payment_received", channel="sms", recipient=order.customer_phone,
                context={"order": order, "amount": amount}, dedup_key=f"pay-{payment.pk}"))
    return payment


def record_failed_payment(order, *, method, amount, user=None, reason="", gateway_response=None):
    """Gateway declined: keep an audit row, never change balances."""
    return record_payment(order, method=method, amount=amount, user=user, status=Payment.Status.FAILED,
                          notes=reason or "Payment failed", verified=False, gateway_response=gateway_response,
                          transaction_id=None)


def _maybe_autocomplete(order, user):

    if order.due_amount > 0:
        return
    served = all(i.status == "served" for i in order.items.all() if i.status in LIVE_ITEM_STATUSES)
    takeaway_ready = order.order_type != Order.Type.DINE_IN and order.status == OrderStatus.READY
    if order.status in (OrderStatus.SERVED,) or (served and order.status != OrderStatus.PENDING) or takeaway_ready:
        transaction.on_commit(lambda: _safe_complete(order.pk, user))


def _safe_complete(order_id, user):
    from apps.core.exceptions import BusinessError as BE
    from apps.ordering.services.status import complete_order

    try:
        complete_order(Order.objects.get(pk=order_id), actor=user)
    except BE:
        pass


def split_by_items_amount(order, item_ids):
    """Share of the order total attributable to the chosen items (discounts/tax/service pro-rated)."""
    if isinstance(item_ids, (str, bytes)):
        raise BusinessError("Invalid item selection.")
    parsed_ids = set()
    for raw in item_ids or ():
        if isinstance(raw, bool):
            raise BusinessError("Invalid item selection.")
        try:
            parsed_ids.add(int(raw))
        except (TypeError, ValueError):
            raise BusinessError("Invalid item selection.")
    items = [i for i in order.items.all() if i.status in LIVE_ITEM_STATUSES]
    chosen = [i for i in items if i.pk in parsed_ids]
    if not chosen:
        raise BusinessError("Select at least one item.")
    gross_all = sum((i.unit_total * i.quantity for i in items), ZERO)
    gross_sel = sum((i.unit_total * i.quantity for i in chosen), ZERO)
    if gross_all <= 0:
        return ZERO
    share = money(order.total * gross_sel / gross_all)
    return min(share, order.due_amount)


def split_equal_amounts(order, ways):
    if isinstance(ways, bool):
        raise BusinessError("Split between 2 and 20 people.")
    try:
        ways = int(ways)
    except (TypeError, ValueError):
        raise BusinessError("Split between 2 and 20 people.")
    if ways < 2 or ways > 20:
        raise BusinessError("Split between 2 and 20 people.")
    due = order.due_amount
    base = money(due / ways)
    amounts = [base] * ways
    amounts[-1] = due - base * (ways - 1)
    return amounts


def session_orders(session):
    return list(Order.objects.filter(table_session=session).exclude(
        status__in=[OrderStatus.CANCELLED, OrderStatus.REJECTED]).order_by("created_at"))


def pay_session(session, *, method, amount, user, transaction_id=None, tendered=None, idempotency_key=None):
    """Merged bill: one payment spread across every unpaid order of a table session."""
    amount = money(amount)
    orders = [o for o in session_orders(session) if o.due_amount > 0]
    total_due = sum((o.due_amount for o in orders), ZERO)
    if not orders:
        raise BusinessError("Nothing is due for this table.")
    if amount > total_due and method != "cash":
        raise BusinessError(f"Amount exceeds the table balance ({total_due}).")
    group = idempotency_key or uuid.uuid4().hex[:20]
    remaining, payments = min(amount, total_due), []
    change = amount - total_due if amount > total_due else ZERO
    for i, o in enumerate(orders):
        if remaining <= 0:
            break
        part = min(remaining, o.due_amount)
        txn = transaction_id if i == 0 else (f"{transaction_id}-{i}" if transaction_id else None)
        p = record_payment(o, method=method, amount=part, user=user, transaction_id=txn, split_group=group,
                           idempotency_key=f"{group}-{o.pk}", tendered=part + (change if i == 0 else ZERO),
                           notes="Table bill")
        payments.append(p)
        remaining -= part
    return payments, change


def request_refund(payment, *, amount, reason, user, can_approve=False):
    amount = money(amount)
    reason = (reason or "").strip()
    if amount <= 0:
        raise BusinessError("Refund amount must be positive.")
    if not reason:
        raise BusinessError("A reason is required for refunds.")
    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=payment.pk)
        if payment.status != Payment.Status.COMPLETED:
            raise BusinessError("Only completed payments can be refunded.")
        pending = sum((r.amount for r in payment.refunds.filter(status=Refund.Status.PENDING)), ZERO)
        if amount > payment.refundable - pending:
            raise BusinessError(f"Maximum refundable is {payment.refundable - pending}.")
        refund = Refund.objects.create(restaurant=payment.restaurant, branch=payment.branch, order=payment.order,
                                       payment=payment, amount=amount, method=payment.method, reason=reason[:255],
                                       requested_by=user)
    if can_approve:
        refund = approve_refund(refund, user=user)
    else:
        from apps.notifications.services import notify_staff

        notify_staff(payment.restaurant, event="refund_processed", branch=payment.branch, level="warning",
                     perm="payments.refund", title=f"Refund approval needed · #{payment.order.number}",
                     body=f"{amount} – {reason}", link="/dashboard/payments/")
    return refund


def approve_refund(refund, *, user, approve=True):
    with transaction.atomic():
        refund = Refund.objects.select_for_update().select_related("payment").get(pk=refund.pk)
        if refund.status != Refund.Status.PENDING:
            raise BusinessError("This refund was already processed.")
        if not approve:
            refund.status = Refund.Status.REJECTED
            refund.approved_by = user
            refund.processed_at = timezone.now()
            refund.save()
            return refund
        order = Order.objects.select_for_update().get(pk=refund.order_id)
        if refund.amount > refund.payment.refundable:
            raise BusinessError("Refund exceeds the refundable amount.")
        refund.status = Refund.Status.COMPLETED
        refund.approved_by = user
        refund.processed_at = timezone.now()
        refund.shift = open_shift_for(user, order.branch) if user else None
        refund.save()
        order.refunded_amount = money(order.refunded_amount + refund.amount)
        update_payment_status(order)
        if order.status == OrderStatus.REFUND_PENDING and order.net_paid <= 0:
            order.status = OrderStatus.REFUNDED
        order.version += 1
        order.save()
    publish("refund.processed", restaurant_id=order.restaurant_id, branch_id=order.branch_id, order=order,
            data={"amount": str(refund.amount), "message": f"Refund of {refund.amount} processed"})
    if order.customer_phone:
        from apps.notifications.services import send_message

        transaction.on_commit(lambda: send_message(
            order.restaurant, event="refund_processed", channel="sms", recipient=order.customer_phone,
            context={"order": order, "amount": refund.amount}, dedup_key=f"refund-{refund.pk}"))
    return refund


# ------------------------------------------------------------------ cash drawer shifts
def open_shift(user, branch, opening_cash):
    opening = money(opening_cash or 0)
    if opening < 0:
        raise BusinessError("Opening cash cannot be negative.")
    if open_shift_for(user, branch):
        raise BusinessError("You already have an open shift.")
    return CashShift.objects.create(restaurant=branch.restaurant, branch=branch, user=user,
                                    opening_cash=opening)


def shift_summary(shift):
    pays = shift.payments.filter(status=Payment.Status.COMPLETED)
    by_method = {}
    for p in pays:
        by_method[p.method] = by_method.get(p.method, ZERO) + p.amount
    cash_refunds = sum((r.amount for r in shift.refunds.filter(status=Refund.Status.COMPLETED, method="cash")), ZERO)
    expected = shift.opening_cash + by_method.get("cash", ZERO) - cash_refunds + shift.cash_in - shift.cash_out
    return {"by_method": by_method, "cash_refunds": cash_refunds, "expected_cash": money(expected),
            "total": sum(by_method.values(), ZERO), "count": pays.count()}


def cash_movement(shift, amount, direction, note=""):
    if direction not in ("in", "out"):
        raise BusinessError("Invalid cash drawer direction.")
    amount = money(amount)
    if amount <= 0:
        raise BusinessError("Amount must be positive.")
    with transaction.atomic():
        shift = CashShift.objects.select_for_update().get(pk=shift.pk)
        if shift.status != CashShift.Status.OPEN:
            raise BusinessError("Shift is closed.")
        if direction == "in":
            shift.cash_in += amount
        else:
            shift.cash_out += amount
        shift.notes = (shift.notes + f" | {direction} {amount} {(note or '').strip()}")[-255:]
        shift.save()
    return shift


def close_shift(shift, counted_cash, notes=""):
    counted = money(counted_cash)
    if counted < 0:
        raise BusinessError("Counted cash cannot be negative.")
    with transaction.atomic():
        shift = CashShift.objects.select_for_update().get(pk=shift.pk)
        if shift.status != CashShift.Status.OPEN:
            raise BusinessError("Shift already closed.")
        summary = shift_summary(shift)
        shift.expected_cash = summary["expected_cash"]
        shift.counted_cash = counted
        shift.difference = shift.counted_cash - shift.expected_cash
        shift.status = CashShift.Status.CLOSED
        shift.closed_at = timezone.now()
        notes = (notes or "").strip()
        if notes:
            shift.notes = (shift.notes + " | " + notes)[-255:]
        shift.save()
    return shift


def total_paid(order):
    return sum((p.amount for p in order.payments.filter(status=Payment.Status.COMPLETED)), Decimal("0"))

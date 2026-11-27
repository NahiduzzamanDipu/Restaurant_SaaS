from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from apps.core.exceptions import BusinessError
from apps.inventory.models import BranchStock, PurchaseOrder, PurchaseOrderItem, Supplier
from apps.inventory.services import receive_purchase_order
from apps.ordering.services.orders import create_order
from apps.ordering.services import status as st
from apps.payments import services as pay
from apps.payments.models import Payment
from apps.reservations.services import create_reservation, set_status
from apps.subscriptions.models import Subscription
from apps.subscriptions.services import has_feature, process_lifecycle
from apps.tables.models import Table
from apps.tables.services import close_session, get_or_open_session, request_bill

pytestmark = pytest.mark.django_db


def order_for(t, lines=None):
    session, _ = get_or_open_session(t["table"])
    return create_order(restaurant=t["r"], branch=t["branch"], table=t["table"], table_session=session,
                        lines=lines or [{"item_id": t["burger"].pk}])  # 300 -> 345


def test_cash_change_and_no_overpayment_for_cards(ta, staff):
    o = order_for(ta)
    with pytest.raises(BusinessError, match="exceeds"):
        pay.record_payment(o, method="card", amount=Decimal("1000"), user=staff["cashier"])
    p = pay.record_payment(o, method="cash", amount=Decimal("500"), user=staff["cashier"])
    o.refresh_from_db()
    assert p.amount == Decimal("345.00") and p.change_given == Decimal("155.00")
    assert o.payment_status == "paid" and o.due_amount == 0
    with pytest.raises(BusinessError, match="already fully paid"):
        pay.record_payment(o, method="cash", amount=Decimal("1"), user=staff["cashier"])


def test_duplicate_payments_prevented(ta, staff):
    o = order_for(ta)
    a = pay.record_payment(o, method="cash", amount=Decimal("100"), idempotency_key="pay-1", user=staff["cashier"])
    b = pay.record_payment(o, method="cash", amount=Decimal("100"), idempotency_key="pay-1", user=staff["cashier"])
    assert a.pk == b.pk
    o.refresh_from_db()
    assert o.paid_amount == Decimal("100.00") and o.payment_status == "partial"
    pay.record_payment(o, method="bkash", amount=Decimal("50"), transaction_id="TX1", user=staff["cashier"])
    with pytest.raises(BusinessError, match="already used"):
        pay.record_payment(o, method="bkash", amount=Decimal("50"), transaction_id="TX1", user=staff["cashier"])
    with pytest.raises(BusinessError, match="Transaction ID"):
        pay.record_payment(o, method="bkash", amount=Decimal("50"), user=staff["cashier"])


def test_failed_payment_does_not_change_balance(ta, staff):
    o = order_for(ta)
    p = pay.record_failed_payment(o, method="card", amount=Decimal("345"), user=staff["cashier"], reason="Declined")
    o.refresh_from_db()
    assert p.status == Payment.Status.FAILED and o.paid_amount == 0 and o.payment_status == "unpaid"


def test_refund_limits_and_status(ta, staff):
    o = order_for(ta)
    p = pay.record_payment(o, method="cash", amount=o.total, user=staff["cashier"])
    with pytest.raises(BusinessError):
        pay.request_refund(p, amount=Decimal("1000"), reason="x", user=staff["manager"], can_approve=True)
    r = pay.request_refund(p, amount=Decimal("45"), reason="Cold food", user=staff["cashier"])
    assert r.status == "pending"
    pay.approve_refund(r, user=staff["manager"])
    o.refresh_from_db()
    assert o.refunded_amount == Decimal("45.00") and o.due_amount == Decimal("45.00")


def test_split_bills_and_session_payment(ta, staff):
    o1 = order_for(ta)
    o2 = order_for(ta, [{"item_id": ta["fries"].pk}])  # 115
    amounts = pay.split_equal_amounts(o1, 3)
    assert sum(amounts) == o1.due_amount
    share = pay.split_by_items_amount(o1, [o1.items.get().pk])
    assert share == o1.total
    session = o1.table_session
    request_bill(session)
    payments, change = pay.pay_session(session, method="cash", amount=Decimal("500"), user=staff["cashier"])
    assert len(payments) == 2 and change == Decimal("40.00")
    for o in (o1, o2):
        o.refresh_from_db()
        assert o.payment_status == "paid"


def test_table_session_closes_only_when_paid(ta, staff):
    o = order_for(ta)
    st.accept_order(o, actor=staff["manager"])
    session = o.table_session
    with pytest.raises(BusinessError, match="due"):
        close_session(session, actor=staff["manager"])
    pay.record_payment(o, method="cash", amount=o.total, user=staff["cashier"])
    close_session(session, actor=staff["manager"])
    o.refresh_from_db()
    ta["table"].refresh_from_db()
    assert o.status == "completed" and ta["table"].status == Table.Status.CLEANING


def test_cash_shift_reconciliation(ta, staff):
    shift = pay.open_shift(staff["cashier"], ta["branch"], Decimal("1000"))
    o = order_for(ta)
    pay.record_payment(o, method="cash", amount=o.total, user=staff["cashier"])
    closed = pay.close_shift(shift, Decimal("1345"))
    assert closed.expected_cash == Decimal("1345.00") and closed.difference == 0


def test_purchase_order_partial_receiving(ta):
    sup = Supplier.objects.create(restaurant=ta["r"], name="Farm")
    po = PurchaseOrder.objects.create(restaurant=ta["r"], branch=ta["branch"], supplier=sup, number="PO-1",
                                      status="ordered")
    item = PurchaseOrderItem.objects.create(purchase_order=po, ingredient=ta["chicken"], quantity=Decimal("500"),
                                            unit_cost=Decimal("0.6"))
    receive_purchase_order(po, {item.pk: "200"}, user=None)
    po.refresh_from_db()
    assert po.status == "partial"
    with pytest.raises(BusinessError):
        receive_purchase_order(po, {item.pk: "400"}, user=None)
    receive_purchase_order(po, {item.pk: "300"}, user=None)
    po.refresh_from_db()
    assert po.status == "received"
    assert BranchStock.objects.get(branch=ta["branch"], ingredient=ta["chicken"]).quantity == Decimal("1500")


def test_reservation_conflicts_prevented(ta, staff):
    day = timezone.localdate() + timedelta(days=2)
    from datetime import time

    r1 = create_reservation(branch=ta["branch"], name="A", phone="017", party_size=2, date=day, time=time(19, 0),
                            table=ta["table"])
    with pytest.raises(BusinessError, match="already booked"):
        create_reservation(branch=ta["branch"], name="B", phone="018", party_size=2, date=day, time=time(19, 30),
                           table=ta["table"])
    create_reservation(branch=ta["branch"], name="C", phone="019", party_size=2, date=day, time=time(21, 0),
                       table=ta["table"])
    set_status(r1, "confirmed", user=staff["manager"])
    with pytest.raises(BusinessError):
        create_reservation(branch=ta["branch"], name="D", phone="011", party_size=10, date=day, time=time(13, 0))


def test_subscription_lifecycle_and_feature_gating(ta):
    sub = ta["r"].subscription
    assert has_feature(ta["r"], "kds")
    sub.trial_ends_at = sub.current_period_end = timezone.now() - timedelta(days=1)
    sub.save()
    process_lifecycle()
    sub.refresh_from_db()
    assert sub.status == Subscription.Status.PAST_DUE and has_feature(ta["r"], "kds")
    process_lifecycle(now=timezone.now() + timedelta(days=10))
    sub.refresh_from_db()
    ta["r"].refresh_from_db()
    assert sub.status == "expired" and ta["r"].status == "suspended"
    assert not has_feature(ta["r"], "kds")
    with pytest.raises(BusinessError):
        order_for(ta)

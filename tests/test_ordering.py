"""Order creation, pricing, editing rules, kitchen workflow."""

from decimal import Decimal

import pytest

from apps.core.exceptions import BusinessError
from apps.inventory.models import BranchStock, StockTransaction
from apps.kitchen.models import KitchenStation
from apps.ordering.models import Order, OrderChangeRequest, OrderEditHistory
from apps.ordering.services import editing, status as st
from apps.ordering.services.orders import add_items_to_order, create_order
from apps.payments.models import FinancialAdjustment
from apps.payments.services import record_payment
from apps.tables.services import get_or_open_session

pytestmark = pytest.mark.django_db


def place(t, lines, **kw):
    session, _ = get_or_open_session(t["table"])
    return create_order(restaurant=t["r"], branch=t["branch"], lines=lines, table=t["table"], table_session=session,
                        device_key="dev-1", **kw)


def test_server_side_pricing_with_vat_and_service_charge(ta):
    o = place(ta, [{"item_id": ta["burger"].pk, "addon_ids": [ta["cheese"].pk], "quantity": 2, "unit_price": "1"}])
    # (300 + 50) * 2 = 700; SC 10% = 70; VAT 5% = 35  -> 805
    assert o.subtotal == Decimal("700.00")
    assert o.service_charge_total == Decimal("70.00")
    assert o.vat_total == Decimal("35.00")
    assert o.total == Decimal("805.00")
    assert o.status == "pending" and o.source == "qr"


def test_variation_price_and_default(ta):
    o = place(ta, [{"item_id": ta["pizza"].pk}])
    assert o.items.get().unit_price == Decimal("800.00")  # default "Large"
    small = ta["pizza"].variations.get(name="Small")
    o2 = place(ta, [{"item_id": ta["pizza"].pk, "variation_id": small.pk}])
    assert o2.items.get().unit_price == Decimal("500.00")


def test_rejects_foreign_addon_and_unavailable_items(ta, tb):
    with pytest.raises(BusinessError):
        place(ta, [{"item_id": ta["burger"].pk, "addon_ids": [tb["cheese"].pk]}])
    with pytest.raises(BusinessError):  # item of another restaurant
        place(ta, [{"item_id": tb["burger"].pk}])
    ta["fries"].availability = "sold_out"
    ta["fries"].save()
    with pytest.raises(BusinessError, match="sold out"):
        place(ta, [{"item_id": ta["fries"].pk}])


def test_idempotency_prevents_duplicate_orders(ta):
    a = place(ta, [{"item_id": ta["burger"].pk}], idempotency_key="k-1")
    b = place(ta, [{"item_id": ta["burger"].pk}], idempotency_key="k-1")
    assert a.pk == b.pk
    assert Order.objects.filter(restaurant=ta["r"]).count() == 1


def test_portion_stock_prevents_overselling(ta):
    ta["fries"].track_stock, ta["fries"].stock_qty = True, 2
    ta["fries"].save()
    with pytest.raises(BusinessError, match="left"):
        place(ta, [{"item_id": ta["fries"].pk, "quantity": 3}])
    place(ta, [{"item_id": ta["fries"].pk, "quantity": 2}])
    with pytest.raises(BusinessError, match="sold out"):
        place(ta, [{"item_id": ta["fries"].pk, "quantity": 1}])


def test_recipe_stock_deduction_and_restore(ta):
    o = place(ta, [{"item_id": ta["burger"].pk, "quantity": 2}])
    stock = BranchStock.objects.get(branch=ta["branch"], ingredient=ta["chicken"])
    assert stock.quantity == Decimal("700")  # 1000 - 2*150
    assert StockTransaction.objects.filter(kind="recipe").count() == 1
    editing.remove_item(o, o.items.get().pk, actor_type="customer")
    stock.refresh_from_db()
    assert stock.quantity == Decimal("1000")


def test_customer_edits_pending_item_and_history_is_kept(ta):
    o = place(ta, [{"item_id": ta["burger"].pk}, {"item_id": ta["fries"].pk}])
    burger_item = o.items.get(name="Burger")
    ticket_version = burger_item.ticket.version
    editing.update_item(o, burger_item.pk, quantity=3, addon_ids=[ta["cheese"].pk], actor_type="customer")
    o.refresh_from_db()
    burger_item.refresh_from_db()
    assert burger_item.quantity == 3 and burger_item.line_total == Decimal("1050.00")
    assert burger_item.ticket.version == ticket_version + 1 and burger_item.ticket.modified_flag
    h = OrderEditHistory.objects.get(order=o)
    assert h.old_data["quantity"] == 1 and h.new_data["quantity"] == 3
    assert h.old_total < h.new_total == o.total


def test_item_level_rules_preparing_item_locked_other_items_editable(ta, staff):
    o = place(ta, [{"item_id": ta["burger"].pk}, {"item_id": ta["fries"].pk}])
    mgr = staff["manager"]
    st.accept_order(o, actor=mgr)
    burger, fries = o.items.get(name="Burger"), o.items.get(name="Fries")
    st.set_item_status(burger, "preparing", actor=mgr)
    # preparing item: direct edit blocked
    with pytest.raises(BusinessError) as e:
        editing.update_item(o, burger.pk, quantity=2, actor_type="customer")
    assert e.value.code == "item_locked"
    # other (accepted, not started) item: still editable
    editing.update_item(o, fries.pk, quantity=2, actor_type="customer")
    fries.refresh_from_db()
    assert fries.quantity == 2
    # change request for preparing item
    cr = editing.request_change(o, item_id=burger.pk, kind="cancel_item", message="Too slow")
    assert cr.status == "pending"
    with pytest.raises(BusinessError):
        editing.request_change(o, item_id=burger.pk, kind="cancel_item")
    editing.resolve_change_request(cr, approve=True, actor=mgr)
    burger.refresh_from_db()
    o.refresh_from_db()
    assert burger.status == "cancelled"
    assert o.total == Decimal("230.00")  # 2 fries = 200 + SC 20 + VAT 10


def test_ready_item_cannot_be_edited_or_requested(ta, staff):
    o = place(ta, [{"item_id": ta["burger"].pk}, {"item_id": ta["fries"].pk}])
    it = o.items.get(name="Fries")
    st.set_item_status(it, "ready", actor=staff["manager"])
    with pytest.raises(BusinessError):
        editing.update_item(o, it.pk, quantity=2, actor_type="customer")
    with pytest.raises(BusinessError):
        editing.request_change(o, item_id=it.pk, kind="modify", message="x")


def test_order_status_derived_from_items_and_station_routing(ta, staff):
    grill = KitchenStation.objects.create(restaurant=ta["r"], name="Grill X", code="grillx")
    ta["burger"].station = grill
    ta["burger"].save()
    o = place(ta, [{"item_id": ta["burger"].pk}, {"item_id": ta["fries"].pk}])
    assert o.tickets.count() == 2
    assert o.items.get(name="Burger").station == grill
    mgr = staff["kitchen_staff"]
    st.accept_order(o, actor=staff["manager"])
    b, f = o.items.get(name="Burger"), o.items.get(name="Fries")
    st.set_item_status(b, "preparing", actor=mgr)
    o.refresh_from_db()
    assert o.status == "preparing"
    st.set_item_status(b, "ready", actor=mgr)
    o.refresh_from_db()
    assert o.status == "partially_ready"
    st.set_item_status(f, "ready", actor=mgr)
    o.refresh_from_db()
    assert o.status == "ready"
    st.mark_served(o, actor=staff["waiter"])
    o.refresh_from_db()
    assert o.status == "served"
    with pytest.raises(BusinessError):  # unpaid
        st.complete_order(o, actor=staff["manager"])


def test_invalid_transition_rejected(ta, staff):
    o = place(ta, [{"item_id": ta["burger"].pk}])
    it = o.items.get()
    with pytest.raises(BusinessError):
        st.set_item_status(it, "served", actor=staff["manager"])


def test_add_more_items_to_active_order(ta, staff):
    o = place(ta, [{"item_id": ta["burger"].pk}])
    st.accept_order(o, actor=staff["manager"])
    add_items_to_order(o, [{"item_id": ta["fries"].pk}], actor_type="customer")
    o.refresh_from_db()
    assert o.items.count() == 2 and o.items.get(name="Fries").batch == 2
    assert o.subtotal == Decimal("400.00")


def test_edit_after_payment_records_financial_adjustment(ta, staff):
    o = place(ta, [{"item_id": ta["burger"].pk}, {"item_id": ta["fries"].pk}])
    record_payment(o, method="cash", amount=o.total, user=staff["cashier"])
    o.refresh_from_db()
    assert o.payment_status == "paid"
    editing.remove_item(o, o.items.get(name="Fries").pk, actor_type="customer")
    o.refresh_from_db()
    adj = FinancialAdjustment.objects.get(order=o)
    assert adj.kind == "edit_decrease" and adj.amount < 0 and adj.status == "pending"
    assert o.payment_status == "overpaid" and o.credit_amount == -adj.amount


def test_customer_cancel_rules(ta, staff):
    o = place(ta, [{"item_id": ta["burger"].pk}])
    order, cr = editing.customer_cancel_order(o, device_key="dev-1")
    assert cr is None and order.status == "cancelled"
    o2 = place(ta, [{"item_id": ta["burger"].pk}])
    st.set_item_status(o2.items.get(), "preparing", actor=staff["manager"])
    order, cr = editing.customer_cancel_order(o2, device_key="dev-1")
    assert cr is not None and cr.kind == OrderChangeRequest.Kind.CANCEL_ORDER
    with pytest.raises(BusinessError):
        editing.customer_cancel_order(o2, device_key="someone-else")

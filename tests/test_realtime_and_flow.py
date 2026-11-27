"""WebSocket authorisation/synchronisation and the full critical guest→kitchen→cashier scenario over HTTP."""

import json
from decimal import Decimal

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from channels.testing import WebsocketCommunicator
from django.test import Client

from apps.ordering.models import Order
from config.asgi import application

pytestmark = pytest.mark.django_db(transaction=True)


def ws(path, cookie=None):
    headers = [(b"origin", b"http://localhost"), (b"host", b"localhost")]
    if cookie:
        headers.append((b"cookie", cookie.encode()))
    return WebsocketCommunicator(application, path, headers=headers)


async def drain(comm, want, tries=8):
    seen = []
    for _ in range(tries):
        try:
            msg = await comm.receive_json_from(timeout=3)
        except Exception:
            break
        seen.append(msg)
        if msg.get("type") == want:
            break
    return seen


def guest_places_order(t, item, idem):
    guest = Client()
    guest.get(f"/q/{t['table'].qr_token}/")
    guest.post(f"/q/{t['table'].qr_token}/cart/", {"act": "add", "item_id": item.pk, "quantity": 1})
    guest.post(f"/q/{t['table'].qr_token}/place/", {"idem": idem})
    return Order.objects.get(idempotency_key=idem)


def test_staff_socket_auth_and_live_order_event(ta, tb, staff):
    c = Client()
    c.force_login(staff["manager"])
    cookie = f"sessionid={c.cookies['sessionid'].value}"

    async def scenario():
        anon = ws(f"/ws/staff/{ta['branch'].pk}/")
        ok, _ = await anon.connect()
        assert not ok, "anonymous socket must be rejected"

        foreign = ws(f"/ws/staff/{tb['branch'].pk}/", cookie)
        ok, _ = await foreign.connect()
        assert not ok, "Restaurant A staff must not join Restaurant B's branch"

        comm = ws(f"/ws/staff/{ta['branch'].pk}/", cookie)
        ok, _ = await comm.connect()
        assert ok
        assert (await comm.receive_json_from())["type"] == "hello"
        order = await sync_to_async(guest_places_order)(ta, ta["burger"], "ws-1")
        seen = await drain(comm, "order.created")
        await comm.disconnect()
        created = [m for m in seen if m.get("type") == "order.created"]
        assert created, seen
        assert created[0]["order"]["number"] == order.number and created[0]["order"]["table"] == "08"

    async_to_sync(scenario)()


def test_customer_socket_receives_item_ready_and_rejects_bad_token(ta, staff):
    from apps.ordering.services import status as st

    order = guest_places_order(ta, ta["fries"], "ws-2")
    item = order.items.first()

    async def scenario():
        bad = ws("/ws/order/not-a-real-token-123/")
        ok, _ = await bad.connect()
        assert not ok

        comm = ws(f"/ws/order/{order.access_token}/")
        ok, _ = await comm.connect()
        assert ok
        await comm.receive_json_from()
        await sync_to_async(st.set_item_status)(item, "ready", actor=staff["kitchen_staff"])
        seen = await drain(comm, "item.status")
        await comm.disconnect()
        events = [m for m in seen if m.get("type") == "item.status"]
        assert events and events[0]["data"]["item_status"] == "ready"
        assert "perm" not in json.dumps(events[0])  # customers never get staff-only fields

    async_to_sync(scenario)()


def test_critical_scenario_end_to_end(ta, staff):
    """Scan Table 08 → order → manager/kitchen/cashier → edit → ready → bill → pay → receipt → session closes."""
    token = ta["table"].qr_token
    guest = Client()
    assert guest.get(f"/q/{token}/").status_code == 200
    guest.post(f"/q/{token}/cart/", {"act": "add", "item_id": ta["burger"].pk, "addon_ids": [ta["cheese"].pk],
                                     "quantity": 1, "notes": "no onion"})
    guest.post(f"/q/{token}/cart/", {"act": "add", "item_id": ta["fries"].pk, "quantity": 1})
    r = guest.post(f"/q/{token}/place/", {"idem": "flow-1", "name": "Rina", "phone": "01711111111"})
    assert r.status_code == 302
    order = Order.objects.get(idempotency_key="flow-1")
    assert guest.get(r["Location"]).status_code == 200
    guest.post(f"/q/{token}/place/", {"idem": "flow-1"})  # double tap → no duplicate
    assert Order.objects.filter(restaurant=ta["r"]).count() == 1

    mgr = Client()
    mgr.force_login(staff["manager"])
    assert ("#" + order.number).encode() in mgr.get("/dashboard/orders/live/").content
    mgr.post(f"/dashboard/orders/{order.pk}/action/accept/")
    kitchen = Client()
    kitchen.force_login(staff["kitchen_staff"])
    burger = order.items.get(name="Burger")
    fries = order.items.get(name="Fries")
    kitchen.post(f"/dashboard/kitchen/item/{burger.pk}/preparing/")
    assert b"no onion" in kitchen.get("/dashboard/kitchen/tickets/").content

    assert guest.post(f"/o/{order.access_token}/item/{fries.pk}/update/", {"quantity": 2}).status_code == 200
    blocked = guest.post(f"/o/{order.access_token}/item/{burger.pk}/update/", {"quantity": 3},
                         HTTP_HX_REQUEST="true")
    assert blocked.status_code == 422
    assert guest.post(f"/o/{order.access_token}/item/{burger.pk}/request/",
                      {"kind": "modify", "message": "extra sauce"}).status_code == 200
    order.refresh_from_db()
    assert order.subtotal == Decimal("550.00")  # (300+50) + 2*100
    assert order.edit_history.count() == 1
    assert b"extra sauce" in mgr.get(f"/dashboard/orders/{order.pk}/").content

    kitchen.post(f"/dashboard/kitchen/item/{burger.pk}/ready/")
    kitchen.post(f"/dashboard/kitchen/item/{fries.pk}/ready/")
    waiter = Client()
    waiter.force_login(staff["waiter"])
    assert b"Ready to serve" in waiter.get("/dashboard/waiter/").content
    waiter.post(f"/dashboard/orders/{order.pk}/items/{burger.pk}/served/")
    waiter.post(f"/dashboard/orders/{order.pk}/items/{fries.pk}/served/")
    order.refresh_from_db()
    assert order.status == "served"

    guest.post(f"/o/{order.access_token}/bill/")
    cashier = Client()
    cashier.force_login(staff["cashier"])
    assert b"BILL REQUESTED" in cashier.get("/dashboard/pos/open/").content
    resp = cashier.post(f"/dashboard/pos/session/{order.table_session_id}/pay/",
                        {"method": "cash", "amount": str(order.total + 50), "idem": "cash-1", "close": "1"})
    assert resp.status_code == 204, resp.content
    order.refresh_from_db()
    assert order.payment_status == "paid" and order.status == "completed"
    assert order.table_session.status == "closed"
    assert b"PAID" in cashier.get(f"/dashboard/orders/{order.pk}/receipt/").content

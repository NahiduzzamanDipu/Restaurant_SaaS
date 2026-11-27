"""Tenant isolation, RBAC, QR security, REST API."""

import pytest
from django.test import Client
from rest_framework.test import APIClient

from apps.integrations.models import APIKey
from apps.ordering.services.orders import create_order
from apps.tables.services import get_or_open_session, resolve_qr

pytestmark = pytest.mark.django_db


def make_order(t):
    s, _ = get_or_open_session(t["table"])
    return create_order(restaurant=t["r"], branch=t["branch"], lines=[{"item_id": t["burger"].pk}],
                        table=t["table"], table_session=s)


def test_restaurant_a_cannot_access_restaurant_b(ta, tb, login):
    ob = make_order(tb)
    c = login(Client(), ta["owner"])
    assert c.get(f"/dashboard/orders/{ob.pk}/").status_code == 404
    assert c.post(f"/dashboard/orders/{ob.pk}/action/accept/").status_code == 404
    assert c.get(f"/dashboard/menu/items/{tb['burger'].pk}/").status_code == 404
    assert c.get(f"/dashboard/tables/{tb['table'].pk}/qr/").status_code == 404
    assert c.post(f"/dashboard/menu/items/{tb['burger'].pk}/availability/", {"value": "sold_out"}).status_code == 404
    tb["burger"].refresh_from_db()
    assert tb["burger"].availability == "available"
    resp = c.get("/dashboard/orders/")
    assert ob.number.encode() not in resp.content or b"Beta" not in resp.content


def test_api_is_tenant_scoped(ta, tb):
    oa, ob = make_order(ta), make_order(tb)
    api = APIClient()
    api.force_authenticate(ta["owner"])
    ids = [o["id"] for o in api.get("/api/v1/orders/").json()["results"]]
    assert oa.pk in ids and ob.pk not in ids
    assert api.get(f"/api/v1/orders/{ob.pk}/").status_code == 404
    assert api.get("/api/v1/orders/", HTTP_X_BRANCH_ID=str(tb["branch"].pk)).status_code == 403


def test_api_key_auth_and_scopes(ta, tb):
    key, raw = APIKey.generate(ta["r"], "test", scopes=["orders"])
    api = APIClient()
    r = api.get("/api/v1/menu-items/", HTTP_X_API_KEY=raw)
    assert r.status_code == 200 and {i["name"] for i in r.json()["results"]} == {"Burger", "Fries", "Pizza"}
    created = api.post("/api/v1/orders/", {"lines": [{"item_id": ta["fries"].pk, "quantity": 2}],
                                           "idempotency_key": "api-1"}, format="json", HTTP_X_API_KEY=raw)
    assert created.status_code == 201, created.content
    assert created.json()["subtotal"] == "200.00"
    # cannot order another tenant's item
    bad = api.post("/api/v1/orders/", {"lines": [{"item_id": tb["fries"].pk}]}, format="json", HTTP_X_API_KEY=raw)
    assert bad.status_code == 422
    # no payments scope
    oid = created.json()["id"]
    pay = api.post(f"/api/v1/orders/{oid}/payments/", {"method": "cash", "amount": "10", "idempotency_key": "p"},
                   format="json", HTTP_X_API_KEY=raw)
    assert pay.status_code == 422
    assert api.get("/api/v1/orders/", HTTP_X_API_KEY="rk_invalid").status_code == 401


def test_token_auth(ta):
    from tests.conftest import PW

    api = APIClient()
    tok = api.post("/api/v1/auth/token/", {"email": "owner@alpha.test", "password": PW}, format="json").json()["token"]
    api.credentials(HTTP_AUTHORIZATION=f"Token {tok}")
    me = api.get("/api/v1/me/").json()
    assert me["restaurant"]["name"] == "Alpha Kitchen" and "orders.manage" in me["permissions"]


def test_public_qr_api(ta):
    api = APIClient()
    menu = api.get(f"/api/v1/public/qr/{ta['table'].qr_token}/menu/")
    assert menu.status_code == 200 and menu.json()["table"] == "08"
    r = api.post(f"/api/v1/public/qr/{ta['table'].qr_token}/orders/",
                 {"lines": [{"item_id": ta["burger"].pk}], "idempotency_key": "pub-1"}, format="json")
    assert r.status_code == 201
    status = api.get(f"/api/v1/public/orders/{r.json()['tracking_token']}/").json()
    assert status["status"] == "pending" and len(status["items"]) == 1
    assert api.get("/api/v1/public/qr/nope-nope-nope/menu/").status_code == 404


def test_qr_token_validation_and_revocation(ta):
    t = ta["table"]
    assert resolve_qr(t.qr_token)[0] == t
    assert resolve_qr("garbage")[0] is None
    old = t.qr_token
    t.regenerate_qr()
    assert resolve_qr(old)[0] is None and resolve_qr(t.qr_token)[0] == t
    t.qr_enabled = False
    t.save()
    assert resolve_qr(t.qr_token)[0] is None
    t.qr_enabled = True
    t.save()
    ta["r"].status = "suspended"
    ta["r"].save()
    assert resolve_qr(t.qr_token)[0] is None


def test_role_permissions_enforced(ta, staff, login):
    waiter = login(Client(), staff["waiter"])
    assert waiter.get("/dashboard/reports/").status_code == 403
    assert waiter.get("/dashboard/pos/").status_code == 403
    assert waiter.get("/dashboard/waiter/").status_code == 200
    kitchen = login(Client(), staff["kitchen_staff"])
    o = make_order(ta)
    assert kitchen.post(f"/dashboard/pos/pay/{o.pk}/", {"method": "cash", "amount": "10"}).status_code == 403
    assert kitchen.get("/dashboard/kitchen/").status_code == 200
    assert kitchen.get("/dashboard/staff/").status_code == 403
    cashier = login(Client(), staff["cashier"])
    assert cashier.get("/dashboard/menu/items/").status_code == 403
    assert cashier.get("/dashboard/pos/").status_code == 200


def test_customer_cannot_edit_someone_elses_order(ta):
    o = make_order(ta)
    stranger = Client()
    r = stranger.post(f"/o/{o.access_token}/item/{o.items.get().pk}/remove/", HTTP_HX_REQUEST="true")
    assert r.status_code == 422
    o.items.get().refresh_from_db()
    assert o.items.get().status == "pending"


def test_unauthenticated_redirects(ta):
    assert Client().get("/dashboard/").status_code == 302
    assert Client().get("/platform/").status_code == 302

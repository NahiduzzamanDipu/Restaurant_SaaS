"""Operational screens: Kitchen Display, POS/cashier, waiter app."""

import uuid
from datetime import timedelta

from django.contrib import messages
from django.db.models import Prefetch, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from apps.core.exceptions import BusinessError
from apps.customers.services import get_or_create_customer
from apps.kitchen.models import KitchenStation, KitchenTicket
from apps.menu.models import Category, MenuItem
from apps.notifications.services import notify_staff
from apps.ordering.models import ACTIVE_ORDER_STATUSES, ItemStatus, Order, OrderItem
from apps.ordering.services import orders as order_svc, status as st
from apps.ordering.services.orders import preview_cart
from apps.payments import services as pay
from apps.payments.models import CashShift, Payment
from apps.tables.models import ServiceRequest, Table, TableSession
from apps.tables import services as tsvc

from .decorators import business_action, hx_toast, staff_required


# ====================================================================== KDS
@staff_required("kitchen.use", feature="kds")
def kitchen(request):
    stations = [s for s in KitchenStation.objects.for_tenant(request.restaurant).filter(is_active=True)
                if s.branch_id in (None, request.branch.pk)]
    return render(request, "dashboard/kitchen/kds.html", {"stations": stations,
                                                          "station_id": request.GET.get("station", ""),
                                                          "view": request.GET.get("view", "active")})


@staff_required("kitchen.use", feature="kds")
def kitchen_tickets(request):
    r = request.restaurant
    view = request.GET.get("view", "active")
    qs = (KitchenTicket.objects.for_tenant(r).filter(branch=request.branch)
          .select_related("order", "order__table", "station")
          .prefetch_related(Prefetch("items", queryset=OrderItem.objects.prefetch_related("addons").order_by("id"))))
    if view == "done":
        qs = qs.filter(status__in=["ready", "done"], updated_at__gte=timezone.now() - timedelta(hours=6)).order_by(
            "-updated_at")[:40]
    else:
        qs = qs.filter(status__in=["new", "in_progress"]).exclude(order__status__in=["cancelled", "rejected"]).order_by(
            "created_at")
    station = request.GET.get("station")
    if station:
        qs = qs.filter(station_id=station)
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(order__number__icontains=q) | Q(order__table__number=q))
    tickets = list(qs)
    prio = {"rush": 0, "high": 1, "normal": 2}
    if view != "done":
        tickets.sort(key=lambda t: (prio.get(t.order.priority, 2), t.created_at))
    rs = r.settings
    return render(request, "dashboard/kitchen/partials/tickets.html", {
        "tickets": tickets, "view": view, "warn": max(1, rs.kitchen_overdue_minutes // 2),
        "late": rs.kitchen_overdue_minutes,
        "stats": _kitchen_stats(r, request.branch)})


def _kitchen_stats(r, branch):
    today = timezone.localdate()
    qs = OrderItem.objects.filter(order__restaurant=r, order__branch=branch, order__business_date=today)
    done = qs.filter(ready_at__isnull=False, preparing_at__isnull=False)
    mins = [(i.ready_at - i.preparing_at).total_seconds() / 60 for i in done.only("ready_at", "preparing_at")[:300]]
    return {"queued": qs.filter(status__in=["pending", "accepted"]).count(),
            "cooking": qs.filter(status="preparing").count(), "ready": qs.filter(status="ready").count(),
            "avg": round(sum(mins) / len(mins), 1) if mins else None}


def _kds_response(request, message):
    resp = HttpResponse(status=204)
    return hx_toast(resp, message, extra={"kds-refresh": True})


@require_POST
@staff_required("kitchen.use")
@business_action
def kitchen_item(request, item_id, to):
    item = get_object_or_404(OrderItem.objects.select_related("order"), pk=item_id,
                             order__restaurant=request.restaurant, order__branch=request.branch)
    if to not in ("accepted", "preparing", "ready"):
        raise BusinessError("Invalid status.")
    st.set_item_status(item, to, actor=request.user)
    return _kds_response(request, f"{item.name}: {ItemStatus(to).label}")


@require_POST
@staff_required("kitchen.use")
@business_action
def kitchen_ticket_action(request, ticket_id, name):
    t = get_object_or_404(KitchenTicket.objects.for_tenant(request.restaurant).select_related("order"),
                          pk=ticket_id, branch=request.branch)
    if name == "accept":
        if t.order.status in ("pending", "submitted", "confirmed"):
            st.accept_order(t.order, actor=request.user)
        msg = "Accepted"
    elif name == "start":
        msg = f"Started {st.set_ticket_status(t, 'preparing', actor=request.user)} item(s)"
    elif name == "ready":
        for it in t.items.filter(status__in=["pending", "accepted"]):
            st.set_item_status(it, "preparing", actor=request.user)
        msg = f"{st.set_ticket_status(t, 'ready', actor=request.user)} item(s) ready"
    elif name == "ack":
        t.modified_flag = False
        t.save(update_fields=["modified_flag"])
        msg = "Change acknowledged"
    elif name == "clarify":
        t.clarification = request.POST.get("message", "")[:255]
        t.save(update_fields=["clarification"])
        notify_staff(request.restaurant, event="change_request", branch=request.branch, level="warning",
                     perm="orders.manage", title=f"Kitchen needs clarification · #{t.order.number}",
                     body=t.clarification, link=f"/dashboard/orders/{t.order_id}/")
        msg = "Clarification sent to manager"
    elif name == "recall":
        for it in t.items.filter(status="ready"):
            st.set_item_status(it, "preparing", actor=request.user)
        msg = "Ticket recalled"
    else:
        raise BusinessError("Unknown action.")
    return _kds_response(request, msg)


@require_POST
@staff_required("kitchen.use")
@business_action
def kitchen_unavailable(request, item_id):
    oi = get_object_or_404(OrderItem.objects.select_related("menu_item"), pk=item_id,
                           order__restaurant=request.restaurant)
    if oi.menu_item:
        MenuItem.all_objects.filter(pk=oi.menu_item_id).update(availability=MenuItem.Availability.SOLD_OUT)
        from django.core.cache import cache

        cache.delete(f"menu:{request.restaurant.pk}")
    notify_staff(request.restaurant, event="kitchen_delay", branch=request.branch, level="danger",
                 perm="orders.manage", title=f"{oi.name} flagged unavailable",
                 body=f"Order #{oi.order.number}: contact the guest to replace it.",
                 link=f"/dashboard/orders/{oi.order_id}/")
    return _kds_response(request, f"{oi.name} marked sold out · manager notified")


# ====================================================================== POS
def _pos_cart(request):
    return request.session.setdefault(f"pos_cart_{request.branch.pk}", {"lines": [], "order_type": "dine_in",
                                                                         "table_id": None, "phone": "", "name": "",
                                                                         "coupon": "", "notes": ""})


def _save_pos(request, cart):
    request.session[f"pos_cart_{request.branch.pk}"] = cart
    request.session.modified = True


@staff_required("pos.use", feature="pos")
def pos(request):
    r = request.restaurant
    cats = Category.objects.for_tenant(r).filter(is_visible=True)
    shift = pay.open_shift_for(request.user, request.branch)
    tables = Table.objects.for_tenant(r).filter(branch=request.branch, is_active=True)
    return render(request, "dashboard/pos/pos.html", {"categories": cats, "shift": shift, "tables": tables,
                                                      "methods": r.settings.payment_methods})


@staff_required("orders.view")
def pos_items(request):
    qs = (MenuItem.objects.for_tenant(request.restaurant).select_related("category")
          .prefetch_related("variations", "addon_groups__addons", "branches"))
    if request.GET.get("cat"):
        qs = qs.filter(category_id=request.GET["cat"])
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(sku__iexact=q) | Q(name_bn__icontains=q))
    items = [(i, i.availability_reason(request.branch)) for i in qs[:120]]
    return render(request, "dashboard/pos/partials/items.html", {"items": items})


@staff_required("orders.view")
def pos_item_options(request, item_id):
    item = get_object_or_404(MenuItem.objects.for_tenant(request.restaurant).prefetch_related(
        "variations", "addon_groups__addons"), pk=item_id)
    return render(request, "dashboard/pos/partials/options.html", {"item": item})


@staff_required("pos.use")
def pos_cart(request):
    cart = _pos_cart(request)
    p = request.POST if request.method == "POST" else None
    if p is not None:
        act = p.get("act")
        if act == "add":
            try:
                item_id = int(p["item_id"])
                qty = max(1, min(50, int(p.get("quantity") or 1)))
            except (KeyError, TypeError, ValueError):
                return HttpResponse(status=400)
            cart["lines"].append({"key": uuid.uuid4().hex[:10], "item_id": item_id,
                                  "variation_id": p.get("variation_id") or None,
                                  "addon_ids": [int(a) for a in p.getlist("addon_ids") if a.isdigit()],
                                  "quantity": qty, "notes": p.get("notes", "")[:255]})
        elif act in ("inc", "dec", "del"):
            for ln in cart["lines"]:
                if ln["key"] == p.get("key"):
                    if act == "inc":
                        ln["quantity"] = min(50, ln["quantity"] + 1)
                    elif act == "dec":
                        ln["quantity"] -= 1
                    if act == "del" or ln["quantity"] < 1:
                        cart["lines"].remove(ln)
                    break
        elif act == "meta":
            cart["order_type"] = p.get("order_type", cart["order_type"])
            raw_table = p.get("table_id")
            cart["table_id"] = int(raw_table) if raw_table and raw_table.isdigit() else None
            cart["phone"] = p.get("phone", "")[:20]
            cart["name"] = p.get("name", "")[:120]
            cart["coupon"] = p.get("coupon", "")[:30]
            cart["notes"] = p.get("notes", "")[:500]
        elif act == "clear":
            cart = {"lines": [], "order_type": "dine_in", "table_id": None, "phone": "", "name": "", "coupon": "",
                    "notes": ""}
        _save_pos(request, cart)
    preview = preview_cart(request.restaurant, request.branch, cart["lines"], order_type=cart["order_type"],
                           coupon_code=cart.get("coupon") or None)
    tables = Table.objects.for_tenant(request.restaurant).filter(branch=request.branch, is_active=True)
    return render(request, "dashboard/pos/partials/cart.html", {"cart": cart, "preview": preview, "tables": tables})


@require_POST
@staff_required("pos.use", feature="pos")
@business_action
def pos_place(request):
    cart = _pos_cart(request)
    if not cart["lines"]:
        raise BusinessError("Add items first.")
    table = session = None
    if cart["order_type"] == "dine_in" and cart.get("table_id"):
        table = get_object_or_404(Table.objects.for_tenant(request.restaurant), pk=cart["table_id"],
                                  branch=request.branch)
        session, _ = tsvc.get_or_open_session(table, opened_by=request.user)
    customer = get_or_create_customer(request.restaurant, cart["phone"], cart["name"]) if cart.get("phone") else None
    order = order_svc.create_order(
        restaurant=request.restaurant, branch=request.branch, lines=cart["lines"], source=Order.Source.POS,
        order_type=cart["order_type"], table=table, table_session=session, customer=customer,
        customer_name=cart.get("name", ""), customer_phone=cart.get("phone", ""), notes=cart.get("notes", ""),
        coupon_code=cart.get("coupon") or None, idempotency_key=request.POST.get("idem") or None,
        created_by=request.user)
    _save_pos(request, {"lines": [], "order_type": "dine_in", "table_id": None, "phone": "", "name": "", "coupon": "",
                        "notes": ""})
    resp = HttpResponse(status=204)
    return hx_toast(resp, f"Order #{order.number} sent to kitchen", extra={"pos-placed": {"order": order.pk}})


@staff_required("pos.use")
def pos_open_orders(request):
    qs = (Order.objects.for_tenant(request.restaurant).filter(branch=request.branch)
          .filter(Q(status__in=ACTIVE_ORDER_STATUSES) | Q(payment_status__in=["unpaid", "partial"],
                                                          status="completed"))
          .exclude(status__in=["cancelled", "rejected"]).select_related("table").order_by("-created_at")[:60])
    q = request.GET.get("q", "")
    if q:
        qs = [o for o in qs if q in o.number or (o.table and q == o.table.number)]
    sessions = (TableSession.objects.for_tenant(request.restaurant)
                .filter(branch=request.branch, status="open").select_related("table"))
    bills = ServiceRequest.objects.for_tenant(request.restaurant).filter(branch=request.branch, kind="bill",
                                                                        status__in=["requested", "accepted"])
    return render(request, "dashboard/pos/partials/open_orders.html", {"orders": qs, "sessions": sessions,
                                                                       "bill_requests": bills})


@staff_required("pos.use")
def pos_checkout(request, pk):
    order = get_object_or_404(Order.objects.for_tenant(request.restaurant).prefetch_related("items__addons"), pk=pk,
                              branch=request.branch)
    split = request.GET.get("split", "")
    ctx = {"order": order, "methods": request.restaurant.settings.payment_methods, "split": split,
           "payments": order.payments.all(), "idem": uuid.uuid4().hex}
    if split == "equal":
        raw_ways = request.GET.get("ways") or 2
        try:
            ways = int(raw_ways)
            ctx["equal_amounts"] = pay.split_equal_amounts(order, ways)
        except (TypeError, ValueError):
            ways = 2
            ctx["error"] = "Split between 2 and 20 people."
        except BusinessError as e:
            ctx["error"] = e.message
        ctx["ways"] = ways
    elif split == "items" and request.GET.getlist("items"):
        try:
            ctx["item_amount"] = pay.split_by_items_amount(order, request.GET.getlist("items"))
            ctx["selected"] = [int(i) for i in request.GET.getlist("items")]
        except (BusinessError, TypeError, ValueError) as e:
            ctx["error"] = getattr(e, "message", "Invalid item selection.")
    return render(request, "dashboard/pos/partials/checkout.html", ctx)


@require_POST
@staff_required("payments.manage")
@business_action
def pos_pay(request, pk):
    order = get_object_or_404(Order.objects.for_tenant(request.restaurant), pk=pk, branch=request.branch)
    p = request.POST
    payment = pay.record_payment(order, method=p.get("method"), amount=p.get("amount") or 0, user=request.user,
                                 idempotency_key=p.get("idem") or None, transaction_id=p.get("transaction_id") or None,
                                 tendered=p.get("tendered") or None, split_items=p.getlist("split_items"),
                                 split_group=p.get("split_group", ""))
    order.refresh_from_db()
    msg = f"Payment {payment.amount} recorded"
    if payment.change_given:
        msg += f" · change {payment.change_given}"
    resp = HttpResponse(status=204)
    return hx_toast(resp, msg, extra={"pos-paid": {"order": order.pk, "due": str(order.due_amount),
                                                   "change": str(payment.change_given)}})


@staff_required("pos.use")
def pos_session_bill(request, session_id):
    session = get_object_or_404(TableSession.objects.for_tenant(request.restaurant).select_related("table"),
                                pk=session_id, branch=request.branch)
    orders = pay.session_orders(session)
    return render(request, "dashboard/pos/partials/session_bill.html", {
        "session": session, "orders": orders, "due": sum((o.due_amount for o in orders), 0),
        "methods": request.restaurant.settings.payment_methods, "idem": uuid.uuid4().hex})


@require_POST
@staff_required("payments.manage")
@business_action
def pos_session_pay(request, session_id):
    session = get_object_or_404(TableSession.objects.for_tenant(request.restaurant), pk=session_id,
                                branch=request.branch)
    p = request.POST
    payments, change = pay.pay_session(session, method=p.get("method"), amount=p.get("amount") or 0,
                                       user=request.user, transaction_id=p.get("transaction_id") or None,
                                       idempotency_key=p.get("idem") or None)
    msg = f"Table bill paid ({len(payments)} order(s))" + (f" · change {change}" if change else "")
    if p.get("close") == "1" and tsvc.session_balance(session) <= 0:
        tsvc.close_session(session, actor=request.user)
        msg += " · table closed"
    ServiceRequest.objects.filter(session=session, kind="bill", status__in=["requested", "accepted"]).update(
        status="completed", handled_by=request.user, handled_at=timezone.now())
    return hx_toast(HttpResponse(status=204), msg, extra={"pos-paid": {"session": session.pk}})


@require_POST
@staff_required("pos.use")
@business_action
def shift_action(request, name):
    shift = pay.open_shift_for(request.user, request.branch)
    if name == "open":
        pay.open_shift(request.user, request.branch, request.POST.get("opening_cash") or 0)
        messages.success(request, "Shift opened.")
    elif name == "close":
        if not shift:
            raise BusinessError("No open shift.")
        s = pay.close_shift(shift, request.POST.get("counted_cash") or 0, request.POST.get("notes", ""))
        messages.success(request, f"Shift closed. Difference: {s.difference}")
        return redirect("dashboard:shift_report", pk=s.pk)
    elif name in ("in", "out"):
        if not shift:
            raise BusinessError("Open a shift first.")
        pay.cash_movement(shift, request.POST.get("amount") or 0, name, request.POST.get("note", ""))
        messages.success(request, "Cash drawer updated.")
    nxt = request.POST.get("next")
    if nxt and url_has_allowed_host_and_scheme(nxt, {request.get_host()}, request.is_secure()):
        return redirect(nxt)
    return redirect("dashboard:pos")


@staff_required("pos.use")
def shift_report(request, pk):
    shift = get_object_or_404(CashShift.objects.for_tenant(request.restaurant).select_related("user", "branch"), pk=pk)
    if shift.user_id != request.user.pk and not request.membership.has_perm("reports.view"):
        raise BusinessError("Not allowed.")
    return render(request, "dashboard/pos/shift_report.html", {"shift": shift, "summary": pay.shift_summary(shift),
                                                               "payments": shift.payments.select_related("order")})


@staff_required("pos.use")
def shifts(request):
    qs = CashShift.objects.for_tenant(request.restaurant).filter(branch=request.branch).select_related("user")[:100]
    return render(request, "dashboard/pos/shifts.html", {"shifts": qs})


# =================================================================== Waiter
@staff_required("waiter.use")
def waiter(request):
    tables = (Table.objects.for_tenant(request.restaurant).filter(branch=request.branch, is_active=True)
              .select_related("section", "assigned_waiter"))
    mine = request.GET.get("mine") == "1"
    if mine:
        tables = tables.filter(assigned_waiter=request.user)
    ready_items = (OrderItem.objects.filter(order__restaurant=request.restaurant, order__branch=request.branch,
                                            status="ready").select_related("order", "order__table")[:40])
    requests_ = ServiceRequest.objects.for_tenant(request.restaurant).filter(
        branch=request.branch, status__in=["requested", "accepted", "in_progress"]).select_related("table")[:30]
    tpl = "dashboard/waiter/partials/board.html" if request.GET.get("partial") else "dashboard/waiter/waiter.html"
    return render(request, tpl, {"tables": tables, "ready_items": ready_items, "requests": requests_, "mine": mine})


@staff_required("waiter.use")
def waiter_table(request, table_id):
    table = get_object_or_404(Table.objects.for_tenant(request.restaurant), pk=table_id, branch=request.branch)
    session = table.active_session
    orders = (Order.objects.filter(table_session=session).exclude(status__in=["cancelled", "rejected"])
              .prefetch_related("items__addons") if session else [])
    return render(request, "dashboard/waiter/table.html", {
        "table": table, "session": session, "orders": orders,
        "due": sum((o.due_amount for o in orders), 0) if session else 0,
        "categories": Category.objects.for_tenant(request.restaurant).filter(is_visible=True),
        "tables": Table.objects.for_tenant(request.restaurant).filter(branch=request.branch, is_active=True)
        .exclude(pk=table.pk)})


@require_POST
@staff_required("waiter.use")
@business_action
def waiter_action(request, table_id, name):
    table = get_object_or_404(Table.objects.for_tenant(request.restaurant), pk=table_id, branch=request.branch)
    session = table.active_session
    p = request.POST
    if name == "open":
        try:
            guests = max(0, int(p.get("guests") or 0))
        except (TypeError, ValueError):
            raise BusinessError("Invalid guest count.")
        tsvc.get_or_open_session(table, opened_by=request.user, guest_count=guests)
        msg = "Table opened"
    elif name == "order":
        if session is None:
            session, _ = tsvc.get_or_open_session(table, opened_by=request.user)
        line = {"item_id": p.get("item_id"), "variation_id": p.get("variation_id") or None,
                "addon_ids": p.getlist("addon_ids"), "quantity": p.get("quantity") or 1, "notes": p.get("notes", "")}
        existing = Order.objects.filter(table_session=session, status__in=ACTIVE_ORDER_STATUSES).order_by(
            "-created_at").first()
        if existing:
            order_svc.add_items_to_order(existing, [line], actor=request.user, actor_type="staff")
        else:
            order_svc.create_order(restaurant=request.restaurant, branch=request.branch, lines=[line],
                                   source=Order.Source.WAITER, table=table, table_session=session,
                                   created_by=request.user, idempotency_key=p.get("idem") or None)
        msg = "Sent to kitchen"
    elif name in ("serve", "transfer", "merge", "close") and session is None:
        raise BusinessError("This table has no open session.")
    elif name == "serve":
        for it in OrderItem.objects.filter(order__table_session=session, status="ready"):
            st.set_item_status(it, "served", actor=request.user)
        msg = "Served"
    elif name == "bill":
        if not session:
            raise BusinessError("Table has no open session.")
        tsvc.request_bill(session, by_customer=False)
        msg = "Bill requested · cashier notified"
    elif name == "transfer":
        to = get_object_or_404(Table.objects.for_tenant(request.restaurant), pk=p.get("to_table"),
                               branch=request.branch)
        tsvc.transfer_session(session, to, actor=request.user)
        return redirect("dashboard:waiter_table", table_id=to.pk)
    elif name == "merge":
        to = get_object_or_404(Table.objects.for_tenant(request.restaurant), pk=p.get("to_table"),
                               branch=request.branch)
        if not to.active_session:
            raise BusinessError("Target table has no open session.")
        tsvc.merge_sessions(session, to.active_session, actor=request.user)
        return redirect("dashboard:waiter_table", table_id=to.pk)
    elif name == "call_manager":
        notify_staff(request.restaurant, event="service_request", branch=request.branch, level="warning",
                     perm="orders.manage", title=f"{table.label}: waiter needs a manager", body=p.get("note", ""))
        msg = "Manager notified"
    elif name == "close":
        tsvc.close_session(session, actor=request.user)
        msg = "Table closed"
    elif name == "cleaned":
        tsvc.mark_cleaned(table)
        msg = "Table available"
    else:
        raise BusinessError("Unknown action.")
    messages.success(request, msg)
    return redirect("dashboard:waiter_table", table_id=table.pk)


@staff_required("payments.manage")
def payments(request):
    from django.core.paginator import Paginator

    from apps.payments.models import Refund

    qs = Payment.objects.for_tenant(request.restaurant).filter(branch=request.branch).select_related(
        "order", "received_by")
    if request.GET.get("method"):
        qs = qs.filter(method=request.GET["method"])
    if request.GET.get("status"):
        qs = qs.filter(status=request.GET["status"])
    page = Paginator(qs, 30).get_page(request.GET.get("page"))
    refunds = Refund.objects.for_tenant(request.restaurant).filter(branch=request.branch).select_related(
        "order", "requested_by", "approved_by")[:30]
    from apps.payments.models import METHOD_CHOICES

    return render(request, "dashboard/payments/list.html", {"page_obj": page, "refunds": refunds,
                                                            "methods": METHOD_CHOICES})


@require_POST
@staff_required("payments.manage")
@business_action
def refund_request(request, payment_id):
    p = get_object_or_404(Payment.objects.for_tenant(request.restaurant), pk=payment_id)
    r = pay.request_refund(p, amount=request.POST.get("amount") or 0, reason=request.POST.get("reason", ""),
                           user=request.user, can_approve=request.membership.has_perm("payments.refund"))
    messages.success(request, "Refund processed." if r.status == "completed" else "Refund sent for approval.")
    nxt = request.POST.get("next")
    if nxt and url_has_allowed_host_and_scheme(nxt, {request.get_host()}, request.is_secure()):
        return redirect(nxt)
    return redirect("dashboard:payments")


@require_POST
@staff_required("payments.refund")
@business_action
def refund_decide(request, refund_id):
    from apps.payments.models import Refund

    r = get_object_or_404(Refund.objects.for_tenant(request.restaurant), pk=refund_id)
    pay.approve_refund(r, user=request.user, approve=request.POST.get("decision") == "approve")
    messages.success(request, "Refund updated.")
    return redirect("dashboard:payments")

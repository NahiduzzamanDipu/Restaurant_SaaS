from datetime import date

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Prefetch, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.accounts.models import User
from apps.audit.services import audit
from apps.core.exceptions import BusinessError
from apps.menu.models import Category, MenuItem
from apps.ordering.models import (ACTIVE_ORDER_STATUSES, ItemStatus, Order, OrderChangeRequest, OrderItem,
                                  OrderStatus)
from apps.ordering.services import editing, orders as order_svc, status as st
from apps.payments.models import FinancialAdjustment

from .decorators import business_action, hx_toast, staff_required


def order_qs(request):
    return (Order.objects.for_tenant(request.restaurant).select_related("table", "customer", "assigned_to")
            .prefetch_related(Prefetch("items", queryset=OrderItem.objects.prefetch_related("addons"))))


def get_order(request, pk):
    qs = order_qs(request)
    order = get_object_or_404(qs, pk=pk)
    if not any(b.pk == order.branch_id for b in request.branches):
        from django.http import Http404

        raise Http404
    return order


@staff_required("orders.view")
def live(request):
    qs = order_qs(request).filter(branch=request.branch, status__in=ACTIVE_ORDER_STATUSES).order_by("created_at")
    src = request.GET.get("source")
    if src:
        qs = qs.filter(source=src)
    orders = list(qs)
    cols = [
        ("new", "New", [o for o in orders if o.status in (OrderStatus.PENDING, OrderStatus.SUBMITTED)]),
        ("kitchen", "In kitchen", [o for o in orders if o.status in (OrderStatus.ACCEPTED, OrderStatus.CONFIRMED,
                                                                       OrderStatus.PREPARING)]),
        ("ready", "Ready", [o for o in orders if o.status in (OrderStatus.READY, OrderStatus.PARTIALLY_READY)]),
        ("served", "Served · awaiting payment", [o for o in orders if o.status == OrderStatus.SERVED]),
    ]
    pending_requests = OrderChangeRequest.objects.filter(order__restaurant=request.restaurant,
                                                         order__branch=request.branch, status="pending").count()
    ctx = {"cols": cols, "count": len(orders), "pending_requests": pending_requests, "source": src}
    if request.headers.get("HX-Request") and request.GET.get("partial"):
        return render(request, "dashboard/orders/partials/board.html", ctx)
    return render(request, "dashboard/orders/live.html", ctx)


@staff_required("orders.view")
def history(request):
    qs = order_qs(request).filter(branch__in=request.branches)
    g = request.GET
    if g.get("branch") == "current" or not g.get("branch"):
        qs = qs.filter(branch=request.branch)
    if g.get("status"):
        qs = qs.filter(status=g["status"])
    if g.get("payment"):
        qs = qs.filter(payment_status=g["payment"])
    if g.get("source"):
        qs = qs.filter(source=g["source"])
    if g.get("type"):
        qs = qs.filter(order_type=g["type"])
    try:
        if g.get("start"):
            qs = qs.filter(business_date__gte=date.fromisoformat(g["start"]))
        if g.get("end"):
            qs = qs.filter(business_date__lte=date.fromisoformat(g["end"]))
    except ValueError:
        messages.error(request, "Invalid date filter.")
    q = g.get("q", "").strip()
    if q:
        qs = qs.filter(Q(number__icontains=q) | Q(customer_phone__icontains=q) | Q(customer_name__icontains=q) |
                       Q(table__number=q))
    page = Paginator(qs, 25).get_page(g.get("page"))
    return render(request, "dashboard/orders/history.html", {
        "page_obj": page, "statuses": OrderStatus.choices, "sources": Order.Source.choices,
        "types": Order.Type.choices, "payments": Order.PaymentStatus.choices})


@staff_required("orders.view")
def detail(request, pk):
    order = get_order(request, pk)
    rs = request.restaurant.settings
    staff = User.objects.filter(memberships__restaurant=request.restaurant, memberships__is_active=True)
    ctx = {
        "order": order,
        "items": order.items.all(),
        "history": order.status_history.select_related("actor", "order_item")[:50],
        "edits": order.edit_history.select_related("actor", "approved_by", "order_item")[:50],
        "requests": order.change_requests.select_related("order_item", "resolved_by"),
        "adjustments": order.adjustments.select_related("created_by", "approved_by"),
        "payments": order.payments.select_related("received_by"),
        "refunds": order.refunds.all(),
        "staff": staff,
        "priorities": Order.Priority.choices,
        "item_statuses": ItemStatus,
        "settings": rs,
        "categories": Category.objects.for_tenant(request.restaurant).filter(is_visible=True),
    }
    tpl = "dashboard/orders/partials/detail_body.html" if request.GET.get("partial") else "dashboard/orders/detail.html"
    return render(request, tpl, ctx)


def _done(request, order, message):
    if request.headers.get("HX-Request"):
        resp = HttpResponse(status=204)
        resp["HX-Refresh"] = "true" if request.POST.get("refresh") else "false"
        return hx_toast(resp, message, extra={"order-changed": order.pk})
    messages.success(request, message)
    return redirect("dashboard:order_detail", pk=order.pk)


@require_POST
@staff_required("orders.manage")
@business_action
def action(request, pk, name):
    order = get_order(request, pk)
    u = request.user
    p = request.POST
    if name == "accept":
        st.accept_order(order, actor=u)
        msg = f"Order #{order.number} accepted"
    elif name == "reject":
        st.reject_order(order, actor=u, reason=p.get("reason", ""))
        msg = "Order rejected"
    elif name == "cancel":
        st.cancel_order(order, actor=u, reason=p.get("reason", "") or "Cancelled by staff", allow_started=True)
        msg = "Order cancelled"
    elif name == "complete":
        st.complete_order(order, actor=u, force=p.get("force") == "1" and request.membership.has_perm(
            "orders.discount"))
        msg = "Order completed"
    elif name == "serve":
        st.mark_served(order, actor=u)
        msg = "Marked as served"
    elif name == "priority":
        st.set_priority(order, p.get("priority"), actor=u)
        msg = "Priority updated"
    elif name == "assign":
        uid = p.get("user_id", "")
        user = User.objects.filter(pk=int(uid), memberships__restaurant=request.restaurant).first() if uid.isdigit() \
            else None
        st.assign_staff(order, user, actor=u)
        msg = "Assignment updated"
    elif name == "discount":
        if not request.membership.has_perm("orders.discount"):
            raise BusinessError("You are not allowed to apply discounts.")
        order_svc.set_manual_discount(order, p.get("amount") or 0, p.get("reason", ""), actor=u)
        msg = "Discount applied"
    elif name == "coupon":
        order_svc.apply_coupon_to_order(order, p.get("code"), actor=u)
        msg = "Coupon applied"
    elif name == "notes":
        editing.update_order_notes(order, p.get("notes", ""), actor=u, actor_type="staff")
        msg = "Notes saved"
    elif name == "delivery":
        deliv = p.get("delivery_status", order.delivery_status)
        if deliv not in Order.DeliveryStatus.values:
            raise BusinessError("Invalid delivery status.")
        order.delivery_status = deliv
        did = p.get("driver_id", "")
        drv = User.objects.filter(pk=int(did), memberships__restaurant=request.restaurant).first() if did.isdigit() \
            else None
        order.driver = drv
        order.version += 1
        order.save(update_fields=["delivery_status", "driver", "version", "updated_at"])
        msg = "Delivery updated"
    else:
        raise BusinessError("Unknown action.")
    audit(f"order.{name}", request=request, obj=order, changes=dict(p.items()) if name != "coupon" else {})
    return _done(request, order, msg)


@require_POST
@staff_required("orders.view")
@business_action
def item_action(request, pk, item_id, name):
    order = get_order(request, pk)
    item = get_object_or_404(OrderItem, pk=item_id, order=order)
    m = request.membership
    if name in ("accepted", "preparing", "ready", "served"):
        if name == "served" and not (m.has_perm("waiter.use") or m.has_perm("orders.manage")):
            raise BusinessError("Not allowed.")
        if name in ("accepted", "preparing", "ready") and not (m.has_perm("kitchen.use") or m.has_perm("orders.manage")):
            raise BusinessError("Not allowed.")
        st.set_item_status(item, name, actor=request.user)
        msg = f"{item.name}: {ItemStatus(name).label}"
    elif name in ("cancel", "qty", "remove"):
        if not m.has_perm("orders.manage"):
            raise BusinessError("Not allowed.")
        if name == "qty":
            try:
                qty = int(request.POST.get("quantity") or 1)
            except (TypeError, ValueError):
                raise BusinessError("Invalid quantity.")
            editing.update_item(order, item.pk, quantity=qty, actor=request.user,
                                actor_type="staff", reason=request.POST.get("reason", "Staff edit"))
            msg = "Quantity updated"
        elif item.status in (ItemStatus.PENDING, ItemStatus.ACCEPTED):
            editing.remove_item(order, item.pk, actor=request.user, actor_type="staff",
                                reason=request.POST.get("reason", "Removed by staff"))
            msg = f"{item.name} removed"
        else:
            st.set_item_status(item, ItemStatus.CANCELLED, actor=request.user,
                               reason=request.POST.get("reason", "Cancelled by staff"))
            from apps.ordering.services.pricing import recalculate_order

            recalculate_order(Order.objects.get(pk=order.pk))
            msg = f"{item.name} cancelled"
    else:
        raise BusinessError("Unknown action.")
    return _done(request, order, msg)


@require_POST
@staff_required("orders.manage")
@business_action
def add_items(request, pk):
    order = get_order(request, pk)
    item = get_object_or_404(MenuItem.objects.for_tenant(request.restaurant), pk=request.POST.get("item_id"))
    line = {"item_id": item.pk, "variation_id": request.POST.get("variation_id") or None,
            "addon_ids": request.POST.getlist("addon_ids"), "quantity": request.POST.get("quantity") or 1,
            "notes": request.POST.get("notes", "")}
    order_svc.add_items_to_order(order, [line], actor=request.user, actor_type="staff")
    return _done(request, order, f"Added {item.name}")


@require_POST
@staff_required("orders.manage")
@business_action
def resolve_request(request, pk, req_id):
    order = get_order(request, pk)
    cr = get_object_or_404(OrderChangeRequest, pk=req_id, order=order)
    editing.resolve_change_request(cr, approve=request.POST.get("decision") == "approve", actor=request.user,
                                   note=request.POST.get("note", ""))
    return _done(request, order, "Request " + ("approved" if request.POST.get("decision") == "approve" else "rejected"))


@require_POST
@staff_required("orders.discount")
@business_action
def resolve_adjustment(request, pk, adj_id):
    order = get_order(request, pk)
    adj = get_object_or_404(FinancialAdjustment, pk=adj_id, order=order)
    editing.approve_adjustment(adj, actor=request.user, approve=request.POST.get("decision") == "approve")
    return _done(request, order, "Adjustment updated")


@staff_required("orders.view")
def change_requests(request):
    qs = (OrderChangeRequest.objects.filter(order__restaurant=request.restaurant, order__branch=request.branch)
          .select_related("order", "order__table", "order_item", "resolved_by"))
    if request.GET.get("show") != "all":
        qs = qs.filter(status="pending")
    return render(request, "dashboard/orders/change_requests.html", {"requests": qs[:100]})


@staff_required("orders.view")
def receipt(request, pk):
    order = get_order(request, pk)
    return render(request, "print/receipt.html", {"order": order, "restaurant": request.restaurant,
                                                  "settings": request.restaurant.settings,
                                                  "payments": order.payments.filter(status="completed")})


@staff_required("orders.view")
def kitchen_ticket(request, pk):
    order = get_order(request, pk)
    tickets = order.tickets.select_related("station").prefetch_related("items__addons")
    from django.utils import timezone

    tickets.update(printed_at=timezone.now())
    return render(request, "print/kitchen_ticket.html", {"order": order, "tickets": tickets,
                                                         "restaurant": request.restaurant})


@staff_required("orders.view")
def item_picker(request, pk):
    """Modal content used by manager/waiter to add items to an order."""
    order = get_order(request, pk)
    item = None
    if request.GET.get("item"):
        item = get_object_or_404(MenuItem.objects.for_tenant(request.restaurant).prefetch_related(
            "variations", "addon_groups__addons"), pk=request.GET["item"])
    q = request.GET.get("q", "")
    items = MenuItem.objects.for_tenant(request.restaurant).filter(availability="available").select_related("category")
    if q:
        items = items.filter(name__icontains=q)
    if request.GET.get("cat"):
        items = items.filter(category_id=request.GET["cat"])
    return render(request, "dashboard/orders/partials/item_picker.html", {
        "order": order, "item": item, "items": items[:60], "q": q,
        "categories": Category.objects.for_tenant(request.restaurant).filter(is_visible=True)})

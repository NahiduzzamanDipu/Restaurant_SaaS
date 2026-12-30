import json
import uuid
from datetime import date as date_cls, datetime

from django.contrib import messages
from django.db.models import Avg, Count, Prefetch, Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.core.exceptions import BusinessError
from apps.core.utils import client_ip, hash_value, rate_limited
from apps.customers.models import Review
from apps.menu.models import Category, MenuItem
from apps.ordering.models import Order, OrderItem
from apps.ordering.services import editing, orders as order_svc
from apps.promotions.services import live_promotions
from apps.subscriptions.models import Plan
from apps.tables.models import ServiceRequest
from apps.tables import services as tsvc
from apps.tenants.models import Branch, Restaurant

from .context import (OrderingContext, current_customer, device_key, get_cart, my_orders, remember_order,
                      save_cart)


def _hx_toast(resp, message, level="success", extra=None):
    trig = {"toast": {"message": message, "level": level}}
    trig.update(extra or {})
    resp["HX-Trigger"] = json.dumps(trig)
    return resp


def _err(request, message, status=422):
    if request.headers.get("HX-Request"):
        resp = HttpResponse(status=status)
        resp["HX-Reswap"] = "none"
        return _hx_toast(resp, message, "error")
    messages.error(request, message)
    return None


# ================================================================== platform landing
def landing(request):
    plans = Plan.objects.filter(is_active=True, is_public=True)
    featured = Restaurant.objects.filter(status="active", is_published=True)[:6]
    return render(request, "storefront/landing.html", {"plans": plans, "featured": featured})


def robots(request):
    lines = ["User-agent: *", "Disallow: /dashboard/", "Disallow: /platform/", "Disallow: /q/", "Disallow: /o/",
             "Disallow: /api/", f"Sitemap: {request.build_absolute_uri('/sitemap.xml')}"]
    return HttpResponse("\n".join(lines), content_type="text/plain")


# ================================================================== restaurant website
def _restaurant(slug):
    r = get_object_or_404(Restaurant.objects.select_related("settings"), slug=slug)
    if not r.is_published or r.status in (Restaurant.Status.SUSPENDED, Restaurant.Status.CLOSED):
        raise Http404
    return r


def _menu_categories(restaurant, branch):
    items_qs = (MenuItem.objects.for_tenant(restaurant).select_related("category")
                .prefetch_related("variations", "branches", "addon_groups").order_by("sort_order", "name"))
    cats = (Category.objects.for_tenant(restaurant).filter(is_visible=True)
            .prefetch_related("branches", Prefetch("items", queryset=items_qs, to_attr="menu_items")))
    out = []
    for c in cats:
        cb = [b.pk for b in c.branches.all()]
        if branch and cb and branch.pk not in cb:
            continue
        rows = []
        for i in c.menu_items:
            ib = [b.pk for b in i.branches.all()]
            if branch and ib and branch.pk not in ib:
                continue
            rows.append((i, i.availability_reason(branch)))
        if rows:
            out.append((c, rows))
    return out


def _site_ctx(r, **extra):
    reviews = Review.objects.for_tenant(r).filter(is_hidden=False)
    agg = reviews.aggregate(avg=Avg("rating"), n=Count("id"))
    return {"restaurant": r, "branches": Branch.objects.filter(restaurant=r, is_active=True).prefetch_related("hours"),
            "rating": agg, "promos": [p for p in live_promotions(r) if p.show_banner], **extra}


def site_home(request, slug):
    r = _restaurant(slug)
    featured = MenuItem.objects.for_tenant(r).filter(Q(is_featured=True) | Q(is_popular=True)).exclude(
        availability="unavailable").select_related("category")[:8]
    reviews = Review.objects.for_tenant(r).filter(is_hidden=False, rating__gte=4).exclude(comment="")[:6]
    return render(request, "storefront/site/home.html", _site_ctx(r, featured=featured, reviews=reviews,
                                                                    page="home"))


def site_menu(request, slug):
    r = _restaurant(slug)
    branch = Branch.objects.filter(restaurant=r, is_active=True, slug=request.GET.get("branch")).first()
    return render(request, "storefront/site/menu.html", _site_ctx(r, cats=_menu_categories(r, branch), page="menu",
                                                                    branch=branch))


def site_about(request, slug):
    r = _restaurant(slug)
    return render(request, "storefront/site/about.html", _site_ctx(r, page="about"))


def site_reviews(request, slug):
    r = _restaurant(slug)
    reviews = Review.objects.for_tenant(r).filter(is_hidden=False).select_related("customer")[:50]
    return render(request, "storefront/site/reviews.html", _site_ctx(r, reviews=reviews, page="reviews"))


def site_reserve(request, slug):
    from apps.reservations.services import create_reservation

    r = _restaurant(slug)
    branches = Branch.objects.filter(restaurant=r, is_active=True)
    from apps.subscriptions.services import has_feature

    if not has_feature(r, "reservations"):
        return render(request, "storefront/site/reserve.html", _site_ctx(r, disabled=True, page="reserve"))
    done = None
    if request.method == "POST":
        p = request.POST
        if rate_limited(f"resv:{hash_value(client_ip(request))}", "5/h"):
            messages.error(request, "Too many requests. Please call the restaurant.")
        else:
            try:
                branch = branches.get(pk=p.get("branch"))
                customer = current_customer(request, r)
                done = create_reservation(
                    branch=branch, name=p.get("name", "").strip(), phone=p.get("phone", "").strip(),
                    email=p.get("email", "").strip(), party_size=p.get("party_size") or 2,
                    date=date_cls.fromisoformat(p.get("date")), time=datetime.strptime(p.get("time"), "%H:%M").time(),
                    special_request=p.get("special_request", ""), customer=customer, source="website")
            except (Branch.DoesNotExist, ValueError, TypeError):
                messages.error(request, "Please complete all fields with valid values.")
            except BusinessError as e:
                messages.error(request, e.message)
            else:
                return redirect("storefront:reservation_manage", slug=r.slug, code=done.code)
    return render(request, "storefront/site/reserve.html", _site_ctx(r, page="reserve",
                                                                       today=timezone.localdate().isoformat()))


def reservation_manage(request, slug, code):
    from apps.reservations.models import Reservation
    from apps.reservations.services import cancel_by_customer

    r = _restaurant(slug)
    res = get_object_or_404(Reservation.objects.for_tenant(r).select_related("branch", "table"), code=code)
    if request.method == "POST" and request.POST.get("cancel"):
        try:
            cancel_by_customer(res)
            messages.success(request, "Your reservation was cancelled.")
        except BusinessError as e:
            messages.error(request, e.message)
        return redirect("storefront:reservation_manage", slug=slug, code=code)
    return render(request, "storefront/site/reservation.html", _site_ctx(r, res=res, page="reserve"))


# ================================================================== ordering contexts
def _qr_context(request, token, track=False):
    table, error = tsvc.resolve_qr(token, ip=client_ip(request) if track else "",
                                   user_agent=request.META.get("HTTP_USER_AGENT", ""), track=track)
    if error:
        return None, error
    session, _ = tsvc.get_or_open_session(table)
    request.session["qr_table"] = {"token": token, "session": session.token}
    return OrderingContext(mode="qr", restaurant=table.restaurant, branch=table.branch, table=table, session=session,
                           key=token), None


def _online_context(request, slug):
    r = _restaurant(slug)
    rs = r.settings
    if not (rs.takeaway_enabled or rs.delivery_enabled):
        return None, "Online ordering is not available for this restaurant."
    branches = list(Branch.objects.filter(restaurant=r, is_active=True, accepts_orders=True))
    if not branches:
        return None, "No branch is accepting online orders right now."
    wanted = request.GET.get("branch") or request.session.get(f"online_branch:{r.pk}")
    branch = next((b for b in branches if str(b.pk) == str(wanted)), branches[0])
    request.session[f"online_branch:{r.pk}"] = branch.pk
    return OrderingContext(mode="online", restaurant=r, branch=branch, key=slug), None


def _resolve(request, kind, key, track=False):
    ctx, error = _qr_context(request, key, track) if kind == "qr" else _online_context(request, key)
    return ctx, error


def _error_page(request, error, status=403):
    return render(request, "storefront/qr/error.html", {"error": error}, status=status)


def _cart_preview(request, ctx):
    cart = get_cart(request, ctx)
    from apps.ordering.services.orders import preview_cart

    order_type = cart.get("order_type") or ("dine_in" if ctx.mode == "qr" else "takeaway")
    fee = ctx.restaurant.settings.delivery_base_fee if order_type == "delivery" else 0
    return cart, preview_cart(ctx.restaurant, ctx.branch, cart["lines"], order_type=order_type,
                              coupon_code=cart.get("coupon") or None, customer=current_customer(request, ctx.restaurant),
                              delivery_fee=fee)


def _active_table_orders(ctx):
    if not ctx.session:
        return []
    return list(Order.objects.filter(table_session=ctx.session).exclude(status__in=["cancelled", "rejected"])
                .order_by("-created_at"))


# ----------------------------------------------------------------- menu
def ordering_menu(request, kind, key):
    ctx, error = _resolve(request, kind, key, track=kind == "qr" and request.method == "GET")
    if error:
        return _error_page(request, error)
    device_key(request)
    cart, preview = _cart_preview(request, ctx)
    r = ctx.restaurant
    cats = _menu_categories(r, ctx.branch)
    q = request.GET.get("q", "").strip().lower()
    if q:
        cats = [(c, [(i, why) for i, why in rows if q in i.name.lower() or q in (i.name_bn or "").lower()
                     or q in (i.description or "").lower()]) for c, rows in cats]
        cats = [(c, rows) for c, rows in cats if rows]
    featured = [(i, why) for _, rows in cats for i, why in rows if (i.is_featured or i.is_recommended) and not why][:8]
    mine = [o for o in _active_table_orders(ctx) if o.access_token in my_orders(request)]
    tpl = "storefront/qr/partials/menu_list.html" if request.headers.get("HX-Request") and q != "" or \
        request.GET.get("partial") else "storefront/qr/menu.html"
    return render(request, tpl, {
        "ctx": ctx, "restaurant": r, "cats": cats, "featured": featured, "cart": cart, "preview": preview, "q": q,
        "promos": [p for p in live_promotions(r, ctx.branch) if p.show_banner][:3], "my_active": mine,
        "customer": current_customer(request, r)})


def ordering_item(request, kind, key, item_id):
    ctx, error = _resolve(request, kind, key)
    if error:
        return _error_page(request, error)
    item = get_object_or_404(MenuItem.objects.for_tenant(ctx.restaurant).prefetch_related(
        "variations", "addon_groups__addons", "images"), pk=item_id)
    edit_key = request.GET.get("edit")
    line = None
    if edit_key:
        line = next((ln for ln in get_cart(request, ctx)["lines"] if ln["key"] == edit_key), None)
    return render(request, "storefront/qr/partials/item_sheet.html", {
        "ctx": ctx, "item": item, "why": item.availability_reason(ctx.branch), "restaurant": ctx.restaurant,
        "line": line, "selected": set(int(a) for a in (line or {}).get("addon_ids", []))})


@require_POST
def ordering_cart(request, kind, key):
    ctx, error = _resolve(request, kind, key)
    if error:
        return _err(request, error) or _error_page(request, error)
    if rate_limited(f"cart:{device_key(request)}", "120/m"):
        return _err(request, "Slow down a little.")
    cart = get_cart(request, ctx)
    p = request.POST
    act = p.get("act")
    msg = None
    if act == "add":
        from apps.ordering.services.pricing import quote_line

        try:
            item_id = int(p.get("item_id") or 0)
            qty = max(1, min(50, int(p.get("quantity") or 1)))
        except (TypeError, ValueError):
            return _err(request, "Invalid item or quantity.")
        line = {"key": p.get("key") or uuid.uuid4().hex[:10], "item_id": item_id,
                "variation_id": p.get("variation_id") or None,
                "addon_ids": [int(a) for a in p.getlist("addon_ids") if a.isdigit()],
                "quantity": qty, "notes": p.get("notes", "")[:255]}
        try:  # validate now so the customer gets instant feedback
            q = quote_line(ctx.restaurant, ctx.branch, item_id=line["item_id"], variation_id=line["variation_id"],
                           addon_ids=line["addon_ids"], quantity=line["quantity"], notes=line["notes"])
        except BusinessError as e:
            return _err(request, e.message)
        existing = next((i for i, ln in enumerate(cart["lines"]) if ln["key"] == line["key"]), None)
        if existing is not None:
            cart["lines"][existing] = line
            msg = f"{q.menu_item.name} updated"
        else:
            cart["lines"].append(line)
            msg = f"Added {q.menu_item.name}"
    elif act in ("inc", "dec", "del"):
        for ln in list(cart["lines"]):
            if ln["key"] == p.get("key"):
                ln["quantity"] += 1 if act == "inc" else -1
                if act == "del" or ln["quantity"] < 1:
                    cart["lines"].remove(ln)
                ln["quantity"] = min(50, ln["quantity"])
    elif act == "meta":
        cart["notes"] = p.get("notes", "")[:500]
        cart["coupon"] = p.get("coupon", "").strip()[:30]
        if ctx.mode == "online" and p.get("order_type") in ("takeaway", "delivery"):
            cart["order_type"] = p["order_type"]
    elif act == "clear":
        cart = {"lines": [], "notes": "", "coupon": ""}
    save_cart(request, ctx, cart)
    cart, preview = _cart_preview(request, ctx)
    target = p.get("target", "bar")
    tpl = "storefront/qr/partials/cart_body.html" if target == "body" else "storefront/qr/partials/cart_bar.html"
    resp = render(request, tpl, {"ctx": ctx, "cart": cart, "preview": preview, "restaurant": ctx.restaurant})
    if preview.get("coupon_error") and act == "meta":
        return _hx_toast(resp, preview["coupon_error"], "error")
    return _hx_toast(resp, msg) if msg else resp


def ordering_checkout(request, kind, key):
    ctx, error = _resolve(request, kind, key)
    if error:
        return _error_page(request, error)
    cart, preview = _cart_preview(request, ctx)
    customer = current_customer(request, ctx.restaurant)
    existing = None
    if ctx.mode == "qr":
        existing = next((o for o in _active_table_orders(ctx) if o.is_active), None)
    return render(request, "storefront/qr/checkout.html", {
        "ctx": ctx, "restaurant": ctx.restaurant, "cart": cart, "preview": preview, "idem": uuid.uuid4().hex,
        "customer": customer, "existing": existing, "settings": ctx.restaurant.settings})


@require_POST
def ordering_place(request, kind, key):
    ctx, error = _resolve(request, kind, key)
    if error:
        return _err(request, error) or _error_page(request, error)
    dk = device_key(request)
    if rate_limited(f"place:{dk}", "6/m") or rate_limited(f"place-ip:{hash_value(client_ip(request))}", "20/m"):
        return _err(request, "Too many orders in a short time. Please wait a moment.") or redirect(
            ctx.url("checkout"))
    cart = get_cart(request, ctx)
    if not cart["lines"]:
        return _err(request, "Your cart is empty.") or redirect(ctx.url("menu"))
    p = request.POST
    customer = current_customer(request, ctx.restaurant)
    phone = (p.get("phone") or (customer.phone if customer else "")).strip()
    name = (p.get("name") or (customer.name if customer else "")).strip()
    try:
        redeem_pts = 0
        if p.get("redeem") and customer and request.session.get(f"customer:{ctx.restaurant.pk}") == customer.pk:
            try:
                redeem_pts = int(p["redeem"])
            except (TypeError, ValueError):
                raise BusinessError("Invalid loyalty points.")
        if phone and customer is None:
            from apps.customers.services import get_or_create_customer

            customer = get_or_create_customer(ctx.restaurant, phone, name)
        if ctx.mode == "qr":
            existing = next((o for o in _active_table_orders(ctx) if o.is_active), None)
            if existing and p.get("mode") != "new":
                order = order_svc.add_items_to_order(existing, cart["lines"], actor_type="customer", device_key=dk)
                if cart.get("notes"):
                    editing.update_order_notes(order, (order.notes + " | " + cart["notes"]).strip(" |"))
            else:
                order = order_svc.create_order(
                    restaurant=ctx.restaurant, branch=ctx.branch, lines=cart["lines"], source=Order.Source.QR,
                    order_type=Order.Type.DINE_IN, table=ctx.table, table_session=ctx.session, customer=customer,
                    customer_name=name, customer_phone=phone, notes=cart.get("notes", ""),
                    coupon_code=cart.get("coupon") or None, idempotency_key=p.get("idem") or None, device_key=dk,
                    redeem_points=redeem_pts)
        else:
            order_type = cart.get("order_type") or "takeaway"
            if not phone or not name:
                raise BusinessError("Name and phone are required for takeaway and delivery.")
            rs = ctx.restaurant.settings
            if order_type == "delivery" and not p.get("address", "").strip():
                raise BusinessError("Enter a delivery address.")
            pickup = None
            if p.get("pickup_time"):
                try:
                    pickup = timezone.make_aware(datetime.combine(timezone.localdate(), datetime.strptime(
                        p["pickup_time"], "%H:%M").time()))
                except ValueError:
                    raise BusinessError("Invalid pickup time.")
            _, prev = _cart_preview(request, ctx)
            if order_type == "delivery" and prev["totals"]["subtotal"] < rs.min_delivery_order:
                raise BusinessError(f"Minimum order for delivery is {rs.min_delivery_order}.")
            order = order_svc.create_order(
                restaurant=ctx.restaurant, branch=ctx.branch, lines=cart["lines"], source=Order.Source.ONLINE,
                order_type=order_type, customer=customer, customer_name=name, customer_phone=phone,
                notes=cart.get("notes", ""), coupon_code=cart.get("coupon") or None,
                idempotency_key=p.get("idem") or None, device_key=dk, delivery_address=p.get("address", ""),
                delivery_fee=rs.delivery_base_fee if order_type == "delivery" else 0, pickup_time=pickup,
                redeem_points=redeem_pts)
    except BusinessError as e:
        return _err(request, e.message) or redirect(ctx.url("checkout"))
    save_cart(request, ctx, {"lines": [], "notes": "", "coupon": ""})
    remember_order(request, order.access_token)
    url = reverse("storefront:track", args=[order.access_token])
    if request.headers.get("HX-Request"):
        resp = HttpResponse(status=204)
        resp["HX-Redirect"] = url
        return resp
    return redirect(url)


@require_POST
def qr_service(request, key):
    ctx, error = _qr_context(request, key)
    if error:
        return _err(request, error) or _error_page(request, error)
    kind = request.POST.get("kind")
    try:
        if kind == "bill":
            tsvc.request_bill(ctx.session)
        else:
            tsvc.create_service_request(ctx.table, ctx.session, kind, request.POST.get("note", ""))
    except BusinessError as e:
        return _err(request, e.message, 429) or redirect(ctx.url("menu"))
    label = dict(ServiceRequest.Kind.choices).get(kind, "Request")
    resp = HttpResponse(status=204)
    return _hx_toast(resp, f"{label}: staff have been notified.")


def qr_orders(request, key):
    ctx, error = _qr_context(request, key)
    if error:
        return _error_page(request, error)
    mine = set(my_orders(request))
    orders = [o for o in _active_table_orders(ctx) if o.access_token in mine]
    if len(orders) == 1:
        return redirect("storefront:track", token=orders[0].access_token)
    return render(request, "storefront/qr/orders.html", {"ctx": ctx, "restaurant": ctx.restaurant, "orders": orders})


# ================================================================== tracking & editing
def _order_for(request, token):
    order = (Order.objects.select_related("restaurant", "restaurant__settings", "branch", "table")
             .prefetch_related(Prefetch("items", queryset=OrderItem.objects.prefetch_related("addons")))
             .filter(access_token=token).first())
    if order is None:
        raise Http404
    return order


TIMELINE = [("submitted", "Order submitted"), ("confirmed", "Restaurant confirmed"), ("preparing", "Preparing"),
            ("ready", "Food ready"), ("served", "Served"), ("completed", "Completed")]
STEP_OF = {"pending": 0, "submitted": 0, "confirmed": 1, "accepted": 1, "preparing": 2, "partially_ready": 2,
           "ready": 3, "served": 4, "completed": 5}


def _track_ctx(request, order):
    rs = order.restaurant.settings
    owner = order.access_token in my_orders(request) or (order.device_key and order.device_key == request.session.get(
        "device_key"))
    items = list(order.items.all())
    step = STEP_OF.get(order.status, -1)
    if order.order_type != "dine_in":
        timeline = [(k, ("Ready for pickup" if order.order_type != "delivery" else "Out for delivery")
                     if k == "ready" else lbl) for k, lbl in TIMELINE if k != "served"]
    else:
        timeline = TIMELINE
    qr_key = order.table.qr_token if order.table_id and order.table.qr_enabled else None
    return {
        "order": order, "restaurant": order.restaurant, "items": items, "owner": owner, "step": step,
        "timeline": timeline, "settings": rs,
        "states": {i.pk: editing.item_edit_state(i, rs) for i in items},
        "pending_requests": {cr.order_item_id for cr in order.change_requests.filter(status="pending")},
        "has_order_cancel_request": order.change_requests.filter(status="pending", kind="cancel_order").exists(),
        "ready_count": sum(1 for i in items if i.status in ("ready", "served")),
        "live_count": sum(1 for i in items if i.is_live),
        "can_cancel": owner and rs.allow_customer_cancel and order.status in ("pending", "accepted", "confirmed"),
        "can_review": owner and order.status in ("served", "completed") and not hasattr(order, "_review_cache") and
        not Review.objects.filter(order=order).exists(),
        "qr_key": qr_key,
        "now": timezone.now(),
    }


def track(request, token):
    order = _order_for(request, token)
    ctx = _track_ctx(request, order)
    tpl = "storefront/qr/partials/track_body.html" if request.GET.get("partial") else "storefront/qr/track.html"
    return render(request, tpl, ctx)


def _owned(request, token):
    order = _order_for(request, token)
    editing.assert_customer_access(order, request.session.get("device_key"), my_orders(request))
    return order


def _track_refresh(request, order, message, level="success"):
    order = _order_for(request, order.access_token)
    resp = render(request, "storefront/qr/partials/track_body.html", _track_ctx(request, order))
    return _hx_toast(resp, message, level, {"close-sheet": True})


def track_item_sheet(request, token, item_id):
    order = _owned(request, token)
    item = get_object_or_404(OrderItem.objects.prefetch_related("addons"), pk=item_id, order=order)
    state = editing.item_edit_state(item, order.restaurant.settings)
    menu_item = None
    if state == "editable" and item.menu_item_id:
        menu_item = MenuItem.all_objects.prefetch_related("variations", "addon_groups__addons").get(
            pk=item.menu_item_id)
    return render(request, "storefront/qr/partials/edit_item_sheet.html", {
        "order": order, "item": item, "state": state, "menu_item": menu_item, "restaurant": order.restaurant,
        "selected": {a.addon_id for a in item.addons.all()}})


@require_POST
def track_item_update(request, token, item_id):
    try:
        order = _owned(request, token)
        p = request.POST
        try:
            qty = int(p.get("quantity") or 1)
        except (TypeError, ValueError):
            raise BusinessError("Invalid quantity.")
        editing.update_item(order, item_id, quantity=qty,
                            variation_id=p.get("variation_id") or None,
                            addon_ids=[int(a) for a in p.getlist("addon_ids") if a.isdigit()],
                            notes=p.get("notes", ""), actor_type="customer", reason=p.get("reason", ""))
    except BusinessError as e:
        return _err(request, e.message)
    return _track_refresh(request, order, "Item updated · kitchen notified")


@require_POST
def track_item_remove(request, token, item_id):
    try:
        order = _owned(request, token)
        editing.remove_item(order, item_id, actor_type="customer", reason=request.POST.get("reason", ""))
    except BusinessError as e:
        return _err(request, e.message)
    return _track_refresh(request, order, "Item removed")


@require_POST
def track_item_request(request, token, item_id):
    try:
        order = _owned(request, token)
        p = request.POST
        editing.request_change(order, item_id=item_id, kind=p.get("kind", "modify"),
                               quantity=int(p["quantity"]) if p.get("quantity", "").isdigit() else None,
                               message=p.get("message", ""))
    except BusinessError as e:
        return _err(request, e.message)
    return _track_refresh(request, order, "Request sent to the restaurant")


@require_POST
def track_cancel(request, token):
    try:
        order = _order_for(request, token)
        order, cr = editing.customer_cancel_order(order, device_key=request.session.get("device_key"),
                                                  session_orders=my_orders(request),
                                                  reason=request.POST.get("reason", ""))
    except BusinessError as e:
        return _err(request, e.message)
    return _track_refresh(request, order, "Cancellation requested" if cr else "Order cancelled")


@require_POST
def track_bill(request, token):
    try:
        order = _owned(request, token)
        if not order.table_session_id:
            raise BusinessError("Please pay at the counter.")
        tsvc.request_bill(order.table_session)
    except BusinessError as e:
        return _err(request, e.message)
    return _track_refresh(request, order, "Bill requested · a staff member is on the way")


@require_POST
def track_review(request, token):
    order = _order_for(request, token)
    if order.access_token not in my_orders(request):
        return _err(request, "Only the customer who placed the order can review it.", 403)
    if Review.objects.filter(order=order).exists():
        return _err(request, "You already reviewed this order.")
    p = request.POST

    def rating(k):
        v = p.get(k)
        return int(v) if v and v.isdigit() and 1 <= int(v) <= 5 else None

    overall = rating("rating")
    if not overall:
        return _err(request, "Choose a star rating.")
    Review.objects.create(restaurant=order.restaurant, branch=order.branch, order=order, customer=order.customer,
                          name=p.get("name", "")[:80] or order.customer_name, rating=overall,
                          food_rating=rating("food"), service_rating=rating("service"),
                          cleanliness_rating=rating("cleanliness"), speed_rating=rating("speed"),
                          comment=p.get("comment", "")[:1000], is_anonymous=p.get("anonymous") == "on")
    return _track_refresh(request, order, "Thank you for your feedback!")


def track_receipt(request, token):
    order = _order_for(request, token)
    return render(request, "print/receipt.html", {"order": order, "restaurant": order.restaurant,
                                                  "settings": order.restaurant.settings, "customer_copy": True,
                                                  "payments": order.payments.filter(status="completed")})


# ================================================================== customer account (OTP)
def account(request, slug):
    from apps.customers.services import request_otp, verify_otp

    r = _restaurant(slug)
    customer = current_customer(request, r)
    if request.method == "POST":
        p = request.POST
        try:
            if p.get("step") == "send":
                code = request_otp(r, p.get("phone", ""), ip=hash_value(client_ip(request)))
                request.session["otp_phone"] = p.get("phone", "")
                messages.success(request, "We sent a 6-digit code by SMS." + (f" (dev code: {code})" if code else ""))
            elif p.get("step") == "verify":
                c = verify_otp(r, request.session.get("otp_phone", ""), p.get("code", ""))
                request.session[f"customer:{r.pk}"] = c.pk
                request.session.pop("otp_phone", None)
                messages.success(request, "You're signed in.")
            elif p.get("step") == "profile" and customer:
                customer.name = p.get("name", "")[:120]
                customer.email = p.get("email", "")[:254]
                if p.get("birthday"):
                    customer.birthday = date_cls.fromisoformat(p["birthday"])
                customer.marketing_opt_in = p.get("marketing") == "on"
                customer.save()
                messages.success(request, "Profile saved.")
            elif p.get("step") == "address" and customer:
                from apps.customers.models import CustomerAddress

                if p.get("address", "").strip():
                    CustomerAddress.objects.create(customer=customer, label=p.get("label", "Home")[:40],
                                                   address=p["address"][:255], area=p.get("area", "")[:80])
                    messages.success(request, "Address saved.")
            elif p.get("step") == "logout":
                request.session.pop(f"customer:{r.pk}", None)
                messages.success(request, "Signed out.")
        except (BusinessError, ValueError) as e:
            messages.error(request, getattr(e, "message", "Invalid value."))
        return redirect("storefront:account", slug=slug)
    ctx = _site_ctx(r, customer=customer, page="account", otp_phone=request.session.get("otp_phone"))
    if customer:
        ctx.update(orders=customer.orders.all()[:20], ledger=customer.loyalty_transactions.all()[:20],
                   addresses=customer.addresses.all(), favorites=customer.favorites.select_related("item"),
                   point_value=r.settings.loyalty_point_value)
    return render(request, "storefront/site/account.html", ctx)


@require_POST
def favorite_toggle(request, slug, item_id):
    from apps.customers.models import FavoriteItem

    r = _restaurant(slug)
    customer = current_customer(request, r)
    if not customer:
        return _err(request, "Sign in to save favourites.", 401) or redirect("storefront:account", slug=slug)
    item = get_object_or_404(MenuItem.objects.for_tenant(r), pk=item_id)
    fav = FavoriteItem.objects.filter(customer=customer, item=item).first()
    if fav:
        fav.delete()
        msg = "Removed from favourites"
    else:
        FavoriteItem.objects.create(customer=customer, item=item)
        msg = "Saved to favourites"
    return _hx_toast(HttpResponse(status=204), msg)

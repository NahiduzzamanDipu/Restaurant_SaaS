"""Order creation – one central order, synchronised to every screen."""

from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from apps.core.exceptions import BusinessError
from apps.core.utils import ZERO, money
from apps.kitchen.models import KitchenStation, KitchenTicket
from apps.menu.models import MenuItem
from apps.ordering.events import publish
from apps.ordering.models import (ItemStatus, Order, OrderItem, OrderItemAddon, OrderNumberCounter, OrderStatus,
                                  OrderStatusHistory)
from apps.promotions.services import live_promotions, validate_coupon

from .pricing import compute_totals, menu_queryset, quote_line, rates_from_settings, recalculate_order


def next_sequence(branch, business_date):
    counter, _ = OrderNumberCounter.objects.get_or_create(branch=branch, business_date=business_date)
    counter = OrderNumberCounter.objects.select_for_update().get(pk=counter.pk)
    counter.last_seq += 1
    counter.save(update_fields=["last_seq"])
    return counter.last_seq


def station_for(menu_item, stations, default_station):
    st = menu_item.station or (menu_item.category.station if menu_item.category_id else None)
    if st and st.is_active and st.pk in stations:
        return st
    return default_station


def branch_stations(restaurant, branch):
    qs = KitchenStation.objects.for_tenant(restaurant).filter(is_active=True)
    stations = {s.pk: s for s in qs if s.branch_id in (None, branch.pk)}
    default = next((s for s in stations.values() if s.is_default), None) or next(iter(stations.values()), None)
    return stations, default


def quote_lines(restaurant, branch, lines, *, check_availability=True):
    """Quote every cart line. Raises the first BusinessError encountered."""
    promotions = live_promotions(restaurant, branch)
    items = {i.pk: i for i in menu_queryset(restaurant).filter(pk__in=[ln.get("item_id") for ln in lines])}
    quotes = []
    for ln in lines:
        q = quote_line(restaurant, branch, item=items.get(_int(ln.get("item_id"))), item_id=ln.get("item_id"),
                       variation_id=ln.get("variation_id"), addon_ids=ln.get("addon_ids") or [],
                       quantity=ln.get("quantity", 1), notes=ln.get("notes", ""), promotions=promotions,
                       check_availability=check_availability)
        quotes.append(q)
    return quotes


def _int(v):
    if isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def preview_cart(restaurant, branch, lines, *, order_type="dine_in", coupon_code=None, customer=None,
                 delivery_fee=ZERO):
    """Non-raising cart preview for UI: returns per-line quotes/errors and totals."""
    promotions = live_promotions(restaurant, branch)
    items = {i.pk: i for i in menu_queryset(restaurant).filter(pk__in=[ln.get("item_id") for ln in lines])}
    results, good = [], []
    for ln in lines:
        try:
            q = quote_line(restaurant, branch, item=items.get(_int(ln.get("item_id"))), item_id=ln.get("item_id"),
                           variation_id=ln.get("variation_id"), addon_ids=ln.get("addon_ids") or [],
                           quantity=ln.get("quantity", 1), notes=ln.get("notes", ""), promotions=promotions)
            results.append({"line": ln, "quote": q, "error": None})
            good.append(q)
        except BusinessError as exc:
            results.append({"line": ln, "quote": None, "error": exc.message, "item": items.get(_int(ln.get("item_id")))})
    gross = sum((q.gross for q in good), ZERO)
    item_disc = sum((q.discount for q in good), ZERO)
    coupon, coupon_error = None, None
    if coupon_code:
        try:
            coupon, _ = validate_coupon(restaurant, coupon_code, branch=branch, subtotal=gross - item_disc,
                                        customer=customer)
        except BusinessError as exc:
            coupon_error = exc.message
    totals = compute_totals(gross=gross, item_discount=item_disc, rates=rates_from_settings(restaurant.settings),
                            order_type=order_type, coupon=coupon, delivery_fee=delivery_fee)
    prep = max((q.menu_item.prep_time_minutes for q in good), default=0)
    return {"lines": results, "totals": totals, "coupon": coupon, "coupon_error": coupon_error,
            "has_errors": any(r["error"] for r in results), "prep_minutes": prep,
            "count": sum(q.quantity for q in good)}


def _reserve_menu_stock(quotes):
    """Lock tracked menu items and decrement portion stock (prevents overselling)."""
    need = {}
    for q in quotes:
        if q.menu_item.track_stock:
            need[q.menu_item.pk] = need.get(q.menu_item.pk, 0) + q.quantity
    if not need:
        return
    locked = {m.pk: m for m in MenuItem.all_objects.select_for_update().filter(pk__in=need.keys())}
    for pk, qty in need.items():
        m = locked[pk]
        if (m.stock_qty or 0) < qty:
            left = max(m.stock_qty or 0, 0)
            raise BusinessError(f"Only {left} portion(s) of {m.name} left.", code="not_available",
                                data={"item_id": pk})
        MenuItem.all_objects.filter(pk=pk).update(stock_qty=F("stock_qty") - qty)


def release_menu_stock(order_item):
    if order_item.menu_item_id and order_item.menu_item and order_item.menu_item.track_stock:
        MenuItem.all_objects.filter(pk=order_item.menu_item_id).update(stock_qty=F("stock_qty") + order_item.quantity)


def create_items(order, quotes, *, status, batch=1, staff_user=None):
    stations, default_station = branch_stations(order.restaurant, order.branch)
    now = timezone.now()
    created = []
    for q in quotes:
        station = station_for(q.menu_item, stations, default_station)
        ticket = None
        if station is not None or default_station is None:
            ticket, made = KitchenTicket.objects.get_or_create(
                order=order, station=station,
                defaults={"restaurant": order.restaurant, "branch": order.branch})
            if not made:
                ticket.version += 1
                ticket.modified_flag = True
                if ticket.status in (KitchenTicket.Status.READY, KitchenTicket.Status.DONE):
                    ticket.status = KitchenTicket.Status.IN_PROGRESS
                ticket.save()
        item = OrderItem.objects.create(
            order=order, menu_item=q.menu_item, variation=q.variation, name=q.menu_item.name,
            name_bn=q.menu_item.name_bn, variation_name=q.variation.name if q.variation else "",
            unit_price=q.unit_price, addons_price=q.addons_price, discount_amount=q.discount,
            quantity=q.quantity, line_total=q.line_total, notes=q.notes, status=status, station=station,
            ticket=ticket, allergens=q.menu_item.allergens or [], prep_time_minutes=q.menu_item.prep_time_minutes,
            promotion_name=q.promotion_name, accepted_at=now if status == ItemStatus.ACCEPTED else None,
            added_by_staff=staff_user, batch=batch,
        )
        OrderItemAddon.objects.bulk_create([
            OrderItemAddon(order_item=item, addon=a, group_name=g.name, name=a.name, price=a.price, kind=g.kind)
            for a, g in q.addons
        ])
        MenuItem.all_objects.filter(pk=q.menu_item.pk).update(order_count=F("order_count") + q.quantity)
        created.append(item)
    return created


def deduct_inventory(items, user=None):
    from apps.inventory.services import deduct_for_order_item
    from apps.subscriptions.services import has_feature

    if not items or not has_feature(items[0].order.restaurant, "inventory"):
        return
    for it in items:
        deduct_for_order_item(it, user=user)


def create_order(*, restaurant, branch, lines, source=Order.Source.QR, order_type=Order.Type.DINE_IN, table=None,
                 table_session=None, customer=None, customer_name="", customer_phone="", notes="", coupon_code=None,
                 idempotency_key=None, created_by=None, device_key="", delivery_address="", delivery_fee=ZERO,
                 delivery_distance_km=None, pickup_time=None, guest_count=0, redeem_points=0,
                 priority=Order.Priority.NORMAL, auto_accept=None):
    if idempotency_key:
        existing = Order.objects.for_tenant(restaurant).filter(idempotency_key=idempotency_key).first()
        if existing:
            return existing
    _validate_context(restaurant, branch, table, table_session, source, order_type)
    if not lines:
        raise BusinessError("Your cart is empty.")
    if len(lines) > 60:
        raise BusinessError("Too many lines in one order.")
    kwargs = dict(
        restaurant=restaurant, branch=branch, lines=lines, source=source, order_type=order_type, table=table,
        table_session=table_session, customer=customer, customer_name=customer_name, customer_phone=customer_phone,
        notes=notes, coupon_code=coupon_code, idempotency_key=idempotency_key, created_by=created_by,
        device_key=device_key, delivery_address=delivery_address, delivery_fee=delivery_fee,
        delivery_distance_km=delivery_distance_km, pickup_time=pickup_time, guest_count=guest_count,
        redeem_points=redeem_points, priority=priority, auto_accept=auto_accept,
    )
    try:
        order = _create_order_tx(**kwargs)
    except IntegrityError:
        if idempotency_key:
            existing = Order.objects.for_tenant(restaurant).filter(idempotency_key=idempotency_key).first()
            if existing:
                return existing
        raise
    return order


@transaction.atomic
def _create_order_tx(*, restaurant, branch, lines, source, order_type, table, table_session, customer, customer_name,
                     customer_phone, notes, coupon_code, idempotency_key, created_by, device_key, delivery_address,
                     delivery_fee, delivery_distance_km, pickup_time, guest_count, redeem_points, priority,
                     auto_accept):
    from apps.tables.models import TableSession

    if table_session is not None:
        table_session = TableSession.objects.select_for_update().get(pk=table_session.pk)
        if table_session.status != TableSession.Status.OPEN:
            raise BusinessError("This table session is closed. Please scan the QR code again.")
    quotes = quote_lines(restaurant, branch, lines)
    _reserve_menu_stock(quotes)

    rs = restaurant.settings
    if auto_accept is None:
        auto_accept = source in (Order.Source.POS, Order.Source.WAITER) or (
            source == Order.Source.QR and rs.auto_accept_qr_orders)
    status = OrderStatus.ACCEPTED if auto_accept else OrderStatus.PENDING
    item_status = ItemStatus.ACCEPTED if auto_accept else ItemStatus.PENDING

    gross = sum((q.gross for q in quotes), ZERO)
    item_disc = sum((q.discount for q in quotes), ZERO)
    coupon = None
    coupon_code = (coupon_code or "").strip()
    if coupon_code:
        coupon, _ = validate_coupon(restaurant, coupon_code, branch=branch, subtotal=gross - item_disc,
                                    customer=customer)

    now = timezone.now()
    business_date = timezone.localdate(now)
    seq = next_sequence(branch, business_date)
    prefix = rs.order_number_prefix or ""
    prep = max((q.menu_item.prep_time_minutes for q in quotes), default=15)
    order = Order.objects.create(
        restaurant=restaurant, branch=branch, number=f"{prefix}{1000 + seq}", seq=seq, business_date=business_date,
        table=table, table_session=table_session, customer=customer, source=source, order_type=order_type,
        status=status, priority=priority, coupon=coupon, rates_snapshot=rates_from_settings(rs),
        notes=(notes or "").strip()[:500], customer_name=(customer_name or "").strip()[:120],
        customer_phone=(customer_phone or "").strip()[:20], delivery_address=(delivery_address or "").strip()[:255],
        delivery_fee=max(ZERO, money(delivery_fee)), delivery_distance_km=delivery_distance_km,
        delivery_status=Order.DeliveryStatus.PENDING if order_type == Order.Type.DELIVERY else "",
        pickup_time=pickup_time, guest_count=max(0, _int(guest_count) or 0),
        idempotency_key=idempotency_key or None,
        device_key=device_key or "", created_by=created_by, accepted_at=now if auto_accept else None,
        estimated_ready_at=now + timedelta(minutes=prep),
    )
    items = create_items(order, quotes, status=item_status, staff_user=created_by)
    if coupon:
        type(coupon).objects.filter(pk=coupon.pk).update(used_count=F("used_count") + 1)
    if redeem_points and customer is not None:
        from apps.customers.services import redeem_points as _redeem

        pts = _int(redeem_points)
        if pts is None or pts < 0:
            raise BusinessError("Invalid loyalty points.")
        if pts > 0:
            order.loyalty_points_redeemed = pts
            order.loyalty_discount = _redeem(order, customer, pts)
    recalculate_order(order)
    deduct_inventory(items, user=created_by)

    OrderStatusHistory.objects.create(order=order, to_status=OrderStatus.SUBMITTED,
                                      actor=created_by, actor_type="staff" if created_by else "customer",
                                      note=f"Placed via {order.get_source_display()}")
    if auto_accept:
        OrderStatusHistory.objects.create(order=order, from_status=OrderStatus.SUBMITTED, to_status=status,
                                          actor=created_by, actor_type="staff" if created_by else "system",
                                          note="Auto-accepted")
    else:
        OrderStatusHistory.objects.create(order=order, from_status=OrderStatus.SUBMITTED, to_status=status,
                                          actor_type="system", note="Awaiting confirmation")

    if table is not None:
        from apps.tables.services import refresh_table_status

        refresh_table_status(table)

    publish("order.created", restaurant_id=restaurant.pk, branch_id=branch.pk, order=order,
            data={"items": len(items), "message": "New order"})
    _notify_new_order(order)
    return order


def _validate_context(restaurant, branch, table, table_session, source, order_type):
    from apps.subscriptions.services import get_subscription, has_feature

    if branch is None or branch.restaurant_id != restaurant.pk:
        raise BusinessError("Invalid branch.")
    if not branch.is_active or not branch.accepts_orders:
        raise BusinessError("This branch is not accepting orders right now.")
    if not restaurant.is_operational:
        raise BusinessError("This restaurant is not accepting orders right now.")
    sub = get_subscription(restaurant)
    if sub is None or not sub.is_usable:
        raise BusinessError("This restaurant is not accepting orders right now.")
    if source == Order.Source.QR and not has_feature(restaurant, "qr_ordering"):
        raise BusinessError("QR ordering is not enabled for this restaurant.")
    if source == Order.Source.POS and not has_feature(restaurant, "pos"):
        raise BusinessError("POS is not included in the current plan.")
    if order_type == Order.Type.DELIVERY and not restaurant.settings.delivery_enabled:
        raise BusinessError("Delivery is not available.")
    if table is not None and (table.restaurant_id != restaurant.pk or table.branch_id != branch.pk):
        raise BusinessError("Invalid table.")
    if table_session is not None and table_session.table_id != getattr(table, "pk", None):
        raise BusinessError("Invalid table session.")
    if sub.plan.monthly_order_limit:
        now = timezone.localdate()
        count = Order.objects.for_tenant(restaurant).filter(business_date__year=now.year,
                                                            business_date__month=now.month).count()
        if count >= sub.plan.monthly_order_limit:
            raise BusinessError("This restaurant has reached its monthly order limit.")


def _notify_new_order(order):
    from apps.notifications.services import notify_staff, send_message

    where = f"Table {order.table.number}" if order.table_id else order.get_order_type_display()
    transaction.on_commit(lambda: notify_staff(
        order.restaurant, event="order_placed", branch=order.branch, level="info", perm="orders.view",
        title=f"New order #{order.number}", body=f"{where} · {order.total}",
        link=f"/dashboard/orders/{order.pk}/"))
    if order.customer_phone:
        from django.conf import settings
        from django.urls import reverse

        link = settings.PUBLIC_BASE_URL.rstrip("/") + reverse("storefront:track", args=[order.access_token])
        send_message(order.restaurant, event="order_placed", channel="sms", recipient=order.customer_phone,
                     context={"order": order, "link": link}, dedup_key=f"order-placed-{order.pk}")


def add_items_to_order(order, lines, *, actor=None, actor_type="customer", device_key=""):
    """Add another round of food to an existing (active) order."""
    from .editing import record_edit

    with transaction.atomic():
        order = Order.objects.select_for_update().select_related("restaurant", "branch").get(pk=order.pk)
        if not order.is_active:
            raise BusinessError("This order is closed. Place a new order instead.")
        if order.status in (OrderStatus.REJECTED, OrderStatus.CANCELLED):
            raise BusinessError("This order was cancelled.")
        quotes = quote_lines(order.restaurant, order.branch, lines)
        _reserve_menu_stock(quotes)
        auto = actor_type == "staff" or order.restaurant.settings.auto_accept_qr_orders
        if order.status in (OrderStatus.PENDING, OrderStatus.SUBMITTED):
            auto = False
        old_total = order.total
        batch = (max((i.batch for i in order.items.all()), default=0) or 0) + 1
        items = create_items(order, quotes, status=ItemStatus.ACCEPTED if auto else ItemStatus.PENDING, batch=batch,
                             staff_user=actor if actor_type == "staff" else None)
        order.refresh_from_db()
        recalculate_order(order, save=False)
        from .status import sync_order_status

        if order.status in (OrderStatus.READY, OrderStatus.SERVED, OrderStatus.PARTIALLY_READY):
            order.status = OrderStatus.ACCEPTED if auto else OrderStatus.PENDING
            OrderStatusHistory.objects.create(order=order, to_status=order.status, actor=actor if actor_type == "staff"
                                              else None, actor_type=actor_type, note="More items added")
        order.version += 1
        order.save()
        deduct_inventory(items, user=actor if actor_type == "staff" else None)
        for it in items:
            record_edit(order, it, "add_item", {}, it.snapshot(), old_total, order.total, actor=actor,
                        actor_type=actor_type, reason="Items added")
            old_total = order.total
        sync_order_status(order, save=True)
        if order.table_id:
            from apps.tables.services import refresh_table_status

            refresh_table_status(order.table)
    publish("order.updated", restaurant_id=order.restaurant_id, branch_id=order.branch_id, order=order,
            data={"change": "items_added", "count": len(items), "message": "Items added"})
    from apps.notifications.services import notify_staff

    transaction.on_commit(lambda: notify_staff(
        order.restaurant, event="order_placed", branch=order.branch, perm="orders.view",
        title=f"Items added to #{order.number}", body=f"{len(items)} new item(s)",
        link=f"/dashboard/orders/{order.pk}/"))
    return order


def apply_coupon_to_order(order, code, *, actor=None):
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        coupon, _ = validate_coupon(order.restaurant, code, branch=order.branch,
                                    subtotal=order.subtotal - order.item_discount_total, customer=order.customer)
        order.coupon = coupon
        recalculate_order(order)
    return order


def set_manual_discount(order, amount, reason, *, actor):
    from apps.payments.models import FinancialAdjustment

    from .editing import record_edit

    amount = money(amount)
    reason = (reason or "").strip()
    if amount < 0:
        raise BusinessError("Discount cannot be negative.")
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        if order.is_closed:
            raise BusinessError("Cannot discount a closed order.")
        max_disc = order.subtotal - order.item_discount_total - order.coupon_discount - order.loyalty_discount
        if amount > max_disc:
            raise BusinessError(f"Discount cannot exceed {max_disc}.")
        old_total = order.total
        order.manual_discount = amount
        order.manual_discount_reason = reason[:120]
        recalculate_order(order, save=False)
        order.version += 1
        order.save()
        adj = FinancialAdjustment.objects.create(restaurant=order.restaurant, order=order, kind="discount",
                                                 amount=order.total - old_total,
                                                 reason=(reason or "Manual discount")[:255],
                                                 status="approved", created_by=actor, approved_by=actor,
                                                 resolved_at=timezone.now())
        record_edit(order, None, "discount", {"manual_discount": str(old_total)}, {"manual_discount": str(amount)},
                    old_total, order.total, actor=actor, actor_type="staff", reason=reason, adjustment=adj)
    publish("order.updated", restaurant_id=order.restaurant_id, branch_id=order.branch_id, order=order,
            data={"change": "discount"})
    return order

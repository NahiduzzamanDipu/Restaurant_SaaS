"""Aggregations for dashboards and reports. All queries are tenant + branch scoped and
use indexed ``business_date`` instead of DB timezone conversion."""

from datetime import timedelta
from datetime import timezone as dt_tz
from decimal import Decimal

from django.db.models import Avg, Count, DurationField, ExpressionWrapper, F, Q, Sum
from django.db.models.functions import ExtractHour
from django.utils import timezone

from apps.core.utils import ZERO, money
from apps.ordering.models import ItemStatus, Order, OrderItem, OrderStatus

EXCLUDED = [OrderStatus.CANCELLED, OrderStatus.REJECTED]
LIVE_ITEMS = [ItemStatus.PENDING, ItemStatus.ACCEPTED, ItemStatus.PREPARING, ItemStatus.READY, ItemStatus.SERVED]


def date_range(request_get, default_days=7):
    today = timezone.localdate()
    try:
        from datetime import date

        start = date.fromisoformat(request_get.get("start")) if request_get.get("start") else None
        end = date.fromisoformat(request_get.get("end")) if request_get.get("end") else None
    except ValueError:
        start = end = None
    preset = request_get.get("range")
    if preset == "today":
        start = end = today
    elif preset == "yesterday":
        start = end = today - timedelta(days=1)
    elif preset == "30d":
        start, end = today - timedelta(days=29), today
    elif preset == "month":
        start, end = today.replace(day=1), today
    elif preset == "year":
        start, end = today.replace(month=1, day=1), today
    end = end or today
    start = start or end - timedelta(days=default_days - 1)
    if start > end:
        start, end = end, start
    return start, end


def orders_qs(restaurant, branch, start, end):
    qs = Order.objects.for_tenant(restaurant).filter(business_date__gte=start, business_date__lte=end)
    if branch is not None:
        qs = qs.filter(branch=branch)
    return qs


def summary(restaurant, branch, start, end):
    from apps.payments.models import Payment, Refund

    qs = orders_qs(restaurant, branch, start, end)
    valid = qs.exclude(status__in=EXCLUDED)
    agg = valid.aggregate(revenue=Sum("total"), orders=Count("id"), discount=Sum("discount_total"),
                          tax=Sum("tax_total"), vat=Sum("vat_total"), sc=Sum("service_charge_total"),
                          avg=Avg("total"), subtotal=Sum("subtotal"))
    total_orders = qs.count()
    cancelled = qs.filter(status__in=EXCLUDED).count()
    pays = Payment.objects.for_tenant(restaurant).filter(order__in=qs, status=Payment.Status.COMPLETED)
    refunds = Refund.objects.for_tenant(restaurant).filter(order__in=qs, status=Refund.Status.COMPLETED)
    paid = pays.aggregate(s=Sum("amount"))["s"] or ZERO
    refunded = refunds.aggregate(s=Sum("amount"))["s"] or ZERO
    revenue = agg["revenue"] or ZERO
    cogs = cost_of_goods(restaurant, branch, start, end)
    return {
        "revenue": money(revenue),
        "orders": agg["orders"] or 0,
        "total_orders": total_orders,
        "avg_order": money(agg["avg"] or 0),
        "discount": money(agg["discount"] or 0),
        "tax": money((agg["tax"] or 0) + (agg["vat"] or 0)),
        "service_charge": money(agg["sc"] or 0),
        "collected": money(paid - refunded),
        "refunded": money(refunded),
        "outstanding": money(revenue - (paid - refunded)) if revenue > paid - refunded else ZERO,
        "cancelled": cancelled,
        "cancellation_rate": round(cancelled * 100 / total_orders, 1) if total_orders else 0,
        "refund_rate": round(float(refunded) * 100 / float(paid), 1) if paid else 0,
        "cogs": money(cogs),
        "gross_profit": money(revenue - cogs - (agg["tax"] or 0) - (agg["vat"] or 0)),
    }


def compare(restaurant, branch, start, end):
    days = (end - start).days + 1
    prev_end = start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=days - 1)
    cur = summary(restaurant, branch, start, end)
    prev = summary(restaurant, branch, prev_start, prev_end)

    def change(a, b):
        a, b = float(a), float(b)
        if b == 0:
            return None
        return round((a - b) * 100 / b, 1)

    return cur, prev, {k: change(cur[k], prev[k]) for k in ("revenue", "orders", "avg_order")}, (prev_start, prev_end)


def daily_series(restaurant, branch, start, end):
    rows = (orders_qs(restaurant, branch, start, end).exclude(status__in=EXCLUDED)
            .values("business_date").annotate(revenue=Sum("total"), orders=Count("id")).order_by("business_date"))
    by_day = {r["business_date"]: r for r in rows}
    labels, revenue, orders = [], [], []
    d = start
    while d <= end:
        r = by_day.get(d)
        labels.append(d.strftime("%d %b"))
        revenue.append(float(r["revenue"]) if r else 0)
        orders.append(r["orders"] if r else 0)
        d += timedelta(days=1)
    return {"labels": labels, "revenue": revenue, "orders": orders}


def hourly(restaurant, branch, start, end):
    offset = int(timezone.localtime().utcoffset().total_seconds() // 3600)
    rows = (orders_qs(restaurant, branch, start, end).exclude(status__in=EXCLUDED)
            .annotate(h=ExtractHour("created_at", tzinfo=dt_tz.utc)).values("h").annotate(n=Count("id"),
                                                                                         rev=Sum("total")))
    counts = [0] * 24
    rev = [0.0] * 24
    for r in rows:
        if r["h"] is None:
            continue
        h = (r["h"] + offset) % 24
        counts[h] += r["n"]
        rev[h] += float(r["rev"] or 0)
    return {"labels": [f"{h:02d}:00" for h in range(24)], "orders": counts, "revenue": rev}


def items_qs(restaurant, branch, start, end):
    return OrderItem.objects.filter(order__in=orders_qs(restaurant, branch, start, end).exclude(status__in=EXCLUDED),
                                    status__in=LIVE_ITEMS)


def top_items(restaurant, branch, start, end, limit=10):
    return list(items_qs(restaurant, branch, start, end).values("menu_item_id", "name")
                .annotate(qty=Sum("quantity"), revenue=Sum("line_total")).order_by("-qty")[:limit])


def category_sales(restaurant, branch, start, end):
    return list(items_qs(restaurant, branch, start, end).values("menu_item__category__name")
                .annotate(qty=Sum("quantity"), revenue=Sum("line_total")).order_by("-revenue"))


def payment_methods(restaurant, branch, start, end):
    from apps.payments.models import Payment

    qs = Payment.objects.for_tenant(restaurant).filter(status=Payment.Status.COMPLETED,
                                                       order__in=orders_qs(restaurant, branch, start, end))
    return list(qs.values("method").annotate(total=Sum("amount"), n=Count("id")).order_by("-total"))


def by_source(restaurant, branch, start, end):
    return list(orders_qs(restaurant, branch, start, end).exclude(status__in=EXCLUDED)
                .values("source").annotate(n=Count("id"), revenue=Sum("total")).order_by("-n"))


def by_type(restaurant, branch, start, end):
    return list(orders_qs(restaurant, branch, start, end).exclude(status__in=EXCLUDED)
                .values("order_type").annotate(n=Count("id"), revenue=Sum("total")).order_by("-n"))


def prep_times(restaurant, branch, start, end):
    dur = ExpressionWrapper(F("ready_at") - F("preparing_at"), output_field=DurationField())
    qs = items_qs(restaurant, branch, start, end).filter(ready_at__isnull=False, preparing_at__isnull=False)
    overall = qs.aggregate(avg=Avg(dur))["avg"]
    stations = list(qs.values("station__name").annotate(avg=Avg(dur), n=Count("id")).order_by("station__name"))
    for s in stations:
        s["minutes"] = round(s["avg"].total_seconds() / 60, 1) if s["avg"] else None
    return {"avg_minutes": round(overall.total_seconds() / 60, 1) if overall else None, "stations": stations}


def staff_performance(restaurant, branch, start, end):
    from apps.payments.models import Payment

    qs = orders_qs(restaurant, branch, start, end).exclude(status__in=EXCLUDED)
    created = {r["created_by__email"]: r for r in qs.filter(created_by__isnull=False)
               .values("created_by__email", "created_by__full_name").annotate(orders=Count("id"), sales=Sum("total"))}
    pays = (Payment.objects.for_tenant(restaurant).filter(order__in=qs, status="completed", received_by__isnull=False)
            .values("received_by__email", "received_by__full_name").annotate(collected=Sum("amount"), n=Count("id")))
    rows = {}
    for email, r in created.items():
        rows[email] = {"name": r["created_by__full_name"] or email, "orders": r["orders"], "sales": r["sales"],
                       "collected": ZERO, "payments": 0}
    for p in pays:
        row = rows.setdefault(p["received_by__email"], {"name": p["received_by__full_name"] or p["received_by__email"],
                                                         "orders": 0, "sales": ZERO, "collected": ZERO,
                                                         "payments": 0})
        row["collected"], row["payments"] = p["collected"], p["n"]
    return sorted(rows.values(), key=lambda r: -(r["collected"] or 0))


def table_utilization(restaurant, branch, start, end):
    from apps.tables.models import TableSession

    qs = TableSession.objects.for_tenant(restaurant).filter(opened_at__date__gte=start - timedelta(days=1),
                                                            opened_at__date__lte=end + timedelta(days=1))
    if branch:
        qs = qs.filter(branch=branch)
    dur = ExpressionWrapper(F("closed_at") - F("opened_at"), output_field=DurationField())
    rows = list(qs.values("table__number").annotate(sessions=Count("id"), avg=Avg(dur, filter=Q(closed_at__isnull=False)))
                .order_by("-sessions"))
    for r in rows:
        r["avg_minutes"] = round(r["avg"].total_seconds() / 60) if r["avg"] else None
    return rows


def cost_of_goods(restaurant, branch, start, end):
    from apps.inventory.models import StockTransaction

    tz = timezone.get_current_timezone()
    from datetime import datetime, time

    s = timezone.make_aware(datetime.combine(start, time.min), tz)
    e = timezone.make_aware(datetime.combine(end, time.max), tz)
    qs = StockTransaction.objects.for_tenant(restaurant).filter(created_at__range=(s, e),
                                                                kind__in=["recipe", "return"])
    if branch:
        qs = qs.filter(branch=branch)
    total = ZERO
    for q, c in qs.values_list("quantity", "unit_cost"):
        total += -q * c
    if total == 0:  # fall back to menu cost prices
        for it in items_qs(restaurant, branch, start, end).select_related("menu_item").only(
                "quantity", "menu_item__cost_price"):
            if it.menu_item and it.menu_item.cost_price:
                total += it.menu_item.cost_price * it.quantity
    return money(max(total, ZERO))


def inventory_usage(restaurant, branch, start, end):
    from datetime import datetime, time

    from apps.inventory.models import StockTransaction

    tz = timezone.get_current_timezone()
    s = timezone.make_aware(datetime.combine(start, time.min), tz)
    e = timezone.make_aware(datetime.combine(end, time.max), tz)
    qs = StockTransaction.objects.for_tenant(restaurant).filter(created_at__range=(s, e))
    if branch:
        qs = qs.filter(branch=branch)
    usage = list(qs.filter(kind__in=["recipe", "return"]).values("ingredient__name", "ingredient__unit")
                 .annotate(qty=Sum("quantity")).order_by("qty"))
    waste = list(qs.filter(kind="waste").values("ingredient__name", "ingredient__unit")
                 .annotate(qty=Sum("quantity")).order_by("qty"))
    purchases = qs.filter(kind="purchase")
    purchase_cost = sum((q * c for q, c in purchases.values_list("quantity", "unit_cost")), Decimal("0"))
    for row in usage + waste:
        row["qty"] = abs(row["qty"] or 0)
    return {"usage": usage[:20], "waste": waste[:20], "purchase_cost": money(purchase_cost)}


def customer_retention(restaurant):
    from apps.customers.models import Customer

    qs = Customer.objects.for_tenant(restaurant)
    total = qs.count()
    returning = qs.filter(visit_count__gt=1).count()
    return {"customers": total, "returning": returning,
            "rate": round(returning * 100 / total, 1) if total else 0,
            "vip": qs.filter(is_vip=True).count()}


def live_overview(restaurant, branch):
    """Dashboard cards for today."""
    from apps.reservations.models import Reservation
    from apps.tables.models import ServiceRequest, Table

    today = timezone.localdate()
    qs = Order.objects.for_tenant(restaurant).filter(business_date=today)
    if branch:
        qs = qs.filter(branch=branch)
    counts = dict(qs.values_list("status").annotate(n=Count("id")))
    tables = Table.objects.for_tenant(restaurant).filter(is_active=True)
    if branch:
        tables = tables.filter(branch=branch)
    tcounts = dict(tables.values_list("status").annotate(n=Count("id")))
    valid = qs.exclude(status__in=EXCLUDED)
    revenue = valid.aggregate(s=Sum("total"))["s"] or ZERO
    paid = valid.aggregate(s=Sum("paid_amount"), r=Sum("refunded_amount"))
    pending_payment = revenue - ((paid["s"] or ZERO) - (paid["r"] or ZERO))
    res = Reservation.objects.for_tenant(restaurant).filter(date=today, status__in=["pending", "confirmed", "seated"])
    sr = ServiceRequest.objects.for_tenant(restaurant).filter(status__in=["requested", "accepted", "in_progress"])
    if branch:
        res, sr = res.filter(branch=branch), sr.filter(branch=branch)
    g = lambda *keys: sum(counts.get(k, 0) for k in keys)  # noqa: E731
    return {
        "orders_today": sum(counts.values()),
        "active": g("pending", "submitted", "confirmed", "accepted", "preparing", "partially_ready", "ready", "served"),
        "pending": g("pending", "submitted"),
        "preparing": g("accepted", "confirmed", "preparing", "partially_ready"),
        "ready": g("ready"),
        "served": g("served"),
        "completed": g("completed"),
        "cancelled": g("cancelled", "rejected"),
        "revenue": money(revenue),
        "pending_payment": money(max(pending_payment, ZERO)),
        "tables_occupied": sum(v for k, v in tcounts.items() if k not in ("available", "out_of_service", "cleaning",
                                                                          "reserved")),
        "tables_available": tcounts.get("available", 0),
        "tables_total": sum(tcounts.values()),
        "reservations": res.count(),
        "service_requests": sr.count(),
    }

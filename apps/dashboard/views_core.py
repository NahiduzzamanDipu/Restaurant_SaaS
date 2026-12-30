import json

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from apps.notifications.models import Notification
from apps.ordering.models import Order
from apps.reports import services as rpt
from apps.tables.models import ServiceRequest
from apps.tables.services import update_service_request
from apps.tenants.services import onboarding_state

from .decorators import business_action, hx_toast, staff_required


def _visible_notifications(request):
    qs = Notification.objects.filter(restaurant=request.restaurant).filter(
        Q(branch__isnull=True) | Q(branch=request.branch)).filter(Q(user__isnull=True) | Q(user=request.user))
    perms = request.membership.permissions
    return [n for n in qs[:60] if not n.required_perm or n.required_perm in perms]


@staff_required()
def home(request):
    from apps.accounts.permissions import ROLE_HOME

    m = request.membership
    if not m.has_perm("dashboard.view"):
        return redirect(ROLE_HOME.get(m.role, "dashboard:orders_live"))
    r, b = request.restaurant, request.branch
    start, end = rpt.date_range({"range": "7d"}, default_days=7)
    ctx = {
        "ov": rpt.live_overview(r, b),
        "series": json.dumps(rpt.daily_series(r, b, start, end)),
        "hourly": json.dumps(rpt.hourly(r, b, start, end)),
        "top_items": rpt.top_items(r, b, start, end, 6),
        "prep": rpt.prep_times(r, b, start, end),
        "recent": Order.objects.for_tenant(r).filter(branch=b).select_related("table")[:8],
        "onboarding": None if r.onboarding_done else onboarding_state(r),
        "delayed": _delayed_tickets(r, b),
        "staff_activity": _staff_activity(r),
    }
    return render(request, "dashboard/home.html", ctx)


def _delayed_tickets(restaurant, branch):
    from datetime import timedelta

    from django.utils import timezone

    from apps.kitchen.models import KitchenTicket

    limit = restaurant.settings.kitchen_overdue_minutes
    return (KitchenTicket.objects.for_tenant(restaurant).filter(branch=branch, status__in=["new", "in_progress"],
                                                                created_at__lt=timezone.now() - timedelta(minutes=limit))
            .select_related("order", "station", "order__table")[:6])


def _staff_activity(restaurant):
    from apps.audit.models import AuditLog

    return AuditLog.objects.filter(restaurant=restaurant).select_related("user")[:6]


@require_POST
@staff_required()
def switch_branch(request):
    try:
        bid = int(request.POST.get("branch_id") or 0)
    except (TypeError, ValueError):
        bid = 0
    if bid and any(b.pk == bid for b in request.branches):
        request.session["active_branch_id"] = bid
    nxt = request.POST.get("next") or ""
    if not nxt or not url_has_allowed_host_and_scheme(nxt, {request.get_host()}, request.is_secure()):
        nxt = reverse("dashboard:home")
    return redirect(nxt)


@staff_required()
def notifications(request):
    items = _visible_notifications(request)
    read = set(request.user.read_notifications.filter(pk__in=[n.pk for n in items]).values_list("pk", flat=True))
    if request.GET.get("partial"):
        return render(request, "dashboard/partials/notification_list.html", {"items": items[:12], "read": read})
    return render(request, "dashboard/notifications.html", {"items": items, "read": read})


@require_POST
@staff_required()
def notifications_read(request):
    items = _visible_notifications(request)
    request.user.read_notifications.add(*items)
    resp = HttpResponse("")
    return hx_toast(resp, "All caught up.", extra={"notifications-read": True})


@staff_required()
def unread_count(request):
    items = _visible_notifications(request)
    read = set(request.user.read_notifications.filter(pk__in=[n.pk for n in items]).values_list("pk", flat=True))
    n = sum(1 for i in items if i.pk not in read)
    return HttpResponse(str(n) if n else "")


@staff_required("service_requests.handle")
def service_requests(request):
    qs = ServiceRequest.objects.for_tenant(request.restaurant).filter(branch=request.branch).select_related(
        "table", "handled_by")
    show = request.GET.get("show", "open")
    if show == "open":
        qs = qs.filter(status__in=["requested", "accepted", "in_progress"])
    page = Paginator(qs, 30).get_page(request.GET.get("page"))
    tpl = "dashboard/partials/service_requests.html" if request.headers.get("HX-Request") else \
        "dashboard/service_requests.html"
    return render(request, tpl, {"page_obj": page, "show": show})


@require_POST
@staff_required("service_requests.handle")
@business_action
def service_request_update(request, pk):
    sr = get_object_or_404(ServiceRequest.objects.for_tenant(request.restaurant), pk=pk)
    update_service_request(sr, request.POST.get("status"), request.user)
    if sr.kind == "bill" and sr.status == "completed" and sr.session_id:
        pass
    if request.headers.get("HX-Request"):
        return service_requests(request)
    return redirect("dashboard:service_requests")


@staff_required()
def search(request):
    q = request.GET.get("q", "").strip()
    r = request.restaurant
    results = {"orders": [], "customers": [], "items": []}
    if len(q) >= 2:
        from apps.customers.models import Customer
        from apps.menu.models import MenuItem

        results["orders"] = Order.objects.for_tenant(r).filter(
            Q(number__icontains=q) | Q(customer_phone__icontains=q) | Q(customer_name__icontains=q))[:8]
        if request.membership.has_perm("customers.view"):
            results["customers"] = Customer.objects.for_tenant(r).filter(Q(phone__icontains=q) | Q(name__icontains=q))[:6]
        results["items"] = MenuItem.objects.for_tenant(r).filter(Q(name__icontains=q) | Q(sku__icontains=q))[:6]
    return render(request, "dashboard/partials/search_results.html", {"q": q, "results": results})


@staff_required("settings.manage")
def onboarding(request):
    from apps.tenants.services import complete_step

    r = request.restaurant
    if request.method == "POST":
        step = request.POST.get("step")
        complete_step(r, step)
        if step == "launch":
            messages.success(request, "Your restaurant is live! Customers can now scan and order.")
            return redirect("dashboard:home")
        messages.success(request, "Step marked complete.")
        return redirect("dashboard:onboarding")
    links = {
        "profile": reverse("dashboard:profile"), "branch": reverse("dashboard:branches_list"),
        "finance": reverse("dashboard:settings"), "menu": reverse("dashboard:items"),
        "tables": reverse("dashboard:tables"), "staff": reverse("dashboard:staff"),
        "plan": reverse("dashboard:billing"), "launch": reverse("storefront:home", args=[r.slug]),
    }
    return render(request, "dashboard/onboarding.html", {"state": onboarding_state(r), "links": links})

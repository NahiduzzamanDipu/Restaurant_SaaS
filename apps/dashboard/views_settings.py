import csv
import json

from django.contrib import messages
from django.core.paginator import Paginator
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.audit.models import AuditLog
from apps.audit.services import audit
from apps.core.exceptions import BusinessError
from apps.integrations.models import APIKey, Integration, Webhook
from apps.integrations.services import test_integration
from apps.notifications.models import NotificationLog, NotificationTemplate
from apps.reports import services as rpt
from apps.subscriptions import services as subs
from apps.subscriptions.models import Plan, SubscriptionInvoice
from apps.tenants.models import Branch

from . import forms as f
from .decorators import business_action, staff_required


@staff_required("settings.manage")
def profile(request):
    form = f.RestaurantProfileForm(request.POST or None, request.FILES or None, instance=request.restaurant)
    if request.method == "POST" and form.is_valid():
        form.save()
        audit("restaurant.profile", request=request, obj=request.restaurant, changes={k: "" for k in form.changed_data})
        messages.success(request, "Profile saved.")
        return redirect("dashboard:profile")
    return render(request, "dashboard/settings/page.html", {"form": form, "title": "Restaurant profile",
                                                            "tab": "profile", "multipart": True})


@staff_required("settings.manage")
def website(request):
    form = f.WebsiteForm(request.POST or None, request.FILES or None, instance=request.restaurant)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Website updated.")
        return redirect("dashboard:website")
    return render(request, "dashboard/settings/page.html", {"form": form, "title": "Website & branding",
                                                            "tab": "website", "multipart": True,
                                                            "preview_url": request.restaurant.get_absolute_url()})


@staff_required("settings.manage")
def settings_view(request):
    form = f.SettingsForm(request.POST or None, instance=request.restaurant.settings)
    if request.method == "POST" and form.is_valid():
        form.save()
        audit("restaurant.settings", request=request, obj=request.restaurant,
              changes={k: str(form.cleaned_data[k]) for k in form.changed_data})
        messages.success(request, "Settings saved. New orders use the updated rates.")
        return redirect("dashboard:settings")
    return render(request, "dashboard/settings/page.html", {"form": form, "title": "Tax, payments & operations",
                                                            "tab": "settings"})


@staff_required("branches.manage")
def branch_hours(request, pk):
    branch = get_object_or_404(Branch.objects.filter(restaurant=request.restaurant), pk=pk)
    from datetime import time

    from apps.tenants.models import BusinessHours

    for wd in range(7):
        BusinessHours.objects.get_or_create(branch=branch, weekday=wd,
                                            defaults={"opens_at": time(10, 0), "closes_at": time(23, 0)})
    formset = f.HoursFormSet(request.POST or None, instance=branch, prefix="h")
    if request.method == "POST" and formset.is_valid():
        formset.save()
        messages.success(request, "Opening hours saved.")
        return redirect("dashboard:branches_list")
    return render(request, "dashboard/settings/hours.html", {"branch": branch, "formset": formset})


# ================================================================ integrations
@staff_required("integrations.manage")
def integrations(request):
    items = Integration.objects.filter(restaurant=request.restaurant)
    return render(request, "dashboard/integrations/index.html", {
        "items": items, "webhooks": Webhook.objects.filter(restaurant=request.restaurant),
        "keys": APIKey.objects.filter(restaurant=request.restaurant),
        "has_api": subs.has_feature(request.restaurant, "api"), "new_key": request.session.pop("new_api_key", None)})


@staff_required("integrations.manage")
def integration_form(request, pk=None):
    obj = get_object_or_404(Integration.objects.filter(restaurant=request.restaurant), pk=pk) if pk else None
    form = f.IntegrationForm(request.POST or None, instance=obj)
    if request.method == "POST" and form.is_valid():
        integ = form.save(commit=False)
        integ.restaurant = request.restaurant
        if Integration.objects.filter(restaurant=request.restaurant, kind=integ.kind, provider=integ.provider).exclude(
                pk=integ.pk).exists():
            messages.error(request, "This provider is already configured.")
        else:
            integ.save()
            audit("integration.save", request=request, obj=integ)
            messages.success(request, "Integration saved. Run a connection test.")
            return redirect("dashboard:integration_detail", pk=integ.pk)
    return render(request, "dashboard/crud/form.html", {
        "form": form, "object": obj, "back_url": "dashboard:integrations",
        "crud": {"title": "Integrations", "singular": "Integration"},
        "masked": obj.masked_credentials if obj else None})


@staff_required("integrations.manage")
def integration_detail(request, pk):
    obj = get_object_or_404(Integration.objects.filter(restaurant=request.restaurant), pk=pk)
    return render(request, "dashboard/integrations/detail.html", {"i": obj, "logs": obj.logs.all()[:50],
                                                                  "masked": obj.masked_credentials})


@require_POST
@staff_required("integrations.manage")
def integration_action(request, pk, name):
    obj = get_object_or_404(Integration.objects.filter(restaurant=request.restaurant), pk=pk)
    if name == "test":
        ok, msg = test_integration(obj)
        (messages.success if ok else messages.error)(request, f"Test {'passed' if ok else 'failed'}: {msg}"[:300])
    elif name == "toggle":
        obj.is_enabled = not obj.is_enabled
        obj.save(update_fields=["is_enabled"])
        messages.success(request, "Integration " + ("enabled" if obj.is_enabled else "disabled"))
    elif name == "delete":
        obj.delete()
        messages.success(request, "Integration removed.")
        return redirect("dashboard:integrations")
    return redirect("dashboard:integration_detail", pk=obj.pk)


@staff_required("integrations.manage")
def webhook_form(request, pk=None):
    obj = get_object_or_404(Webhook.objects.filter(restaurant=request.restaurant), pk=pk) if pk else None
    form = f.WebhookForm(request.POST or None, instance=obj, restaurant=request.restaurant)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Webhook saved.")
        return redirect("dashboard:integrations")
    deliveries = obj.deliveries.all()[:30] if obj else []
    return render(request, "dashboard/integrations/webhook_form.html", {"form": form, "object": obj,
                                                                        "deliveries": deliveries})


@require_POST
@staff_required("integrations.manage")
def webhook_action(request, pk, name):
    obj = get_object_or_404(Webhook.objects.filter(restaurant=request.restaurant), pk=pk)
    if name == "delete":
        obj.delete()
        messages.success(request, "Webhook deleted.")
    elif name == "retry":
        from apps.integrations.tasks import deliver_webhook

        for d in obj.deliveries.filter(status__in=["failed", "dead"])[:50]:
            d.status = "failed"
            d.save(update_fields=["status"])
            deliver_webhook.delay(d.pk)
        messages.success(request, "Retry queued.")
        return redirect("dashboard:webhook_edit", pk=obj.pk)
    elif name == "test":
        from apps.integrations.models import WebhookDelivery
        from apps.integrations.tasks import deliver_webhook
        import uuid

        d = WebhookDelivery.objects.create(webhook=obj, event="ping", event_id=uuid.uuid4().hex,
                                           payload={"event": "ping", "restaurant": request.restaurant.slug})
        deliver_webhook.delay(d.pk)
        messages.success(request, "Test event sent.")
        return redirect("dashboard:webhook_edit", pk=obj.pk)
    return redirect("dashboard:integrations")


@require_POST
@staff_required("integrations.manage")
@business_action
def api_key_create(request):
    subs.require_feature(request.restaurant, "api", "API access")
    scopes = request.POST.getlist("scopes")
    key, raw = APIKey.generate(request.restaurant, request.POST.get("name") or "API key", scopes, request.user)
    request.session["new_api_key"] = raw
    audit("api_key.create", request=request, obj=key)
    messages.success(request, "API key created. Copy it now – it won't be shown again.")
    return redirect("dashboard:integrations")


@require_POST
@staff_required("integrations.manage")
def api_key_revoke(request, pk):
    key = get_object_or_404(APIKey.objects.filter(restaurant=request.restaurant), pk=pk)
    key.is_active = False
    key.save(update_fields=["is_active"])
    audit("api_key.revoke", request=request, obj=key)
    messages.success(request, "API key revoked.")
    return redirect("dashboard:integrations")


# ================================================================ notifications config
@staff_required("settings.manage")
def notification_settings(request):
    from apps.notifications.services import DEFAULT_TEMPLATES

    templates = NotificationTemplate.objects.filter(restaurant=request.restaurant)
    logs = NotificationLog.objects.filter(restaurant=request.restaurant)
    if request.GET.get("status"):
        logs = logs.filter(status=request.GET["status"])
    page = Paginator(logs, 25).get_page(request.GET.get("page"))
    form = f.TemplateForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        NotificationTemplate.objects.update_or_create(
            restaurant=request.restaurant, event=form.cleaned_data["event"], channel=form.cleaned_data["channel"],
            defaults={"subject": form.cleaned_data["subject"], "body": form.cleaned_data["body"],
                      "is_active": form.cleaned_data["is_active"]})
        messages.success(request, "Template saved.")
        return redirect("dashboard:notification_settings")
    return render(request, "dashboard/settings/notifications.html", {
        "templates": templates, "page_obj": page, "form": form,
        "defaults": [(k[0], k[1], v) for k, v in DEFAULT_TEMPLATES.items()]})


@require_POST
@staff_required("settings.manage")
def notification_retry(request, pk):
    log = get_object_or_404(NotificationLog.objects.filter(restaurant=request.restaurant), pk=pk)
    from apps.notifications.tasks import deliver_notification

    log.status = "queued"
    log.save(update_fields=["status"])
    deliver_notification.delay(log.pk)
    messages.success(request, "Retry queued.")
    return redirect("dashboard:notification_settings")


# ================================================================ billing (SaaS)
@staff_required("billing.manage")
def billing(request):
    r = request.restaurant
    sub = subs.get_subscription(r)
    return render(request, "dashboard/settings/billing.html", {
        "sub": sub, "plans": Plan.objects.filter(is_active=True, is_public=True), "usage": subs.usage(r),
        "invoices": SubscriptionInvoice.objects.filter(restaurant=r)[:24],
        "methods": SubscriptionInvoice.METHODS[:-1]})


@require_POST
@staff_required("billing.manage")
@business_action
def billing_action(request, name):
    r = request.restaurant
    sub = subs.get_subscription(r)
    if sub is None:
        raise BusinessError("No active subscription found.")
    if name == "change":
        plan = get_object_or_404(Plan, pk=request.POST.get("plan"), is_active=True)
        inv = subs.change_plan(sub, plan, request.POST.get("cycle") or sub.billing_cycle)
        messages.success(request, f"Invoice {inv.number} created – pay it to activate {plan.name}." if inv else
                         f"{plan.name} will apply at the end of the current period.")
    elif name == "pay":
        invoice = get_object_or_404(SubscriptionInvoice.objects.filter(restaurant=r), pk=request.POST.get("invoice"))
        subs.submit_invoice_payment(invoice, request.POST.get("method"), request.POST.get("transaction_id", "").strip())
        messages.success(request, "Payment submitted for verification.")
    elif name == "renew":
        inv = subs.create_invoice(sub)
        messages.success(request, f"Renewal invoice {inv.number} created.")
    elif name == "cancel":
        subs.cancel_subscription(sub)
        messages.success(request, "Subscription will end at the close of the current period.")
    audit(f"billing.{name}", request=request, obj=sub)
    return redirect("dashboard:billing")


@staff_required("settings.manage")
def audit_log(request):
    qs = AuditLog.objects.filter(restaurant=request.restaurant).select_related("user")
    if request.GET.get("q"):
        qs = qs.filter(action__icontains=request.GET["q"])
    page = Paginator(qs, 40).get_page(request.GET.get("page"))
    return render(request, "dashboard/settings/audit.html", {"page_obj": page})


# ================================================================ reports
@staff_required("reports.view", feature="analytics")
def reports(request):
    r = request.restaurant
    branch = None if request.GET.get("branch") == "all" else request.branch
    if request.GET.get("branch") == "all" and request.membership.role not in ("owner", "admin", "manager"):
        branch = request.branch
    start, end = rpt.date_range(request.GET)
    cur, prev, change, prev_range = rpt.compare(r, branch, start, end)
    data = {
        "cur": cur, "prev": prev, "change": change, "prev_range": prev_range, "start": start, "end": end,
        "series": json.dumps(rpt.daily_series(r, branch, start, end)),
        "hourly": json.dumps(rpt.hourly(r, branch, start, end)),
        "top": rpt.top_items(r, branch, start, end, 15),
        "categories": rpt.category_sales(r, branch, start, end),
        "methods": rpt.payment_methods(r, branch, start, end),
        "sources": rpt.by_source(r, branch, start, end), "types": rpt.by_type(r, branch, start, end),
        "prep": rpt.prep_times(r, branch, start, end),
        "staff": rpt.staff_performance(r, branch, start, end),
        "tables": rpt.table_utilization(r, branch, start, end)[:15],
        "inventory": rpt.inventory_usage(r, branch, start, end),
        "retention": rpt.customer_retention(r),
        "branch_mode": "all" if branch is None else "current",
        "advanced": subs.has_feature(r, "advanced_reports"),
        "branches_perf": _branches_perf(r, start, end) if branch is None else [],
    }
    return render(request, "dashboard/reports.html", data)


def _branches_perf(r, start, end):
    return [(b, rpt.summary(r, b, start, end)) for b in Branch.objects.filter(restaurant=r)]


@staff_required("reports.view", feature="analytics")
@business_action
def reports_export(request, kind):
    r = request.restaurant
    branch = None if request.GET.get("branch") == "all" else request.branch
    if request.GET.get("branch") == "all" and request.membership.role not in ("owner", "admin", "manager"):
        branch = request.branch
    start, end = rpt.date_range(request.GET)
    fmt = request.GET.get("format", "csv")
    if fmt == "xlsx":
        subs.require_feature(r, "advanced_reports", "Excel exports")
    rows, header = _export_rows(r, branch, start, end, kind)
    fname = f"{r.slug}-{kind}-{start}-{end}"
    if fmt == "xlsx":
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.title = kind[:30]
        ws.append(header)
        for row in rows:
            ws.append([_csv_safe(c) if isinstance(c, str) else (str(c) if c is not None else "") for c in row])
        resp = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = f'attachment; filename="{fname}.xlsx"'
        wb.save(resp)
        return resp
    resp = HttpResponse(content_type="text/csv")
    resp["Content-Disposition"] = f'attachment; filename="{fname}.csv"'
    w = csv.writer(resp)
    w.writerow(header)
    for row in rows:
        w.writerow([_csv_safe(c) for c in row])
    return resp


def _csv_safe(v):
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s  # CSV formula injection guard


def _export_rows(r, branch, start, end, kind):
    if kind == "orders":
        qs = rpt.orders_qs(r, branch, start, end).select_related("table")
        header = ["Number", "Date", "Branch", "Table", "Source", "Type", "Status", "Payment", "Subtotal", "Discount",
                  "VAT", "Tax", "Service", "Total", "Paid", "Refunded"]
        rows = [[o.number, o.business_date, o.branch_id, o.table.number if o.table else "", o.source, o.order_type,
                 o.status, o.payment_status, o.subtotal, o.discount_total, o.vat_total, o.tax_total,
                 o.service_charge_total, o.total, o.paid_amount, o.refunded_amount] for o in qs.iterator()]
    elif kind == "items":
        header = ["Item", "Quantity", "Revenue"]
        rows = [[x["name"], x["qty"], x["revenue"]] for x in rpt.top_items(r, branch, start, end, 1000)]
    elif kind == "payments":
        from apps.payments.models import Payment

        qs = Payment.objects.for_tenant(r).filter(order__in=rpt.orders_qs(r, branch, start, end)).select_related(
            "order", "received_by")
        header = ["Date", "Order", "Method", "Amount", "Status", "Transaction ID", "Received by"]
        rows = [[p.created_at, p.order.number, p.method, p.amount, p.status, p.transaction_id or "",
                 p.received_by.email if p.received_by else ""] for p in qs.iterator()]
    elif kind == "daily":
        s = rpt.daily_series(r, branch, start, end)
        header = ["Day", "Orders", "Revenue"]
        rows = list(zip(s["labels"], s["orders"], s["revenue"]))
    else:
        raise BusinessError("Unknown export.")
    return rows, header

import json
from datetime import timedelta
from decimal import Decimal

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.accounts.models import StaffMembership, StaffShift
from apps.accounts.permissions import ASSIGNABLE_BY
from apps.accounts import services as staff_svc
from apps.audit.services import audit
from apps.core.exceptions import BusinessError
from apps.customers.models import Customer, Review
from apps.customers.services import adjust_points
from apps.inventory import services as inv
from apps.inventory.models import BranchStock, Ingredient, PurchaseOrder, StockTransaction
from apps.menu.models import AddonGroup, Category, MenuItem
from apps.ordering.models import Order
from apps.reservations import services as resv
from apps.reservations.models import Reservation
from apps.tables import services as tsvc
from apps.tables.models import Floor, Table
from apps.tables.qr import qr_png, qr_svg

from . import forms as f
from .decorators import business_action, hx_toast, staff_required


# ================================================================ Tables / floor
@staff_required("tables.view")
def tables(request):
    qs = (Table.objects.for_tenant(request.restaurant).filter(branch=request.branch)
          .select_related("floor", "section", "assigned_waiter"))
    floors = Floor.objects.for_tenant(request.restaurant).filter(branch=request.branch)
    floor_id = request.GET.get("floor")
    current = floors.filter(pk=floor_id).first() if floor_id else floors.first()
    view = request.GET.get("view", "plan")
    plan_tables = qs.filter(floor=current) if current else qs
    ctx = {"tables": qs, "floors": floors, "floor": current, "plan_tables": plan_tables, "view": view,
           "statuses": Table.Status.choices}
    if request.GET.get("partial"):
        return render(request, "dashboard/tables/partials/plan.html", ctx)
    return render(request, "dashboard/tables/index.html", ctx)


@staff_required("tables.manage")
def table_form(request, pk=None):
    obj = get_object_or_404(Table.objects.for_tenant(request.restaurant), pk=pk) if pk else None
    form = f.TableForm(request.POST or None, instance=obj, restaurant=request.restaurant,
                       branch=obj.branch if obj else request.branch)
    if request.method == "POST" and form.is_valid():
        if obj is None:
            from apps.subscriptions.services import check_limit

            try:
                check_limit(request.restaurant, "table_limit", Table.objects.for_tenant(request.restaurant).count(),
                            "tables")
            except BusinessError as e:
                messages.error(request, e.message)
                return redirect("dashboard:tables")
        t = form.save(commit=False)
        if obj is None:
            t.branch = request.branch
        t.save()
        audit("table.save", request=request, obj=t)
        messages.success(request, "Table saved.")
        return redirect("dashboard:tables")
    return render(request, "dashboard/crud/form.html", {"form": form, "object": obj, "crud": {
        "title": "Tables", "singular": "Table", "slug": "tables_x"}, "back_url": "dashboard:tables"})


@require_POST
@staff_required("tables.manage")
def table_delete(request, pk):
    t = get_object_or_404(Table.objects.for_tenant(request.restaurant), pk=pk)
    if t.active_session:
        messages.error(request, "Close the table session before deleting.")
    elif Order.objects.filter(table=t).exists():
        t.is_active = False
        t.qr_enabled = False
        t.save(update_fields=["is_active", "qr_enabled"])
        messages.success(request, "Table has order history, so it was deactivated instead of deleted.")
    else:
        t.delete()
        messages.success(request, "Table deleted.")
    return redirect("dashboard:tables")


@staff_required("tables.manage")
def tables_bulk(request):
    from apps.subscriptions.services import check_limit

    form = f.BulkTablesForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        created = 0
        try:
            with transaction.atomic():
                for n in range(d["start"], d["start"] + d["count"]):
                    number = f"{d['prefix']}{n:02d}"
                    if Table.objects.filter(branch=request.branch, number=number).exists():
                        continue
                    check_limit(request.restaurant, "table_limit",
                                Table.objects.for_tenant(request.restaurant).count(), "tables")
                    Table.objects.create(restaurant=request.restaurant, branch=request.branch, number=number,
                                         capacity=d["capacity"], pos_x=40 + (created % 6) * 140,
                                         pos_y=40 + (created // 6) * 130)
                    created += 1
        except BusinessError as e:
            messages.error(request, e.message)
            return redirect("dashboard:tables")
        messages.success(request, f"{created} table(s) created with unique QR codes.")
        return redirect("dashboard:tables")
    return render(request, "dashboard/tables/bulk.html", {"form": form})


@require_POST
@staff_required("tables.manage")
def floor_layout_save(request):
    try:
        data = json.loads(request.body or "[]")
    except ValueError:
        return JsonResponse({"ok": False}, status=400)
    if not isinstance(data, list):
        return JsonResponse({"ok": False}, status=400)
    try:
        ids = {int(d["id"]): d for d in data if isinstance(d, dict) and "id" in d}
        updates = []
        for t in Table.objects.for_tenant(request.restaurant).filter(pk__in=ids.keys(), branch=request.branch):
            d = ids[t.pk]
            t.pos_x, t.pos_y = max(0, int(d.get("x", t.pos_x))), max(0, int(d.get("y", t.pos_y)))
            t.width = min(400, max(50, int(d.get("w", t.width))))
            t.height = min(400, max(50, int(d.get("h", t.height))))
            updates.append(t)
    except (TypeError, ValueError):
        return JsonResponse({"ok": False}, status=400)
    for t in updates:
        t.save(update_fields=["pos_x", "pos_y", "width", "height"])
    return JsonResponse({"ok": True, "saved": len(updates)})


@staff_required("tables.view")
def table_detail(request, pk):
    t = get_object_or_404(Table.objects.for_tenant(request.restaurant).select_related("floor", "section"), pk=pk,
                          branch__in=request.branches)
    session = t.active_session
    orders = (Order.objects.filter(table_session=session).exclude(status__in=["cancelled", "rejected"])
              .prefetch_related("items") if session else [])
    others = Table.objects.for_tenant(request.restaurant).filter(branch=t.branch, is_active=True).exclude(pk=t.pk)
    reservations = Reservation.objects.filter(table=t, date=timezone.localdate(),
                                              status__in=Reservation.BLOCKING)
    return render(request, "dashboard/tables/partials/detail.html", {
        "t": t, "session": session, "orders": orders, "others": others, "reservations": reservations,
        "due": sum((o.due_amount for o in orders), 0) if session else 0, "statuses": Table.Status.choices})


@require_POST
@staff_required("tables.view")
@business_action
def table_action(request, pk, name):
    t = get_object_or_404(Table.objects.for_tenant(request.restaurant), pk=pk, branch__in=request.branches)
    m = request.membership
    session = t.active_session
    p = request.POST
    manage = m.has_perm("tables.manage") or m.has_perm("waiter.use") or m.has_perm("pos.use")
    if not manage:
        raise BusinessError("Not allowed.")
    if name == "open":
        try:
            guests = max(0, int(p.get("guests") or 0))
        except (TypeError, ValueError):
            raise BusinessError("Invalid guest count.")
        tsvc.get_or_open_session(t, opened_by=request.user, guest_count=guests)
        msg = "Session opened"
    elif name == "close":
        if not session:
            raise BusinessError("No open session.")
        tsvc.close_session(session, actor=request.user, force=p.get("force") == "1" and m.has_perm("orders.discount"))
        msg = "Session closed"
    elif name == "cleaned":
        tsvc.mark_cleaned(t)
        msg = "Marked clean"
    elif name == "status":
        tsvc.set_manual_status(t, p.get("status"))
        msg = "Status updated"
    elif name == "transfer":
        to = get_object_or_404(Table.objects.for_tenant(request.restaurant), pk=p.get("to"), branch=t.branch)
        tsvc.transfer_session(session, to, actor=request.user)
        msg = f"Moved to {to.label}"
    elif name == "merge":
        to = get_object_or_404(Table.objects.for_tenant(request.restaurant), pk=p.get("to"), branch=t.branch)
        if not to.active_session or not session:
            raise BusinessError("Both tables need an open session to merge.")
        tsvc.merge_sessions(session, to.active_session, actor=request.user)
        msg = f"Merged into {to.label}"
    elif name == "bill":
        if not session:
            raise BusinessError("No open session.")
        tsvc.request_bill(session, by_customer=False)
        msg = "Bill requested"
    elif name == "regen_qr":
        if not m.has_perm("tables.manage"):
            raise BusinessError("Not allowed.")
        t.regenerate_qr()
        audit("table.qr_regenerated", request=request, obj=t)
        msg = "New QR generated – the old code no longer works"
    elif name == "toggle_qr":
        if not m.has_perm("tables.manage"):
            raise BusinessError("Not allowed.")
        t.qr_enabled = not t.qr_enabled
        t.save(update_fields=["qr_enabled"])
        msg = "QR " + ("enabled" if t.qr_enabled else "disabled")
    else:
        raise BusinessError("Unknown action.")
    resp = HttpResponse(status=204)
    return hx_toast(resp, msg, extra={"tables-changed": True})


@staff_required("tables.view")
def table_qr(request, pk):
    t = get_object_or_404(Table.objects.for_tenant(request.restaurant), pk=pk)
    if request.GET.get("format") == "png":
        resp = HttpResponse(qr_png(t.qr_url()), content_type="image/png")
        resp["Content-Disposition"] = f'attachment; filename="table-{t.number}-qr.png"'
        return resp
    return HttpResponse(qr_svg(t.qr_url()), content_type="image/svg+xml")


@staff_required("tables.view")
def qr_cards(request):
    qs = Table.objects.for_tenant(request.restaurant).filter(branch=request.branch, is_active=True)
    ids = request.GET.getlist("t")
    if ids:
        qs = qs.filter(pk__in=ids)
    cards = [(t, qr_svg(t.qr_url(), box_size=8)) for t in qs]
    return render(request, "print/qr_cards.html", {"cards": cards, "restaurant": request.restaurant,
                                                   "branch": request.branch})


# ================================================================ Menu
@staff_required("menu.manage")
def items(request):
    qs = MenuItem.objects.for_tenant(request.restaurant).select_related("category", "station")
    if request.GET.get("cat"):
        qs = qs.filter(category_id=request.GET["cat"])
    if request.GET.get("availability"):
        qs = qs.filter(availability=request.GET["availability"])
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(name_bn__icontains=q) | Q(sku__icontains=q))
    page = Paginator(qs.order_by("category__sort_order", "sort_order", "name"), 30).get_page(request.GET.get("page"))
    return render(request, "dashboard/menu/items.html", {
        "page_obj": page, "categories": Category.objects.for_tenant(request.restaurant),
        "availability": MenuItem.Availability.choices})


@staff_required("menu.manage")
def item_form(request, pk=None):
    r = request.restaurant
    obj = get_object_or_404(MenuItem.objects.for_tenant(r), pk=pk) if pk else None
    form = f.MenuItemForm(request.POST or None, request.FILES or None, instance=obj, restaurant=r)
    vformset = f.VariationFormSet(request.POST or None, instance=obj or MenuItem(), prefix="var")
    rformset = f.RecipeFormSet(request.POST or None, instance=obj or MenuItem(), prefix="rec",
                               form_kwargs={"restaurant": r, "item": obj})
    if not Category.objects.for_tenant(r).exists():
        messages.info(request, "Create a category first.")
        return redirect("dashboard:categories_create")
    if request.method == "POST":
        if obj is None:
            from apps.subscriptions.services import check_limit

            try:
                check_limit(r, "menu_item_limit", MenuItem.objects.for_tenant(r).count(), "menu items")
            except BusinessError as e:
                messages.error(request, e.message)
                return redirect("dashboard:items")
        if form.is_valid() and vformset.is_valid() and rformset.is_valid():
            with transaction.atomic():
                item = form.save()
                vformset.instance = item
                vformset.save()
                rformset.instance = item
                rformset.save()
            from django.core.cache import cache

            cache.delete(f"menu:{r.pk}")
            audit("menu_item.save", request=request, obj=item, changes={k: "" for k in form.changed_data})
            messages.success(request, f"{item.name} saved.")
            if request.POST.get("_continue"):
                return redirect("dashboard:item_edit", pk=item.pk)
            return redirect("dashboard:items")
    return render(request, "dashboard/menu/item_form.html", {"form": form, "vformset": vformset,
                                                             "rformset": rformset, "object": obj})


@require_POST
@staff_required("menu.manage")
def item_quick(request, pk, name):
    item = get_object_or_404(MenuItem.objects.for_tenant(request.restaurant), pk=pk)
    if name == "availability":
        val = request.POST.get("value")
        if val in MenuItem.Availability.values:
            item.availability = val
            item.save(update_fields=["availability", "updated_at"])
    elif name in ("is_featured", "is_recommended", "is_popular"):
        setattr(item, name, not getattr(item, name))
        item.save(update_fields=[name, "updated_at"])
    elif name == "duplicate":
        with transaction.atomic():
            variations = list(item.variations.all())
            groups = list(item.addon_groups.all())
            branches = list(item.branches.all())
            recipe = list(item.recipe_lines.all())
            item.pk = None
            item.slug = ""
            item.name = f"{item.name} (copy)"
            item.order_count = 0
            item.save()
            for v in variations:
                v.pk, v.item = None, item
                v.save()
            for rl in recipe:
                rl.pk, rl.menu_item, rl.variation = None, item, None
                rl.save()
            item.addon_groups.set(groups)
            item.branches.set(branches)
        messages.success(request, "Item duplicated.")
        return redirect("dashboard:item_edit", pk=item.pk)
    elif name == "delete":
        item.soft_delete()
        messages.success(request, f"{item.name} deleted.")
        audit("menu_item.delete", request=request, obj=item)
        return redirect("dashboard:items")
    from django.core.cache import cache

    cache.delete(f"menu:{request.restaurant.pk}")
    if request.headers.get("HX-Request"):
        return render(request, "dashboard/menu/partials/item_row.html", {"item": item,
                                                                         "availability": MenuItem.Availability.choices})
    return redirect("dashboard:items")


@staff_required("menu.manage")
def addon_groups(request):
    groups = AddonGroup.objects.for_tenant(request.restaurant).prefetch_related("addons", "items")
    return render(request, "dashboard/menu/addon_groups.html", {"groups": groups})


@staff_required("menu.manage")
def addon_group_form(request, pk=None):
    obj = get_object_or_404(AddonGroup.objects.for_tenant(request.restaurant), pk=pk) if pk else None
    form = f.AddonGroupForm(request.POST or None, instance=obj, restaurant=request.restaurant)
    formset = f.AddonFormSet(request.POST or None, instance=obj or AddonGroup(), prefix="addon")
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        with transaction.atomic():
            g = form.save()
            formset.instance = g
            formset.save()
        messages.success(request, "Option group saved.")
        return redirect("dashboard:addon_groups")
    return render(request, "dashboard/menu/addon_group_form.html", {"form": form, "formset": formset, "object": obj})


@require_POST
@staff_required("menu.manage")
def addon_group_delete(request, pk):
    g = get_object_or_404(AddonGroup.objects.for_tenant(request.restaurant), pk=pk)
    g.delete()
    messages.success(request, "Option group deleted.")
    return redirect("dashboard:addon_groups")


@require_POST
@staff_required("menu.manage")
def categories_reorder(request):
    try:
        raw = json.loads(request.body or "[]")
        if not isinstance(raw, list):
            return JsonResponse({"ok": False}, status=400)
        ids = [int(i) for i in raw]
    except (TypeError, ValueError):
        return JsonResponse({"ok": False}, status=400)
    for idx, cid in enumerate(ids):
        Category.objects.for_tenant(request.restaurant).filter(pk=cid).update(sort_order=idx)
    return JsonResponse({"ok": True})


# ================================================================ Inventory
@staff_required("inventory.manage", feature="inventory")
def ingredients(request):
    r, b = request.restaurant, request.branch
    qs = Ingredient.objects.for_tenant(r).select_related("supplier")
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(sku__icontains=q))
    stocks = {s.ingredient_id: s for s in BranchStock.objects.filter(branch=b, ingredient__in=qs)}
    rows = []
    for i in qs:
        s = stocks.get(i.pk)
        qty = s.quantity if s else Decimal("0")
        rows.append({"i": i, "qty": qty, "low": qty <= i.min_stock, "value": (qty * i.cost_per_unit).quantize(
            Decimal("0.01"))})
    if request.GET.get("low") == "1":
        rows = [r_ for r_ in rows if r_["low"]]
    from apps.inventory.models import StockBatch

    expiring = StockBatch.objects.filter(branch=b, remaining__gt=0, expiry_date__isnull=False,
                                         expiry_date__lte=timezone.localdate() + timedelta(days=7)
                                         ).select_related("ingredient")[:10]
    return render(request, "dashboard/inventory/ingredients.html", {
        "rows": rows, "valuation": sum((x["value"] for x in rows), Decimal("0")),
        "low_count": sum(1 for x in rows if x["low"]), "expiring": expiring,
        "move_form": f.StockMovementForm(restaurant=r)})


@staff_required("inventory.manage", feature="inventory")
def ingredient_form(request, pk=None):
    obj = get_object_or_404(Ingredient.objects.for_tenant(request.restaurant), pk=pk) if pk else None
    form = f.IngredientForm(request.POST or None, instance=obj, restaurant=request.restaurant)
    if request.method == "POST" and form.is_valid():
        i = form.save()
        BranchStock.objects.get_or_create(restaurant=request.restaurant, branch=request.branch, ingredient=i)
        messages.success(request, "Ingredient saved.")
        return redirect("dashboard:ingredients")
    return render(request, "dashboard/crud/form.html", {"form": form, "object": obj, "back_url": "dashboard:ingredients",
                                                        "crud": {"title": "Ingredients", "singular": "Ingredient"}})


@require_POST
@staff_required("inventory.manage", feature="inventory")
@business_action
def stock_move(request):
    form = f.StockMovementForm(request.POST, restaurant=request.restaurant)
    if not form.is_valid():
        raise BusinessError("Check the stock form: " + "; ".join(
            f"{k}: {v[0]}" for k, v in form.errors.items()))
    d = form.cleaned_data
    if d["kind"] == "count":
        inv.set_stock_level(request.branch, d["ingredient"], d["quantity"], request.user, d["note"] or "Stock count")
    else:
        inv.manual_movement(request.branch, d["ingredient"], d["quantity"], d["kind"], request.user, d["note"],
                            d.get("unit_cost"), d.get("batch_no", ""), d.get("expiry_date"))
    messages.success(request, f"{d['ingredient'].name} stock updated.")
    return redirect("dashboard:ingredients")


@staff_required("inventory.manage", feature="inventory")
def stock_history(request):
    qs = StockTransaction.objects.for_tenant(request.restaurant).filter(branch=request.branch).select_related(
        "ingredient", "user")
    if request.GET.get("ingredient"):
        qs = qs.filter(ingredient_id=request.GET["ingredient"])
    if request.GET.get("kind"):
        qs = qs.filter(kind=request.GET["kind"])
    page = Paginator(qs, 40).get_page(request.GET.get("page"))
    return render(request, "dashboard/inventory/history.html", {
        "page_obj": page, "kinds": StockTransaction.Kind.choices,
        "ingredients": Ingredient.objects.for_tenant(request.restaurant)})


@staff_required("purchasing.manage", feature="purchasing")
def purchases(request):
    qs = PurchaseOrder.objects.for_tenant(request.restaurant).filter(branch=request.branch).select_related("supplier")
    if request.GET.get("status"):
        qs = qs.filter(status=request.GET["status"])
    page = Paginator(qs, 25).get_page(request.GET.get("page"))
    return render(request, "dashboard/inventory/purchases.html", {"page_obj": page,
                                                                  "statuses": PurchaseOrder.Status.choices})


@staff_required("purchasing.manage", feature="purchasing")
def purchase_form(request, pk=None):
    r = request.restaurant
    obj = get_object_or_404(PurchaseOrder.objects.for_tenant(r), pk=pk) if pk else None
    if obj and obj.status not in ("draft", "ordered"):
        messages.error(request, "Only draft or ordered purchase orders can be edited.")
        return redirect("dashboard:purchase_detail", pk=obj.pk)
    form = f.PurchaseOrderForm(request.POST or None, instance=obj, restaurant=r)
    formset = f.POItemFormSet(request.POST or None, instance=obj or PurchaseOrder(), prefix="items",
                              form_kwargs={"restaurant": r})
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        with transaction.atomic():
            po = form.save(commit=False)
            if obj is None:
                po.branch = request.branch
                po.number = inv.next_po_number(r)
                po.created_by = request.user
            po.status = "ordered" if request.POST.get("submit") == "order" else (po.status or "draft")
            po.save()
            formset.instance = po
            formset.save()
            inv.recalc_po_total(po)
        messages.success(request, f"{po.number} saved.")
        return redirect("dashboard:purchase_detail", pk=po.pk)
    return render(request, "dashboard/inventory/purchase_form.html", {"form": form, "formset": formset,
                                                                      "object": obj})


@staff_required("purchasing.manage", feature="purchasing")
def purchase_detail(request, pk):
    po = get_object_or_404(PurchaseOrder.objects.for_tenant(request.restaurant).select_related("supplier"), pk=pk)
    return render(request, "dashboard/inventory/purchase_detail.html", {
        "po": po, "items": po.items.select_related("ingredient"), "payments": po.payments.all()})


@require_POST
@staff_required("purchasing.manage", feature="purchasing")
@business_action
def purchase_action(request, pk, name):
    po = get_object_or_404(PurchaseOrder.objects.for_tenant(request.restaurant), pk=pk)
    if name == "receive":
        qty = {int(k.split("_", 1)[1]): v for k, v in request.POST.items()
               if k.startswith("recv_") and v and k.split("_", 1)[1].isdigit()}
        exp = {int(k.split("_", 1)[1]): v for k, v in request.POST.items()
               if k.startswith("exp_") and v and k.split("_", 1)[1].isdigit()}
        inv.receive_purchase_order(po, qty, request.user, exp)
        messages.success(request, "Stock received.")
    elif name == "pay":
        inv.pay_supplier(po, request.POST.get("amount") or 0, request.POST.get("method", "cash"),
                         request.POST.get("reference", ""), request.user)
        messages.success(request, "Supplier payment recorded.")
    elif name == "cancel":
        if po.status in ("received", "partial"):
            raise BusinessError("Received purchase orders can't be cancelled.")
        po.status = "cancelled"
        po.save(update_fields=["status"])
        messages.success(request, "Purchase order cancelled.")
    elif name == "order":
        po.status = "ordered"
        po.save(update_fields=["status"])
    return redirect("dashboard:purchase_detail", pk=po.pk)


# ================================================================ Staff
@staff_required("staff.manage")
def staff(request):
    qs = (StaffMembership.objects.filter(restaurant=request.restaurant).select_related("user")
          .prefetch_related("branches").order_by("-is_active", "role"))
    on_shift = set(StaffShift.objects.filter(restaurant=request.restaurant, clock_out__isnull=True)
                   .values_list("membership_id", flat=True))
    return render(request, "dashboard/staff/list.html", {"members": qs, "on_shift": on_shift})


@staff_required("staff.manage")
@business_action
def staff_create(request):
    assignable = ASSIGNABLE_BY.get(request.membership.role, set())
    form = f.StaffCreateForm(request.POST or None, restaurant=request.restaurant, assignable=assignable)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        m = staff_svc.create_staff(request.restaurant, actor_membership=request.membership, email=d["email"],
                                   full_name=d["full_name"], phone=d["phone"], role=d["role"], password=d["password"],
                                   branches=list(d["branches"]) or [request.branch], all_branches=d["all_branches"],
                                   job_title=d["job_title"])
        audit("staff.create", request=request, obj=m)
        messages.success(request, f"{m.user.display_name} added.")
        return redirect("dashboard:staff")
    return render(request, "dashboard/crud/form.html", {"form": form, "back_url": "dashboard:staff",
                                                        "crud": {"title": "Staff", "singular": "Staff member"}})


@staff_required("staff.manage")
@business_action
def staff_edit(request, pk):
    m = get_object_or_404(StaffMembership.objects.filter(restaurant=request.restaurant).select_related("user"), pk=pk)
    assignable = ASSIGNABLE_BY.get(request.membership.role, set())
    initial = {"role": m.role, "job_title": m.job_title, "all_branches": m.all_branches,
               "branches": m.branches.all(), "is_active": m.is_active}
    form = f.StaffUpdateForm(request.POST or None, restaurant=request.restaurant, assignable=assignable,
                             initial=initial)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        staff_svc.update_staff(m, actor_membership=request.membership, role=d["role"], branches=list(d["branches"]),
                               all_branches=d["all_branches"], is_active=d["is_active"], job_title=d["job_title"])
        audit("staff.update", request=request, obj=m, changes={"role": d["role"], "active": d["is_active"]})
        messages.success(request, "Staff member updated.")
        return redirect("dashboard:staff")
    history = m.user.login_history.filter(restaurant=request.restaurant)[:10]
    shifts = m.shifts.all()[:10]
    from apps.audit.models import AuditLog

    activity = AuditLog.objects.filter(restaurant=request.restaurant, user=m.user)[:15]
    return render(request, "dashboard/staff/edit.html", {"form": form, "m": m, "history": history, "shifts": shifts,
                                                         "activity": activity})


@require_POST
@staff_required()
@business_action
def clock(request):
    if request.POST.get("dir") == "out":
        staff_svc.clock_out(request.membership)
        messages.success(request, "Clocked out.")
    else:
        staff_svc.clock_in(request.membership, request.branch)
        messages.success(request, "Clocked in.")
    return redirect(request.POST.get("next") or "dashboard:home")


# ================================================================ Customers & reviews
@staff_required("customers.view")
def customers(request):
    qs = Customer.objects.for_tenant(request.restaurant)
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(phone__icontains=q) | Q(name__icontains=q) | Q(email__icontains=q))
    if request.GET.get("tier"):
        qs = qs.filter(tier=request.GET["tier"])
    page = Paginator(qs, 30).get_page(request.GET.get("page"))
    from apps.reports.services import customer_retention

    return render(request, "dashboard/customers/list.html", {"page_obj": page, "tiers": Customer.Tier.choices,
                                                             "retention": customer_retention(request.restaurant)})


@staff_required("customers.view")
def customer_detail(request, pk):
    c = get_object_or_404(Customer.objects.for_tenant(request.restaurant), pk=pk)
    form = f.CustomerForm(request.POST or None, instance=c, restaurant=request.restaurant)
    if request.method == "POST":
        if request.POST.get("points"):
            try:
                adjust_points(c, int(request.POST["points"]), request.POST.get("note", "Manual adjustment"))
                messages.success(request, "Points adjusted.")
            except ValueError:
                messages.error(request, "Enter a whole number of points.")
            return redirect("dashboard:customer_detail", pk=c.pk)
        if form.is_valid():
            form.save()
            messages.success(request, "Customer saved.")
            return redirect("dashboard:customer_detail", pk=c.pk)
    return render(request, "dashboard/customers/detail.html", {
        "c": c, "form": form, "orders": c.orders.all()[:20], "ledger": c.loyalty_transactions.all()[:30],
        "stats": c.orders.exclude(status__in=["cancelled", "rejected"]).aggregate(total=Sum("total"))})


@staff_required("reviews.manage")
def reviews(request):
    qs = Review.objects.for_tenant(request.restaurant).select_related("order", "customer", "branch")
    if request.GET.get("rating"):
        qs = qs.filter(rating=request.GET["rating"])
    page = Paginator(qs, 20).get_page(request.GET.get("page"))
    from django.db.models import Avg

    stats = Review.objects.for_tenant(request.restaurant).aggregate(
        avg=Avg("rating"), food=Avg("food_rating"), service=Avg("service_rating"),
        clean=Avg("cleanliness_rating"), speed=Avg("speed_rating"))
    from apps.ordering.models import OrderItem

    low_items = (OrderItem.objects.filter(order__review__rating__lte=2, order__restaurant=request.restaurant)
                 .values("name").annotate(n=Sum("quantity")).order_by("-n")[:5])
    return render(request, "dashboard/reviews.html", {"page_obj": page, "stats": stats, "low_items": low_items})


@require_POST
@staff_required("reviews.manage")
def review_respond(request, pk):
    rv = get_object_or_404(Review.objects.for_tenant(request.restaurant), pk=pk)
    form = f.ReviewResponseForm(request.POST, instance=rv)
    if form.is_valid():
        obj = form.save(commit=False)
        if obj.response and not rv.responded_at:
            obj.responded_at = timezone.now()
        obj.save()
        messages.success(request, "Review updated.")
    return redirect("dashboard:reviews")


# ================================================================ Reservations
@staff_required("reservations.manage", feature="reservations")
def reservations(request):
    from datetime import date as d_

    try:
        day = d_.fromisoformat(request.GET["date"]) if request.GET.get("date") else timezone.localdate()
    except ValueError:
        day = timezone.localdate()
    qs = Reservation.objects.for_tenant(request.restaurant).filter(branch=request.branch, date=day).select_related(
        "table")
    if request.GET.get("status"):
        qs = qs.filter(status=request.GET["status"])
    week = [day + timedelta(days=i) for i in range(-1, 6)]
    counts = dict(Reservation.objects.for_tenant(request.restaurant).filter(
        branch=request.branch, date__in=week, status__in=Reservation.BLOCKING).values_list("date").annotate(
        n=Sum("party_size")))
    form = f.StaffReservationForm(branch=request.branch, initial={"date": day})
    tables = Table.objects.for_tenant(request.restaurant).filter(branch=request.branch, is_active=True)
    return render(request, "dashboard/reservations.html", {
        "day": day, "reservations": qs, "week": [(w, counts.get(w, 0)) for w in week], "form": form,
        "tables": tables, "statuses": Reservation.Status.choices})


@require_POST
@staff_required("reservations.manage", feature="reservations")
@business_action
def reservation_create(request):
    form = f.StaffReservationForm(request.POST, branch=request.branch)
    if not form.is_valid():
        raise BusinessError("Check the form: " + "; ".join(f"{k}: {v[0]}" for k, v in form.errors.items()))
    d = form.cleaned_data
    r = resv.create_reservation(branch=request.branch, name=d["name"], phone=d["phone"], email=d["email"],
                                party_size=d["party_size"], date=d["date"], time=d["time"], table=d["table"],
                                special_request=d["special_request"], source="staff", user=request.user,
                                auto_confirm=d["confirm_now"])
    messages.success(request, f"Reservation {r.code} created.")
    return redirect(f"/dashboard/reservations/?date={d['date']:%Y-%m-%d}")


@require_POST
@staff_required("reservations.manage", feature="reservations")
@business_action
def reservation_action(request, pk, name):
    r = get_object_or_404(Reservation.objects.for_tenant(request.restaurant), pk=pk, branch=request.branch)
    if name == "assign":
        t = get_object_or_404(Table.objects.for_tenant(request.restaurant), pk=request.POST.get("table"))
        resv.assign_table(r, t, user=request.user)
        messages.success(request, f"Assigned {t.label}.")
    elif name == "deposit":
        r.deposit_paid = True
        r.deposit_reference = request.POST.get("reference", "")[:100]
        r.save(update_fields=["deposit_paid", "deposit_reference"])
        messages.success(request, "Deposit recorded.")
    else:
        resv.set_status(r, name, user=request.user, note=request.POST.get("note", ""))
        messages.success(request, f"Reservation {r.get_status_display().lower()}.")
    return redirect(f"/dashboard/reservations/?date={r.date:%Y-%m-%d}")

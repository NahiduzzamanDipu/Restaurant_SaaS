from apps.inventory.models import Supplier
from apps.kitchen.models import KitchenStation
from apps.menu.models import Category
from apps.promotions.models import Coupon, Promotion
from apps.tables.models import Floor, Section
from apps.tenants.models import Branch

from . import forms as f
from .crud import Crud


class CategoryCrud(Crud):
    model = Category
    form_class = f.CategoryForm
    perm = "menu.manage"
    title, singular, slug, icon = "Categories", "Category", "categories", "tag"
    columns = [("Name", "name"), ("Bengali", "name_bn"), ("Items", lambda o: o.items.filter(is_deleted=False).count()),
               ("Station", "station"), ("Order", "sort_order"), ("Visible", "is_visible")]
    search_fields = ["name", "name_bn"]
    ordering = ["sort_order", "name"]
    soft_delete = True
    help_text = "Categories organise your menu. Drag order controls the customer menu order."


class StationCrud(Crud):
    model = KitchenStation
    form_class = f.StationForm
    perm = "kitchen.manage"
    title, singular, slug, icon = "Kitchen stations", "Station", "stations", "kitchen"
    columns = [("Name", "name"), ("Code", "code"), ("Branch", lambda o: o.branch or "All branches"),
               ("Default", "is_default"), ("Active", "is_active")]
    help_text = "Items route to the station set on the item, else its category, else the default station."


class FloorCrud(Crud):
    model = Floor
    form_class = f.FloorForm
    perm = "tables.manage"
    title, singular, slug, icon = "Floors", "Floor", "floors", "layers"
    columns = [("Name", "name"), ("Tables", lambda o: o.tables.count()), ("Order", "sort_order")]
    branch_scoped = True


class SectionCrud(Crud):
    model = Section
    form_class = f.SectionForm
    perm = "tables.manage"
    title, singular, slug, icon = "Sections", "Section", "sections", "layers"
    columns = [("Name", "name"), ("Type", lambda o: o.get_kind_display()), ("Floor", "floor"),
               ("Tables", lambda o: o.tables.count())]
    branch_scoped = True


class SupplierCrud(Crud):
    model = Supplier
    form_class = f.SupplierForm
    perm = "purchasing.manage"
    feature = "purchasing"
    title, singular, slug, icon = "Suppliers", "Supplier", "suppliers", "truck"
    columns = [("Name", "name"), ("Contact", "contact_person"), ("Phone", "phone"), ("Email", "email"),
               ("Open POs", lambda o: o.purchase_orders.exclude(status__in=["received", "cancelled"]).count()),
               ("Active", "is_active")]
    search_fields = ["name", "contact_person", "phone"]


class CouponCrud(Crud):
    model = Coupon
    form_class = f.CouponForm
    perm = "promotions.manage"
    feature = "promotions"
    title, singular, slug, icon = "Coupons", "Coupon", "coupons", "gift"
    columns = [("Code", "code"), ("Type", lambda o: o.get_kind_display()), ("Value", "value"),
               ("Used", lambda o: f"{o.used_count}/{o.usage_limit or '∞'}"), ("Ends", "ends_at"),
               ("Active", "is_active")]
    search_fields = ["code", "description"]


class PromotionCrud(Crud):
    model = Promotion
    form_class = f.PromotionForm
    perm = "promotions.manage"
    feature = "promotions"
    title, singular, slug, icon = "Promotions", "Promotion", "promotions", "megaphone"
    columns = [("Name", "name"), ("Type", lambda o: o.get_kind_display()), ("Value", "value"),
               ("Live now", lambda o: "Yes" if o.is_live() else "No"), ("Active", "is_active")]
    search_fields = ["name"]


class BranchCrud(Crud):
    model = Branch
    form_class = f.BranchForm
    perm = "branches.manage"
    title, singular, slug, icon = "Branches", "Branch", "branches", "branch"
    columns = [("Name", "name"), ("Code", "code"), ("City", "city"), ("Phone", "phone"), ("Main", "is_main"),
               ("Active", "is_active"), ("Accepting orders", "accepts_orders")]
    can_delete = False

    @classmethod
    def queryset(cls, request):
        return Branch.objects.filter(restaurant=request.restaurant)

    @classmethod
    def form_view(cls, request, pk=None):
        from django.contrib import messages
        from django.shortcuts import redirect

        from apps.core.exceptions import BusinessError

        if pk is None and request.method == "POST":
            from apps.subscriptions.services import check_limit

            try:
                check_limit(request.restaurant, "branch_limit", Branch.objects.filter(
                    restaurant=request.restaurant).count(), "branches")
            except BusinessError as e:
                messages.error(request, e.message)
                return redirect("dashboard:branches_list")
        return super().form_view(request, pk)

    @classmethod
    def before_save(cls, request, obj, is_new):
        if obj.is_main:
            Branch.objects.filter(restaurant=request.restaurant).exclude(pk=obj.pk).update(is_main=False)


ALL = [CategoryCrud, StationCrud, FloorCrud, SectionCrud, SupplierCrud, CouponCrud, PromotionCrud, BranchCrud]

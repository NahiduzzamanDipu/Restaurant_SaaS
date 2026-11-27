from django import forms
from django.forms import inlineformset_factory

from apps.accounts.permissions import Role
from apps.customers.models import Customer, Review
from apps.integrations.models import Integration, Webhook
from apps.inventory.models import (Ingredient, PurchaseOrder, PurchaseOrderItem, RecipeLine, StockTransaction,
                                   Supplier)
from apps.kitchen.models import KitchenStation
from apps.menu.models import ALLERGENS, DIETARY_TAGS, Addon, AddonGroup, Category, MenuItem, Variation
from apps.notifications.models import NotificationTemplate
from apps.promotions.models import Coupon, Promotion
from apps.tables.models import Floor, Section, Table
from apps.tenants.models import Branch, BusinessHours, Restaurant, RestaurantSettings

from .crud import TenantModelForm

WEEKDAYS = [(str(i), d) for i, d in enumerate(["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"])]
DT = {"type": "datetime-local"}
TIME = forms.TimeInput(attrs={"type": "time"}, format="%H:%M")
DATE = forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")


class JSONMultipleChoiceField(forms.MultipleChoiceField):
    widget = forms.CheckboxSelectMultiple

    def prepare_value(self, value):
        return [str(v) for v in (value or [])]


class CategoryForm(TenantModelForm):
    class Meta:
        model = Category
        fields = ["name", "name_bn", "description", "image", "sort_order", "is_visible", "station", "branches"]
        widgets = {"branches": forms.CheckboxSelectMultiple}


class MenuItemForm(TenantModelForm):
    allergens = JSONMultipleChoiceField(choices=ALLERGENS, required=False)
    dietary_tags = JSONMultipleChoiceField(choices=DIETARY_TAGS, required=False)
    available_days = JSONMultipleChoiceField(choices=WEEKDAYS, required=False,
                                             help_text="Leave empty for every day")

    class Meta:
        model = MenuItem
        fields = ["name", "name_bn", "category", "description", "image", "price", "discounted_price", "cost_price",
                  "prep_time_minutes", "sku", "ingredients_text", "allergens", "dietary_tags", "calories",
                  "availability", "is_featured", "is_recommended", "is_popular", "track_stock", "stock_qty",
                  "available_days", "available_from", "available_until", "station", "addon_groups", "branches",
                  "allow_special_instructions", "sort_order"]
        widgets = {"description": forms.Textarea(attrs={"rows": 3}), "addon_groups": forms.CheckboxSelectMultiple,
                   "branches": forms.CheckboxSelectMultiple, "available_from": TIME, "available_until": TIME}

    def clean_available_days(self):
        return [int(d) for d in self.cleaned_data.get("available_days") or []]

    def clean(self):
        data = super().clean()
        price, disc = data.get("price"), data.get("discounted_price")
        if price is not None and disc is not None and disc >= price:
            self.add_error("discounted_price", "Discounted price must be lower than the price.")
        if data.get("track_stock") and data.get("stock_qty") is None:
            self.add_error("stock_qty", "Set the stock quantity when tracking stock.")
        if bool(data.get("available_from")) != bool(data.get("available_until")):
            self.add_error("available_until", "Set both start and end times, or neither.")
        return data


VariationFormSet = inlineformset_factory(MenuItem, Variation, fields=["name", "name_bn", "price", "is_default",
                                                                     "is_available", "sort_order"],
                                         extra=1, can_delete=True)


class RecipeLineForm(forms.ModelForm):
    class Meta:
        model = RecipeLine
        fields = ["ingredient", "variation", "quantity"]

    def __init__(self, *args, restaurant=None, item=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["ingredient"].queryset = Ingredient.objects.for_tenant(restaurant).filter(is_active=True)
        self.fields["variation"].queryset = Variation.objects.filter(item=item) if item else Variation.objects.none()
        self.fields["variation"].required = False


RecipeFormSet = inlineformset_factory(MenuItem, RecipeLine, form=RecipeLineForm, extra=2, can_delete=True)


class AddonGroupForm(TenantModelForm):
    class Meta:
        model = AddonGroup
        fields = ["name", "name_bn", "kind", "selection_type", "is_required", "min_select", "max_select", "sort_order"]

    def clean(self):
        d = super().clean()
        if d.get("max_select") and d.get("min_select") and d["min_select"] > d["max_select"]:
            self.add_error("max_select", "Maximum must be ≥ minimum.")
        return d


AddonFormSet = inlineformset_factory(AddonGroup, Addon, fields=["name", "name_bn", "price", "is_available",
                                                                "is_default", "sort_order"], extra=2, can_delete=True)


class StationForm(TenantModelForm):
    class Meta:
        model = KitchenStation
        fields = ["name", "code", "branch", "color", "is_default", "is_active", "sort_order", "printer_name"]
        widgets = {"color": forms.TextInput(attrs={"type": "color"})}


class FloorForm(TenantModelForm):
    class Meta:
        model = Floor
        fields = ["name", "sort_order", "width", "height"]


class SectionForm(TenantModelForm):
    class Meta:
        model = Section
        fields = ["name", "kind", "floor", "color"]
        widgets = {"color": forms.TextInput(attrs={"type": "color"})}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        if self.branch:
            self.fields["floor"].queryset = self.fields["floor"].queryset.filter(branch=self.branch)


class TableForm(TenantModelForm):
    class Meta:
        model = Table
        fields = ["number", "name", "capacity", "floor", "section", "shape", "status", "is_active", "qr_enabled",
                  "assigned_waiter"]

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        if self.branch:
            self.fields["floor"].queryset = self.fields["floor"].queryset.filter(branch=self.branch)
            self.fields["section"].queryset = self.fields["section"].queryset.filter(branch=self.branch)

    def clean_number(self):
        n = self.cleaned_data["number"].strip()
        branch = self.instance.branch if self.instance.pk else self.branch
        qs = Table.objects.filter(branch=branch, number=n)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError("A table with this number already exists in this branch.")
        return n


class BulkTablesForm(forms.Form):
    prefix = forms.CharField(required=False, max_length=4, help_text="Optional, e.g. R for R01…")
    start = forms.IntegerField(min_value=1, initial=1)
    count = forms.IntegerField(min_value=1, max_value=100, initial=10)
    capacity = forms.IntegerField(min_value=1, max_value=30, initial=4)


class BranchForm(TenantModelForm):
    class Meta:
        model = Branch
        fields = ["name", "code", "address", "city", "phone", "email", "latitude", "longitude", "is_main",
                  "is_active", "accepts_orders", "delivery_radius_km"]


HoursFormSet = inlineformset_factory(Branch, BusinessHours, fields=["weekday", "opens_at", "closes_at", "is_closed"],
                                     extra=0, can_delete=False, widgets={"opens_at": TIME, "closes_at": TIME,
                                                                         "weekday": forms.HiddenInput})


class SupplierForm(TenantModelForm):
    class Meta:
        model = Supplier
        fields = ["name", "contact_person", "phone", "email", "address", "payment_terms", "notes", "is_active"]
        widgets = {"notes": forms.Textarea(attrs={"rows": 3})}


class IngredientForm(TenantModelForm):
    class Meta:
        model = Ingredient
        fields = ["name", "sku", "unit", "cost_per_unit", "min_stock", "max_stock", "supplier", "storage", "is_active"]


class StockMovementForm(forms.Form):
    KINDS = [(StockTransaction.Kind.STOCK_IN, "Stock in"), (StockTransaction.Kind.STOCK_OUT, "Stock out"),
             (StockTransaction.Kind.WASTE, "Waste"), ("count", "Stock count (set level)")]
    ingredient = forms.ModelChoiceField(queryset=Ingredient.objects.none())
    kind = forms.ChoiceField(choices=KINDS)
    quantity = forms.DecimalField(max_digits=12, decimal_places=3, min_value=0)
    unit_cost = forms.DecimalField(max_digits=12, decimal_places=4, required=False, min_value=0)
    batch_no = forms.CharField(required=False, max_length=40)
    expiry_date = forms.DateField(required=False, widget=DATE)
    note = forms.CharField(required=False, max_length=200)

    def __init__(self, *a, restaurant=None, **kw):
        super().__init__(*a, **kw)
        self.fields["ingredient"].queryset = Ingredient.objects.for_tenant(restaurant).filter(is_active=True)


class PurchaseOrderForm(TenantModelForm):
    class Meta:
        model = PurchaseOrder
        fields = ["supplier", "expected_date", "notes"]
        widgets = {"expected_date": DATE}


class POItemForm(forms.ModelForm):
    class Meta:
        model = PurchaseOrderItem
        fields = ["ingredient", "quantity", "unit_cost"]

    def __init__(self, *a, restaurant=None, **kw):
        super().__init__(*a, **kw)
        self.fields["ingredient"].queryset = Ingredient.objects.for_tenant(restaurant)


POItemFormSet = inlineformset_factory(PurchaseOrder, PurchaseOrderItem, form=POItemForm, extra=3, can_delete=True)


class CouponForm(TenantModelForm):
    class Meta:
        model = Coupon
        fields = ["code", "description", "kind", "value", "min_order_amount", "max_discount", "starts_at", "ends_at",
                  "usage_limit", "per_customer_limit", "branches", "is_active"]
        widgets = {"starts_at": forms.DateTimeInput(attrs=DT), "ends_at": forms.DateTimeInput(attrs=DT),
                   "branches": forms.CheckboxSelectMultiple}

    def clean_code(self):
        code = self.cleaned_data["code"].strip().upper()
        qs = Coupon.objects.for_tenant(self.restaurant).filter(code=code)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError("This code already exists.")
        return code

    def clean(self):
        d = super().clean()
        if d.get("kind") == "percent" and d.get("value") and d["value"] > 100:
            self.add_error("value", "Percentage can't exceed 100.")
        return d


class PromotionForm(TenantModelForm):
    days = JSONMultipleChoiceField(choices=WEEKDAYS, required=False)

    class Meta:
        model = Promotion
        fields = ["name", "description", "kind", "value", "items", "categories", "branches", "days", "start_time",
                  "end_time", "starts_at", "ends_at", "banner_image", "show_banner", "is_active", "priority"]
        widgets = {"items": forms.CheckboxSelectMultiple, "categories": forms.CheckboxSelectMultiple,
                   "branches": forms.CheckboxSelectMultiple, "start_time": TIME, "end_time": TIME,
                   "starts_at": forms.DateTimeInput(attrs=DT), "ends_at": forms.DateTimeInput(attrs=DT)}

    def clean_days(self):
        return [int(d) for d in self.cleaned_data.get("days") or []]


class StaffCreateForm(forms.Form):
    full_name = forms.CharField(max_length=150)
    email = forms.EmailField()
    phone = forms.CharField(max_length=20, required=False)
    role = forms.ChoiceField(choices=Role.CHOICES)
    job_title = forms.CharField(max_length=80, required=False)
    password = forms.CharField(widget=forms.PasswordInput, required=False, min_length=8,
                               help_text="Required for new accounts (min 8 characters)")
    all_branches = forms.BooleanField(required=False)
    branches = forms.ModelMultipleChoiceField(queryset=Branch.objects.none(), required=False,
                                              widget=forms.CheckboxSelectMultiple)

    def __init__(self, *a, restaurant=None, assignable=None, **kw):
        super().__init__(*a, **kw)
        self.fields["branches"].queryset = Branch.objects.filter(restaurant=restaurant)
        if assignable is not None:
            self.fields["role"].choices = [c for c in Role.CHOICES if c[0] in assignable]


class StaffUpdateForm(forms.Form):
    role = forms.ChoiceField(choices=Role.CHOICES)
    job_title = forms.CharField(max_length=80, required=False)
    all_branches = forms.BooleanField(required=False)
    branches = forms.ModelMultipleChoiceField(queryset=Branch.objects.none(), required=False,
                                              widget=forms.CheckboxSelectMultiple)
    is_active = forms.BooleanField(required=False)

    def __init__(self, *a, restaurant=None, assignable=None, **kw):
        super().__init__(*a, **kw)
        self.fields["branches"].queryset = Branch.objects.filter(restaurant=restaurant)
        if assignable is not None:
            self.fields["role"].choices = [c for c in Role.CHOICES if c[0] in assignable or c[0] == self.initial.get(
                "role")]


class RestaurantProfileForm(forms.ModelForm):
    class Meta:
        model = Restaurant
        fields = ["name", "restaurant_type", "service_mode", "tagline", "description", "logo", "cover_image", "email",
                  "phone", "address", "city", "country", "currency", "currency_symbol", "timezone"]
        widgets = {"description": forms.Textarea(attrs={"rows": 4})}


class WebsiteForm(forms.ModelForm):
    facebook = forms.URLField(required=False)
    instagram = forms.URLField(required=False)
    tiktok = forms.URLField(required=False)
    youtube = forms.URLField(required=False)

    class Meta:
        model = Restaurant
        fields = ["is_published", "website_theme", "brand_color", "accent_color", "tagline", "description", "logo",
                  "cover_image", "custom_domain"]
        widgets = {"brand_color": forms.TextInput(attrs={"type": "color"}),
                   "accent_color": forms.TextInput(attrs={"type": "color"}),
                   "description": forms.Textarea(attrs={"rows": 4})}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        for k in ("facebook", "instagram", "tiktok", "youtube"):
            self.fields[k].initial = (self.instance.social_links or {}).get(k, "")

    def save(self, commit=True):
        obj = super().save(commit=False)
        obj.social_links = {k: self.cleaned_data[k] for k in ("facebook", "instagram", "tiktok", "youtube")
                            if self.cleaned_data.get(k)}
        if commit:
            obj.save()
        return obj


class SettingsForm(forms.ModelForm):
    enabled_payment_methods = JSONMultipleChoiceField(choices=RestaurantSettings.PAYMENT_METHODS, required=True)

    class Meta:
        model = RestaurantSettings
        exclude = ["restaurant", "created_at", "updated_at"]


class IntegrationForm(forms.ModelForm):
    api_key = forms.CharField(required=False, widget=forms.PasswordInput(render_value=False),
                              help_text="Leave blank to keep the stored value")
    secret = forms.CharField(required=False, widget=forms.PasswordInput(render_value=False),
                             help_text="Secret / password / app secret")
    sender_id = forms.CharField(required=False)
    username = forms.CharField(required=False)
    host = forms.CharField(required=False, help_text="Printer host / custom API URL")
    port = forms.IntegerField(required=False)

    class Meta:
        model = Integration
        fields = ["kind", "provider", "name", "is_enabled", "rate_limit_per_minute"]

    def save(self, commit=True):
        obj = super().save(commit=False)
        creds = obj.credentials if obj.pk else {}
        for key, src in (("api_key", "api_key"), ("secret", "secret"), ("sender_id", "sender_id"),
                         ("username", "username")):
            v = self.cleaned_data.get(src)
            if v:
                creds[key] = v
        if obj.provider == "bkash" and creds.get("api_key"):
            creds.setdefault("app_key", creds["api_key"])
            if creds.get("secret"):
                creds.setdefault("app_secret", creds["secret"])
        obj.credentials = creds
        cfg = dict(obj.config or {})
        if self.cleaned_data.get("host"):
            cfg["host"] = self.cleaned_data["host"]
            cfg["api_url"] = self.cleaned_data["host"] if self.cleaned_data["host"].startswith("http") else ""
        if self.cleaned_data.get("port"):
            cfg["port"] = self.cleaned_data["port"]
        obj.config = cfg
        if commit:
            obj.save()
        return obj


class WebhookForm(TenantModelForm):
    EVENTS = [("order.created", "Order created"), ("order.updated", "Order updated"),
              ("order.status_changed", "Order status changed"), ("order.item_status_changed", "Item status changed"),
              ("payment.received", "Payment received"), ("refund.processed", "Refund processed"),
              ("reservation.created", "Reservation created"), ("reservation.updated", "Reservation updated")]
    events = JSONMultipleChoiceField(choices=EVENTS, required=False, help_text="None selected = all events")

    class Meta:
        model = Webhook
        fields = ["url", "description", "events", "is_active"]

    def clean_url(self):
        url = self.cleaned_data["url"]
        if not url.startswith("https://") and "localhost" not in url:
            raise forms.ValidationError("Webhook URLs must use HTTPS.")
        return url


class TemplateForm(forms.ModelForm):
    class Meta:
        model = NotificationTemplate
        fields = ["event", "channel", "subject", "body", "is_active"]
        widgets = {"body": forms.Textarea(attrs={"rows": 4})}

    def clean_body(self):
        from django.template import Template, TemplateSyntaxError

        body = self.cleaned_data["body"]
        try:
            Template(body)
        except TemplateSyntaxError as exc:
            raise forms.ValidationError(f"Template error: {exc}")
        if "{%" in body and any(t in body for t in ("load", "include", "extends", "debug")):
            raise forms.ValidationError("Only {{ variables }} and simple filters are allowed.")
        return body


class CustomerForm(TenantModelForm):
    class Meta:
        model = Customer
        fields = ["name", "phone", "email", "birthday", "tier", "is_vip", "marketing_opt_in", "notes"]
        widgets = {"birthday": DATE}


class ReviewResponseForm(forms.ModelForm):
    class Meta:
        model = Review
        fields = ["response", "is_hidden"]
        widgets = {"response": forms.Textarea(attrs={"rows": 3})}


class StaffReservationForm(forms.Form):
    name = forms.CharField(max_length=120)
    phone = forms.CharField(max_length=20)
    email = forms.EmailField(required=False)
    party_size = forms.IntegerField(min_value=1, max_value=50, initial=2)
    date = forms.DateField(widget=DATE)
    time = forms.TimeField(widget=TIME)
    table = forms.ModelChoiceField(queryset=Table.objects.none(), required=False)
    special_request = forms.CharField(required=False, max_length=500, widget=forms.Textarea(attrs={"rows": 2}))
    confirm_now = forms.BooleanField(required=False, initial=True)

    def __init__(self, *a, branch=None, **kw):
        super().__init__(*a, **kw)
        self.fields["table"].queryset = Table.objects.filter(branch=branch, is_active=True)

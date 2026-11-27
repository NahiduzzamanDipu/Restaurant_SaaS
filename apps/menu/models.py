from decimal import Decimal

from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.text import slugify

from apps.core.models import SoftDeleteManager, SoftDeleteModel, TenantManager, TenantModel
from apps.core.validators import IMAGE_VALIDATORS, tenant_upload_path

POSITIVE = [MinValueValidator(Decimal("0"))]

DIETARY_TAGS = [
    ("veg", "Vegetarian"), ("vegan", "Vegan"), ("halal", "Halal"), ("gluten_free", "Gluten free"),
    ("spicy", "Spicy"), ("dairy_free", "Dairy free"), ("nut_free", "Nut free"), ("keto", "Keto"),
]
ALLERGENS = [
    ("gluten", "Gluten"), ("dairy", "Dairy"), ("egg", "Egg"), ("peanut", "Peanut"), ("tree_nut", "Tree nuts"),
    ("soy", "Soy"), ("fish", "Fish"), ("shellfish", "Shellfish"), ("sesame", "Sesame"), ("mustard", "Mustard"),
]


def _unique_slug(model, restaurant_id, name, pk=None):
    base = slugify(name)[:70] or "item"
    slug, i = base, 2
    while model.all_objects.filter(restaurant_id=restaurant_id, slug=slug).exclude(pk=pk).exists():
        slug, i = f"{base}-{i}", i + 1
    return slug


class Category(TenantModel, SoftDeleteModel):
    name = models.CharField(max_length=100)
    name_bn = models.CharField("Bengali name", max_length=100, blank=True)
    slug = models.SlugField(max_length=80)
    description = models.CharField(max_length=255, blank=True)
    image = models.ImageField(upload_to=tenant_upload_path("menu"), blank=True, validators=IMAGE_VALIDATORS)
    sort_order = models.PositiveIntegerField(default=0, db_index=True)
    is_visible = models.BooleanField(default=True)
    branches = models.ManyToManyField("tenants.Branch", blank=True, help_text="Empty = all branches")
    station = models.ForeignKey("kitchen.KitchenStation", null=True, blank=True, on_delete=models.SET_NULL,
                                help_text="Default kitchen station for items in this category")

    objects = SoftDeleteManager()
    all_objects = TenantManager()

    class Meta:
        ordering = ["sort_order", "name"]
        verbose_name_plural = "categories"
        constraints = [models.UniqueConstraint(fields=["restaurant", "slug"], name="uniq_category_slug")]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = _unique_slug(Category, self.restaurant_id, self.name, self.pk)
        super().save(*args, **kwargs)


class AddonGroup(TenantModel):
    """Variations-agnostic option group: add-ons (priced) or customisations (spice/sugar/ice/remove)."""

    class Kind(models.TextChoices):
        ADDON = "addon", "Add-ons"
        OPTION = "option", "Customisation"

    class Selection(models.TextChoices):
        SINGLE = "single", "Single choice"
        MULTIPLE = "multiple", "Multiple choice"

    name = models.CharField(max_length=100)
    name_bn = models.CharField(max_length=100, blank=True)
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.ADDON)
    selection_type = models.CharField(max_length=10, choices=Selection.choices, default=Selection.MULTIPLE)
    is_required = models.BooleanField(default=False)
    min_select = models.PositiveSmallIntegerField(default=0)
    max_select = models.PositiveSmallIntegerField(default=0, help_text="0 = no limit")
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "name"]

    def __str__(self):
        return self.name

    @property
    def effective_min(self):
        if self.is_required:
            return max(1, self.min_select)
        return self.min_select

    @property
    def effective_max(self):
        if self.selection_type == self.Selection.SINGLE:
            return 1
        return self.max_select or 0


class Addon(models.Model):
    group = models.ForeignKey(AddonGroup, on_delete=models.CASCADE, related_name="addons")
    name = models.CharField(max_length=100)
    name_bn = models.CharField(max_length=100, blank=True)
    price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"), validators=POSITIVE)
    is_available = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False)
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "id"]

    def __str__(self):
        return self.name


class MenuItem(TenantModel, SoftDeleteModel):
    class Availability(models.TextChoices):
        AVAILABLE = "available", "Available"
        UNAVAILABLE = "unavailable", "Unavailable"
        SOLD_OUT = "sold_out", "Sold out"

    category = models.ForeignKey(Category, on_delete=models.PROTECT, related_name="items")
    name = models.CharField(max_length=150)
    name_bn = models.CharField("Bengali name", max_length=150, blank=True)
    slug = models.SlugField(max_length=90)
    description = models.TextField(blank=True)
    image = models.ImageField(upload_to=tenant_upload_path("menu"), blank=True, validators=IMAGE_VALIDATORS)
    price = models.DecimalField(max_digits=10, decimal_places=2, validators=POSITIVE)
    discounted_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, validators=POSITIVE)
    cost_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, validators=POSITIVE,
                                     help_text="Used for profit estimates when no recipe exists")
    prep_time_minutes = models.PositiveIntegerField(default=15)
    sku = models.CharField(max_length=40, blank=True, db_index=True)
    ingredients_text = models.CharField("Ingredients", max_length=500, blank=True)
    allergens = models.JSONField(default=list, blank=True)
    dietary_tags = models.JSONField(default=list, blank=True)
    calories = models.PositiveIntegerField(null=True, blank=True)
    is_featured = models.BooleanField(default=False)
    is_recommended = models.BooleanField(default=False)
    is_popular = models.BooleanField(default=False)
    availability = models.CharField(max_length=15, choices=Availability.choices, default=Availability.AVAILABLE,
                                    db_index=True)
    track_stock = models.BooleanField(default=False, help_text="Limit sales to stock quantity (portions)")
    stock_qty = models.IntegerField(null=True, blank=True)
    available_days = models.JSONField(default=list, blank=True, help_text="Weekdays 0=Mon..6=Sun; empty = every day")
    available_from = models.TimeField(null=True, blank=True)
    available_until = models.TimeField(null=True, blank=True)
    branches = models.ManyToManyField("tenants.Branch", blank=True, help_text="Empty = all branches")
    station = models.ForeignKey("kitchen.KitchenStation", null=True, blank=True, on_delete=models.SET_NULL)
    addon_groups = models.ManyToManyField(AddonGroup, blank=True, related_name="items")
    allow_special_instructions = models.BooleanField(default=True)
    sort_order = models.PositiveIntegerField(default=0)
    order_count = models.PositiveIntegerField(default=0, help_text="Denormalised popularity counter")

    objects = SoftDeleteManager()
    all_objects = TenantManager()

    class Meta:
        ordering = ["sort_order", "name"]
        constraints = [models.UniqueConstraint(fields=["restaurant", "slug"], name="uniq_menuitem_slug")]
        indexes = [models.Index(fields=["restaurant", "category", "availability"])]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = _unique_slug(MenuItem, self.restaurant_id, self.name, self.pk)
        super().save(*args, **kwargs)

    @property
    def effective_price(self):
        if self.discounted_price is not None and self.discounted_price < self.price:
            return self.discounted_price
        return self.price

    @property
    def has_discount(self):
        return self.discounted_price is not None and self.discounted_price < self.price

    def resolve_station(self):
        return self.station or (self.category.station if self.category_id else None)

    def availability_reason(self, branch=None, at=None):
        """Return None when orderable, otherwise a human readable reason."""
        if self.is_deleted:
            return "This item was removed from the menu."
        if self.availability == self.Availability.SOLD_OUT:
            return f"{self.name} is sold out."
        if self.availability == self.Availability.UNAVAILABLE:
            return f"{self.name} is currently unavailable."
        if not self.category.is_visible or self.category.is_deleted:
            return f"{self.name} is currently unavailable."
        if self.track_stock and (self.stock_qty or 0) <= 0:
            return f"{self.name} is sold out."
        if branch is not None:
            branch_ids = [b.pk for b in self.branches.all()]
            if branch_ids and branch.pk not in branch_ids:
                return f"{self.name} is not served at this branch."
        at = timezone.localtime(at or timezone.now())
        if self.available_days and at.weekday() not in [int(d) for d in self.available_days]:
            return f"{self.name} is not available today."
        if self.available_from and self.available_until:
            t = at.time()
            if self.available_from <= self.available_until:
                ok = self.available_from <= t <= self.available_until
            else:
                ok = t >= self.available_from or t <= self.available_until
            if not ok:
                return (f"{self.name} is available {self.available_from:%H:%M}–{self.available_until:%H:%M}.")
        return None

    def is_available_now(self, branch=None):
        return self.availability_reason(branch) is None


class MenuItemImage(models.Model):
    item = models.ForeignKey(MenuItem, on_delete=models.CASCADE, related_name="images")
    image = models.ImageField(upload_to=tenant_upload_path("menu"), validators=IMAGE_VALIDATORS)
    alt_text = models.CharField(max_length=150, blank=True)
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "id"]


class Variation(models.Model):
    """Portion/size variant. ``price`` is the full price of this variant."""

    item = models.ForeignKey(MenuItem, on_delete=models.CASCADE, related_name="variations")
    name = models.CharField(max_length=60)
    name_bn = models.CharField(max_length=60, blank=True)
    price = models.DecimalField(max_digits=10, decimal_places=2, validators=POSITIVE)
    is_default = models.BooleanField(default=False)
    is_available = models.BooleanField(default=True)
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "price"]

    def __str__(self):
        return f"{self.item.name} – {self.name}"

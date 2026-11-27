from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models

from apps.core.models import BranchModel, TenantModel

QTY = dict(max_digits=12, decimal_places=3)
POSITIVE = [MinValueValidator(Decimal("0"))]


class Supplier(TenantModel):
    name = models.CharField(max_length=120)
    contact_person = models.CharField(max_length=120, blank=True)
    phone = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    address = models.CharField(max_length=255, blank=True)
    payment_terms = models.CharField(max_length=120, blank=True)
    notes = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Ingredient(TenantModel):
    UNITS = [("kg", "kg"), ("g", "g"), ("l", "L"), ("ml", "ml"), ("pcs", "pcs"), ("pack", "Pack"), ("box", "Box")]

    name = models.CharField(max_length=120)
    sku = models.CharField(max_length=40, blank=True)
    unit = models.CharField(max_length=5, choices=UNITS, default="g")
    cost_per_unit = models.DecimalField(max_digits=12, decimal_places=4, default=Decimal("0"), validators=POSITIVE)
    min_stock = models.DecimalField(**QTY, default=Decimal("0"), validators=POSITIVE)
    max_stock = models.DecimalField(**QTY, default=Decimal("0"), validators=POSITIVE)
    supplier = models.ForeignKey(Supplier, null=True, blank=True, on_delete=models.SET_NULL)
    storage = models.CharField(max_length=60, blank=True, help_text="e.g. Freezer, Dry store")
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["restaurant", "name"], name="uniq_ingredient_name")]

    def __str__(self):
        return f"{self.name} ({self.unit})"


class BranchStock(BranchModel):
    ingredient = models.ForeignKey(Ingredient, on_delete=models.CASCADE, related_name="stocks")
    quantity = models.DecimalField(**QTY, default=Decimal("0"))
    low_stock_alerted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["branch", "ingredient"], name="uniq_branch_stock")]

    @property
    def is_low(self):
        return self.quantity <= self.ingredient.min_stock

    @property
    def value(self):
        return (self.quantity * self.ingredient.cost_per_unit).quantize(Decimal("0.01"))


class StockBatch(BranchModel):
    ingredient = models.ForeignKey(Ingredient, on_delete=models.CASCADE, related_name="batches")
    batch_no = models.CharField(max_length=40, blank=True)
    quantity = models.DecimalField(**QTY)
    remaining = models.DecimalField(**QTY)
    expiry_date = models.DateField(null=True, blank=True, db_index=True)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["expiry_date", "received_at"]


class StockTransaction(BranchModel):
    class Kind(models.TextChoices):
        STOCK_IN = "in", "Stock in"
        STOCK_OUT = "out", "Stock out"
        ADJUSTMENT = "adjust", "Adjustment"
        PURCHASE = "purchase", "Purchase received"
        RECIPE = "recipe", "Recipe deduction"
        RETURN = "return", "Returned (order cancelled)"
        WASTE = "waste", "Waste"
        TRANSFER = "transfer", "Transfer"

    ingredient = models.ForeignKey(Ingredient, on_delete=models.CASCADE, related_name="transactions")
    kind = models.CharField(max_length=10, choices=Kind.choices, db_index=True)
    quantity = models.DecimalField(**QTY, help_text="Signed: positive = in, negative = out")
    balance_after = models.DecimalField(**QTY)
    unit_cost = models.DecimalField(max_digits=12, decimal_places=4, default=Decimal("0"))
    order_item = models.ForeignKey("ordering.OrderItem", null=True, blank=True, on_delete=models.SET_NULL)
    purchase_order = models.ForeignKey("inventory.PurchaseOrder", null=True, blank=True, on_delete=models.SET_NULL)
    note = models.CharField(max_length=255, blank=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["restaurant", "branch", "kind", "created_at"])]

    @property
    def value(self):
        return (abs(self.quantity) * self.unit_cost).quantize(Decimal("0.01"))


class RecipeLine(models.Model):
    """Ingredient usage per 1 unit of a menu item (optionally per variation)."""

    menu_item = models.ForeignKey("menu.MenuItem", on_delete=models.CASCADE, related_name="recipe_lines")
    variation = models.ForeignKey("menu.Variation", null=True, blank=True, on_delete=models.CASCADE,
                                  help_text="Empty = applies to every variation")
    ingredient = models.ForeignKey(Ingredient, on_delete=models.PROTECT, related_name="recipe_lines")
    quantity = models.DecimalField(**QTY, validators=[MinValueValidator(Decimal("0.001"))])

    class Meta:
        ordering = ["id"]


class PurchaseOrder(BranchModel):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ORDERED = "ordered", "Ordered"
        PARTIAL = "partial", "Partially received"
        RECEIVED = "received", "Received"
        CANCELLED = "cancelled", "Cancelled"

    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="purchase_orders")
    number = models.CharField(max_length=20)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT, db_index=True)
    expected_date = models.DateField(null=True, blank=True)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    paid_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    notes = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["restaurant", "number"], name="uniq_po_number")]

    def __str__(self):
        return self.number

    @property
    def due(self):
        return self.total - self.paid_amount


class PurchaseOrderItem(models.Model):
    purchase_order = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name="items")
    ingredient = models.ForeignKey(Ingredient, on_delete=models.PROTECT)
    quantity = models.DecimalField(**QTY, validators=[MinValueValidator(Decimal("0.001"))])
    received_quantity = models.DecimalField(**QTY, default=Decimal("0"))
    unit_cost = models.DecimalField(max_digits=12, decimal_places=4, validators=POSITIVE)

    @property
    def line_total(self):
        return (self.quantity * self.unit_cost).quantize(Decimal("0.01"))

    @property
    def outstanding(self):
        return max(Decimal("0"), self.quantity - self.received_quantity)


class SupplierPayment(TenantModel):
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="payments")
    purchase_order = models.ForeignKey(PurchaseOrder, null=True, blank=True, on_delete=models.SET_NULL,
                                       related_name="payments")
    amount = models.DecimalField(max_digits=12, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])
    method = models.CharField(max_length=20, default="cash")
    reference = models.CharField(max_length=100, blank=True)
    paid_at = models.DateField()
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ["-paid_at", "-id"]

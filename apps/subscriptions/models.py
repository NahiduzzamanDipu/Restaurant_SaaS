from decimal import Decimal

from django.db import models
from django.utils import timezone

from apps.core.models import TimeStampedModel

FEATURES = [
    ("qr_ordering", "QR ordering"),
    ("kds", "Kitchen display"),
    ("pos", "POS"),
    ("inventory", "Inventory & recipes"),
    ("purchasing", "Suppliers & purchasing"),
    ("analytics", "Analytics"),
    ("advanced_reports", "Advanced reports & exports"),
    ("reservations", "Reservations"),
    ("loyalty", "Loyalty & rewards"),
    ("promotions", "Promotions & coupons"),
    ("delivery", "Takeaway & delivery"),
    ("api", "API & webhooks"),
    ("sms", "SMS notifications"),
    ("custom_domain", "Custom domain"),
    ("multi_branch", "Multiple branches"),
]


class Plan(TimeStampedModel):
    name = models.CharField(max_length=60)
    slug = models.SlugField(unique=True)
    description = models.CharField(max_length=255, blank=True)
    monthly_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    annual_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    currency = models.CharField(max_length=3, default="BDT")
    trial_days = models.PositiveIntegerField(default=14)
    branch_limit = models.PositiveIntegerField(default=1)
    staff_limit = models.PositiveIntegerField(default=5)
    table_limit = models.PositiveIntegerField(default=20)
    menu_item_limit = models.PositiveIntegerField(default=100)
    monthly_order_limit = models.PositiveIntegerField(default=0, help_text="0 = unlimited")
    storage_mb = models.PositiveIntegerField(default=500)
    support_level = models.CharField(max_length=40, default="Email")
    features = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    is_public = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False, help_text="Plan assigned to new registrations")
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "monthly_price"]

    def __str__(self):
        return self.name

    def has_feature(self, code):
        return code in (self.features or [])

    @property
    def feature_labels(self):
        labels = dict(FEATURES)
        return [labels.get(f, f) for f in self.features or []]


class Subscription(TimeStampedModel):
    class Status(models.TextChoices):
        TRIAL = "trial", "Trial"
        ACTIVE = "active", "Active"
        PAST_DUE = "past_due", "Past due (grace)"
        EXPIRED = "expired", "Expired"
        CANCELLED = "cancelled", "Cancelled"

    class Cycle(models.TextChoices):
        MONTHLY = "monthly", "Monthly"
        ANNUAL = "annual", "Annual"

    restaurant = models.OneToOneField("tenants.Restaurant", on_delete=models.CASCADE, related_name="subscription")
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name="subscriptions")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.TRIAL, db_index=True)
    billing_cycle = models.CharField(max_length=10, choices=Cycle.choices, default=Cycle.MONTHLY)
    started_at = models.DateTimeField(default=timezone.now)
    trial_ends_at = models.DateTimeField(null=True, blank=True)
    current_period_start = models.DateTimeField(null=True, blank=True)
    current_period_end = models.DateTimeField(null=True, blank=True, db_index=True)
    grace_period_days = models.PositiveIntegerField(default=7)
    cancel_at_period_end = models.BooleanField(default=False)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    pending_plan = models.ForeignKey(Plan, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    custom_limits = models.JSONField(default=dict, blank=True, help_text="Enterprise overrides, e.g. branch_limit")

    def __str__(self):
        return f"{self.restaurant} – {self.plan} ({self.status})"

    @property
    def is_usable(self):
        return self.status in (self.Status.TRIAL, self.Status.ACTIVE, self.Status.PAST_DUE)

    @property
    def days_left(self):
        end = self.trial_ends_at if self.status == self.Status.TRIAL else self.current_period_end
        if not end:
            return None
        return max(0, (end - timezone.now()).days)

    def limit(self, name):
        if name in (self.custom_limits or {}):
            return int(self.custom_limits[name])
        return getattr(self.plan, name)


class SubscriptionInvoice(TimeStampedModel):
    class Status(models.TextChoices):
        DUE = "due", "Due"
        PENDING_VERIFICATION = "pending", "Pending verification"
        PAID = "paid", "Paid"
        VOID = "void", "Void"

    METHODS = [("bank", "Bank transfer"), ("bkash", "bKash"), ("nagad", "Nagad"), ("rocket", "Rocket"),
               ("card", "Card"), ("online", "Online gateway"), ("manual", "Manual / waived")]

    restaurant = models.ForeignKey("tenants.Restaurant", on_delete=models.CASCADE, related_name="saas_invoices")
    subscription = models.ForeignKey(Subscription, on_delete=models.CASCADE, related_name="invoices")
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT)
    number = models.CharField(max_length=30, unique=True)
    billing_cycle = models.CharField(max_length=10, choices=Subscription.Cycle.choices)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default="BDT")
    period_start = models.DateTimeField()
    period_end = models.DateTimeField()
    due_date = models.DateTimeField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DUE, db_index=True)
    payment_method = models.CharField(max_length=20, choices=METHODS, blank=True)
    transaction_id = models.CharField(max_length=100, null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    verified_by = models.ForeignKey("accounts.User", null=True, blank=True, on_delete=models.SET_NULL)
    notes = models.CharField(max_length=255, blank=True)

    def save(self, *args, **kwargs):
        self.transaction_id = (self.transaction_id or "").strip() or None  # NULLs never collide
        super().save(*args, **kwargs)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["payment_method", "transaction_id"], name="uniq_saas_txn")
        ]

    def __str__(self):
        return self.number

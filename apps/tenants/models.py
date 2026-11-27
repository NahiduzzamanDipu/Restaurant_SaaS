from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.urls import reverse
from django.utils.text import slugify

from apps.core.models import TimeStampedModel
from apps.core.validators import IMAGE_VALIDATORS, tenant_upload_path

PERCENT = [MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))]


class Restaurant(TimeStampedModel):
    """The tenant."""

    class Status(models.TextChoices):
        ONBOARDING = "onboarding", "Onboarding"
        ACTIVE = "active", "Active"
        SUSPENDED = "suspended", "Suspended"
        CLOSED = "closed", "Closed"

    class ServiceMode(models.TextChoices):
        QR_ONLY = "qr", "QR only"
        WAITER_ONLY = "waiter", "Waiter only"
        HYBRID = "hybrid", "Hybrid"

    TYPE_CHOICES = [
        ("restaurant", "Restaurant"), ("cafe", "Cafe"), ("fast_food", "Fast food"), ("fine_dining", "Fine dining"),
        ("bakery", "Bakery"), ("food_court", "Food court"), ("cloud_kitchen", "Cloud kitchen"), ("bar", "Bar & grill"),
    ]
    THEMES = [("warm", "Warm"), ("classic", "Classic"), ("minimal", "Minimal")]

    name = models.CharField(max_length=150)
    slug = models.SlugField(max_length=80, unique=True)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="owned_restaurants")
    restaurant_type = models.CharField(max_length=30, choices=TYPE_CHOICES, default="restaurant")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ONBOARDING, db_index=True)
    service_mode = models.CharField(max_length=10, choices=ServiceMode.choices, default=ServiceMode.HYBRID)
    tagline = models.CharField(max_length=200, blank=True)
    description = models.TextField(blank=True)
    logo = models.ImageField(upload_to=tenant_upload_path("brand"), blank=True, validators=IMAGE_VALIDATORS)
    cover_image = models.ImageField(upload_to=tenant_upload_path("brand"), blank=True, validators=IMAGE_VALIDATORS)
    brand_color = models.CharField(max_length=7, default="#1F7A4D")
    accent_color = models.CharField(max_length=7, default="#E8743B")
    website_theme = models.CharField(max_length=20, choices=THEMES, default="warm")
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    address = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=80, blank=True)
    country = models.CharField(max_length=60, default="Bangladesh")
    currency = models.CharField(max_length=3, default="BDT")
    currency_symbol = models.CharField(max_length=4, default="৳")
    timezone = models.CharField(max_length=50, default="Asia/Dhaka")
    social_links = models.JSONField(default=dict, blank=True)
    gallery = models.JSONField(default=list, blank=True)
    custom_domain = models.CharField(max_length=120, blank=True, db_index=True)
    is_published = models.BooleanField(default=True)
    onboarding_completed = models.JSONField(default=list, blank=True)
    onboarding_done = models.BooleanField(default=False)
    suspended_reason = models.CharField(max_length=255, blank=True)

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.name)[:60] or "restaurant"
            slug, i = base, 2
            while Restaurant.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug, i = f"{base}-{i}", i + 1
            self.slug = slug
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        return reverse("storefront:home", args=[self.slug])

    @property
    def is_operational(self):
        return self.status in (self.Status.ACTIVE, self.Status.ONBOARDING)


class RestaurantSettings(TimeStampedModel):
    """Financial + operational configuration. Nothing here is hardcoded in code."""

    PAYMENT_METHODS = [
        ("cash", "Cash"), ("card", "Card"), ("bkash", "bKash"), ("nagad", "Nagad"), ("rocket", "Rocket"),
        ("bank", "Bank transfer"), ("online", "Online gateway"), ("other", "Other"),
    ]

    restaurant = models.OneToOneField(Restaurant, on_delete=models.CASCADE, related_name="settings")
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0"), validators=PERCENT)
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0"), validators=PERCENT)
    service_charge_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0"), validators=PERCENT)
    service_charge_dine_in_only = models.BooleanField(default=True)
    tax_inclusive = models.BooleanField(default=False, help_text="Menu prices already include VAT/tax")
    auto_accept_qr_orders = models.BooleanField(default=False)
    allow_edit_accepted_items = models.BooleanField(default=True)
    require_approval_for_paid_edits = models.BooleanField(default=True)
    allow_customer_cancel = models.BooleanField(default=True)
    enabled_payment_methods = models.JSONField(default=list, blank=True)
    order_number_prefix = models.CharField(max_length=6, blank=True)
    receipt_width = models.CharField(max_length=4, choices=[("58", "58mm"), ("80", "80mm")], default="80")
    receipt_header = models.CharField(max_length=255, blank=True)
    receipt_footer = models.CharField(max_length=255, default="Thank you! Please visit again.")
    show_logo_on_receipt = models.BooleanField(default=True)
    loyalty_enabled = models.BooleanField(default=True)
    loyalty_points_per_100 = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal("1"))
    loyalty_point_value = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal("1"))
    loyalty_min_redeem = models.PositiveIntegerField(default=50)
    service_request_cooldown_seconds = models.PositiveIntegerField(default=60)
    kitchen_overdue_minutes = models.PositiveIntegerField(default=20)
    reservation_slot_minutes = models.PositiveIntegerField(default=90)
    reservation_deposit = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    delivery_enabled = models.BooleanField(default=False)
    takeaway_enabled = models.BooleanField(default=True)
    delivery_base_fee = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    delivery_fee_per_km = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    min_delivery_order = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    sms_notifications_enabled = models.BooleanField(default=False)

    def __str__(self):
        return f"Settings for {self.restaurant}"

    @property
    def payment_methods(self):
        enabled = self.enabled_payment_methods or ["cash", "card"]
        labels = dict(self.PAYMENT_METHODS)
        return [(m, labels.get(m, m)) for m in enabled if m in labels]


class Branch(TimeStampedModel):
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name="branches")
    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=80)
    code = models.CharField(max_length=10, blank=True)
    address = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=80, blank=True)
    phone = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    is_main = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    accepts_orders = models.BooleanField(default=True)
    delivery_radius_km = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("5"))

    class Meta:
        ordering = ["-is_main", "name"]
        constraints = [models.UniqueConstraint(fields=["restaurant", "slug"], name="uniq_branch_slug")]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.name)[:60] or "branch"
            slug, i = base, 2
            while Branch.objects.filter(restaurant_id=self.restaurant_id, slug=slug).exclude(pk=self.pk).exists():
                slug, i = f"{base}-{i}", i + 1
            self.slug = slug
        super().save(*args, **kwargs)

    def is_open_at(self, dt):
        hours = {h.weekday: h for h in self.hours.all()}
        h = hours.get(dt.weekday())
        if not h:
            return True  # no hours configured = always open
        if h.is_closed:
            return False
        t = dt.time()
        if h.opens_at <= h.closes_at:
            return h.opens_at <= t <= h.closes_at
        return t >= h.opens_at or t <= h.closes_at  # past midnight


class BusinessHours(models.Model):
    WEEKDAYS = [(0, "Monday"), (1, "Tuesday"), (2, "Wednesday"), (3, "Thursday"), (4, "Friday"), (5, "Saturday"),
                (6, "Sunday")]
    branch = models.ForeignKey(Branch, on_delete=models.CASCADE, related_name="hours")
    weekday = models.PositiveSmallIntegerField(choices=WEEKDAYS)
    opens_at = models.TimeField()
    closes_at = models.TimeField()
    is_closed = models.BooleanField(default=False)

    class Meta:
        ordering = ["weekday"]
        constraints = [models.UniqueConstraint(fields=["branch", "weekday"], name="uniq_branch_weekday")]

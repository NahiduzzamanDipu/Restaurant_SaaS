from decimal import Decimal

from django.db import models
from django.utils import timezone

from apps.core.models import TenantModel
from apps.core.validators import IMAGE_VALIDATORS, tenant_upload_path


class Coupon(TenantModel):
    class Kind(models.TextChoices):
        PERCENT = "percent", "Percentage"
        FIXED = "fixed", "Fixed amount"

    code = models.CharField(max_length=30)
    description = models.CharField(max_length=200, blank=True)
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.PERCENT)
    value = models.DecimalField(max_digits=10, decimal_places=2)
    min_order_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    max_discount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    starts_at = models.DateTimeField(null=True, blank=True)
    ends_at = models.DateTimeField(null=True, blank=True)
    usage_limit = models.PositiveIntegerField(default=0, help_text="0 = unlimited")
    used_count = models.PositiveIntegerField(default=0)
    per_customer_limit = models.PositiveIntegerField(default=0, help_text="0 = unlimited")
    branches = models.ManyToManyField("tenants.Branch", blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["restaurant", "code"], name="uniq_coupon_code")]

    def __str__(self):
        return self.code

    def save(self, *args, **kwargs):
        self.code = (self.code or "").strip().upper()
        super().save(*args, **kwargs)


class Promotion(TenantModel):
    class Kind(models.TextChoices):
        PERCENT = "percent", "Percentage off"
        FIXED = "fixed", "Fixed amount off per item"
        BOGO = "bogo", "Buy one get one"
        HAPPY_HOUR = "happy_hour", "Happy hour (percentage)"
        COMBO = "combo", "Combo price"

    name = models.CharField(max_length=120)
    description = models.CharField(max_length=255, blank=True)
    kind = models.CharField(max_length=15, choices=Kind.choices, default=Kind.PERCENT)
    value = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"),
                                help_text="Percent, amount, or combo price depending on type")
    items = models.ManyToManyField("menu.MenuItem", blank=True, related_name="promotions")
    categories = models.ManyToManyField("menu.Category", blank=True, related_name="promotions")
    branches = models.ManyToManyField("tenants.Branch", blank=True)
    days = models.JSONField(default=list, blank=True, help_text="Weekdays 0=Mon..6=Sun; empty = every day")
    start_time = models.TimeField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)
    starts_at = models.DateTimeField(null=True, blank=True)
    ends_at = models.DateTimeField(null=True, blank=True)
    banner_image = models.ImageField(upload_to=tenant_upload_path("promo"), blank=True, validators=IMAGE_VALIDATORS)
    show_banner = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    priority = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["-priority", "-created_at"]

    def __str__(self):
        return self.name

    def is_live(self, branch=None, at=None):
        if not self.is_active:
            return False
        at = timezone.localtime(at or timezone.now())
        if self.starts_at and at < self.starts_at:
            return False
        if self.ends_at and at > self.ends_at:
            return False
        if self.days and at.weekday() not in [int(d) for d in self.days]:
            return False
        if self.start_time and self.end_time:
            t = at.time()
            if self.start_time <= self.end_time:
                if not (self.start_time <= t <= self.end_time):
                    return False
            elif not (t >= self.start_time or t <= self.end_time):
                return False
        if branch is not None:
            ids = [b.pk for b in self.branches.all()]
            if ids and branch.pk not in ids:
                return False
        return True

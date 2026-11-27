from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from apps.core.models import TenantModel, TimeStampedModel

RATING = [MinValueValidator(1), MaxValueValidator(5)]


class Customer(TenantModel):
    class Tier(models.TextChoices):
        BRONZE = "bronze", "Bronze"
        SILVER = "silver", "Silver"
        GOLD = "gold", "Gold"
        PLATINUM = "platinum", "Platinum"

    phone = models.CharField(max_length=20)
    name = models.CharField(max_length=120, blank=True)
    email = models.EmailField(blank=True)
    birthday = models.DateField(null=True, blank=True)
    tier = models.CharField(max_length=10, choices=Tier.choices, default=Tier.BRONZE)
    is_vip = models.BooleanField(default=False)
    points_balance = models.IntegerField(default=0)
    lifetime_points = models.IntegerField(default=0)
    total_spent = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    visit_count = models.PositiveIntegerField(default=0)
    last_visit_at = models.DateTimeField(null=True, blank=True)
    referral_code = models.CharField(max_length=12, blank=True, db_index=True)
    referred_by = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL)
    marketing_opt_in = models.BooleanField(default=False)
    notes = models.CharField(max_length=255, blank=True)
    phone_verified = models.BooleanField(default=False)

    class Meta:
        ordering = ["-last_visit_at", "-created_at"]
        constraints = [models.UniqueConstraint(fields=["restaurant", "phone"], name="uniq_customer_phone")]

    def __str__(self):
        return self.name or self.phone


class CustomerOTP(TimeStampedModel):
    restaurant = models.ForeignKey("tenants.Restaurant", on_delete=models.CASCADE)
    phone = models.CharField(max_length=20, db_index=True)
    code_hash = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    consumed = models.BooleanField(default=False)


class CustomerAddress(TimeStampedModel):
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="addresses")
    label = models.CharField(max_length=40, default="Home")
    address = models.CharField(max_length=255)
    area = models.CharField(max_length=80, blank=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    is_default = models.BooleanField(default=False)


class FavoriteItem(TimeStampedModel):
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="favorites")
    item = models.ForeignKey("menu.MenuItem", on_delete=models.CASCADE)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["customer", "item"], name="uniq_fav")]


class LoyaltyTransaction(TenantModel):
    KINDS = [("earn", "Earned"), ("redeem", "Redeemed"), ("adjust", "Adjustment"), ("referral", "Referral"),
             ("birthday", "Birthday"), ("reversal", "Reversal")]
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="loyalty_transactions")
    order = models.ForeignKey("ordering.Order", null=True, blank=True, on_delete=models.SET_NULL)
    kind = models.CharField(max_length=10, choices=KINDS)
    points = models.IntegerField()
    balance_after = models.IntegerField()
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["order", "kind"], name="uniq_loyalty_order_kind"),
        ]


class Review(TenantModel):
    branch = models.ForeignKey("tenants.Branch", null=True, blank=True, on_delete=models.SET_NULL)
    order = models.OneToOneField("ordering.Order", null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="review")
    customer = models.ForeignKey(Customer, null=True, blank=True, on_delete=models.SET_NULL)
    name = models.CharField(max_length=80, blank=True)
    rating = models.PositiveSmallIntegerField(validators=RATING)
    food_rating = models.PositiveSmallIntegerField(null=True, blank=True, validators=RATING)
    service_rating = models.PositiveSmallIntegerField(null=True, blank=True, validators=RATING)
    cleanliness_rating = models.PositiveSmallIntegerField(null=True, blank=True, validators=RATING)
    speed_rating = models.PositiveSmallIntegerField(null=True, blank=True, validators=RATING)
    comment = models.TextField(blank=True, max_length=1000)
    is_anonymous = models.BooleanField(default=False)
    is_hidden = models.BooleanField(default=False)
    response = models.TextField(blank=True)
    responded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def display_name(self):
        if self.is_anonymous:
            return "Anonymous"
        return self.name or (self.customer.name if self.customer_id else "") or "Guest"

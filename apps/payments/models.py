from decimal import Decimal

from django.conf import settings
from django.db import models

from apps.core.models import BranchModel, TenantModel

METHOD_CHOICES = [
    ("cash", "Cash"), ("card", "Card"), ("bkash", "bKash"), ("nagad", "Nagad"), ("rocket", "Rocket"),
    ("bank", "Bank transfer"), ("online", "Online gateway"), ("loyalty", "Loyalty points"), ("other", "Other"),
]


class CashShift(BranchModel):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        CLOSED = "closed", "Closed"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="cash_shifts")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN, db_index=True)
    opened_at = models.DateTimeField(auto_now_add=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    opening_cash = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    cash_in = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"),
                                  help_text="Manual cash added (float top-ups)")
    cash_out = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"),
                                   help_text="Manual cash removed (payouts)")
    expected_cash = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    counted_cash = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    difference = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    notes = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-opened_at"]


class Payment(BranchModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending verification"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        VOID = "void", "Void"

    order = models.ForeignKey("ordering.Order", on_delete=models.PROTECT, related_name="payments")
    method = models.CharField(max_length=10, choices=METHOD_CHOICES)
    amount = models.DecimalField(max_digits=12, decimal_places=2, help_text="Amount applied to the order")
    tendered = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    change_given = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.COMPLETED, db_index=True)
    transaction_id = models.CharField(max_length=100, null=True, blank=True)
    idempotency_key = models.CharField(max_length=64, null=True, blank=True)
    split_group = models.CharField(max_length=40, blank=True, help_text="Groups payments of one split bill")
    split_items = models.JSONField(default=list, blank=True, help_text="Order item ids paid by this split")
    received_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    shift = models.ForeignKey(CashShift, null=True, blank=True, on_delete=models.SET_NULL, related_name="payments")
    verified = models.BooleanField(default=True)
    gateway_response = models.JSONField(default=dict, blank=True)
    failure_reason = models.CharField(max_length=255, blank=True)
    notes = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["restaurant", "idempotency_key"], name="uniq_payment_idempotency"),
            models.UniqueConstraint(fields=["restaurant", "method", "transaction_id"], name="uniq_payment_txn"),
        ]
        indexes = [models.Index(fields=["restaurant", "branch", "created_at"]),
                   models.Index(fields=["restaurant", "method", "status"])]

    def save(self, *args, **kwargs):
        self.transaction_id = (self.transaction_id or "").strip() or None
        super().save(*args, **kwargs)

    @property
    def refunded_total(self):
        return sum((r.amount for r in self.refunds.filter(status=Refund.Status.COMPLETED)), Decimal("0"))

    @property
    def refundable(self):
        return self.amount - self.refunded_total


class Refund(BranchModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending approval"
        COMPLETED = "completed", "Completed"
        REJECTED = "rejected", "Rejected"

    order = models.ForeignKey("ordering.Order", on_delete=models.PROTECT, related_name="refunds")
    payment = models.ForeignKey(Payment, on_delete=models.PROTECT, related_name="refunds")
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    method = models.CharField(max_length=10, choices=METHOD_CHOICES)
    reason = models.CharField(max_length=255)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")
    processed_at = models.DateTimeField(null=True, blank=True)
    transaction_id = models.CharField(max_length=100, blank=True)
    shift = models.ForeignKey(CashShift, null=True, blank=True, on_delete=models.SET_NULL, related_name="refunds")

    class Meta:
        ordering = ["-created_at"]


class FinancialAdjustment(TenantModel):
    """Every change to what a customer owes after payment is recorded here – never silent."""

    class Kind(models.TextChoices):
        EDIT_INCREASE = "edit_increase", "Additional charge after edit"
        EDIT_DECREASE = "edit_decrease", "Credit after edit"
        DISCOUNT = "discount", "Manual discount"
        WRITE_OFF = "write_off", "Write-off"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending approval"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        SETTLED = "settled", "Settled"

    order = models.ForeignKey("ordering.Order", on_delete=models.CASCADE, related_name="adjustments")
    kind = models.CharField(max_length=15, choices=Kind.choices)
    amount = models.DecimalField(max_digits=12, decimal_places=2, help_text="Positive = customer owes more")
    reason = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

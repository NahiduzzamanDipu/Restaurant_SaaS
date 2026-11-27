from datetime import datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.core.models import BranchModel
from apps.core.utils import short_code


def new_reservation_code():
    return short_code(8)


class Reservation(BranchModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        CONFIRMED = "confirmed", "Confirmed"
        SEATED = "seated", "Seated"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"
        REJECTED = "rejected", "Rejected"
        NO_SHOW = "no_show", "No-show"

    BLOCKING = [Status.PENDING, Status.CONFIRMED, Status.SEATED]

    code = models.CharField(max_length=12, unique=True, default=new_reservation_code)
    table = models.ForeignKey("tables.Table", null=True, blank=True, on_delete=models.SET_NULL,
                              related_name="reservations")
    customer = models.ForeignKey("customers.Customer", null=True, blank=True, on_delete=models.SET_NULL)
    name = models.CharField(max_length=120)
    phone = models.CharField(max_length=20)
    email = models.EmailField(blank=True)
    party_size = models.PositiveSmallIntegerField()
    date = models.DateField(db_index=True)
    time = models.TimeField()
    duration_minutes = models.PositiveIntegerField(default=90)
    starts_at = models.DateTimeField(db_index=True)
    ends_at = models.DateTimeField(db_index=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)
    special_request = models.CharField(max_length=500, blank=True)
    preferred_section = models.CharField(max_length=60, blank=True)
    deposit_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    deposit_paid = models.BooleanField(default=False)
    deposit_reference = models.CharField(max_length=100, blank=True)
    source = models.CharField(max_length=20, default="website")
    reminder_sent_at = models.DateTimeField(null=True, blank=True)
    handled_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    internal_note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["date", "time"]
        indexes = [models.Index(fields=["branch", "date", "status"])]

    def __str__(self):
        return f"{self.name} · {self.date} {self.time:%H:%M} · {self.party_size}p"

    def compute_window(self):
        tz = timezone.get_current_timezone()
        start = timezone.make_aware(datetime.combine(self.date, self.time), tz)
        self.starts_at = start
        self.ends_at = start + timedelta(minutes=self.duration_minutes)

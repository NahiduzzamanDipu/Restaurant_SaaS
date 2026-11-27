from django.conf import settings
from django.db import models
from django.urls import reverse
from django.utils import timezone

from apps.core.models import BranchModel
from apps.core.utils import secure_token


def new_qr_token():
    return secure_token(24)


class Floor(BranchModel):
    name = models.CharField(max_length=60)
    sort_order = models.PositiveIntegerField(default=0)
    width = models.PositiveIntegerField(default=1000)
    height = models.PositiveIntegerField(default=700)

    class Meta:
        ordering = ["sort_order", "name"]

    def __str__(self):
        return self.name


class Section(BranchModel):
    KINDS = [
        ("indoor", "Indoor"), ("outdoor", "Outdoor"), ("vip", "VIP"), ("rooftop", "Rooftop"),
        ("family", "Family Zone"), ("private", "Private Dining"), ("bar", "Bar"), ("other", "Other"),
    ]
    floor = models.ForeignKey(Floor, null=True, blank=True, on_delete=models.SET_NULL, related_name="sections")
    name = models.CharField(max_length=60)
    kind = models.CharField(max_length=20, choices=KINDS, default="indoor")
    color = models.CharField(max_length=7, default="#F4EFE6")

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Table(BranchModel):
    class Status(models.TextChoices):
        AVAILABLE = "available", "Available"
        OCCUPIED = "occupied", "Occupied"
        ORDERING = "ordering", "Ordering"
        PREPARING = "preparing", "Preparing"
        READY = "ready", "Food ready"
        AWAITING_PAYMENT = "awaiting_payment", "Awaiting payment"
        RESERVED = "reserved", "Reserved"
        CLEANING = "cleaning", "Cleaning"
        OUT_OF_SERVICE = "out_of_service", "Out of service"

    SHAPES = [("square", "Square"), ("round", "Round"), ("rect", "Rectangle")]

    floor = models.ForeignKey(Floor, null=True, blank=True, on_delete=models.SET_NULL, related_name="tables")
    section = models.ForeignKey(Section, null=True, blank=True, on_delete=models.SET_NULL, related_name="tables")
    number = models.CharField(max_length=10)
    name = models.CharField(max_length=60, blank=True)
    capacity = models.PositiveSmallIntegerField(default=4)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.AVAILABLE, db_index=True)
    is_active = models.BooleanField(default=True)
    shape = models.CharField(max_length=10, choices=SHAPES, default="square")
    pos_x = models.IntegerField(default=40)
    pos_y = models.IntegerField(default=40)
    width = models.PositiveIntegerField(default=90)
    height = models.PositiveIntegerField(default=90)
    rotation = models.IntegerField(default=0)
    qr_token = models.CharField(max_length=64, unique=True, default=new_qr_token)
    qr_enabled = models.BooleanField(default=True)
    qr_generated_at = models.DateTimeField(default=timezone.now)
    qr_scan_count = models.PositiveIntegerField(default=0)
    assigned_waiter = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                        related_name="assigned_tables")

    class Meta:
        ordering = ["branch", "number"]
        constraints = [models.UniqueConstraint(fields=["branch", "number"], name="uniq_table_number_branch")]

    def __str__(self):
        return f"Table {self.number}"

    @property
    def label(self):
        return self.name or f"Table {self.number}"

    def qr_url(self):
        return settings.PUBLIC_BASE_URL.rstrip("/") + reverse("storefront:qr_entry", args=[self.qr_token])

    def regenerate_qr(self):
        self.qr_token = new_qr_token()
        self.qr_generated_at = timezone.now()
        self.save(update_fields=["qr_token", "qr_generated_at"])

    @property
    def active_session(self):
        return self.sessions.filter(status=TableSession.Status.OPEN).order_by("-opened_at").first()


class QRScan(models.Model):
    table = models.ForeignKey(Table, on_delete=models.CASCADE, related_name="scans")
    ip_hash = models.CharField(max_length=64)
    user_agent = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)


class TableSession(BranchModel):
    """A sitting at a table. Multiple orders and devices share one session."""

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        CLOSED = "closed", "Closed"

    table = models.ForeignKey(Table, on_delete=models.CASCADE, related_name="sessions")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN, db_index=True)
    token = models.CharField(max_length=64, unique=True, default=new_qr_token)
    opened_at = models.DateTimeField(default=timezone.now)
    closed_at = models.DateTimeField(null=True, blank=True)
    opened_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                  related_name="+")
    closed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                  related_name="+")
    waiter = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="+")
    guest_count = models.PositiveSmallIntegerField(default=0)
    customer = models.ForeignKey("customers.Customer", null=True, blank=True, on_delete=models.SET_NULL)
    bill_requested_at = models.DateTimeField(null=True, blank=True)
    merged_into = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL)
    notes = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-opened_at"]
        indexes = [models.Index(fields=["table", "status"])]

    def __str__(self):
        return f"Session {self.pk} @ {self.table}"


class ServiceRequest(BranchModel):
    class Kind(models.TextChoices):
        CALL_WAITER = "call_waiter", "Call waiter"
        WATER = "water", "Water"
        EXTRA_PLATE = "plate", "Extra plate"
        CUTLERY = "cutlery", "Cutlery"
        NAPKIN = "napkin", "Napkin"
        BILL = "bill", "Request bill"
        ASSISTANCE = "assistance", "Assistance"
        OTHER = "other", "Other"

    class Status(models.TextChoices):
        REQUESTED = "requested", "Requested"
        ACCEPTED = "accepted", "Accepted"
        IN_PROGRESS = "in_progress", "In progress"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"

    table = models.ForeignKey(Table, on_delete=models.CASCADE, related_name="service_requests")
    session = models.ForeignKey(TableSession, null=True, blank=True, on_delete=models.SET_NULL)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    note = models.CharField(max_length=200, blank=True)
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.REQUESTED, db_index=True)
    handled_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    handled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def is_open(self):
        return self.status in (self.Status.REQUESTED, self.Status.ACCEPTED, self.Status.IN_PROGRESS)

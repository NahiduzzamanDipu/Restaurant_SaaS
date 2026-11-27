from django.conf import settings
from django.db import models

from apps.core.models import TimeStampedModel

EVENTS = [
    ("order_placed", "Order placed"), ("order_confirmed", "Order confirmed"), ("order_rejected", "Order rejected"),
    ("order_preparing", "Preparing"), ("order_ready", "Ready"), ("order_served", "Served"),
    ("order_cancelled", "Order cancelled"), ("bill_requested", "Bill requested"),
    ("payment_received", "Payment received"), ("refund_processed", "Refund"),
    ("reservation_received", "Reservation received"), ("reservation_confirmed", "Reservation confirmed"),
    ("reservation_reminder", "Reservation reminder"), ("reservation_cancelled", "Reservation cancelled"),
    ("loyalty_reward", "Loyalty reward"), ("subscription", "SaaS subscription"), ("low_stock", "Low stock"),
    ("expiry_alert", "Ingredient expiry"), ("kitchen_delay", "Kitchen delay"),
    ("service_request", "Customer assistance"), ("change_request", "Order change request"),
    ("otp", "OTP code"), ("staff_invite", "Staff invitation"),
]
CHANNELS = [("sms", "SMS"), ("email", "Email"), ("in_app", "In-app"), ("push", "Push (future)"),
            ("whatsapp", "WhatsApp (future)")]


class NotificationTemplate(TimeStampedModel):
    """Message template. restaurant=NULL rows are platform defaults; a tenant row overrides."""

    restaurant = models.ForeignKey("tenants.Restaurant", null=True, blank=True, on_delete=models.CASCADE)
    event = models.CharField(max_length=30, choices=EVENTS)
    channel = models.CharField(max_length=10, choices=CHANNELS)
    subject = models.CharField(max_length=200, blank=True)
    body = models.TextField(help_text="Django template syntax, e.g. {{ order.number }}")
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["restaurant", "event", "channel"], name="uniq_tpl")]

    def __str__(self):
        return f"{self.event}/{self.channel}"


class Notification(TimeStampedModel):
    """In-app notification for staff (shown in the notification centre)."""

    LEVELS = [("info", "Info"), ("success", "Success"), ("warning", "Warning"), ("danger", "Urgent")]

    restaurant = models.ForeignKey("tenants.Restaurant", on_delete=models.CASCADE, related_name="notifications")
    branch = models.ForeignKey("tenants.Branch", null=True, blank=True, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE,
                             help_text="Empty = visible to all staff with the permission")
    required_perm = models.CharField(max_length=40, blank=True)
    event = models.CharField(max_length=30, choices=EVENTS)
    title = models.CharField(max_length=150)
    body = models.CharField(max_length=500, blank=True)
    level = models.CharField(max_length=10, choices=LEVELS, default="info")
    link = models.CharField(max_length=255, blank=True)
    read_by = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="read_notifications")

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["restaurant", "branch", "created_at"])]


class NotificationLog(TimeStampedModel):
    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        SKIPPED = "skipped", "Skipped"

    restaurant = models.ForeignKey("tenants.Restaurant", null=True, blank=True, on_delete=models.CASCADE)
    event = models.CharField(max_length=30, choices=EVENTS)
    channel = models.CharField(max_length=10, choices=CHANNELS)
    recipient = models.CharField(max_length=200)
    subject = models.CharField(max_length=200, blank=True)
    body = models.TextField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED, db_index=True)
    provider = models.CharField(max_length=30, blank=True)
    provider_response = models.TextField(blank=True)
    error = models.CharField(max_length=500, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    dedup_key = models.CharField(max_length=150, null=True, blank=True, unique=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

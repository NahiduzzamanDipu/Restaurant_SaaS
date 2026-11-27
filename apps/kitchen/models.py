from django.db import models

from apps.core.models import TenantModel


class KitchenStation(TenantModel):
    branch = models.ForeignKey("tenants.Branch", null=True, blank=True, on_delete=models.CASCADE,
                               help_text="Empty = station exists in every branch")
    name = models.CharField(max_length=60)
    code = models.SlugField(max_length=30)
    color = models.CharField(max_length=7, default="#1F7A4D")
    is_default = models.BooleanField(default=False, help_text="Receives items without an explicit station")
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveIntegerField(default=0)
    printer_name = models.CharField(max_length=80, blank=True)

    class Meta:
        ordering = ["sort_order", "name"]
        constraints = [models.UniqueConstraint(fields=["restaurant", "code"], name="uniq_station_code")]

    def __str__(self):
        return self.name


class KitchenTicket(TenantModel):
    """One ticket per order per station. Items reference the ticket."""

    class Status(models.TextChoices):
        NEW = "new", "New"
        IN_PROGRESS = "in_progress", "In progress"
        READY = "ready", "Ready"
        DONE = "done", "Done"
        CANCELLED = "cancelled", "Cancelled"

    branch = models.ForeignKey("tenants.Branch", on_delete=models.CASCADE)
    order = models.ForeignKey("ordering.Order", on_delete=models.CASCADE, related_name="tickets")
    station = models.ForeignKey(KitchenStation, null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="tickets")
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.NEW, db_index=True)
    version = models.PositiveIntegerField(default=1, help_text="Incremented on every modification")
    modified_flag = models.BooleanField(default=False, help_text="Shows a modification alert on KDS")
    printed_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    ready_at = models.DateTimeField(null=True, blank=True)
    clarification = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [models.UniqueConstraint(fields=["order", "station"], name="uniq_ticket_order_station")]
        indexes = [models.Index(fields=["branch", "status"])]

    def __str__(self):
        return f"Ticket {self.order.number} / {self.station or 'Kitchen'}"

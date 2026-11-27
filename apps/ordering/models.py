from decimal import Decimal

from django.conf import settings
from django.db import models

from apps.core.models import BranchModel, TimeStampedModel
from apps.core.utils import secure_token


def new_access_token():
    return secure_token(24)


class OrderStatus(models.TextChoices):
    SUBMITTED = "submitted", "Submitted"
    PENDING = "pending", "Pending confirmation"
    CONFIRMED = "confirmed", "Confirmed"
    ACCEPTED = "accepted", "Accepted"
    PREPARING = "preparing", "Preparing"
    PARTIALLY_READY = "partially_ready", "Partially ready"
    READY = "ready", "Ready"
    SERVED = "served", "Served"
    COMPLETED = "completed", "Completed"
    CANCELLED = "cancelled", "Cancelled"
    REJECTED = "rejected", "Rejected"
    REFUND_PENDING = "refund_pending", "Refund pending"
    REFUNDED = "refunded", "Refunded"


ACTIVE_ORDER_STATUSES = [
    OrderStatus.SUBMITTED, OrderStatus.PENDING, OrderStatus.CONFIRMED, OrderStatus.ACCEPTED, OrderStatus.PREPARING,
    OrderStatus.PARTIALLY_READY, OrderStatus.READY, OrderStatus.SERVED,
]
CLOSED_ORDER_STATUSES = [OrderStatus.COMPLETED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.REFUNDED]


class ItemStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    ACCEPTED = "accepted", "Accepted"
    PREPARING = "preparing", "Preparing"
    READY = "ready", "Ready"
    SERVED = "served", "Served"
    CANCELLED = "cancelled", "Cancelled"
    REJECTED = "rejected", "Rejected"


LIVE_ITEM_STATUSES = [ItemStatus.PENDING, ItemStatus.ACCEPTED, ItemStatus.PREPARING, ItemStatus.READY,
                      ItemStatus.SERVED]


class Order(BranchModel):
    class Source(models.TextChoices):
        QR = "qr", "QR table order"
        WAITER = "waiter", "Waiter order"
        POS = "pos", "POS order"
        ONLINE = "online", "Online order"
        PHONE = "phone", "Phone order"
        API = "api", "API"

    class Type(models.TextChoices):
        DINE_IN = "dine_in", "Dine-in"
        TAKEAWAY = "takeaway", "Takeaway"
        PICKUP = "pickup", "Pickup"
        DELIVERY = "delivery", "Delivery"

    class PaymentStatus(models.TextChoices):
        UNPAID = "unpaid", "Unpaid"
        PARTIAL = "partial", "Partially paid"
        PAID = "paid", "Paid"
        OVERPAID = "overpaid", "Overpaid (refund due)"
        REFUNDED = "refunded", "Refunded"

    class Priority(models.TextChoices):
        NORMAL = "normal", "Normal"
        HIGH = "high", "High"
        RUSH = "rush", "Rush"

    class DeliveryStatus(models.TextChoices):
        NONE = "", "—"
        PENDING = "pending", "Awaiting dispatch"
        ASSIGNED = "assigned", "Driver assigned"
        OUT = "out", "Out for delivery"
        DELIVERED = "delivered", "Delivered"
        FAILED = "failed", "Failed"

    number = models.CharField(max_length=20, db_index=True)
    seq = models.PositiveIntegerField(default=0)
    business_date = models.DateField(db_index=True)
    table = models.ForeignKey("tables.Table", null=True, blank=True, on_delete=models.SET_NULL, related_name="orders")
    table_session = models.ForeignKey("tables.TableSession", null=True, blank=True, on_delete=models.SET_NULL,
                                      related_name="orders")
    customer = models.ForeignKey("customers.Customer", null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="orders")
    source = models.CharField(max_length=10, choices=Source.choices, default=Source.QR, db_index=True)
    order_type = models.CharField(max_length=10, choices=Type.choices, default=Type.DINE_IN, db_index=True)
    status = models.CharField(max_length=20, choices=OrderStatus.choices, default=OrderStatus.PENDING, db_index=True)
    payment_status = models.CharField(max_length=10, choices=PaymentStatus.choices, default=PaymentStatus.UNPAID,
                                      db_index=True)
    priority = models.CharField(max_length=10, choices=Priority.choices, default=Priority.NORMAL)

    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    item_discount_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    discount_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    manual_discount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    manual_discount_reason = models.CharField(max_length=120, blank=True)
    coupon = models.ForeignKey("promotions.Coupon", null=True, blank=True, on_delete=models.SET_NULL)
    coupon_discount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    loyalty_points_redeemed = models.PositiveIntegerField(default=0)
    loyalty_discount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    tax_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    vat_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    service_charge_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    delivery_fee = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    paid_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    refunded_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    tax_inclusive = models.BooleanField(default=False)
    rates_snapshot = models.JSONField(default=dict, blank=True)

    notes = models.CharField(max_length=500, blank=True)
    customer_name = models.CharField(max_length=120, blank=True)
    customer_phone = models.CharField(max_length=20, blank=True)
    delivery_address = models.CharField(max_length=255, blank=True)
    delivery_zone = models.CharField(max_length=80, blank=True)
    delivery_distance_km = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    delivery_status = models.CharField(max_length=12, choices=DeliveryStatus.choices, blank=True, default="")
    driver = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="deliveries")
    pickup_time = models.DateTimeField(null=True, blank=True)
    guest_count = models.PositiveSmallIntegerField(default=0)

    access_token = models.CharField(max_length=64, unique=True, default=new_access_token)
    idempotency_key = models.CharField(max_length=64, null=True, blank=True)
    device_key = models.CharField(max_length=64, blank=True, help_text="Customer session key that placed the order")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="created_orders")
    assigned_to = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="assigned_orders")
    accepted_at = models.DateTimeField(null=True, blank=True)
    preparing_at = models.DateTimeField(null=True, blank=True)
    ready_at = models.DateTimeField(null=True, blank=True)
    served_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.CharField(max_length=255, blank=True)
    estimated_ready_at = models.DateTimeField(null=True, blank=True)
    version = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["restaurant", "idempotency_key"], name="uniq_order_idempotency"),
            models.UniqueConstraint(fields=["branch", "business_date", "seq"], name="uniq_order_seq"),
        ]
        indexes = [
            models.Index(fields=["restaurant", "branch", "status"]),
            models.Index(fields=["restaurant", "business_date"]),
            models.Index(fields=["table_session", "status"]),
        ]

    def __str__(self):
        return f"#{self.number}"

    @property
    def net_paid(self):
        return self.paid_amount - self.refunded_amount

    @property
    def due_amount(self):
        due = self.total - self.net_paid
        return due if due > 0 else Decimal("0.00")

    @property
    def credit_amount(self):
        """Money owed back to the customer (e.g. after an edit reduced a paid order)."""
        extra = self.net_paid - self.total
        return extra if extra > 0 else Decimal("0.00")

    @property
    def is_active(self):
        return self.status in ACTIVE_ORDER_STATUSES

    @property
    def is_closed(self):
        return self.status in CLOSED_ORDER_STATUSES

    def live_items(self):
        return [i for i in self.items.all() if i.status in LIVE_ITEM_STATUSES]


class OrderNumberCounter(models.Model):
    """Per-branch, per-day order sequence. Locked with SELECT ... FOR UPDATE."""

    branch = models.ForeignKey("tenants.Branch", on_delete=models.CASCADE)
    business_date = models.DateField()
    last_seq = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["branch", "business_date"], name="uniq_counter_day")]


class OrderItem(TimeStampedModel):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    menu_item = models.ForeignKey("menu.MenuItem", null=True, on_delete=models.SET_NULL, related_name="order_items")
    variation = models.ForeignKey("menu.Variation", null=True, blank=True, on_delete=models.SET_NULL)
    name = models.CharField(max_length=150)
    name_bn = models.CharField(max_length=150, blank=True)
    variation_name = models.CharField(max_length=60, blank=True)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2, help_text="Base/variation price per unit")
    addons_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"),
                                       help_text="Add-ons price per unit")
    discount_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"),
                                          help_text="Promotion discount for the whole line")
    quantity = models.PositiveIntegerField(default=1)
    line_total = models.DecimalField(max_digits=12, decimal_places=2)
    notes = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=10, choices=ItemStatus.choices, default=ItemStatus.PENDING, db_index=True)
    station = models.ForeignKey("kitchen.KitchenStation", null=True, blank=True, on_delete=models.SET_NULL)
    ticket = models.ForeignKey("kitchen.KitchenTicket", null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="items")
    allergens = models.JSONField(default=list, blank=True)
    prep_time_minutes = models.PositiveIntegerField(default=15)
    promotion_name = models.CharField(max_length=120, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    preparing_at = models.DateTimeField(null=True, blank=True)
    ready_at = models.DateTimeField(null=True, blank=True)
    served_at = models.DateTimeField(null=True, blank=True)
    cancelled_reason = models.CharField(max_length=200, blank=True)
    stock_deducted = models.BooleanField(default=False)
    added_by_staff = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    batch = models.PositiveSmallIntegerField(default=1, help_text="Round of ordering within the order")

    class Meta:
        ordering = ["id"]
        indexes = [models.Index(fields=["order", "status"])]

    def __str__(self):
        return f"{self.quantity} x {self.name}"

    @property
    def display_name(self):
        return f"{self.name} ({self.variation_name})" if self.variation_name else self.name

    @property
    def unit_total(self):
        return self.unit_price + self.addons_price

    @property
    def is_live(self):
        return self.status in LIVE_ITEM_STATUSES

    def snapshot(self):
        return {
            "id": self.pk,
            "name": self.display_name,
            "quantity": self.quantity,
            "unit_price": str(self.unit_price),
            "addons_price": str(self.addons_price),
            "line_total": str(self.line_total),
            "addons": [a.label for a in self.addons.all()] if self.pk else [],
            "notes": self.notes,
            "status": self.status,
        }


class OrderItemAddon(models.Model):
    order_item = models.ForeignKey(OrderItem, on_delete=models.CASCADE, related_name="addons")
    addon = models.ForeignKey("menu.Addon", null=True, on_delete=models.SET_NULL)
    group_name = models.CharField(max_length=100)
    name = models.CharField(max_length=100)
    price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    kind = models.CharField(max_length=10, default="addon")

    class Meta:
        ordering = ["id"]

    @property
    def label(self):
        return f"{self.group_name}: {self.name}"


class OrderStatusHistory(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="status_history")
    order_item = models.ForeignKey(OrderItem, null=True, blank=True, on_delete=models.CASCADE)
    from_status = models.CharField(max_length=20, blank=True)
    to_status = models.CharField(max_length=20)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    actor_type = models.CharField(max_length=10, default="staff")  # staff | customer | system
    note = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["created_at", "id"]


class OrderEditHistory(models.Model):
    class Action(models.TextChoices):
        ADD_ITEM = "add_item", "Item added"
        REMOVE_ITEM = "remove_item", "Item removed"
        CHANGE_QTY = "change_qty", "Quantity changed"
        MODIFY_ITEM = "modify_item", "Item modified"
        CANCEL_ITEM = "cancel_item", "Item cancelled"
        DISCOUNT = "discount", "Discount applied"
        ORDER_NOTE = "order_note", "Order note changed"
        TRANSFER = "transfer", "Order transferred"

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="edit_history")
    order_item = models.ForeignKey(OrderItem, null=True, blank=True, on_delete=models.SET_NULL)
    action = models.CharField(max_length=15, choices=Action.choices)
    old_data = models.JSONField(default=dict, blank=True)
    new_data = models.JSONField(default=dict, blank=True)
    old_total = models.DecimalField(max_digits=12, decimal_places=2)
    new_total = models.DecimalField(max_digits=12, decimal_places=2)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    actor_type = models.CharField(max_length=10, default="customer")
    reason = models.CharField(max_length=255, blank=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")
    financial_adjustment = models.ForeignKey("payments.FinancialAdjustment", null=True, blank=True,
                                             on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    @property
    def delta(self):
        return self.new_total - self.old_total


class OrderChangeRequest(TimeStampedModel):
    """Customer asks to change/cancel an item that is already being prepared."""

    class Kind(models.TextChoices):
        MODIFY = "modify", "Modify item"
        CANCEL_ITEM = "cancel_item", "Cancel item"
        CANCEL_ORDER = "cancel_order", "Cancel order"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="change_requests")
    order_item = models.ForeignKey(OrderItem, null=True, blank=True, on_delete=models.CASCADE)
    kind = models.CharField(max_length=15, choices=Kind.choices)
    requested_quantity = models.PositiveIntegerField(null=True, blank=True)
    message = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-created_at"]


class RealtimeEvent(models.Model):
    """Persisted event log: lets reconnecting clients catch up and de-duplicate."""

    event_id = models.CharField(max_length=40, unique=True)
    restaurant = models.ForeignKey("tenants.Restaurant", on_delete=models.CASCADE)
    branch = models.ForeignKey("tenants.Branch", null=True, on_delete=models.CASCADE)
    order = models.ForeignKey(Order, null=True, blank=True, on_delete=models.CASCADE)
    event_type = models.CharField(max_length=40)
    payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        indexes = [models.Index(fields=["branch", "created_at"])]

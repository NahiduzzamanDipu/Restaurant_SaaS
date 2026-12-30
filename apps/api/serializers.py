from rest_framework import serializers

from apps.customers.models import Customer
from apps.inventory.models import BranchStock, Ingredient
from apps.kitchen.models import KitchenTicket
from apps.menu.models import Addon, AddonGroup, Category, MenuItem, Variation
from apps.notifications.models import Notification
from apps.ordering.models import Order, OrderItem, OrderItemAddon
from apps.payments.models import Payment
from apps.reservations.models import Reservation
from apps.tables.models import Table
from apps.tenants.models import Branch, Restaurant


class RestaurantSerializer(serializers.ModelSerializer):
    class Meta:
        model = Restaurant
        fields = ["id", "name", "slug", "restaurant_type", "status", "service_mode", "currency", "timezone", "phone",
                  "email", "address", "brand_color"]


class BranchSerializer(serializers.ModelSerializer):
    class Meta:
        model = Branch
        fields = ["id", "name", "slug", "code", "address", "city", "phone", "is_main", "is_active", "accepts_orders"]


class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = ["id", "name", "name_bn", "slug", "description", "sort_order", "is_visible"]


class VariationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Variation
        fields = ["id", "name", "name_bn", "price", "is_default", "is_available"]


class AddonSerializer(serializers.ModelSerializer):
    class Meta:
        model = Addon
        fields = ["id", "name", "price", "is_available"]


class AddonGroupSerializer(serializers.ModelSerializer):
    addons = AddonSerializer(many=True, read_only=True)

    class Meta:
        model = AddonGroup
        fields = ["id", "name", "kind", "selection_type", "is_required", "min_select", "max_select", "addons"]


class MenuItemSerializer(serializers.ModelSerializer):
    variations = VariationSerializer(many=True, read_only=True)
    addon_groups = AddonGroupSerializer(many=True, read_only=True)
    effective_price = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    available_now = serializers.SerializerMethodField()

    class Meta:
        model = MenuItem
        fields = ["id", "category", "name", "name_bn", "slug", "description", "price", "discounted_price",
                  "effective_price", "prep_time_minutes", "sku", "allergens", "dietary_tags", "availability",
                  "is_featured", "is_recommended", "is_popular", "track_stock", "stock_qty", "variations",
                  "addon_groups", "available_now"]
        read_only_fields = ["slug"]

    def get_available_now(self, obj):
        return obj.availability_reason(self.context.get("branch")) is None


class AvailabilitySerializer(serializers.Serializer):
    availability = serializers.ChoiceField(choices=MenuItem.Availability.choices)
    stock_qty = serializers.IntegerField(required=False, allow_null=True, min_value=0)


class TableSerializer(serializers.ModelSerializer):
    qr_url = serializers.SerializerMethodField()

    class Meta:
        model = Table
        fields = ["id", "branch", "number", "name", "capacity", "status", "is_active", "qr_enabled", "qr_url",
                  "floor", "section"]
        read_only_fields = ["branch", "status", "qr_url"]

    def get_qr_url(self, obj):
        return obj.qr_url()


class OrderItemAddonSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrderItemAddon
        fields = ["group_name", "name", "price"]


class OrderItemSerializer(serializers.ModelSerializer):
    addons = OrderItemAddonSerializer(many=True, read_only=True)

    class Meta:
        model = OrderItem
        fields = ["id", "menu_item", "name", "variation_name", "quantity", "unit_price", "addons_price",
                  "discount_amount", "line_total", "notes", "status", "station", "addons"]


class OrderSerializer(serializers.ModelSerializer):
    items = OrderItemSerializer(many=True, read_only=True)
    table_number = serializers.CharField(source="table.number", default=None, read_only=True)
    due_amount = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)

    class Meta:
        model = Order
        fields = ["id", "number", "branch", "table", "table_number", "source", "order_type", "status",
                  "payment_status", "priority", "subtotal", "discount_total", "vat_total", "tax_total",
                  "service_charge_total", "delivery_fee", "total", "paid_amount", "refunded_amount", "due_amount",
                  "notes", "customer_name", "customer_phone", "created_at", "accepted_at", "ready_at", "completed_at",
                  "version", "items"]


class LineInputSerializer(serializers.Serializer):
    item_id = serializers.IntegerField()
    variation_id = serializers.IntegerField(required=False, allow_null=True)
    addon_ids = serializers.ListField(child=serializers.IntegerField(), required=False, default=list)
    quantity = serializers.IntegerField(min_value=1, max_value=50, default=1)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=255, default="")


class OrderCreateSerializer(serializers.Serializer):
    lines = LineInputSerializer(many=True)
    order_type = serializers.ChoiceField(choices=Order.Type.choices, default="dine_in")
    source = serializers.ChoiceField(choices=[("pos", "POS"), ("phone", "Phone"), ("api", "API"),
                                              ("waiter", "Waiter")], default="api")
    table_id = serializers.IntegerField(required=False, allow_null=True)
    customer_name = serializers.CharField(required=False, allow_blank=True, default="")
    customer_phone = serializers.CharField(required=False, allow_blank=True, default="")
    notes = serializers.CharField(required=False, allow_blank=True, default="")
    coupon_code = serializers.CharField(required=False, allow_blank=True, default="")
    delivery_address = serializers.CharField(required=False, allow_blank=True, default="")
    idempotency_key = serializers.CharField(required=False, max_length=64, allow_blank=True, default="")


class PublicOrderCreateSerializer(serializers.Serializer):
    lines = LineInputSerializer(many=True)
    customer_name = serializers.CharField(required=False, allow_blank=True, default="")
    customer_phone = serializers.CharField(required=False, allow_blank=True, default="")
    notes = serializers.CharField(required=False, allow_blank=True, default="")
    idempotency_key = serializers.CharField(max_length=64)


class StatusSerializer(serializers.Serializer):
    status = serializers.CharField()
    reason = serializers.CharField(required=False, allow_blank=True, default="")


class ItemEditSerializer(serializers.Serializer):
    quantity = serializers.IntegerField(min_value=1, max_value=50, required=False)
    variation_id = serializers.IntegerField(required=False, allow_null=True)
    addon_ids = serializers.ListField(child=serializers.IntegerField(), required=False)
    notes = serializers.CharField(required=False, allow_blank=True)
    reason = serializers.CharField(required=False, allow_blank=True, default="")


class PaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Payment
        fields = ["id", "order", "method", "amount", "tendered", "change_given", "status", "transaction_id",
                  "created_at"]


class PaymentCreateSerializer(serializers.Serializer):
    method = serializers.CharField()
    amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    transaction_id = serializers.CharField(required=False, allow_blank=True, default="")
    tendered = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    idempotency_key = serializers.CharField(max_length=64)


class KitchenTicketSerializer(serializers.ModelSerializer):
    items = OrderItemSerializer(many=True, read_only=True)
    order_number = serializers.CharField(source="order.number", read_only=True)
    table = serializers.CharField(source="order.table.number", default=None, read_only=True)
    station_name = serializers.CharField(source="station.name", default=None, read_only=True)

    class Meta:
        model = KitchenTicket
        fields = ["id", "order", "order_number", "table", "station", "station_name", "status", "version",
                  "modified_flag", "created_at", "items"]


class ReservationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Reservation
        fields = ["id", "code", "branch", "table", "name", "phone", "email", "party_size", "date", "time", "status",
                  "special_request", "deposit_amount", "deposit_paid", "created_at"]
        read_only_fields = ["code", "branch", "status", "deposit_amount", "deposit_paid", "table"]


class IngredientSerializer(serializers.ModelSerializer):
    stock = serializers.SerializerMethodField()

    class Meta:
        model = Ingredient
        fields = ["id", "name", "sku", "unit", "cost_per_unit", "min_stock", "max_stock", "is_active", "stock"]

    def get_stock(self, obj):
        b = self.context.get("branch")
        s = BranchStock.objects.filter(ingredient=obj, branch=b).first() if b else None
        return str(s.quantity) if s else "0"


class StockMoveSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=["in", "out", "waste", "adjust"])
    quantity = serializers.DecimalField(max_digits=12, decimal_places=3)
    note = serializers.CharField(required=False, allow_blank=True, default="")


class CustomerSerializer(serializers.ModelSerializer):
    class Meta:
        model = Customer
        fields = ["id", "phone", "name", "email", "tier", "is_vip", "points_balance", "total_spent", "visit_count",
                  "last_visit_at"]
        read_only_fields = ["points_balance", "total_spent", "visit_count", "last_visit_at"]


class NotificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Notification
        fields = ["id", "event", "title", "body", "level", "link", "created_at"]


class StaffSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField(source="user.display_name")
    email = serializers.EmailField(source="user.email")
    role = serializers.CharField()
    is_active = serializers.BooleanField()

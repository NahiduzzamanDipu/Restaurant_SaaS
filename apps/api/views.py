"""REST API v1. Every queryset is scoped to the caller's restaurant (and branch where relevant)."""

from django.contrib.auth import authenticate
from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, status, viewsets
from rest_framework.authtoken.models import Token
from rest_framework.decorators import action, api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, ScopedRateThrottle
from rest_framework.views import APIView

from apps.accounts.models import StaffMembership
from apps.core.exceptions import BusinessError
from apps.customers.models import Customer
from apps.inventory.models import Ingredient
from apps.inventory import services as inv
from apps.kitchen.models import KitchenTicket
from apps.menu.models import Category, MenuItem
from apps.notifications.models import Notification
from apps.ordering.models import ACTIVE_ORDER_STATUSES, Order, OrderItem
from apps.ordering.services import editing, orders as order_svc, status as st
from apps.payments import services as pay
from apps.payments.models import Payment
from apps.reports import services as rpt
from apps.reservations import services as resv
from apps.reservations.models import Reservation
from apps.tables.models import Table
from apps.tables import services as tsvc
from apps.tenants.models import Branch

from . import serializers as s
from .authentication import APIKeyUser
from .permissions import TenantPermission

BRANCH_HEADER = OpenApiParameter("X-Branch-Id", str, OpenApiParameter.HEADER, required=False,
                                 description="Branch id (defaults to the first accessible branch)")


def actor(request):
    return None if isinstance(request.user, APIKeyUser) else request.user


class TenantViewSetMixin:
    permission_classes = [TenantPermission]

    @property
    def restaurant(self):
        # None during OpenAPI schema generation -> for_tenant(None) yields an empty queryset
        return getattr(self.request, "api_restaurant", None)

    @property
    def branch(self):
        return getattr(self.request, "api_branch", None)

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["branch"] = getattr(self.request, "api_branch", None)
        return ctx


# ---------------------------------------------------------------- auth
class TokenView(APIView):
    """Exchange staff email + password for an API token."""

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [AnonRateThrottle]

    @extend_schema(request={"application/json": {"type": "object", "properties": {
        "email": {"type": "string"}, "password": {"type": "string"}}}}, responses={200: dict})
    def post(self, request):
        user = authenticate(request, email=(request.data.get("email") or "").strip().lower(),
                            password=request.data.get("password") or "")
        if user is None or not StaffMembership.objects.filter(user=user, is_active=True).exists():
            return Response({"error": {"code": "invalid_credentials", "message": "Invalid credentials."}},
                            status=status.HTTP_401_UNAUTHORIZED)
        token, _ = Token.objects.get_or_create(user=user)
        return Response({"token": token.key})


class MeView(APIView):
    permission_classes = [TenantPermission]

    @extend_schema(responses={200: dict})
    def get(self, request):
        return Response({
            "restaurant": s.RestaurantSerializer(request.api_restaurant).data,
            "branches": s.BranchSerializer(request.api_branches, many=True).data,
            "permissions": sorted(request.api_perms),
            "role": request.api_membership.role if request.api_membership else "api_key",
        })


# ---------------------------------------------------------------- resources
class BranchViewSet(TenantViewSetMixin, viewsets.ReadOnlyModelViewSet):
    serializer_class = s.BranchSerializer

    def get_queryset(self):
        return Branch.objects.filter(restaurant=self.restaurant, pk__in=[b.pk for b in self.request.api_branches])


class CategoryViewSet(TenantViewSetMixin, viewsets.ModelViewSet):
    serializer_class = s.CategorySerializer
    required_perms = {"GET": "menu.view", "*": "menu.manage"}

    def get_queryset(self):
        return Category.objects.for_tenant(self.restaurant)

    def perform_create(self, serializer):
        serializer.save(restaurant=self.restaurant)

    def perform_destroy(self, instance):
        instance.soft_delete()


class MenuItemViewSet(TenantViewSetMixin, viewsets.ModelViewSet):
    serializer_class = s.MenuItemSerializer
    required_perms = {"GET": "menu.view", "*": "menu.manage"}
    filterset_fields = ["category", "availability", "is_featured"]
    search_fields = ["name", "name_bn", "sku"]

    def get_queryset(self):
        return (MenuItem.objects.for_tenant(self.restaurant).select_related("category")
                .prefetch_related("variations", "addon_groups__addons", "branches"))

    def perform_create(self, serializer):
        cat = serializer.validated_data.get("category")
        if cat and cat.restaurant_id != self.restaurant.pk:
            raise BusinessError("Invalid category.")
        serializer.save(restaurant=self.restaurant)

    def perform_update(self, serializer):
        cat = serializer.validated_data.get("category")
        if cat and cat.restaurant_id != self.restaurant.pk:
            raise BusinessError("Invalid category.")
        serializer.save()

    def perform_destroy(self, instance):
        instance.soft_delete()

    @extend_schema(request=s.AvailabilitySerializer, responses=s.MenuItemSerializer)
    @action(detail=True, methods=["post"])
    def availability(self, request, pk=None):
        item = self.get_object()
        ser = s.AvailabilitySerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        item.availability = ser.validated_data["availability"]
        if "stock_qty" in ser.validated_data:
            item.stock_qty = ser.validated_data["stock_qty"]
        item.save()
        return Response(self.get_serializer(item).data)


class TableViewSet(TenantViewSetMixin, viewsets.ReadOnlyModelViewSet):
    serializer_class = s.TableSerializer
    required_perms = {"GET": "tables.view", "*": "tables.manage"}

    def get_queryset(self):
        return Table.objects.for_tenant(self.restaurant).filter(branch=self.branch)

    @extend_schema(responses=s.TableSerializer)
    @action(detail=True, methods=["post"], url_path="regenerate-qr")
    def regenerate_qr(self, request, pk=None):
        if "tables.manage" not in request.api_perms:
            raise BusinessError("Missing permission tables.manage")
        t = self.get_object()
        t.regenerate_qr()
        return Response(self.get_serializer(t).data)


@extend_schema(parameters=[BRANCH_HEADER])
class OrderViewSet(TenantViewSetMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    serializer_class = s.OrderSerializer
    required_perms = {"GET": "orders.view", "create": "orders.manage", "*": "orders.manage"}
    filterset_fields = ["status", "payment_status", "source", "order_type", "business_date"]
    search_fields = ["number", "customer_phone", "customer_name"]
    ordering_fields = ["created_at", "total"]

    def get_queryset(self):
        qs = (Order.objects.for_tenant(self.restaurant).filter(branch=self.branch).select_related("table")
              .prefetch_related(Prefetch("items", queryset=OrderItem.objects.prefetch_related("addons"))))
        if self.request.query_params.get("active") == "1":
            qs = qs.filter(status__in=ACTIVE_ORDER_STATUSES)
        return qs

    @extend_schema(request=s.OrderCreateSerializer, responses={201: s.OrderSerializer})
    def create(self, request):
        ser = s.OrderCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        table = session = None
        if d.get("table_id"):
            table = get_object_or_404(Table.objects.for_tenant(self.restaurant), pk=d["table_id"], branch=self.branch)
            session, _ = tsvc.get_or_open_session(table, opened_by=actor(request))
        order = order_svc.create_order(
            restaurant=self.restaurant, branch=self.branch, lines=d["lines"], source=d["source"],
            order_type=d["order_type"], table=table, table_session=session, customer_name=d["customer_name"],
            customer_phone=d["customer_phone"], notes=d["notes"], coupon_code=d["coupon_code"] or None,
            delivery_address=d["delivery_address"], idempotency_key=d["idempotency_key"] or None,
            created_by=actor(request))
        return Response(self.get_serializer(self.get_queryset().get(pk=order.pk)).data, status=201)

    @extend_schema(request=s.StatusSerializer, responses=s.OrderSerializer)
    @action(detail=True, methods=["post"])
    def status(self, request, pk=None):
        order = self.get_object()
        ser = s.StatusSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        to, reason, a = ser.validated_data["status"], ser.validated_data["reason"], actor(request)
        handlers = {
            "accepted": lambda: st.accept_order(order, actor=a),
            "rejected": lambda: st.reject_order(order, actor=a, reason=reason),
            "cancelled": lambda: st.cancel_order(order, actor=a, reason=reason, allow_started=True),
            "served": lambda: st.mark_served(order, actor=a),
            "completed": lambda: st.complete_order(order, actor=a),
        }
        if to not in handlers:
            raise BusinessError(f"Unsupported status: {to}")
        handlers[to]()
        return Response(self.get_serializer(self.get_queryset().get(pk=order.pk)).data)

    @extend_schema(request=s.LineInputSerializer(many=True), responses=s.OrderSerializer)
    @action(detail=True, methods=["post"], url_path="items")
    def add_items(self, request, pk=None):
        order = self.get_object()
        ser = s.LineInputSerializer(data=request.data, many=True)
        ser.is_valid(raise_exception=True)
        order_svc.add_items_to_order(order, ser.validated_data, actor=actor(request), actor_type="staff")
        return Response(self.get_serializer(self.get_queryset().get(pk=order.pk)).data)

    @extend_schema(request=s.ItemEditSerializer, responses=s.OrderSerializer)
    @action(detail=True, methods=["patch", "delete"], url_path=r"items/(?P<item_id>\d+)")
    def edit_item(self, request, pk=None, item_id=None):
        order = self.get_object()
        if request.method == "DELETE":
            editing.remove_item(order, int(item_id), actor=actor(request), actor_type="staff",
                                reason=request.query_params.get("reason", "API"))
        else:
            ser = s.ItemEditSerializer(data=request.data)
            ser.is_valid(raise_exception=True)
            d = ser.validated_data
            editing.update_item(order, int(item_id), quantity=d.get("quantity"), variation_id=d.get("variation_id"),
                                addon_ids=d.get("addon_ids"), notes=d.get("notes"), actor=actor(request),
                                actor_type="staff", reason=d.get("reason", ""))
        return Response(self.get_serializer(self.get_queryset().get(pk=order.pk)).data)

    @extend_schema(request=s.StatusSerializer, responses=s.OrderSerializer)
    @action(detail=True, methods=["post"], url_path=r"items/(?P<item_id>\d+)/status")
    def item_status(self, request, pk=None, item_id=None):
        order = self.get_object()
        item = get_object_or_404(OrderItem, pk=item_id, order=order)
        ser = s.StatusSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        st.set_item_status(item, ser.validated_data["status"], actor=actor(request),
                           reason=ser.validated_data["reason"])
        return Response(self.get_serializer(self.get_queryset().get(pk=order.pk)).data)

    @extend_schema(request=s.PaymentCreateSerializer, responses={201: s.PaymentSerializer})
    @action(detail=True, methods=["get", "post"])
    def payments(self, request, pk=None):
        order = self.get_object()
        if request.method == "GET":
            return Response(s.PaymentSerializer(order.payments.all(), many=True).data)
        if "payments.manage" not in request.api_perms:
            raise BusinessError("Missing permission payments.manage")
        ser = s.PaymentCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        p = pay.record_payment(order, method=d["method"], amount=d["amount"], user=actor(request),
                               idempotency_key=d["idempotency_key"], transaction_id=d["transaction_id"] or None,
                               tendered=d.get("tendered"))
        return Response(s.PaymentSerializer(p).data, status=201)


class KitchenTicketViewSet(TenantViewSetMixin, viewsets.ReadOnlyModelViewSet):
    serializer_class = s.KitchenTicketSerializer
    required_perms = {"*": "kitchen.use"}
    filterset_fields = ["station", "status"]

    def get_queryset(self):
        return (KitchenTicket.objects.for_tenant(self.restaurant).filter(branch=self.branch)
                .select_related("order", "order__table", "station").prefetch_related("items__addons")
                .exclude(status__in=["done", "cancelled"]))


class ReservationViewSet(TenantViewSetMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin,
                         mixins.CreateModelMixin, viewsets.GenericViewSet):
    serializer_class = s.ReservationSerializer
    required_perms = {"GET": "reservations.view", "*": "reservations.manage"}
    filterset_fields = ["date", "status"]

    def get_queryset(self):
        return Reservation.objects.for_tenant(self.restaurant).filter(branch=self.branch)

    def create(self, request):
        ser = self.get_serializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        r = resv.create_reservation(branch=self.branch, name=d["name"], phone=d["phone"], email=d.get("email", ""),
                                    party_size=d["party_size"], date=d["date"], time=d["time"],
                                    special_request=d.get("special_request", ""), source="api")
        return Response(self.get_serializer(r).data, status=201)

    @extend_schema(request=s.StatusSerializer, responses=s.ReservationSerializer)
    @action(detail=True, methods=["post"])
    def status(self, request, pk=None):
        r = self.get_object()
        ser = s.StatusSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        resv.set_status(r, ser.validated_data["status"], user=actor(request), note=ser.validated_data["reason"])
        return Response(self.get_serializer(r).data)


class IngredientViewSet(TenantViewSetMixin, viewsets.ModelViewSet):
    serializer_class = s.IngredientSerializer
    required_perms = {"GET": "inventory.view", "*": "inventory.manage"}
    search_fields = ["name", "sku"]

    def get_queryset(self):
        return Ingredient.objects.for_tenant(self.restaurant)

    def perform_create(self, serializer):
        serializer.save(restaurant=self.restaurant)

    @extend_schema(request=s.StockMoveSerializer, responses=s.IngredientSerializer)
    @action(detail=True, methods=["post"])
    def stock(self, request, pk=None):
        ing = self.get_object()
        ser = s.StockMoveSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        if d["kind"] == "adjust":
            inv.set_stock_level(self.branch, ing, d["quantity"], actor(request), d["note"] or "API count")
        else:
            inv.manual_movement(self.branch, ing, d["quantity"], d["kind"], actor(request), d["note"])
        return Response(self.get_serializer(ing).data)


class CustomerViewSet(TenantViewSetMixin, viewsets.ModelViewSet):
    serializer_class = s.CustomerSerializer
    required_perms = {"*": "customers.view"}
    search_fields = ["phone", "name", "email"]

    def get_queryset(self):
        return Customer.objects.for_tenant(self.restaurant)

    def perform_create(self, serializer):
        serializer.save(restaurant=self.restaurant)


class PaymentViewSet(TenantViewSetMixin, viewsets.ReadOnlyModelViewSet):
    serializer_class = s.PaymentSerializer
    required_perms = {"*": "payments.manage"}
    filterset_fields = ["method", "status"]

    def get_queryset(self):
        return Payment.objects.for_tenant(self.restaurant).filter(branch=self.branch)


class NotificationViewSet(TenantViewSetMixin, viewsets.ReadOnlyModelViewSet):
    serializer_class = s.NotificationSerializer

    def get_queryset(self):
        return Notification.objects.filter(restaurant=self.restaurant, branch=self.branch)


class StaffViewSet(TenantViewSetMixin, viewsets.ReadOnlyModelViewSet):
    serializer_class = s.StaffSerializer
    required_perms = {"*": "staff.manage"}

    def get_queryset(self):
        return StaffMembership.objects.filter(restaurant=self.restaurant).select_related("user")


class AnalyticsView(APIView):
    permission_classes = [TenantPermission]
    required_perms = {"GET": "reports.view"}

    @extend_schema(parameters=[OpenApiParameter("start", str), OpenApiParameter("end", str), BRANCH_HEADER],
                   responses={200: dict})
    def get(self, request):
        r, b = request.api_restaurant, request.api_branch
        start, end = rpt.date_range(request.query_params)
        summary = {k: str(v) if hasattr(v, "quantize") else v for k, v in rpt.summary(r, b, start, end).items()}
        return Response({"start": start, "end": end, "summary": summary,
                         "daily": rpt.daily_series(r, b, start, end),
                         "top_items": [{**x, "revenue": str(x["revenue"])} for x in rpt.top_items(r, b, start, end)]})


# ---------------------------------------------------------------- public (QR) API
class PublicOrderThrottle(ScopedRateThrottle):
    scope_attr = "throttle_scope"


@extend_schema(responses={200: dict})
@api_view(["GET"])
@permission_classes([AllowAny])
@throttle_classes([AnonRateThrottle])
def public_menu(request, qr_token):
    """Menu for a table QR token (what a customer sees after scanning)."""
    table, error = tsvc.resolve_qr(qr_token, track=False)
    if error:
        return Response({"error": {"code": "invalid_qr", "message": error}}, status=404)
    items = (MenuItem.objects.for_tenant(table.restaurant).filter(category__is_visible=True)
             .select_related("category").prefetch_related("variations", "addon_groups__addons", "branches"))
    return Response({"restaurant": table.restaurant.name, "branch": table.branch.name, "table": table.number,
                     "currency": table.restaurant.currency,
                     "categories": s.CategorySerializer(Category.objects.for_tenant(table.restaurant)
                                                        .filter(is_visible=True), many=True).data,
                     "items": s.MenuItemSerializer(items, many=True, context={"branch": table.branch}).data})


class PublicOrderView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_scope = "public_order"
    throttle_classes = [ScopedRateThrottle]

    @extend_schema(request=s.PublicOrderCreateSerializer, responses={201: dict})
    def post(self, request, qr_token):
        table, error = tsvc.resolve_qr(qr_token, track=False)
        if error:
            return Response({"error": {"code": "invalid_qr", "message": error}}, status=404)
        ser = s.PublicOrderCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        session, _ = tsvc.get_or_open_session(table)
        order = order_svc.create_order(restaurant=table.restaurant, branch=table.branch, lines=d["lines"],
                                       source=Order.Source.QR, table=table, table_session=session,
                                       customer_name=d["customer_name"], customer_phone=d["customer_phone"],
                                       notes=d["notes"], idempotency_key=d["idempotency_key"])
        return Response({"number": order.number, "status": order.status, "total": str(order.total),
                         "tracking_token": order.access_token}, status=201)


@extend_schema(responses={200: dict})
@api_view(["GET"])
@permission_classes([AllowAny])
@throttle_classes([AnonRateThrottle])
def public_order_status(request, token):
    order = Order.objects.filter(access_token=token).prefetch_related("items").first()
    if order is None:
        return Response({"error": {"code": "not_found", "message": "Order not found"}}, status=404)
    return Response({"number": order.number, "status": order.status, "payment_status": order.payment_status,
                     "total": str(order.total), "due": str(order.due_amount), "version": order.version,
                     "items": [{"id": i.pk, "name": i.display_name, "quantity": i.quantity, "status": i.status}
                               for i in order.items.all()]})

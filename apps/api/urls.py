from django.urls import include, path
from rest_framework.routers import DefaultRouter

from . import views as v

router = DefaultRouter()
router.register("branches", v.BranchViewSet, basename="branch")
router.register("categories", v.CategoryViewSet, basename="category")
router.register("menu-items", v.MenuItemViewSet, basename="menuitem")
router.register("tables", v.TableViewSet, basename="table")
router.register("orders", v.OrderViewSet, basename="order")
router.register("kitchen/tickets", v.KitchenTicketViewSet, basename="kitchenticket")
router.register("reservations", v.ReservationViewSet, basename="reservation")
router.register("ingredients", v.IngredientViewSet, basename="ingredient")
router.register("customers", v.CustomerViewSet, basename="customer")
router.register("payments", v.PaymentViewSet, basename="payment")
router.register("notifications", v.NotificationViewSet, basename="notification")
router.register("staff", v.StaffViewSet, basename="staff")

app_name = "v1"

urlpatterns = [
    path("auth/token/", v.TokenView.as_view(), name="token"),
    path("me/", v.MeView.as_view(), name="me"),
    path("analytics/summary/", v.AnalyticsView.as_view(), name="analytics"),
    path("public/qr/<str:qr_token>/menu/", v.public_menu, name="public_menu"),
    path("public/qr/<str:qr_token>/orders/", v.PublicOrderView.as_view(), name="public_order"),
    path("public/orders/<str:token>/", v.public_order_status, name="public_order_status"),
    path("", include(router.urls)),
]

from django.urls import path

from . import views as v

app_name = "platform"

urlpatterns = [
    path("", v.overview, name="overview"),
    path("restaurants/", v.restaurants, name="restaurants"),
    path("restaurants/<int:pk>/", v.restaurant_detail, name="restaurant_detail"),
    path("restaurants/<int:pk>/<slug:name>/", v.restaurant_action, name="restaurant_action"),
    path("plans/", v.plans, name="plans"),
    path("plans/new/", v.plan_form, name="plan_create"),
    path("plans/<int:pk>/", v.plan_form, name="plan_edit"),
    path("invoices/", v.invoices, name="invoices"),
    path("invoices/<int:pk>/<slug:name>/", v.invoice_action, name="invoice_action"),
    path("activity/", v.activity, name="activity"),
]

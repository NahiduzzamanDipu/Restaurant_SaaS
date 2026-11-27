"""Django admin registrations (support tooling for platform staff; tenants use /dashboard/)."""

from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from apps.accounts.models import StaffMembership, User
from apps.audit.models import AuditLog
from apps.menu.models import Category, MenuItem
from apps.notifications.models import NotificationLog, NotificationTemplate
from apps.ordering.models import Order, OrderItem
from apps.payments.models import Payment, Refund
from apps.subscriptions.models import Plan, Subscription, SubscriptionInvoice
from apps.tenants.models import Branch, Restaurant


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    ordering = ["email"]
    list_display = ["email", "full_name", "is_superuser", "is_active"]
    search_fields = ["email", "full_name"]
    fieldsets = ((None, {"fields": ("email", "username", "password")}),
                 ("Profile", {"fields": ("full_name", "phone")}),
                 ("Permissions", {"fields": ("is_active", "is_staff", "is_superuser")}))
    add_fieldsets = ((None, {"fields": ("email", "username", "password1", "password2")}),)


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    readonly_fields = ["name", "quantity", "unit_price", "line_total", "status"]
    fields = readonly_fields


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ["number", "restaurant", "branch", "status", "payment_status", "total", "created_at"]
    list_filter = ["status", "payment_status", "source"]
    search_fields = ["number", "customer_phone"]
    inlines = [OrderItemInline]
    readonly_fields = [f.name for f in Order._meta.fields]


for m in (Restaurant, Branch, StaffMembership, Category, MenuItem, Payment, Refund, Plan, Subscription,
          SubscriptionInvoice, NotificationTemplate, NotificationLog, AuditLog):
    admin.site.register(m)

"""Tenant resolution + permission checks for every API request.

Tenant comes from the API key or the authenticated user's membership – never from request data.
Branch comes from ``X-Branch-Id`` (or ?branch=) and is validated against the caller's access.
"""

from rest_framework import permissions
from rest_framework.exceptions import NotAuthenticated, PermissionDenied

from apps.accounts.models import StaffMembership

from .authentication import APIKeyUser

# API key scopes → permission codes they unlock
SCOPE_PERMS = {
    "read": {"orders.view", "menu.view", "tables.view", "reports.view", "customers.view", "reservations.view",
             "inventory.view", "kitchen.use"},
    "orders": {"orders.view", "orders.manage", "kitchen.use"},
    "menu": {"menu.manage"},
    "payments": {"payments.manage"},
    "reservations": {"reservations.manage"},
    "inventory": {"inventory.manage"},
}


def resolve_tenant(request):
    if getattr(request, "_tenant_resolved", False):
        return
    request._tenant_resolved = True
    request.api_restaurant = None
    request.api_membership = None
    request.api_perms = set()
    request.api_branches = []
    user = request.user
    if isinstance(user, APIKeyUser):
        key = user.key
        request.api_restaurant = key.restaurant
        perms = set(SCOPE_PERMS["read"])
        for s in key.scopes or []:
            perms |= SCOPE_PERMS.get(s, set())
        request.api_perms = perms
        from apps.tenants.models import Branch

        request.api_branches = list(Branch.objects.filter(restaurant=key.restaurant, is_active=True))
    elif user and user.is_authenticated:
        m = (StaffMembership.objects.select_related("restaurant").filter(user=user, is_active=True).first())
        if m:
            request.api_membership = m
            request.api_restaurant = m.restaurant
            request.api_perms = m.permissions | ({"menu.view", "inventory.view", "reservations.view"}
                                                 if m.permissions else set())
            request.api_branches = list(m.accessible_branches())
    bid = request.headers.get("X-Branch-Id") or request.query_params.get("branch")
    request.api_branch = None
    if request.api_branches:
        if bid:
            request.api_branch = next((b for b in request.api_branches if str(b.pk) == str(bid)), None)
            if request.api_branch is None:
                raise PermissionDenied("You do not have access to this branch.")
        else:
            request.api_branch = request.api_branches[0]


class TenantPermission(permissions.BasePermission):
    """Requires a tenant; view sets ``required_perms = {"GET": "orders.view", "POST": "orders.manage"}``."""

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            raise NotAuthenticated()
        resolve_tenant(request)
        if request.api_restaurant is None:
            raise PermissionDenied("No restaurant is associated with these credentials.")
        if request.api_restaurant.status == "suspended":
            raise PermissionDenied("This restaurant account is suspended.")
        required = getattr(view, "required_perms", {})
        action = getattr(view, "action", None)
        perm = required.get(action) or required.get(request.method) or required.get("*")
        if perm and perm not in request.api_perms:
            raise PermissionDenied(f"Missing permission: {perm}")
        return True

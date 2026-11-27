"""Tenant context resolution.

For authenticated staff the middleware attaches:
  request.membership  – StaffMembership for the active restaurant
  request.restaurant  – the tenant
  request.branch      – active branch (session-selected, validated against access)
  request.branches    – branches the staff member may access

Nothing here trusts client input except the session-stored branch id, which is
re-validated against the membership on every request.
"""

from contextvars import ContextVar

from django.utils import timezone

_current_restaurant: ContextVar = ContextVar("current_restaurant", default=None)


def get_current_restaurant():
    return _current_restaurant.get()


class TenantContextMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.restaurant = None
        request.membership = None
        request.branch = None
        request.branches = []
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            self._resolve(request, user)
        token = _current_restaurant.set(request.restaurant)
        try:
            if request.restaurant is not None:
                tz = request.restaurant.timezone or None
                if tz:
                    try:
                        import zoneinfo

                        timezone.activate(zoneinfo.ZoneInfo(tz))
                    except Exception:
                        timezone.deactivate()
            response = self.get_response(request)
        finally:
            _current_restaurant.reset(token)
            timezone.deactivate()
        return response

    @staticmethod
    def _resolve(request, user):
        from apps.accounts.models import StaffMembership

        memberships = StaffMembership.objects.select_related("restaurant").filter(user=user, is_active=True)
        wanted = request.session.get("active_restaurant_id")
        membership = None
        for m in memberships:
            if wanted and m.restaurant_id == wanted:
                membership = m
                break
        if membership is None:
            membership = memberships.first()
        if membership is None:
            return
        request.membership = membership
        request.restaurant = membership.restaurant
        branches = list(membership.accessible_branches())
        request.branches = branches
        wanted_branch = request.session.get("active_branch_id")
        branch = next((b for b in branches if b.pk == wanted_branch), None)
        request.branch = branch or (branches[0] if branches else None)

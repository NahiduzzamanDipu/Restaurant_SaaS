import json
from functools import wraps

from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.http import HttpResponse
from django.shortcuts import redirect, render

from apps.core.exceptions import BusinessError


def staff_required(perm=None, feature=None):
    """Require an active staff membership (+ permission, + plan feature). Never trusts the client."""

    def deco(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect_to_login(request.get_full_path())
            m = request.membership
            if m is None:
                if request.user.is_superuser:
                    return redirect("platform:overview")
                return render(request, "dashboard/no_access.html", {"reason": "no_membership"}, status=403)
            r = request.restaurant
            if r.status == r.Status.SUSPENDED and not view.__name__.startswith("billing"):
                return render(request, "dashboard/suspended.html", {"restaurant": r}, status=402)
            if perm and not m.has_perm(perm):
                return render(request, "dashboard/no_access.html", {"reason": "permission", "perm": perm}, status=403)
            if feature:
                from apps.subscriptions.services import has_feature

                if not has_feature(r, feature):
                    return render(request, "dashboard/upgrade.html", {"feature": feature}, status=402)
            return view(request, *args, **kwargs)

        wrapper.required_perm = perm
        return wrapper

    return deco


def hx_toast(response, message, level="success", extra=None):
    trigger = {"toast": {"message": message, "level": level}}
    if extra:
        trigger.update(extra)
    response["HX-Trigger"] = json.dumps(trigger)
    return response


def business_action(view):
    """Turn BusinessError into a toast (HTMX) or flash message instead of a 500."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except BusinessError as exc:
            if request.headers.get("HX-Request"):
                resp = HttpResponse(status=422)
                resp["HX-Reswap"] = "none"
                return hx_toast(resp, exc.message, "error")
            messages.error(request, exc.message)
            return redirect(request.META.get("HTTP_REFERER") or "dashboard:home")

    return wrapper

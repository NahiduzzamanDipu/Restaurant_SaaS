from django.conf import settings


def platform(request):
    return {
        "PLATFORM_NAME": settings.PLATFORM_NAME,
        "PUBLIC_BASE_URL": settings.PUBLIC_BASE_URL,
        "current_restaurant": getattr(request, "restaurant", None),
        "current_branch": getattr(request, "branch", None),
        "current_branches": getattr(request, "branches", []),
        "current_membership": getattr(request, "membership", None),
    }

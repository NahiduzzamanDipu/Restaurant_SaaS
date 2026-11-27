from apps.core.utils import client_ip

from .models import AuditLog


def audit(action, *, request=None, user=None, restaurant=None, obj=None, changes=None):
    """Record an audit entry. Never raises – auditing must not break the operation."""
    try:
        if request is not None:
            user = user or (request.user if request.user.is_authenticated else None)
            restaurant = restaurant or getattr(request, "restaurant", None)
        AuditLog.objects.create(
            restaurant=restaurant,
            user=user,
            action=action,
            object_type=obj.__class__.__name__ if obj is not None else "",
            object_id=str(getattr(obj, "pk", "") or ""),
            object_repr=str(obj)[:200] if obj is not None else "",
            changes=_jsonable(changes or {}),
            ip_address=client_ip(request) if request is not None else "",
        )
    except Exception:  # pragma: no cover
        import logging

        logging.getLogger(__name__).exception("audit log failed")


def _jsonable(data):
    import json

    return json.loads(json.dumps(data, default=str))

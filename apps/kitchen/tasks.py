from datetime import timedelta

from celery import shared_task
from django.core.cache import cache
from django.utils import timezone


@shared_task
def check_kitchen_delays():
    """Alert managers about tickets older than the restaurant's overdue threshold (once per ticket)."""
    from apps.notifications.services import notify_staff

    from .models import KitchenTicket

    now = timezone.now()
    alerts = 0
    for t in (KitchenTicket.objects.select_related("restaurant__settings", "branch", "order", "station")
              .filter(status__in=[KitchenTicket.Status.NEW, KitchenTicket.Status.IN_PROGRESS])[:500]):
        limit = t.restaurant.settings.kitchen_overdue_minutes
        if t.created_at > now - timedelta(minutes=limit):
            continue
        key = f"kdelay:{t.pk}:{t.version}"
        if not cache.add(key, 1, timeout=3600 * 6):
            continue
        notify_staff(t.restaurant, event="kitchen_delay", branch=t.branch, level="danger", perm="kitchen.manage",
                     title=f"Kitchen delay · #{t.order.number}",
                     body=f"{t.station or 'Kitchen'}: waiting {int((now - t.created_at).total_seconds() // 60)} min",
                     link="/dashboard/kitchen/")
        alerts += 1
    return alerts

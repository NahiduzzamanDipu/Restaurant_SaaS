from datetime import timedelta

from celery import shared_task
from django.db.models import F
from django.utils import timezone


@shared_task
def scan_low_stock_and_expiry():
    from apps.notifications.services import notify_staff

    from .models import BranchStock, StockBatch

    alerts = 0
    low = (BranchStock.objects.select_related("ingredient", "branch", "restaurant")
           .filter(quantity__lte=F("ingredient__min_stock"), low_stock_alerted_at__isnull=True))
    for s in low[:500]:
        notify_staff(s.restaurant, event="low_stock", branch=s.branch, level="warning", perm="inventory.manage",
                     title=f"Low stock: {s.ingredient.name}", body=f"{s.quantity} {s.ingredient.unit} left.",
                     link="/dashboard/inventory/")
        s.low_stock_alerted_at = timezone.now()
        s.save(update_fields=["low_stock_alerted_at"])
        alerts += 1
    soon = timezone.localdate() + timedelta(days=3)
    for b in (StockBatch.objects.select_related("ingredient", "branch", "restaurant")
              .filter(expiry_date__lte=soon, remaining__gt=0)[:200]):
        notify_staff(b.restaurant, event="expiry_alert", branch=b.branch, level="warning", perm="inventory.manage",
                     title=f"Expiring: {b.ingredient.name}", body=f"Batch {b.batch_no or b.pk} expires {b.expiry_date}.",
                     link="/dashboard/inventory/")
        alerts += 1
    return alerts

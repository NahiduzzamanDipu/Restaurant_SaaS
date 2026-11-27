from datetime import timedelta

from celery import shared_task
from django.utils import timezone


@shared_task
def send_reservation_reminders():
    from apps.notifications.services import send_message

    from .models import Reservation

    now = timezone.now()
    due = Reservation.objects.select_related("restaurant").filter(
        status=Reservation.Status.CONFIRMED, reminder_sent_at__isnull=True,
        starts_at__gte=now, starts_at__lte=now + timedelta(hours=2))
    count = 0
    for r in due[:200]:
        send_message(r.restaurant, event="reservation_reminder", channel="sms", recipient=r.phone,
                     context={"reservation": r}, dedup_key=f"resv-remind-{r.pk}")
        r.reminder_sent_at = now
        r.save(update_fields=["reminder_sent_at"])
        count += 1
    return count

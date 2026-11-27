from celery import shared_task
from django.utils import timezone


@shared_task
def deliver_webhook(delivery_id):
    from .models import WebhookDelivery
    from .services import send_webhook

    d = WebhookDelivery.objects.select_related("webhook").filter(pk=delivery_id).first()
    if not d or d.status == "success":
        return "skip"
    return "ok" if send_webhook(d) else "failed"


@shared_task
def retry_failed_webhooks():
    from .models import WebhookDelivery

    ids = list(WebhookDelivery.objects.filter(status="failed", next_retry_at__lte=timezone.now())
               .values_list("pk", flat=True)[:100])
    for pk in ids:
        deliver_webhook.delay(pk)
    return len(ids)

from datetime import timedelta

from celery import shared_task
from django.utils import timezone

MAX_ATTEMPTS = 5


@shared_task(bind=True, max_retries=MAX_ATTEMPTS, default_retry_delay=30)
def deliver_notification(self, log_id):
    from .models import NotificationLog
    from .services import deliver

    log = NotificationLog.objects.select_related("restaurant").filter(pk=log_id).first()
    if not log or log.status == NotificationLog.Status.SENT:
        return "skip"
    ok = deliver(log)
    if not ok and log.status == NotificationLog.Status.FAILED and log.attempts < MAX_ATTEMPTS:
        try:
            raise self.retry(countdown=30 * log.attempts)
        except self.MaxRetriesExceededError:  # pragma: no cover
            return "failed"
        except Exception:
            # In eager mode retry raises Retry; swallow so the request path isn't broken.
            return "retry-scheduled"
    return "sent" if ok else "failed"


@shared_task
def retry_failed_notifications():
    from .models import NotificationLog

    cutoff = timezone.now() - timedelta(days=1)
    ids = list(NotificationLog.objects.filter(status=NotificationLog.Status.FAILED, attempts__lt=MAX_ATTEMPTS,
                                              created_at__gte=cutoff).values_list("pk", flat=True)[:200])
    for pk in ids:
        deliver_notification.delay(pk)
    return len(ids)

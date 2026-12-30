"""Centralised notification entry points.

- ``notify_staff``     → in-app notification + realtime push to the branch staff group
- ``send_message``     → queued SMS/email via Celery with retries, dedup and delivery logs
"""

import logging

from django.db import IntegrityError, transaction
from django.template import Context, Template, TemplateSyntaxError

from .models import Notification, NotificationLog, NotificationTemplate

logger = logging.getLogger(__name__)

DEFAULT_TEMPLATES = {
    ("order_placed", "sms"): "{{ restaurant.name }}: order #{{ order.number }} received. Track: {{ link }}",
    ("order_confirmed", "sms"): "{{ restaurant.name }}: your order #{{ order.number }} is confirmed.",
    ("order_ready", "sms"): "{{ restaurant.name }}: order #{{ order.number }} is ready!",
    ("order_rejected", "sms"): "{{ restaurant.name }}: sorry, order #{{ order.number }} could not be accepted.",
    ("payment_received", "sms"): "{{ restaurant.name }}: payment of {{ amount }} received for #{{ order.number }}.",
    ("refund_processed", "sms"): "{{ restaurant.name }}: refund of {{ amount }} processed for #{{ order.number }}.",
    ("reservation_received", "sms"): "{{ restaurant.name }}: reservation request {{ reservation.code }} received.",
    ("reservation_confirmed", "sms"): (
        "{{ restaurant.name }}: table for {{ reservation.party_size }} confirmed on {{ reservation.date }} "
        "at {{ reservation.time|time:'H:i' }}. Code {{ reservation.code }}"
    ),
    ("reservation_reminder", "sms"): (
        "Reminder: {{ restaurant.name }} reservation today at {{ reservation.time|time:'H:i' }}."
    ),
    ("reservation_cancelled", "sms"): "{{ restaurant.name }}: reservation {{ reservation.code }} cancelled.",
    ("loyalty_reward", "sms"): "{{ restaurant.name }}: you earned {{ points }} points! Balance {{ balance }}.",
    ("otp", "sms"): "Your {{ restaurant.name }} verification code is {{ code }}. Valid 5 minutes.",
    ("subscription", "email"): "{{ message }}",
    ("staff_invite", "email"): "You were invited to join {{ restaurant.name }}. Accept: {{ link }}",
}


def render_template(restaurant, event, channel, context):
    tpl = (NotificationTemplate.objects.filter(restaurant=restaurant, event=event, channel=channel, is_active=True)
           .first() or NotificationTemplate.objects.filter(restaurant__isnull=True, event=event, channel=channel,
                                                           is_active=True).first())
    if tpl:
        subject_src, body_src = tpl.subject, tpl.body
    else:
        body_src = DEFAULT_TEMPLATES.get((event, channel))
        subject_src = event.replace("_", " ").title()
    if not body_src:
        return None, None
    ctx = Context(context, autoescape=False)
    try:
        return Template(subject_src or "").render(ctx), Template(body_src).render(ctx)
    except TemplateSyntaxError:
        logger.warning("Invalid notification template syntax for event=%s channel=%s", event, channel)
        return None, None


def notify_staff(restaurant, *, event, title, body="", branch=None, link="", level="info", perm="", user=None):
    n = Notification.objects.create(restaurant=restaurant, branch=branch, event=event, title=(title or "")[:150],
                                    body=(body or "")[:500], link=link, level=level, required_perm=perm, user=user)
    if branch is not None:
        from apps.ordering.events import publish

        publish("notification", restaurant_id=restaurant.pk, branch_id=branch.pk, customer=False,
                data={"id": n.pk, "title": n.title, "body": n.body, "level": level, "link": link, "event": event,
                      "perm": perm})
    return n


def send_message(restaurant, *, event, channel, recipient, context, dedup_key=None, force=False):
    """Queue a customer/staff message. Returns the NotificationLog (or None when skipped)."""
    recipient = (recipient or "").strip()
    if not recipient:
        return None
    if channel == "sms" and restaurant is not None and not force:
        if not getattr(restaurant.settings, "sms_notifications_enabled", False):
            return None
    context = {"restaurant": restaurant, **context}
    subject, body = render_template(restaurant, event, channel, context)
    if body is None:
        return None
    try:
        with transaction.atomic():
            log = NotificationLog.objects.create(
                restaurant=restaurant, event=event, channel=channel, recipient=recipient, subject=subject or "",
                body=body, dedup_key=dedup_key,
            )
    except IntegrityError:
        return None  # duplicate prevented

    from .tasks import deliver_notification

    transaction.on_commit(lambda: deliver_notification.delay(log.pk))
    return log


def deliver(log):
    from django.utils import timezone

    from .providers import EmailProvider, ProviderError, get_sms_provider

    log.attempts += 1
    try:
        if log.channel == "sms":
            provider = get_sms_provider(log.restaurant)
            ok, resp = provider.send(log.recipient, log.body)
            log.provider = provider.name
        elif log.channel == "email":
            ok, resp = EmailProvider().send(log.recipient, log.subject, log.body)
            log.provider = "email"
        else:
            ok, resp = False, f"channel {log.channel} not yet supported"
            log.status = NotificationLog.Status.SKIPPED
    except ProviderError as exc:
        ok, resp = False, str(exc)
    log.provider_response = resp or ""
    if ok:
        log.status = NotificationLog.Status.SENT
        log.sent_at = timezone.now()
        log.error = ""
    elif log.status != NotificationLog.Status.SKIPPED:
        log.status = NotificationLog.Status.FAILED
        log.error = (resp or "")[:500]
    log.save()
    return ok

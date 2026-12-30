import hashlib
import hmac
import json
import time
import urllib.parse
import urllib.request
from datetime import timedelta

from django.db import IntegrityError
from django.utils import timezone

from .models import Integration, IntegrationLog, Webhook, WebhookDelivery

# Realtime event name -> public webhook event name
WEBHOOK_EVENTS = {
    "order.created": "order.created",
    "order.updated": "order.updated",
    "order.status": "order.status_changed",
    "item.status": "order.item_status_changed",
    "payment.received": "payment.received",
    "refund.processed": "refund.processed",
    "reservation.created": "reservation.created",
    "reservation.updated": "reservation.updated",
}


def dispatch_webhooks(restaurant_id, event_type, payload):
    name = WEBHOOK_EVENTS.get(event_type)
    if not name:
        return 0
    from .tasks import deliver_webhook

    count = 0
    for hook in Webhook.objects.filter(restaurant_id=restaurant_id, is_active=True):
        if not hook.wants(name):
            continue
        try:
            d = WebhookDelivery.objects.create(webhook=hook, event=name, event_id=payload["event_id"],
                                               payload={"event": name, **payload})
        except IntegrityError:
            continue
        deliver_webhook.delay(d.pk)
        count += 1
    return count


def sign(secret, body: bytes, ts: str):
    return hmac.new((secret or "").encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()


def is_valid_webhook_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def send_webhook(delivery):
    hook = delivery.webhook
    delivery.attempts += 1
    if not is_valid_webhook_url(hook.url):
        delivery.response_code = None
        delivery.response_body = "Invalid webhook URL (must use http or https)"
        delivery.status = "dead"
        delivery.next_retry_at = None
        delivery.save()
        return False
    body = json.dumps(delivery.payload, default=str).encode()
    ts = str(int(time.time()))
    req = urllib.request.Request(hook.url.strip(), data=body, method="POST", headers={
        "Content-Type": "application/json",
        "X-Webhook-Event": delivery.event,
        "X-Webhook-Id": delivery.event_id,
        "X-Webhook-Timestamp": ts,
        "X-Webhook-Signature": sign(hook.secret, body, ts),
        "User-Agent": "RestaurantSaaS-Webhooks/1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:  # noqa: S310 - tenant-configured URL
            delivery.response_code = resp.status
            delivery.response_body = resp.read(500).decode(errors="replace")
            ok = 200 <= resp.status < 300
    except Exception as exc:
        delivery.response_code = getattr(exc, "code", None)
        delivery.response_body = str(exc)[:500]
        ok = False
    if ok:
        delivery.status = "success"
        delivery.next_retry_at = None
    else:
        delivery.status = "dead" if delivery.attempts >= 6 else "failed"
        delivery.next_retry_at = timezone.now() + timedelta(minutes=2 ** delivery.attempts)
    delivery.save()
    return ok


def log_call(integration, action, success, latency_ms=0, status_code=None, request_summary="", response=""):
    IntegrationLog.objects.create(integration=integration, action=action, success=success, latency_ms=latency_ms,
                                  status_code=status_code, request_summary=request_summary[:500],
                                  response_summary=str(response)[:2000])
    Integration.objects.filter(pk=integration.pk).update(request_count=integration.request_count + 1)


def test_integration(integration):
    """Run a non-destructive connectivity check per provider and record the outcome."""
    started = time.monotonic()
    ok, message = False, "No test available for this provider"
    creds = integration.credentials
    try:
        if integration.provider == "bulksmsbd":
            from apps.notifications.providers import BulkSMSBDProvider

            api_key = (creds.get("api_key") or "").strip()
            sender_id = (creds.get("sender_id") or "").strip()
            if not api_key or not sender_id:
                ok, message = False, "api_key and sender_id are required"
            else:
                message = BulkSMSBDProvider(api_key, sender_id,
                                            integration.config.get("api_url") or None).balance()
                ok = "error" not in message.lower()
        elif integration.provider == "smtp":
            from django.core.mail import get_connection

            conn = get_connection()
            conn.open()
            conn.close()
            ok, message = True, "SMTP connection opened"
        elif integration.provider in ("bkash", "nagad", "sslcommerz", "stripe"):
            from apps.payments.gateways import get_gateway

            ok, message = get_gateway(integration).test()
        elif integration.provider == "browser_print":
            ok, message = True, "Browser printing needs no connection"
        elif integration.provider == "escpos_network":
            import socket

            host = (integration.config.get("host") or "").strip()
            port = int(integration.config.get("port") or 9100)
            if not host:
                ok, message = False, "Printer host is required"
            elif not (1 <= port <= 65535):
                ok, message = False, "Printer port must be between 1 and 65535"
            else:
                with socket.create_connection((host, port), timeout=3):
                    ok, message = True, f"Printer reachable at {host}:{port}"
        elif integration.provider == "google_maps":
            ok = bool(creds.get("api_key"))
            message = "API key stored" if ok else "api_key missing"
    except Exception as exc:
        ok, message = False, str(exc)
    latency = int((time.monotonic() - started) * 1000)
    integration.status = "ok" if ok else "error"
    integration.last_error = "" if ok else str(message)[:500]
    integration.last_tested_at = timezone.now()
    integration.save(update_fields=["status", "last_error", "last_tested_at", "updated_at"])
    log_call(integration, "test_connection", ok, latency, response=message)
    return ok, message

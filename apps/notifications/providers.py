"""Delivery provider adapters. Each ``send`` returns ``(success, provider_response)``.

BulkSMSBD: implemented against its public HTTP API
(``GET/POST https://bulksmsbd.net/api/smsapi?api_key=&type=text&number=&senderid=&message=``,
``response_code`` 202 = accepted). Credentials come from the tenant's SMS Integration
record or the platform-wide BULKSMSBD_* env vars. Verify against the official docs
supplied with your account before going live.
"""

import json
import logging
import urllib.parse
import urllib.request

from django.conf import settings
from django.core.mail import send_mail

logger = logging.getLogger(__name__)


class ProviderError(Exception):
    pass


def normalize_bd_phone(phone: str) -> str:
    digits = "".join(c for c in (phone or "") if c.isdigit())
    if digits.startswith("00880"):
        digits = digits[2:]
    if digits.startswith("880"):
        return digits
    if digits.startswith("0") and len(digits) == 11:
        return "88" + digits
    if len(digits) == 10 and digits.startswith("1"):
        return "880" + digits
    return digits


class ConsoleSMSProvider:
    name = "console"

    def send(self, to, message):
        logger.info("[SMS console] to=%s msg=%s", to, message)
        return True, "logged to console"


class BulkSMSBDProvider:
    name = "bulksmsbd"

    def __init__(self, api_key, sender_id, api_url=None, timeout=10):
        api_key = (api_key or "").strip()
        sender_id = (sender_id or "").strip()
        if not api_key or not sender_id:
            raise ProviderError("BulkSMSBD api_key and sender_id are required")
        self.api_key = api_key
        self.sender_id = sender_id
        self.api_url = api_url or settings.BULKSMSBD_API_URL
        self.timeout = timeout

    def send(self, to, message):
        data = urllib.parse.urlencode({
            "api_key": self.api_key, "type": "text", "number": normalize_bd_phone(to),
            "senderid": self.sender_id, "message": message,
        }).encode()
        req = urllib.request.Request(self.api_url, data=data, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 - fixed https URL
                body = resp.read().decode(errors="replace")
        except Exception as exc:
            return False, f"network error: {exc}"
        try:
            parsed = json.loads(body)
            if not isinstance(parsed, dict):
                return False, body[:500]
            code = int(parsed.get("response_code", 0))
        except (ValueError, TypeError):
            return False, body[:500]
        return code == 202, body[:500]

    def balance(self):
        url = self.api_url.replace("smsapi", "getBalanceApi") + "?" + urllib.parse.urlencode({"api_key": self.api_key})
        try:
            with urllib.request.urlopen(url, timeout=self.timeout) as resp:  # noqa: S310
                return resp.read().decode(errors="replace")
        except Exception as exc:
            return f"network error: {exc}"


def get_sms_provider(restaurant=None):
    """Tenant integration first, then platform env config, else console."""
    if restaurant is not None:
        from apps.integrations.models import Integration

        integ = Integration.objects.filter(restaurant=restaurant, kind="sms", provider="bulksmsbd",
                                           is_enabled=True).first()
        if integ:
            creds = integ.credentials
            return BulkSMSBDProvider(creds.get("api_key"), creds.get("sender_id"),
                                     integ.config.get("api_url") or None)
    if settings.SMS_PROVIDER == "bulksmsbd" and settings.BULKSMSBD_API_KEY:
        return BulkSMSBDProvider(settings.BULKSMSBD_API_KEY, settings.BULKSMSBD_SENDER_ID)
    return ConsoleSMSProvider()


class EmailProvider:
    name = "email"

    def send(self, to, subject, body):
        try:
            send_mail(subject or "Notification", body, settings.DEFAULT_FROM_EMAIL, [to], fail_silently=False)
            return True, "sent"
        except Exception as exc:
            return False, str(exc)[:500]

import hashlib
import json

from django.conf import settings
from django.db import models

from apps.core.models import TimeStampedModel
from apps.core.utils import decrypt_text, encrypt_text, secure_token


class Integration(TimeStampedModel):
    """Provider configuration. Secrets are Fernet-encrypted at rest and never rendered to templates."""

    KINDS = [
        ("payment", "Payment gateway"), ("sms", "SMS"), ("email", "Email"), ("whatsapp", "WhatsApp"),
        ("maps", "Google Maps"), ("analytics", "Analytics"), ("receipt_printer", "Receipt printer"),
        ("kitchen_printer", "Kitchen printer"), ("cash_drawer", "Cash drawer"), ("barcode", "Barcode scanner"),
        ("customer_display", "Customer display"), ("other", "Other"),
    ]
    PROVIDERS = [
        ("bulksmsbd", "BulkSMSBD"), ("smtp", "SMTP"), ("bkash", "bKash"), ("nagad", "Nagad"),
        ("sslcommerz", "SSLCommerz"), ("stripe", "Stripe"), ("google_maps", "Google Maps"),
        ("google_analytics", "Google Analytics"), ("escpos_network", "ESC/POS network printer"),
        ("browser_print", "Browser print"), ("whatsapp_cloud", "WhatsApp Cloud API"), ("custom", "Custom"),
    ]
    STATUS = [("not_configured", "Not configured"), ("ok", "Connected"), ("error", "Error"),
              ("untested", "Not tested")]

    restaurant = models.ForeignKey("tenants.Restaurant", null=True, blank=True, on_delete=models.CASCADE,
                                   related_name="integrations")
    kind = models.CharField(max_length=20, choices=KINDS)
    provider = models.CharField(max_length=20, choices=PROVIDERS)
    name = models.CharField(max_length=80, blank=True)
    is_enabled = models.BooleanField(default=False)
    config = models.JSONField(default=dict, blank=True, help_text="Non-secret settings")
    encrypted_credentials = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS, default="untested")
    last_tested_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=500, blank=True)
    request_count = models.PositiveIntegerField(default=0)
    rate_limit_per_minute = models.PositiveIntegerField(default=60)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["restaurant", "kind", "provider"], name="uniq_integration")]

    def __str__(self):
        return self.name or self.get_provider_display()

    @property
    def credentials(self):
        raw = decrypt_text(self.encrypted_credentials)
        return json.loads(raw) if raw else {}

    @credentials.setter
    def credentials(self, value):
        self.encrypted_credentials = encrypt_text(json.dumps(value or {}))

    @property
    def masked_credentials(self):
        return {k: (v[:2] + "•" * 6 + v[-2:] if isinstance(v, str) and len(v) > 6 else "••••")
                for k, v in self.credentials.items()}


class IntegrationLog(models.Model):
    integration = models.ForeignKey(Integration, on_delete=models.CASCADE, related_name="logs")
    action = models.CharField(max_length=60)
    success = models.BooleanField(default=True)
    status_code = models.IntegerField(null=True, blank=True)
    latency_ms = models.PositiveIntegerField(default=0)
    request_summary = models.CharField(max_length=500, blank=True)
    response_summary = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]


class Webhook(TimeStampedModel):
    restaurant = models.ForeignKey("tenants.Restaurant", on_delete=models.CASCADE, related_name="webhooks")
    url = models.URLField()
    events = models.JSONField(default=list, help_text="Event names, e.g. order.created; empty = all")
    secret = models.CharField(max_length=64, default=secure_token)
    is_active = models.BooleanField(default=True)
    description = models.CharField(max_length=120, blank=True)

    def __str__(self):
        return self.url

    def wants(self, event):
        return not self.events or event in self.events


class WebhookDelivery(TimeStampedModel):
    webhook = models.ForeignKey(Webhook, on_delete=models.CASCADE, related_name="deliveries")
    event = models.CharField(max_length=60)
    event_id = models.CharField(max_length=40)
    payload = models.JSONField()
    status = models.CharField(max_length=10, default="pending", db_index=True)  # pending|success|failed|dead
    response_code = models.IntegerField(null=True, blank=True)
    response_body = models.CharField(max_length=500, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_retry_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["webhook", "event_id"], name="uniq_webhook_event")]


class APIKey(TimeStampedModel):
    restaurant = models.ForeignKey("tenants.Restaurant", on_delete=models.CASCADE, related_name="api_keys")
    name = models.CharField(max_length=80)
    prefix = models.CharField(max_length=12, db_index=True)
    key_hash = models.CharField(max_length=64, unique=True)
    scopes = models.JSONField(default=list, blank=True, help_text="Empty = read-only")
    is_active = models.BooleanField(default=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    usage_count = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)

    def __str__(self):
        return f"{self.name} ({self.prefix}…)"

    @staticmethod
    def hash_key(raw):
        return hashlib.sha256(raw.encode()).hexdigest()

    @classmethod
    def generate(cls, restaurant, name, scopes=None, user=None):
        raw = "rk_" + secure_token(30)
        obj = cls.objects.create(restaurant=restaurant, name=name, prefix=raw[:10], key_hash=cls.hash_key(raw),
                                 scopes=scopes or [], created_by=user)
        return obj, raw

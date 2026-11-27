from django.utils import timezone
from rest_framework import authentication, exceptions

from apps.integrations.models import APIKey


class APIKeyUser:
    """Pseudo user for tenant API keys (no Django account behind it)."""

    is_authenticated = True
    is_active = True
    is_superuser = False
    is_staff = False
    pk = None
    id = None

    def __init__(self, key):
        self.key = key

    def __str__(self):
        return f"apikey:{self.key.prefix}"


class APIKeyAuthentication(authentication.BaseAuthentication):
    keyword = "X-API-Key"

    def authenticate(self, request):
        raw = request.headers.get(self.keyword)
        if not raw:
            return None
        key = APIKey.objects.select_related("restaurant").filter(key_hash=APIKey.hash_key(raw.strip()),
                                                                 is_active=True).first()
        if key is None:
            raise exceptions.AuthenticationFailed("Invalid API key.")
        from apps.subscriptions.services import has_feature

        if not has_feature(key.restaurant, "api"):
            raise exceptions.AuthenticationFailed("API access is not included in this restaurant's plan.")
        APIKey.objects.filter(pk=key.pk).update(last_used_at=timezone.now(), usage_count=key.usage_count + 1)
        return APIKeyUser(key), key

    def authenticate_header(self, request):
        return self.keyword

"""Map restaurant sub-domains (slug.PLATFORM_DOMAIN) and custom domains onto /r/<slug>/ URLs."""

from django.conf import settings

PASSTHROUGH = ("/static/", "/media/", "/q/", "/o/", "/ws/", "/api/", "/accounts/", "/dashboard/", "/platform/",
               "/r/", "/django-admin/")


class RestaurantDomainMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        self.base = settings.PLATFORM_DOMAIN.split(":")[0].lower()

    def __call__(self, request):
        host = request.get_host().split(":")[0].lower()
        if host and host != self.base and not host.startswith(("localhost", "127.")) and \
                not request.path_info.startswith(PASSTHROUGH):
            slug = self._slug_for(host)
            if slug:
                request.path_info = f"/r/{slug}{request.path_info}"
        return self.get_response(request)

    def _slug_for(self, host):
        from django.core.cache import cache

        from apps.tenants.models import Restaurant

        key = f"host:{host}"
        slug = cache.get(key)
        if slug is None:
            if host.endswith("." + self.base):
                sub = host[: -len(self.base) - 1]
                slug = sub if Restaurant.objects.filter(slug=sub).exists() else ""
            else:
                r = Restaurant.objects.filter(custom_domain=host).only("slug").first()
                slug = r.slug if r else ""
            cache.set(key, slug, 300)
        return slug or None

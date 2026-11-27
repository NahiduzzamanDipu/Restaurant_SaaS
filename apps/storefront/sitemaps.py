from django.contrib.sitemaps import Sitemap
from django.urls import reverse

from apps.tenants.models import Restaurant


class RestaurantSitemap(Sitemap):
    changefreq = "daily"
    priority = 0.8

    def items(self):
        return list(Restaurant.objects.filter(is_published=True, status="active").order_by("pk"))

    def location(self, obj):
        return reverse("storefront:home", args=[obj.slug])

    def lastmod(self, obj):
        return obj.updated_at


class RestaurantMenuSitemap(RestaurantSitemap):
    priority = 0.7

    def location(self, obj):
        return reverse("storefront:menu", args=[obj.slug])


SITEMAPS = {"restaurants": RestaurantSitemap, "menus": RestaurantMenuSitemap}

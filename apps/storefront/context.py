"""Ordering context shared by QR table ordering and online (takeaway/delivery) ordering."""

from dataclasses import dataclass

from django.urls import reverse

from apps.core.utils import secure_token


@dataclass
class OrderingContext:
    mode: str  # "qr" | "online"
    restaurant: object
    branch: object
    table: object = None
    session: object = None
    key: str = ""  # qr token or restaurant slug

    @property
    def cart_session_key(self):
        scope = self.session.token if self.session else f"online:{self.branch.pk}"
        return f"cart:{self.restaurant.pk}:{scope}"

    def url(self, name, *args):
        if self.mode == "qr":
            return reverse(f"storefront:qr_{name}", args=[self.key, *args])
        return reverse(f"storefront:online_{name}", args=[self.key, *args])

    @property
    def urls(self):
        """Pre-resolved URLs for templates (which can't call methods with arguments)."""
        names = ["menu", "cart", "checkout", "place"] + (["service", "orders"] if self.mode == "qr" else [])
        out = {n: self.url(n) for n in names}
        out["item"] = self.url("item", 0)[:-2]  # ".../item/" – append "<id>/"
        return out


def device_key(request):
    dk = request.session.get("device_key")
    if not dk:
        dk = secure_token(16)
        request.session["device_key"] = dk
    return dk


def my_orders(request):
    return request.session.get("my_orders", [])


def remember_order(request, token):
    lst = [t for t in request.session.get("my_orders", []) if t != token]
    lst.insert(0, token)
    request.session["my_orders"] = lst[:30]


def get_cart(request, ctx):
    return request.session.get(ctx.cart_session_key, {"lines": [], "notes": "", "coupon": ""})


def save_cart(request, ctx, cart):
    request.session[ctx.cart_session_key] = cart
    request.session.modified = True


def current_customer(request, restaurant):
    from apps.customers.models import Customer

    cid = request.session.get(f"customer:{restaurant.pk}")
    if not cid:
        return None
    return Customer.objects.filter(pk=cid, restaurant=restaurant).first()

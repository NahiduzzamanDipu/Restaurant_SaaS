from django.urls import path

from . import views as v

app_name = "storefront"


def _bind(fn, kind):
    def view(request, *args, **kwargs):
        return fn(request, kind, *args, **kwargs)

    view.__name__ = f"{fn.__name__}_{kind}"
    return view


urlpatterns = [
    path("", v.landing, name="landing"),
    path("robots.txt", v.robots, name="robots"),
    # restaurant website
    path("r/<slug:slug>/", v.site_home, name="home"),
    path("r/<slug:slug>/menu/", v.site_menu, name="menu"),
    path("r/<slug:slug>/about/", v.site_about, name="about"),
    path("r/<slug:slug>/reviews/", v.site_reviews, name="reviews"),
    path("r/<slug:slug>/reserve/", v.site_reserve, name="reserve"),
    path("r/<slug:slug>/reservation/<str:code>/", v.reservation_manage, name="reservation_manage"),
    path("r/<slug:slug>/account/", v.account, name="account"),
    path("r/<slug:slug>/favorite/<int:item_id>/", v.favorite_toggle, name="favorite_toggle"),
    # online ordering (takeaway / delivery)
    path("r/<slug:key>/order/", _bind(v.ordering_menu, "online"), name="online_menu"),
    path("r/<slug:key>/order/item/<int:item_id>/", _bind(v.ordering_item, "online"), name="online_item"),
    path("r/<slug:key>/order/cart/", _bind(v.ordering_cart, "online"), name="online_cart"),
    path("r/<slug:key>/order/checkout/", _bind(v.ordering_checkout, "online"), name="online_checkout"),
    path("r/<slug:key>/order/place/", _bind(v.ordering_place, "online"), name="online_place"),
    # QR table ordering
    path("q/<str:key>/", _bind(v.ordering_menu, "qr"), name="qr_entry"),
    path("q/<str:key>/menu/", _bind(v.ordering_menu, "qr"), name="qr_menu"),
    path("q/<str:key>/item/<int:item_id>/", _bind(v.ordering_item, "qr"), name="qr_item"),
    path("q/<str:key>/cart/", _bind(v.ordering_cart, "qr"), name="qr_cart"),
    path("q/<str:key>/checkout/", _bind(v.ordering_checkout, "qr"), name="qr_checkout"),
    path("q/<str:key>/place/", _bind(v.ordering_place, "qr"), name="qr_place"),
    path("q/<str:key>/service/", v.qr_service, name="qr_service"),
    path("q/<str:key>/orders/", v.qr_orders, name="qr_orders"),
    # tracking
    path("o/<str:token>/", v.track, name="track"),
    path("o/<str:token>/receipt/", v.track_receipt, name="track_receipt"),
    path("o/<str:token>/item/<int:item_id>/", v.track_item_sheet, name="track_item"),
    path("o/<str:token>/item/<int:item_id>/update/", v.track_item_update, name="track_item_update"),
    path("o/<str:token>/item/<int:item_id>/remove/", v.track_item_remove, name="track_item_remove"),
    path("o/<str:token>/item/<int:item_id>/request/", v.track_item_request, name="track_item_request"),
    path("o/<str:token>/cancel/", v.track_cancel, name="track_cancel"),
    path("o/<str:token>/bill/", v.track_bill, name="track_bill"),
    path("o/<str:token>/review/", v.track_review, name="track_review"),
]

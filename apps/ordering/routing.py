from django.urls import path, re_path

from . import consumers

websocket_urlpatterns = [
    path("ws/staff/<int:branch_id>/", consumers.StaffConsumer.as_asgi()),
    re_path(r"^ws/order/(?P<token>[A-Za-z0-9_\-]{10,64})/$", consumers.OrderConsumer.as_asgi()),
]

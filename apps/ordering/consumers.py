"""WebSocket consumers.

StaffConsumer  ws/staff/<branch_id>/   – session-authenticated staff; membership + branch access
                                          + permission verified server-side before joining the group.
OrderConsumer  ws/order/<token>/       – customer tracking; token is a 192-bit secret bound to one order.
"""

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.utils import timezone

from .events import order_group, staff_group

STAFF_PERMS = {"orders.view", "kitchen.use", "waiter.use", "service_requests.handle", "pos.use"}


class StaffConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        user = self.scope.get("user")
        try:
            self.branch_id = int(self.scope["url_route"]["kwargs"]["branch_id"])
        except (KeyError, ValueError):
            await self.close(code=4400)
            return
        if user is None or not user.is_authenticated:
            await self.close(code=4401)
            return
        perms = await self._authorise(user.pk, self.branch_id)
        if perms is None:
            await self.close(code=4403)
            return
        self.perms = perms
        self.group = staff_group(self.branch_id)
        await self.channel_layer.group_add(self.group, self.channel_name)
        await self.accept()
        await self.send_json({"type": "hello", "server_time": timezone.now().isoformat()})

    @database_sync_to_async
    def _authorise(self, user_id, branch_id):
        from apps.accounts.models import StaffMembership
        from apps.tenants.models import Branch

        branch = Branch.objects.filter(pk=branch_id, is_active=True).first()
        if branch is None:
            return None
        m = StaffMembership.objects.filter(user_id=user_id, restaurant_id=branch.restaurant_id, is_active=True).first()
        if m is None or not m.can_access_branch(branch_id):
            return None
        perms = m.permissions
        if not perms & STAFF_PERMS:
            return None
        return perms

    async def disconnect(self, code):
        if hasattr(self, "group"):
            await self.channel_layer.group_discard(self.group, self.channel_name)

    async def receive_json(self, content, **kwargs):
        kind = content.get("type")
        if kind == "ping":
            await self.send_json({"type": "pong", "server_time": timezone.now().isoformat()})
        elif kind == "catchup":
            events = await self._events_since(content.get("since"))
            for e in events:
                await self.send_json(e)

    @database_sync_to_async
    def _events_since(self, since):
        from django.utils.dateparse import parse_datetime

        from .models import RealtimeEvent

        dt = parse_datetime(since) if since else None
        if dt is None:
            return []
        qs = RealtimeEvent.objects.filter(branch_id=self.branch_id, created_at__gt=dt).order_by("created_at")[:200]
        return [e.payload for e in qs]

    async def rt_event(self, event):
        payload = event["payload"]
        perm = (payload.get("data") or {}).get("perm")
        if perm and perm not in self.perms:
            return
        await self.send_json(payload)


class OrderConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        token = self.scope["url_route"]["kwargs"].get("token", "")
        if not token or len(token) > 64 or not await self._order_exists(token):
            await self.close(code=4404)
            return
        self.group = order_group(token)
        await self.channel_layer.group_add(self.group, self.channel_name)
        await self.accept()
        await self.send_json({"type": "hello"})

    @database_sync_to_async
    def _order_exists(self, token):
        from .models import Order

        return Order.objects.filter(access_token=token).exists()

    async def disconnect(self, code):
        if hasattr(self, "group"):
            await self.channel_layer.group_discard(self.group, self.channel_name)

    async def receive_json(self, content, **kwargs):
        if content.get("type") == "ping":
            await self.send_json({"type": "pong"})

    async def rt_event(self, event):
        await self.send_json(event["payload"])

"""Real-time event publishing.

Events are persisted (RealtimeEvent) and broadcast *after* the DB transaction commits,
so screens never see an order that was rolled back. Each event carries a unique
``event_id`` that clients use to drop duplicates after reconnecting.

Groups:
  staff.b<branch_id>   – every authorised staff screen of a branch (manager/cashier/kitchen/waiter)
  order.<access_token> – the customer's tracking screen for one order
"""

import logging
import uuid

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction

logger = logging.getLogger(__name__)


def staff_group(branch_id):
    return f"staff.b{branch_id}"


def order_group(access_token):
    return f"order.{access_token}"


def order_summary(order):
    return {
        "id": order.pk,
        "number": order.number,
        "status": order.status,
        "status_label": order.get_status_display(),
        "payment_status": order.payment_status,
        "table": order.table.number if order.table_id else None,
        "total": str(order.total),
        "due": str(order.due_amount),
        "source": order.source,
        "order_type": order.order_type,
        "version": order.version,
    }


def publish(event_type, *, restaurant_id, branch_id, order=None, data=None, customer=True, staff=True):
    event_id = uuid.uuid4().hex
    payload = {"event_id": event_id, "type": event_type, "data": data or {}}
    if order is not None:
        payload["order"] = order_summary(order)

    def _send():
        from .models import RealtimeEvent

        try:
            RealtimeEvent.objects.create(
                event_id=event_id, restaurant_id=restaurant_id, branch_id=branch_id,
                order=order if order is not None and order.pk else None, event_type=event_type, payload=payload,
            )
        except Exception:  # pragma: no cover
            logger.exception("persisting realtime event failed")
        layer = get_channel_layer()
        if layer is None:
            return
        try:
            if staff and branch_id:
                async_to_sync(layer.group_send)(staff_group(branch_id), {"type": "rt.event", "payload": payload})
            if customer and order is not None:
                async_to_sync(layer.group_send)(order_group(order.access_token),
                                                {"type": "rt.event", "payload": _customer_payload(payload)})
        except Exception:  # Redis down – clients fall back to polling
            logger.exception("realtime broadcast failed for %s", event_type)
        try:
            from apps.integrations.services import dispatch_webhooks

            dispatch_webhooks(restaurant_id, event_type, payload)
        except Exception:  # pragma: no cover
            logger.exception("webhook dispatch failed")

    transaction.on_commit(_send)
    return event_id


def _customer_payload(payload):
    """Customers only receive order-level info, never staff-only data."""
    safe = {"event_id": payload["event_id"], "type": payload["type"]}
    if "order" in payload:
        o = payload["order"]
        safe["order"] = {k: o[k] for k in ("number", "status", "status_label", "payment_status", "total", "due",
                                            "version")}
    data = payload.get("data") or {}
    safe["data"] = {k: v for k, v in data.items() if k in ("item_id", "item_status", "message", "request_id")}
    return safe

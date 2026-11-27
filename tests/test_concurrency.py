"""Real parallel requests against MySQL row locks / unique constraints."""

import threading

import pytest
from django.db import connection

from apps.core.exceptions import BusinessError
from apps.ordering.models import Order
from apps.ordering.services.orders import create_order

pytestmark = pytest.mark.django_db(transaction=True)


def _run_parallel(n, fn):
    results, barrier = [], threading.Barrier(n)

    def worker():
        barrier.wait()
        try:
            results.append(fn())
        except BusinessError as e:
            results.append(e)
        finally:
            connection.close()

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return results


def test_concurrent_submits_create_one_order(ta):
    def place():
        return create_order(restaurant=ta["r"], branch=ta["branch"], lines=[{"item_id": ta["burger"].pk}],
                            table=ta["table"], idempotency_key="double-tap")

    results = _run_parallel(4, place)
    orders = {r.pk for r in results if isinstance(r, Order)}
    assert len(orders) == 1
    assert Order.objects.filter(restaurant=ta["r"]).count() == 1


def test_concurrent_orders_cannot_oversell_last_portion(ta):
    ta["fries"].track_stock, ta["fries"].stock_qty = True, 1
    ta["fries"].save()

    def place():
        return create_order(restaurant=ta["r"], branch=ta["branch"], lines=[{"item_id": ta["fries"].pk}])

    results = _run_parallel(3, place)
    assert sum(isinstance(r, Order) for r in results) == 1
    ta["fries"].refresh_from_db()
    assert ta["fries"].stock_qty == 0


def test_concurrent_orders_get_unique_numbers(ta):
    def place():
        return create_order(restaurant=ta["r"], branch=ta["branch"], lines=[{"item_id": ta["burger"].pk}])

    results = _run_parallel(5, place)
    numbers = [r.number for r in results if isinstance(r, Order)]
    assert len(numbers) == 5 and len(set(numbers)) == 5

import os

from celery import Celery
from celery.schedules import crontab

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

app = Celery("restaurant_saas")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()

app.conf.beat_schedule = {
    "subscriptions-daily-lifecycle": {
        "task": "apps.subscriptions.tasks.process_subscription_lifecycle",
        "schedule": crontab(hour=0, minute=15),
    },
    "inventory-low-stock-scan": {
        "task": "apps.inventory.tasks.scan_low_stock_and_expiry",
        "schedule": crontab(minute=0, hour="*/6"),
    },
    "reservations-reminders": {
        "task": "apps.reservations.tasks.send_reservation_reminders",
        "schedule": crontab(minute="*/15"),
    },
    "kitchen-delay-alerts": {
        "task": "apps.kitchen.tasks.check_kitchen_delays",
        "schedule": crontab(minute="*/2"),
    },
    "webhooks-retry": {
        "task": "apps.integrations.tasks.retry_failed_webhooks",
        "schedule": crontab(minute="*/5"),
    },
    "notifications-retry": {
        "task": "apps.notifications.tasks.retry_failed_notifications",
        "schedule": crontab(minute="*/10"),
    },
}

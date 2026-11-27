from celery import shared_task


@shared_task
def process_subscription_lifecycle():
    from .services import process_lifecycle

    return process_lifecycle()

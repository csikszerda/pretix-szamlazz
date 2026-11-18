import logging

from pretix.base.services.tasks import EventTask
from pretix.celery_app import app

from . import invoicing

logger = logging.getLogger(__name__)


@app.task(base=EventTask, bind=True, max_retries=10, acks_late=True)
def sync_order(self, event, order_id: int):
    result = invoicing.sync(order_id)
    if result == invoicing.WAIT:
        # 30 s, 1 min, 2 min, ... up to an hour. After that the periodic task keeps trying.
        raise self.retry(countdown=min(30 * 2 ** self.request.retries, 3600))
    return result


def enqueue(order):
    try:
        sync_order.apply_async(kwargs={"event": order.event_id, "order_id": order.pk})
    except Exception:
        # The order is still flagged as needing a sync, so the periodic task will pick it up.
        logger.exception("Could not queue the szamlazz.hu invoice update for order %s", order.code)

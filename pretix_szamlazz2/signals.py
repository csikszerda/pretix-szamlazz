# NOTE: This plugin is only set up to do the basic invoicing for Csíkszerda.
# If you use it, make sure you adjust it your needs!
# We take no responsibility for any problems if you use it.

import datetime
import logging

from django.dispatch import receiver
from django.template.loader import get_template
from django.templatetags.static import static
from django.urls import resolve, reverse
from django.utils.html import format_html
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _
from django_scopes import scopes_disabled

from pretix.base.logentrytypes import OrderLogEntryType, log_entry_types
from pretix.base.models import Order
from pretix.base.signals import (
    order_canceled, order_changed, order_paid, order_reactivated, periodic_task,
)
from pretix.control.signals import nav_event, nav_event_settings, order_info
from pretix.presale.signals import html_head

from . import invoicing
from .models import SzamlazzDocument, SzamlazzOrder
from .pretix_types import EventRequest

logger = logging.getLogger(__name__)


@receiver(order_paid, dispatch_uid="szamlazz_order_paid")
@receiver(order_canceled, dispatch_uid="szamlazz_order_canceled")
@receiver(order_changed, dispatch_uid="szamlazz_order_changed")
@receiver(order_reactivated, dispatch_uid="szamlazz_order_reactivated")
def szamlazz_order_updated(sender, order: Order, **kwargs):
    invoicing.request_sync(order)


@log_entry_types.new_from_dict({
    "pretix_szamlazz2.invoice.issued": _("szamlazz.hu invoice {number} was issued and emailed to {email}."),
    "pretix_szamlazz2.storno.issued": _("szamlazz.hu storno invoice {number} was issued for invoice {corrects}."),
    "pretix_szamlazz2.invoice.failed": _("szamlazz.hu invoice could not be issued: {error}"),
    "pretix_szamlazz2.storno.failed": _("szamlazz.hu storno invoice could not be issued: {error}"),
    "pretix_szamlazz2.invoice.imported": _("Existing szamlazz.hu invoice {number} was linked to this order."),
    "pretix_szamlazz2.retry": _("szamlazz.hu invoicing was retried."),
})
class SzamlazzLogEntryType(OrderLogEntryType):
    pass


@receiver(html_head, dispatch_uid="szamlazz_html_head")
def szamlazz_html_head(sender, request, **kwargs):
    # Checks Hungarian tax numbers in the invoice address form before it is sent.
    return format_html('<script src="{}" async></script>', static("pretix_szamlazz2/hu-tax-number.js"))


@receiver(order_info, dispatch_uid="szamlazz_order_info")
def szamlazz_order_info(sender, request: EventRequest, order: Order, **kwargs):
    docs = list(SzamlazzDocument.objects.filter(order=order).select_related("corrects").prefetch_related("corrections"))
    state = SzamlazzOrder.objects.filter(order=order).first()
    can_retry = request.user.has_event_permission(request.organizer, request.event, "event.orders:write",
                                                  request=request)
    return get_template("pretix_szamlazz2/order_info.html").render({
        "event": sender,
        "order": order,
        "docs": docs,
        "state": state,
        "can_retry": can_retry,
        "has_failed": any(d.state == SzamlazzDocument.STATE_FAILED for d in docs),
        "not_handled": invoicing.not_handled(order),
        "invoices_testmode": invoicing.invoices_testmode(sender),
    }, request=request)


@receiver(nav_event, dispatch_uid="szamlazz_nav")
def szamlazz_nav(sender, request: EventRequest, **kwargs):
    if not request.user.has_event_permission(request.organizer, request.event, "event.orders:read", request=request):
        return []
    url = resolve(request.path_info)
    return [{
        "label": "Számlázz.hu",
        "url": reverse("plugins:pretix_szamlazz2:documents", kwargs={
            "event": request.event.slug,
            "organizer": request.event.organizer.slug,
        }),
        "icon": "file-text-o",
        "active": url.namespace == "plugins:pretix_szamlazz2" and url.url_name != "settings",
    }]


@receiver(nav_event_settings, dispatch_uid="szamlazz_nav_settings")
def szamlazz_nav_settings(sender, request: EventRequest, **kwargs):
    if not request.user.has_event_permission(request.organizer, request.event, "event.settings.general:write",
                                             request=request):
        return []
    url = resolve(request.path_info)
    return [{
        "label": "Számlázz.hu",
        "url": reverse("plugins:pretix_szamlazz2:settings", kwargs={
            "event": request.event.slug,
            "organizer": request.event.organizer.slug,
        }),
        "active": url.namespace == "plugins:pretix_szamlazz2" and url.url_name == "settings",
    }]


@receiver(periodic_task, dispatch_uid="szamlazz_periodic")
def szamlazz_periodic(sender, **kwargs):
    """Safety net: pick up orders whose background job was lost or gave up retrying."""
    from .tasks import enqueue

    cutoff = now() - datetime.timedelta(minutes=15)
    with scopes_disabled():
        pending = (SzamlazzOrder.objects
                   .filter(needs_sync=True, sync_requested__lt=cutoff)
                   .exclude(last_synced__gt=cutoff)
                   .select_related("order", "order__event")[:100])
        for state in pending:
            if "pretix_szamlazz2" in state.order.event.get_plugins():
                enqueue(state.order)

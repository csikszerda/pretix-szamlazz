import datetime

from django import forms
from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Exists, OuterRef
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import ListView

from pretix.base.forms import SecretKeySettingsField, SettingsForm
from pretix.base.models import Event, Order
from pretix.control.permissions import EventPermissionRequiredMixin
from pretix.control.views.event import EventSettingsFormView, EventSettingsViewMixin

from . import invoicing
from .models import SzamlazzDocument, SzamlazzOrder
from .pretix_types import EventRequest


class DocumentListView(EventPermissionRequiredMixin, ListView):
    """All szamlazz.hu invoices and storno invoices of the event, newest first."""

    request: EventRequest  # pyrefly: ignore[bad-override-mutable-attribute]
    template_name = "pretix_szamlazz2/documents.html"
    permission = "event.orders:read"
    context_object_name = "docs"
    paginate_by = 50

    def get_queryset(self):
        qs = (SzamlazzDocument.objects
              .filter(order__event=self.request.event)
              .select_related("order", "corrects")
              .order_by("-id"))
        state = self.request.GET.get("state")
        if state in dict(SzamlazzDocument.STATES):
            qs = qs.filter(state=state)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        event = self.request.event
        counts = dict(SzamlazzDocument.objects.filter(order__event=event)
                      .values_list("state").annotate(n=Count("id")).order_by())
        ctx["states"] = [(key, label, counts.get(key, 0)) for key, label in SzamlazzDocument.STATES]
        ctx["state"] = self.request.GET.get("state", "")
        # Paid orders that should have an invoice but have none issued (and none on its way).
        has_invoice = SzamlazzDocument.objects.filter(
            order=OuterRef("pk"), kind=SzamlazzDocument.KIND_INVOICE,
            state__in=(SzamlazzDocument.STATE_ISSUED, SzamlazzDocument.STATE_PENDING, SzamlazzDocument.STATE_SENDING),
        )
        since = event.settings.get(invoicing.SINCE_SETTING, as_type=datetime.datetime)
        ctx["old_plugin_enabled"] = invoicing.OLD_PLUGIN in event.get_plugins()
        ctx["missing"] = [] if ctx["old_plugin_enabled"] or since is None else list(
            Order.objects
            .filter(event=event, status=Order.STATUS_PAID, total__gt=0, datetime__gte=since)
            .filter(**({} if invoicing.invoices_testmode(event) else {"testmode": False}))
            .exclude(Exists(has_invoice))
            .order_by("datetime")
            .values_list("code", flat=True)[:200])
        ctx["waiting"] = SzamlazzOrder.objects.filter(order__event=event, needs_sync=True).count()
        ctx["can_retry"] = self.request.user.has_event_permission(
            self.request.organizer, event, "event.orders:write", request=self.request)
        return ctx


class SyncView(EventPermissionRequiredMixin, View):
    """Retry failed documents of an order and bring its invoices up to date now."""

    permission = "event.orders:write"

    def post(self, request: EventRequest, *args, **kwargs):
        try:
            order = Order.objects.get(event=request.event, code=kwargs["code"])
        except Order.DoesNotExist:
            raise Http404()
        with transaction.atomic():
            SzamlazzDocument.objects.filter(order=order, state=SzamlazzDocument.STATE_FAILED).update(
                state=SzamlazzDocument.STATE_PENDING, error="")
            SzamlazzOrder.objects.filter(order=order).update(last_error="")
            invoicing.request_sync(order)
            order.log_action("pretix_szamlazz2.retry", user=request.user)
        messages.success(request, _("The order's szamlazz.hu invoices are being updated. Reload the page in a "
                                    "moment to see the result."))
        if request.POST.get("next") == "documents":
            return redirect(reverse("plugins:pretix_szamlazz2:documents", kwargs={
                "organizer": request.organizer.slug, "event": request.event.slug}))
        return redirect(reverse("control:event.order", kwargs={
            "organizer": request.organizer.slug, "event": request.event.slug, "code": order.code}))


def setting_problems(event) -> list:
    """pretix invoice settings that don't fit invoicing through szamlazz.hu, named as in pretix's invoice settings."""
    s = event.settings
    problems = []
    if s.invoice_generate != "False":
        problems.append(_("pretix also makes its own invoices. Set “Generate invoices” to no, so customers only get "
                          "the szamlazz.hu invoice."))
    if not (s.invoice_address_asked and s.invoice_address_required):
        problems.append(_("szamlazz.hu needs a postcode, city and street. Turn on “Ask for invoice address” and "
                          "“Require invoice address”."))
    if not s.invoice_name_required:
        problems.append(_("Every invoice needs a name. Turn on “Require customer name”."))
    if not s.invoice_address_vatid or "HU" not in (s.invoice_address_vatid_required_countries or []):
        problems.append(_("Hungarian business customers must give their tax number. Turn on “Ask for VAT ID” and "
                          "add Hungary to “Require VAT ID in”."))
    return problems


class AgentKeyForm(SettingsForm):
    szamlazz2_agent_key = SecretKeySettingsField(
        label=_("Számla Agent key"),
        help_text=_("From szamlazz.hu: Settings → Számla Agent keys. Invoices for this event are issued with "
                    "this key, so on the account it belongs to. Copying the event copies the key too."),
        required=False,
    )
    szamlazz2_invoice_testmode = forms.BooleanField(
        label=_("Invoice test mode orders"),
        help_text=_("Only with the key of a szamlazz.hu test account: with a real account's key, test orders would "
                    "get real invoices. Turn it off before the event goes live with a real key."),
        required=False,
    )


class SettingsView(EventSettingsViewMixin, EventSettingsFormView):
    request: EventRequest  # pyrefly: ignore[bad-override-mutable-attribute]
    model = Event
    form_class = AgentKeyForm
    template_name = "pretix_szamlazz2/settings.html"
    permission = "event.settings.general:write"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["setting_problems"] = setting_problems(self.request.event)
        return ctx

    def get_success_url(self) -> str:
        return reverse("plugins:pretix_szamlazz2:settings", kwargs={
            "organizer": self.request.organizer.slug, "event": self.request.event.slug})

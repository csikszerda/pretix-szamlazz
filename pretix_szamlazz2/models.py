from typing import TYPE_CHECKING

from django.db import models
from django.utils.translation import gettext_lazy as _, pgettext_lazy
from django_scopes import ScopedManager
from pretix.base.models import Order

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager


class SzamlazzOrder(models.Model):
    """Per-order bookkeeping: whether the order's szamlazz.hu documents need to be brought up to date.

    The flag is set in the same database transaction as the order change, so a change can't be
    lost even if the background job never runs; the periodic task picks up anything left over.
    The row also serves as the lock that keeps two jobs from working on the same order at once.
    """

    order = models.OneToOneField(Order, on_delete=models.CASCADE, related_name="szamlazz")
    needs_sync = models.BooleanField(default=False)
    sync_requested = models.DateTimeField(null=True)
    last_synced = models.DateTimeField(null=True)
    # Whether szamlazz.hu was asked for invoices issued before this plugin kept records (orders
    # from before it was installed). Until then nothing is issued for the order, so an invoice that
    # already exists is never issued a second time.
    checked_existing = models.BooleanField(default=False)
    # Problems that aren't tied to one document, e.g. szamlazz.hu refusing the lookup.
    last_error = models.TextField(blank=True)

    objects = ScopedManager(organizer="order__event__organizer")


class SzamlazzDocument(models.Model):
    """An invoice or storno invoice on szamlazz.hu, or one we intend to create."""

    KIND_INVOICE = "invoice"
    KIND_STORNO = "storno"
    KINDS = (
        (KIND_INVOICE, _("Invoice")),
        (KIND_STORNO, _("Storno invoice")),
    )

    # Not sent yet.
    STATE_PENDING = "pending"
    # A request was sent and we don't know the outcome yet (or the job was interrupted). Before
    # sending again, szamlazz.hu is asked whether the document exists, so it is never created twice.
    STATE_SENDING = "sending"
    STATE_ISSUED = "issued"
    # szamlazz.hu refused it. Needs a person to look at the error and retry.
    STATE_FAILED = "failed"
    # Never sent and no longer needed, e.g. the order was cancelled before the invoice went out.
    STATE_SKIPPED = "skipped"
    STATES = (
        (STATE_PENDING, pgettext_lazy("szamlazz", "Waiting to be sent")),
        (STATE_SENDING, pgettext_lazy("szamlazz", "Sending")),
        (STATE_ISSUED, pgettext_lazy("szamlazz", "Issued")),
        (STATE_FAILED, pgettext_lazy("szamlazz", "Failed")),
        (STATE_SKIPPED, pgettext_lazy("szamlazz", "Not needed")),
    )

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="szamlazz_documents")
    kind = models.CharField(max_length=16, choices=KINDS)
    # For a storno invoice: the invoice it reverses.
    corrects = models.ForeignKey("self", null=True, blank=True, on_delete=models.CASCADE, related_name="corrections")
    # The order number given to szamlazz.hu (rendelésszám): the order code for an order's first
    # invoice, CODE-2, CODE-3, ... for invoices issued again after a change. Lets us find it there.
    reference = models.CharField(max_length=64)
    state = models.CharField(max_length=16, choices=STATES, default=STATE_PENDING)
    number = models.CharField(max_length=64, blank=True)
    # What the invoice was issued for (see invoicing.invoice_lines). None for invoices imported
    # from szamlazz.hu, whose lines we don't know; those are compared by total.
    lines = models.JSONField(null=True, blank=True)
    amount = models.DecimalField(max_digits=13, decimal_places=2, null=True, blank=True)
    email = models.CharField(max_length=254, blank=True)
    customer_url = models.TextField(blank=True)
    error = models.TextField(blank=True)
    attempts = models.PositiveIntegerField(default=0)
    imported = models.BooleanField(default=False)
    created = models.DateTimeField(auto_now_add=True)
    last_attempt = models.DateTimeField(null=True, blank=True)
    issued = models.DateTimeField(null=True, blank=True)

    objects = ScopedManager(organizer="order__event__organizer")

    if TYPE_CHECKING:
        corrections: RelatedManager["SzamlazzDocument"]  # the reverse side of `corrects`

    class Meta:
        ordering = ("id",)

    def __str__(self):
        return self.number or f"{self.get_kind_display()} #{self.pk}"

    @property
    def corrected(self) -> "SzamlazzDocument":
        """The invoice a storno invoice reverses."""
        if self.corrects is None:
            raise ValueError(f"{self.get_kind_display()} #{self.pk} doesn't correct an invoice.")
        return self.corrects

    @property
    def is_reversed(self) -> bool:
        return any(c.state == self.STATE_ISSUED for c in self.corrections.all())

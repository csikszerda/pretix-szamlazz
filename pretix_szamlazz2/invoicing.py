"""Keeps an order's szamlazz.hu invoices in line with the order.

``sync(order_id)`` compares what the order should be invoiced for with the documents on record and
takes one step at a time: issue an invoice, reverse (storno) an invoice that no longer matches, or
find out what happened to a request that was interrupted. Each step is planned under a per-order
database lock, and the szamlazz.hu request runs outside the transaction, after the document has
been marked as being sent. So a crash or timeout leaves a document in the "sending" state, and the
next run asks szamlazz.hu whether it exists before sending anything again: no duplicate invoices.
"""

import datetime
import logging
import zoneinfo
from dataclasses import dataclass
from decimal import Decimal
from textwrap import dedent
from typing import Optional, Union

from django.db import IntegrityError, transaction
from django.utils import translation
from django.utils.timezone import now
from django_scopes import scopes_disabled
from i18nfield.strings import LazyI18nString
from xsdata.models.datatype import XmlDate

from pretix.base.models import InvoiceAddress, Order, OrderPayment
from pretix.base.models.tax import is_eu_country

from . import szamlazz
from .models import SzamlazzDocument as Doc, SzamlazzOrder
from .szamlazz_types import szamla_letrehozas as L, szamla_sztorno as S

logger = logging.getLogger(__name__)

BUDAPEST = zoneinfo.ZoneInfo("Europe/Budapest")
# A document stays "sending" at most this long before another run may check what happened to it.
# Well beyond szamlazz.TIMEOUT: that limits each read, not the whole request, and szamlazz.hu may still
# finish a request after we stopped waiting for it. Checking too early could send an invoice twice.
SENDING_GRACE = datetime.timedelta(minutes=30)

REPLY_TO = "csikszerda.kozonsegszervezes@gmail.com"

# szamlazz.hu payment method ("fizmod") for each pretix payment provider. Orders paid any other way
# stop with an error instead of naming the wrong method on the invoice.
PAYMENT_METHODS = {
    "stripe": "Bankkártya",
    "banktransfer": "Átutalás",
}

# szamlazz.hu errors about the account rather than the invoice (https://docs.szamlazz.hu/agent/basics/error-codes):
# login failed (a wrong key), login blocked (subscription), no permission, e-invoicing not enabled, e-invoice
# signing failed. The same request works once the account is fixed, so orders wait instead of failing.
ACCOUNT_ERRORS = {"3", "54", "55", "135", "136", "164"}

# Buyer's tax status ("adoalany") as szamlazz.hu reports it to NAV.
ADOALANY_HUNGARIAN_TAX_NUMBER = 1
ADOALANY_NONE = -1  # a private person
ADOALANY_EU_BUSINESS = 6
ADOALANY_NON_EU_BUSINESS = 7
PAID_COMMENT = "A számla kiegyenlítése megtörtént, pénzügyi rendezést nem igényel."

DONE = "done"  # nothing left to do
WAIT = "wait"  # try again later (szamlazz.hu unavailable, or another run is mid-request)
STUCK = "stuck"  # a document failed and needs a person to look at it


# The plugin this one replaces. It stays enabled on the events it already invoiced.
OLD_PLUGIN = "pretix_szamlazz"
# Event setting: when this plugin was first enabled on the event (set by PluginApp.installed).
SINCE_SETTING = "szamlazz2_since"
# Event setting: the Számla Agent key of the szamlazz.hu account that issues the event's invoices.
KEY_SETTING = "szamlazz2_agent_key"
NO_KEY = "No Számla Agent key is set for this event (event settings → Számlázz.hu). Invoices will be issued once it is."


def agent_key(event) -> str:
    return event.settings.get(KEY_SETTING) or ""


# Event setting: invoice test mode orders too. Meant for trying the plugin out with the key of a
# szamlazz.hu test account; with a real account's key, test orders would get real invoices.
TESTMODE_SETTING = "szamlazz2_invoice_testmode"


def invoices_testmode(event) -> bool:
    return event.settings.get(TESTMODE_SETTING, as_type=bool, default=False)


def not_handled(order: Order) -> Optional[str]:
    """Why the plugin leaves this order alone, or None if it looks after the order.

    It only touches orders placed after it was enabled on their event, and nothing on an event where the
    old plugin is still enabled. So orders invoiced by the old plugin never get a storno, a new invoice or
    an email from this one, whatever happens to them.
    """
    event = order.event
    if "pretix_szamlazz2" not in event.get_plugins():
        return "The plugin isn't enabled on this event."
    if OLD_PLUGIN in event.get_plugins():
        return "The old Számlázz.hu plugin is also enabled on this event, so this one does nothing here."
    since = event.settings.get(SINCE_SETTING, as_type=datetime.datetime)
    if since is None:
        return "The plugin doesn't know when it was enabled on this event; disable and enable it again."
    if order.datetime < since:
        return (f"The order was placed before the plugin was enabled on this event "
                f"({since.astimezone(BUDAPEST):%Y-%m-%d %H:%M}), so it is left alone.")
    found = Doc.objects.filter(order=order, kind=Doc.KIND_INVOICE, imported=True).first()
    if found:
        # Invoiced by someone else, normally the original plugin while both were enabled.
        return (f"szamlazz.hu already had invoice {found.number or '(no number)'} for this order, issued without this "
                f"plugin, so the plugin leaves the order alone.")
    return None


class CannotInvoice(Exception):
    """The order can't be invoiced as it is (missing address, wrong currency, ...)."""


def hu(value) -> str:
    if isinstance(value, LazyI18nString):
        return value.localize("hu")
    return str(value or "")


def invoice_lines(order: Order) -> list[dict]:
    """What an invoice for the order should contain, as plain data that can be stored and compared."""
    with translation.override("hu"):
        return _invoice_lines(order)


def _invoice_lines(order: Order) -> list[dict]:
    lines = []
    for p in order.positions.select_related("item", "variation", "subevent").order_by("positionid"):
        ev = p.subevent or order.event
        name = hu(p.item.name)
        if p.variation:
            name += f" – {hu(p.variation.value)}"
        lines.append({
            # What the line is for, independent of names and dates that can be edited later.
            "key": f"position:{p.pk}:{p.item_id}:{p.variation_id or ''}:{p.subevent_id or ''}",
            "name": name,
            "comment": f"{hu(ev.name)} - {ev.date_from.astimezone(BUDAPEST):%Y. %m. %d. %H:%M}",
            "price": str(p.price),
            "tax_rate": str(p.tax_rate),
        })
    for f in order.fees.all():
        lines.append({
            "key": f"fee:{f.pk}:{f.fee_type}",
            "name": f.description or f.get_fee_type_display(),
            "comment": "",
            "price": str(f.value),
            "tax_rate": str(f.tax_rate),
        })
    return lines


def check_lines(order: Order, lines: list[dict]):
    if order.event.currency != "HUF":
        raise CannotInvoice(f"Only HUF can be invoiced, this event uses {order.event.currency}.")
    taxed = [line["name"] for line in lines if Decimal(line["tax_rate"]) != 0]
    if taxed:
        # Invoices are issued as AAM (alanyi adómentes), which only fits untaxed prices.
        raise CannotInvoice(f"Invoices are issued as tax-exempt (AAM), but these have VAT: {', '.join(taxed)}.")
    total = sum((Decimal(line["price"]) for line in lines), Decimal("0"))
    if total != order.total:
        raise CannotInvoice(f"The invoice lines add up to {total}, but the order total is {order.total}.")


def wanted_lines(order: Order) -> Optional[list[dict]]:
    """The lines the order should currently be invoiced for, or None if it shouldn't have an invoice.

    Raises CannotInvoice if it should have one but it can't be issued.
    """
    if (order.testmode and not invoices_testmode(order.event)) or order.status != Order.STATUS_PAID or order.total == 0:
        return None
    lines = invoice_lines(order)
    check_lines(order, lines)
    return lines


def matches(doc: Doc, lines: Optional[list[dict]]) -> bool:
    """Whether an issued invoice still fits the order.

    Compares what was sold and for how much, not names or dates: renaming a product or moving the event
    doesn't make an invoice wrong, and reissuing it would send the customer two more emails.
    """
    if lines is None or doc.lines is None:
        return False
    if any("key" not in line for line in doc.lines):
        # Issued before lines had keys.
        return [(line["price"], line["tax_rate"]) for line in doc.lines] == [(line["price"], line["tax_rate"]) for line in lines]
    return ([(line["key"], line["price"], line["tax_rate"]) for line in doc.lines]
            == [(line["key"], line["price"], line["tax_rate"]) for line in lines])


def xml_date(d: datetime.datetime) -> XmlDate:
    d = d.astimezone(BUDAPEST)
    return XmlDate(year=d.year, month=d.month, day=d.day)


def payment_method(order: Order) -> str:
    providers = sorted(set(order.payments.filter(state=OrderPayment.PAYMENT_STATE_CONFIRMED)
                           .exclude(provider="free").values_list("provider", flat=True)))
    if not providers:
        raise CannotInvoice("The order has no confirmed payment.")
    if len(providers) > 1:
        raise CannotInvoice(f"The order was paid in more than one way ({', '.join(providers)}), and an invoice "
                            f"can only name one payment method.")
    if providers[0] not in PAYMENT_METHODS:
        raise CannotInvoice(f"Payments with “{providers[0]}” have no szamlazz.hu payment method yet. Add one to "
                            f"PAYMENT_METHODS in pretix_szamlazz2/invoicing.py.")
    return PAYMENT_METHODS[providers[0]]


@dataclass
class Buyer:
    name: str
    signer: Optional[str]  # the person, when buying for a company
    tax_number: Optional[str]  # Hungarian, 12345678-1-23
    eu_vat_id: Optional[str]
    adoalany: int


def buyer(address: InvoiceAddress) -> Buyer:
    """Who the invoice is for, from pretix's invoice address form.

    Businesses tick "business customer" and give a company name and, for Hungary, their tax number in
    pretix's VAT ID field. Our pretix patch accepts Hungarian tax numbers there and checks them; pretix
    itself would only accept an EU VAT number.
    """
    country = str(address.country or "")
    if not address.is_business:
        return Buyer(name=address.name, signer=None, tax_number=None, eu_vat_id=None, adoalany=ADOALANY_NONE)
    name = address.company or address.name
    signer = address.name if address.company else None
    if country == "HU":
        if not address.vat_id:
            raise CannotInvoice("This Hungarian business customer gave no tax number. Add it to the order's invoice "
                                "address (VAT ID field), then press “Check and update now”.")
        if not address.vat_id_validated:
            raise CannotInvoice(f"The tax number “{address.vat_id}” hasn't been checked. Use “Check VAT ID” on the "
                                f"order page, then press “Check and update now”.")
        return Buyer(name=name, signer=signer, tax_number=address.vat_id, eu_vat_id=None,
                     adoalany=ADOALANY_HUNGARIAN_TAX_NUMBER)
    if is_eu_country(country):
        return Buyer(name=name, signer=signer, tax_number=None, eu_vat_id=address.vat_id or None,
                     adoalany=ADOALANY_EU_BUSINESS)
    return Buyer(name=name, signer=signer, tax_number=None, eu_vat_id=None, adoalany=ADOALANY_NON_EU_BUSINESS)


def check_address(address: InvoiceAddress, name: str):
    missing = [what for what, value in (("name", name), ("postcode", address.zipcode), ("city", address.city),
                                        ("street address", address.street)) if not (value or "").strip()]
    if missing:
        raise CannotInvoice(f"The invoice address has no {', '.join(missing)}, which szamlazz.hu requires. Add it to "
                            f"the order's invoice address, then press “Check and update now”.")


def invoice_request(order: Order, doc: Doc) -> L.SzamlaLetrehozas:
    # Country names and the like in Hungarian, like the rest of the invoice.
    with translation.override("hu"):
        return _invoice_request(order, doc)


def _invoice_request(order: Order, doc: Doc) -> L.SzamlaLetrehozas:
    address = InvoiceAddress.objects.filter(order=order).first()
    if address is None:
        raise CannotInvoice("The order has no invoice address.")
    who = buyer(address)
    check_address(address, who.name)
    if doc.lines is None:
        raise CannotInvoice("The invoice has no lines.")  # only imported invoices have none, and they're never sent
    lines = doc.lines
    today = xml_date(now())
    comment = PAID_COMMENT
    if address.internal_reference:
        comment += f"\n\nVevő megjegyzése: {address.internal_reference}"
    if doc.reference == order.code:
        email_text = """\
            Kedves [vevőneve]!

            Köszönjük rendelésedet a Csíkszerda jegyboltjában!

            Itt tudod megtekinteni a számládat:
        """
    else:
        email_text = """\
            Kedves [vevőneve]!

            Módosult a rendelésed a Csíkszerda jegyboltjában, ezért új számlát állítottunk ki.

            Itt tudod megtekinteni az új számládat:
        """
    return L.SzamlaLetrehozas(
        beallitasok=L.Beallitasok(
            szamlaagentkulcs=agent_key(order.event),
            eszamla=True,
            valasz_verzio=2,  # XML response
            szamla_letoltes=False,
            szamla_kulso_azon=doc.reference,
        ),
        fejlec=L.Fejlec(
            teljesites_datum=today,
            fizetesi_hatarido_datum=today,
            fizmod=payment_method(order),
            penznem="HUF",
            szamla_nyelve=L.SzamlaNyelve.HU,
            fizetve=True,
            rendeles_szam=doc.reference,
            megjegyzes=comment,
        ),
        elado=L.Elado(
            email_szoveg=dedent(email_text),
            email_targy="Csíkszerda számla",
            email_replyto=REPLY_TO,
        ),
        vevo=L.Vevo(
            nev=who.name,
            alairo_neve=who.signer,
            irsz=address.zipcode,
            telepules=address.city,
            cim=address.street,
            email=order.email,
            adoalany=who.adoalany,
            adoszam=who.tax_number,
            adoszam_eu=who.eu_vat_id,
            # CountryField returns a Country object; pyrefly takes it for a str.
            orszag=address.country.name if address.country else None,  # pyrefly: ignore[missing-attribute]
            telefonszam=str(order.phone) if order.phone else None,
            send_email=True,
        ),
        tetelek=L.Tetelek(tetel=[
            L.Tetel(
                megnevezes=line["name"],
                megjegyzes=line["comment"] or None,
                mennyiseg=1,
                mennyisegi_egyseg="db",
                netto_egysegar=float(line["price"]),
                afakulcs="AAM",
                netto_ertek=float(line["price"]),
                afa_ertek=0,
                brutto_ertek=float(line["price"]),
            )
            for line in lines
        ]),
    )


def storno_request(order: Order, doc: Doc) -> S.SzamlaSztorno:
    return S.SzamlaSztorno(
        beallitasok=S.Beallitasok(
            szamlaagentkulcs=agent_key(order.event),
            eszamla=True,
            szamla_letoltes=False,
            valasz_verzio=2,  # XML response
        ),
        fejlec=S.Fejlec(
            szamlaszam=doc.corrected.number,
            kelt_datum=xml_date(now()),
        ),
        elado=S.Elado(
            email_szoveg=dedent("""\
                Kedves [vevőneve]!

                Töröltük vagy módosítottuk rendelésedet a Csíkszerda jegyboltjában, ezért sztornóztuk a korábbi számládat.

                Itt tudod megtekinteni a sztornó számládat:
            """),
            email_targy="Csíkszerda sztornó számla",
            email_replyto=REPLY_TO,
        ),
        vevo=S.Vevo(email=order.email),
    )


def next_reference(order: Order, docs: list[Doc]) -> str:
    n = sum(1 for d in docs if d.kind == Doc.KIND_INVOICE) + 1
    return order.code if n == 1 else f"{order.code}-{n}"


@dataclass
class Step:
    action: str  # DONE, WAIT, STUCK, "send", "resolve", "adopt", "again"
    doc: Optional[Doc] = None


def _lock(order_id: int) -> SzamlazzOrder:
    try:
        SzamlazzOrder.objects.get_or_create(order_id=order_id)
    except IntegrityError:
        pass  # created concurrently
    return SzamlazzOrder.objects.select_for_update(of=("self",)).get(order_id=order_id)


def _plan(order_id: int) -> Step:
    """Decide the next step. Runs inside a transaction holding the order's lock."""
    state = _lock(order_id)
    order = Order.objects.select_related("event").get(pk=order_id)
    if not_handled(order):
        return Step(DONE)
    if not agent_key(order.event):
        # Nothing can be sent or looked up. Keep the order waiting: the retries and the periodic task
        # pick it up once a key is set.
        if state.last_error != NO_KEY:
            state.last_error = NO_KEY
            state.save(update_fields=["last_error"])
        return Step(WAIT)
    docs = list(Doc.objects.filter(order=order).prefetch_related("corrections"))

    sending = [d for d in docs if d.state == Doc.STATE_SENDING]
    if sending:
        doc = sending[0]
        if doc.last_attempt and doc.last_attempt > now() - SENDING_GRACE:
            return Step(WAIT)  # another run is waiting for szamlazz.hu right now
        return Step("resolve", doc)

    if not docs and not state.checked_existing:
        if order.testmode and not invoices_testmode(order.event):
            state.checked_existing = True
            state.save(update_fields=["checked_existing"])
            return Step(DONE)
        return Step("adopt")

    for doc in docs:
        if doc.kind == Doc.KIND_STORNO and doc.state == Doc.STATE_PENDING:
            return Step("send", _mark_sending(doc))
        if doc.kind == Doc.KIND_STORNO and doc.state == Doc.STATE_FAILED:
            return Step(STUCK)

    current = [d for d in docs if d.kind == Doc.KIND_INVOICE and d.state != Doc.STATE_SKIPPED and not d.is_reversed]
    current = current[-1] if current else None
    try:
        wanted: Union[list[dict], CannotInvoice, None] = wanted_lines(order)
    except CannotInvoice as e:
        wanted = e

    if current is None:
        if wanted is None:
            return Step(DONE)
        doc = Doc(order=order, kind=Doc.KIND_INVOICE, reference=next_reference(order, docs), email=order.email or "",
                  amount=order.total)
        if isinstance(wanted, CannotInvoice):
            doc.state = Doc.STATE_FAILED
            doc.error = str(wanted)
            doc.save()
            order.log_action("pretix_szamlazz2.invoice.failed", data={"error": doc.error})
            return Step(STUCK)
        doc.lines = wanted
        doc.save()
        return Step("send", _mark_sending(doc))

    if current.state in (Doc.STATE_PENDING, Doc.STATE_FAILED):
        # Never issued, so it can simply be changed or dropped.
        if wanted is None:
            current.state = Doc.STATE_SKIPPED
            current.save(update_fields=["state"])
            return Step("again")
        if isinstance(wanted, CannotInvoice):
            if current.state != Doc.STATE_FAILED or current.error != str(wanted):
                current.state = Doc.STATE_FAILED
                current.error = str(wanted)
                current.save(update_fields=["state", "error"])
                order.log_action("pretix_szamlazz2.invoice.failed", data={"error": current.error})
            return Step(STUCK)
        if current.lines != wanted:
            current.lines = wanted
            current.amount = order.total
            current.email = order.email or ""
            current.state = Doc.STATE_PENDING
            current.error = ""
            current.save(update_fields=["lines", "amount", "email", "state", "error"])
        if current.state == Doc.STATE_FAILED:
            return Step(STUCK)
        return Step("send", _mark_sending(current))

    if current.state == Doc.STATE_ISSUED and not matches(current, wanted if isinstance(wanted, list) else None):
        storno = Doc.objects.create(order=order, kind=Doc.KIND_STORNO, corrects=current, reference=current.reference,
                                    email=order.email or "", amount=-current.amount if current.amount is not None else None)
        return Step("send", _mark_sending(storno))

    return Step(DONE)


def _mark_sending(doc: Doc) -> Doc:
    doc.state = Doc.STATE_SENDING
    doc.attempts += 1
    doc.last_attempt = now()
    doc.save(update_fields=["state", "attempts", "last_attempt"])
    return doc


def _finish(doc: Doc, **fields) -> bool:
    """Store the outcome of a request, unless another run has taken over the document meanwhile."""
    return Doc.objects.filter(pk=doc.pk, state=Doc.STATE_SENDING, attempts=doc.attempts).update(**fields) == 1


def _send(doc: Doc) -> Optional[str]:
    order = doc.order
    try:
        if doc.kind == Doc.KIND_INVOICE:
            result = szamlazz.create_invoice(invoice_request(order, doc))
        else:
            result = szamlazz.reverse_invoice(storno_request(order, doc))
    except szamlazz.SzamlazzError as e:
        if e.code in ACCOUNT_ERRORS:
            # Nothing was issued. Send it again once the account works.
            _finish(doc, state=Doc.STATE_PENDING, error=str(e))
            SzamlazzOrder.objects.filter(order=order).update(last_error=f"szamlazz.hu refused the request: {e}")
            return WAIT
        if _finish(doc, state=Doc.STATE_FAILED, error=str(e)):
            order.log_action(f"pretix_szamlazz2.{doc.kind}.failed", data={"error": str(e)})
        return STUCK
    except CannotInvoice as e:
        if _finish(doc, state=Doc.STATE_FAILED, error=str(e)):
            order.log_action(f"pretix_szamlazz2.{doc.kind}.failed", data={"error": str(e)})
        return STUCK
    except szamlazz.SzamlazzUnavailable as e:
        # The outcome is unknown. The document stays "sending" and is checked on the next run.
        logger.warning("szamlazz.hu request for order %s interrupted: %s", order.code, e)
        Doc.objects.filter(pk=doc.pk, state=Doc.STATE_SENDING).update(error=str(e))
        return WAIT
    if _finish(doc, state=Doc.STATE_ISSUED, number=result.number, issued=now(), error="",
               customer_url=result.customer_url or "",
               amount=result.gross if result.gross is not None and doc.kind == Doc.KIND_INVOICE else doc.amount):
        _log_issued(order, doc, result.number)
        logger.info("szamlazz.hu %s %s issued for order %s", doc.kind, result.number, order.code)
    else:
        # The answer came after another run had already checked what happened to this request (see
        # SENDING_GRACE), and may have sent it again.
        logger.error("Late answer from szamlazz.hu for order %s: %s %s; check for a duplicate", order.code, doc.kind,
                     result.number)
        order.log_action("pretix_szamlazz2.late_answer", data={"kind": doc.kind, "number": result.number})
    return None


def _log_issued(order: Order, doc: Doc, number: str):
    data = {"number": number, "email": doc.email}
    if doc.kind == Doc.KIND_STORNO:
        data["corrects"] = doc.corrected.number
    order.log_action(f"pretix_szamlazz2.{doc.kind}.issued", data=data)


def _resolve(doc: Doc) -> Optional[str]:
    """Find out whether an interrupted request went through."""
    order = doc.order
    try:
        if doc.kind == Doc.KIND_INVOICE:
            found = szamlazz.find_invoice(agent_key(order.event), order_number=doc.reference)
            if found and (found.type == "SS" or found.reversed):
                # It went through, but someone has already reversed it on szamlazz.hu directly.
                number = found.referenced_number if found.type == "SS" else found.number
                error = (f"Invoice {number} was issued, but it has already been reversed on szamlazz.hu directly. "
                         f"Check it there before retrying.")
                if _finish(doc, state=Doc.STATE_FAILED, number=number, error=error):
                    order.log_action("pretix_szamlazz2.invoice.failed", data={"error": error})
                return STUCK
            storno_number = ""
        else:
            found = szamlazz.find_invoice(agent_key(order.event), number=doc.corrected.number)
            if found is None:
                if _finish(doc, state=Doc.STATE_FAILED,
                           error=f"Invoice {doc.corrected.number} doesn't exist on szamlazz.hu."):
                    order.log_action("pretix_szamlazz2.storno.failed", data={"error": "invoice not found"})
                return STUCK
            storno_number = ""
            if found.reversed:
                latest = szamlazz.find_invoice(agent_key(order.event), order_number=doc.reference)
                if latest and latest.type == "SS" and latest.referenced_number == doc.corrected.number:
                    storno_number = latest.number
    except (szamlazz.SzamlazzUnavailable, szamlazz.SzamlazzError) as e:
        logger.warning("Checking szamlazz.hu for order %s failed: %s", order.code, e)
        Doc.objects.filter(pk=doc.pk, state=Doc.STATE_SENDING).update(error=f"Checking szamlazz.hu failed: {e}")
        return WAIT

    if doc.kind == Doc.KIND_INVOICE and found:
        if _finish(doc, state=Doc.STATE_ISSUED, number=found.number, issued=now(), error="",
                   amount=found.gross if found.gross is not None else doc.amount):
            _log_issued(order, doc, found.number)
    elif doc.kind == Doc.KIND_STORNO and found and found.reversed:
        if _finish(doc, state=Doc.STATE_ISSUED, number=storno_number, issued=now(), error=""):
            _log_issued(order, doc, storno_number)
    else:
        # It didn't go through: send it again.
        _finish(doc, state=Doc.STATE_PENDING)
    return None


def _adopt(order_id: int) -> Optional[str]:
    """Before the first invoice: check whether szamlazz.hu already has one for the order, issued without this
    plugin (normally by the original plugin). If so, record it; not_handled then leaves the order alone."""
    order = Order.objects.get(pk=order_id)
    try:
        found = szamlazz.find_invoice(agent_key(order.event), order_number=order.code)
    except (szamlazz.SzamlazzUnavailable, szamlazz.SzamlazzError) as e:
        # A lookup only fails for reasons outside the order (outage, wrong key, account blocked), so wait.
        SzamlazzOrder.objects.filter(order_id=order_id).update(last_error=f"Checking szamlazz.hu failed: {e}")
        return WAIT
    with transaction.atomic():
        state = _lock(order_id)
        if state.checked_existing or Doc.objects.filter(order=order).exists():
            return None
        if found:
            import_found(order, found)
        state.checked_existing = True
        state.last_error = ""
        state.save(update_fields=["checked_existing", "last_error"])
    return None


def import_found(order: Order, found: szamlazz.FoundInvoice):
    issued = None
    if found.issue_date:
        issued = datetime.datetime.fromisoformat(found.issue_date).replace(tzinfo=BUDAPEST)
    common = dict(order=order, reference=order.code, state=Doc.STATE_ISSUED, email=found.email or order.email or "",
                  imported=True, issued=issued)
    if found.type == "SS":
        invoice = Doc.objects.create(kind=Doc.KIND_INVOICE, number=found.referenced_number,
                                     amount=-found.gross if found.gross is not None else None, **common)
        Doc.objects.create(kind=Doc.KIND_STORNO, corrects=invoice, number=found.number, amount=found.gross, **common)
    else:
        invoice = Doc.objects.create(kind=Doc.KIND_INVOICE, number=found.number, amount=found.gross, **common)
        if found.reversed:
            Doc.objects.create(kind=Doc.KIND_STORNO, corrects=invoice, number="",
                               amount=-found.gross if found.gross is not None else None, **common)
    order.log_action("pretix_szamlazz2.invoice.imported", data={"number": invoice.number})


def sync(order_id: int) -> str:
    """Bring the order's szamlazz.hu documents up to date. Returns DONE, WAIT or STUCK."""
    started = now()
    for _ in range(10):
        with transaction.atomic():
            step = _plan(order_id)
        if step.action in ("send", "resolve"):
            assert step.doc is not None, "a send or resolve step always has a document"
            result = (_send if step.action == "send" else _resolve)(step.doc)
        elif step.action == "adopt":
            result = _adopt(order_id)
        elif step.action == "again":
            result = None
        else:
            result = step.action
        if result in (WAIT, STUCK, DONE):
            break
    else:
        result = WAIT

    with transaction.atomic():
        state = _lock(order_id)
        state.last_synced = now()
        fields = ["last_synced"]
        if result != WAIT and not (state.sync_requested and state.sync_requested > started):
            # Done for now, unless the order changed while we were working.
            state.needs_sync = False
            fields.append("needs_sync")
        if result == DONE and state.last_error:
            state.last_error = ""
            fields.append("last_error")
        if result == WAIT and not state.needs_sync:
            # Make sure something comes back to it: the periodic task only looks at flagged orders.
            state.needs_sync = True
            state.sync_requested = state.sync_requested or now()
            fields += ["needs_sync", "sync_requested"]
        state.save(update_fields=fields)
        if result != WAIT and state.needs_sync:
            result = WAIT
    return result


def request_sync(order: Order):
    """Note that the order needs syncing, in the caller's transaction, and queue the job after commit.

    Never raises: invoicing problems must not get in the way of payments or cancellations.
    """
    from .tasks import enqueue

    if not_handled(order):
        return
    try:
        with transaction.atomic(), scopes_disabled():
            SzamlazzOrder.objects.update_or_create(order=order, defaults={"needs_sync": True, "sync_requested": now()})
    except Exception:
        logger.exception("Could not record that order %s needs a szamlazz.hu invoice update", order.code)
        return
    transaction.on_commit(lambda: enqueue(order))

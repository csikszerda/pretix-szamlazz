import datetime
import pathlib
from decimal import Decimal

import pytest
from django.core.management import call_command
from django.test import override_settings
from django.utils.timezone import now
from django_scopes import scopes_disabled
from lxml import etree
from xsdata.formats.dataclass.context import XmlContext
from xsdata.formats.dataclass.serializers import XmlSerializer

from pretix.base.models import Event, InvoiceAddress, Order, OrderPayment
from pretix_szamlazz2 import invoicing
from pretix_szamlazz2.models import SzamlazzDocument as Doc, SzamlazzOrder

from .conftest import make_order

pytestmark = pytest.mark.django_db
XSD = pathlib.Path(__file__).parent.parent / "xsd"


def sync(order):
    with scopes_disabled():
        return invoicing.sync(order.pk)


def docs(order):
    with scopes_disabled():
        return list(Doc.objects.filter(order=order).select_related("corrects").prefetch_related("corrections").order_by("id"))


def log_actions(order):
    with scopes_disabled():
        return [entry.action_type for entry in order.all_logentries().order_by("id")]


def creates(fake):
    return [r for r in fake.requests if r[0] != "action-szamla_agent_xml"]


def backdate_sending(order):
    with scopes_disabled():
        Doc.objects.filter(order=order, state=Doc.STATE_SENDING).update(
            last_attempt=now() - invoicing.SENDING_GRACE - datetime.timedelta(minutes=1))


def test_paid_order_is_invoiced(fake, order):
    assert sync(order) == invoicing.DONE
    [doc] = docs(order)
    [invoice] = fake.invoices
    assert doc.kind == Doc.KIND_INVOICE and doc.state == Doc.STATE_ISSUED
    assert doc.number == invoice["number"]
    assert doc.reference == "ABC12" == invoice["order_number"]
    assert doc.amount == Decimal("3000") == invoice["gross"]
    assert doc.email == "vevo@example.com" == invoice["email"]
    assert doc.customer_url.startswith("https://www.szamlazz.hu/")
    assert doc.issued is not None
    assert invoice["buyer"] == "Kiss Anna"
    assert invoice["lines"] == ["Jegy"]
    # It first checked whether szamlazz.hu already had an invoice for the order.
    assert fake.requests[0][0] == "action-szamla_agent_xml"
    assert "pretix_szamlazz2.invoice.issued" in log_actions(order)


def test_sync_is_idempotent(fake, order):
    sync(order)
    n = len(fake.requests)
    assert sync(order) == invoicing.DONE
    assert len(fake.requests) == n
    assert len(fake.invoices) == 1


def test_lost_response_after_creation_does_not_duplicate(fake, order):
    fake.fail_next = "timeout_after"
    assert sync(order) == invoicing.WAIT
    [doc] = docs(order)
    assert doc.state == Doc.STATE_SENDING
    assert "timed out" in doc.error

    # Too soon: another run might still be waiting for szamlazz.hu.
    n = len(fake.requests)
    assert sync(order) == invoicing.WAIT
    assert len(fake.requests) == n

    backdate_sending(order)
    assert sync(order) == invoicing.DONE
    [doc] = docs(order)
    assert doc.state == Doc.STATE_ISSUED
    assert len(fake.invoices) == 1
    assert doc.number == fake.invoices[0]["number"]
    assert len(creates(fake)) == 1


def test_timeout_before_creation_is_sent_again(fake, order):
    fake.fail_next = "timeout_before"
    assert sync(order) == invoicing.WAIT
    backdate_sending(order)
    assert sync(order) == invoicing.DONE
    assert len(fake.invoices) == 1
    assert len(creates(fake)) == 2
    assert docs(order)[0].attempts == 2


def test_maintenance_is_retried(fake, order):
    fake.fail_next = "maintenance"
    assert sync(order) == invoicing.WAIT
    backdate_sending(order)
    assert sync(order) == invoicing.DONE
    assert len(fake.invoices) == 1


def test_lookup_outage_waits(fake, order):
    fake.fail_next = "timeout_after"
    sync(order)
    backdate_sending(order)
    fake.lookups_unavailable = True
    assert sync(order) == invoicing.WAIT
    assert docs(order)[0].state == Doc.STATE_SENDING
    fake.lookups_unavailable = False
    assert sync(order) == invoicing.DONE
    assert len(fake.invoices) == 1


def test_rejected_invoice_waits_for_a_person(fake, order):
    fake.fail_next = ("error", "57", "Hibás XML")
    assert sync(order) == invoicing.STUCK
    [doc] = docs(order)
    assert doc.state == Doc.STATE_FAILED
    assert doc.error == "57: Hibás XML"
    assert "pretix_szamlazz2.invoice.failed" in log_actions(order)

    n = len(fake.requests)
    assert sync(order) == invoicing.STUCK
    assert len(fake.requests) == n

    # What the retry button does.
    with scopes_disabled():
        Doc.objects.filter(pk=doc.pk).update(state=Doc.STATE_PENDING, error="")
    assert sync(order) == invoicing.DONE
    assert docs(order)[0].state == Doc.STATE_ISSUED
    assert len(fake.invoices) == 1


def test_cancelled_order_gets_storno(fake, order):
    sync(order)
    order.status = Order.STATUS_CANCELED
    order.save()
    assert sync(order) == invoicing.DONE
    invoice, storno = docs(order)
    assert storno.kind == Doc.KIND_STORNO and storno.state == Doc.STATE_ISSUED
    assert storno.corrects == invoice
    assert storno.number == fake.stornos[0]["number"]
    assert fake.stornos[0]["ref"] == invoice.number
    assert invoice.is_reversed
    assert "pretix_szamlazz2.storno.issued" in log_actions(order)
    n = len(fake.requests)
    assert sync(order) == invoicing.DONE
    assert len(fake.requests) == n


def test_order_without_email(fake, event, item):
    # pretix allows orders without an email address, e.g. from the box office.
    order = make_order(event, item, email=None)
    assert sync(order) == invoicing.DONE
    order.status = Order.STATUS_CANCELED
    order.save()
    assert sync(order) == invoicing.DONE
    invoice, storno = docs(order)
    assert invoice.state == storno.state == Doc.STATE_ISSUED
    assert invoice.email == storno.email == ""
    assert fake.invoices[0]["email"] is None


def test_unpaid_order_is_not_invoiced(fake, event, item):
    order = make_order(event, item, status=Order.STATUS_PENDING)
    assert sync(order) == invoicing.DONE
    order.status = Order.STATUS_CANCELED
    order.save()
    assert sync(order) == invoicing.DONE
    assert docs(order) == []
    assert creates(fake) == []


def test_order_cancelled_before_invoice_went_out(fake, order):
    fake.fail_next = ("error", "57", "Hibás XML")
    sync(order)
    order.status = Order.STATUS_CANCELED
    order.save()
    assert sync(order) == invoicing.DONE
    assert docs(order)[0].state == Doc.STATE_SKIPPED
    assert fake.invoices == []


def test_changed_order_is_reissued(fake, event, item):
    order = make_order(event, item, prices=(Decimal("3000"), Decimal("2000")))
    sync(order)
    with scopes_disabled():
        position = order.positions.get(positionid=2)
        position.canceled = True
        position.save()
    order.total = Decimal("3000")
    order.save()
    assert sync(order) == invoicing.DONE
    first, storno, second = docs(order)
    assert storno.corrects == first and storno.state == Doc.STATE_ISSUED
    assert second.reference == "ABC12-2" and second.state == Doc.STATE_ISSUED
    assert second.amount == Decimal("3000")
    assert [i["gross"] for i in fake.invoices] == [Decimal("5000"), Decimal("3000")]
    assert fake.invoices[0]["reversed"]


def test_existing_invoice_is_recorded_and_left_alone(fake, order, django_capture_on_commit_callbacks):
    from pretix.base.services.orders import cancel_order

    # Issued by the original plugin, e.g. while both plugins were enabled.
    fake.docs.append(dict(number="E-OLD-1", type="SZ", ref="", order_number="ABC12", reversed=False,
                          gross=Decimal("3000"), email="vevo@example.com"))
    assert sync(order) == invoicing.DONE
    [doc] = docs(order)
    assert doc.imported and doc.number == "E-OLD-1" and doc.state == Doc.STATE_ISSUED
    assert "pretix_szamlazz2.invoice.imported" in log_actions(order)
    with scopes_disabled():
        reason = invoicing.not_handled(order)
    assert reason and "E-OLD-1" in reason

    # Whatever happens to the order later, the plugin doesn't touch it.
    with django_capture_on_commit_callbacks(execute=True), scopes_disabled():
        cancel_order(order.pk, send_mail=False)
    assert sync(order) == invoicing.DONE
    assert len(docs(order)) == 1
    assert creates(fake) == []


def test_existing_invoice_is_left_alone_even_if_it_doesnt_match(fake, order):
    fake.docs.append(dict(number="E-OLD-1", type="SZ", ref="", order_number="ABC12", reversed=False,
                          gross=Decimal("5000"), email="vevo@example.com"))
    assert sync(order) == invoicing.DONE
    assert [d.number for d in docs(order)] == ["E-OLD-1"]
    assert creates(fake) == []


def test_existing_invoice_without_total_is_left_alone(fake, order):
    fake.docs.append(dict(number="E-OLD-1", type="SZ", ref="", order_number="ABC12", reversed=False,
                          gross="", email="vevo@example.com"))
    assert sync(order) == invoicing.DONE
    [doc] = docs(order)
    assert doc.number == "E-OLD-1" and doc.amount is None
    assert creates(fake) == []


def test_existing_reversed_invoice_is_adopted(fake, event, item):
    order = make_order(event, item, status=Order.STATUS_CANCELED)
    fake.docs.append(dict(number="E-OLD-1", type="SZ", ref="", order_number="ABC12", reversed=True,
                          gross=Decimal("3000"), email="vevo@example.com"))
    fake.docs.append(dict(number="E-OLD-2", type="SS", ref="E-OLD-1", order_number="ABC12", reversed=False,
                          gross=Decimal("-3000"), email="vevo@example.com"))
    assert sync(order) == invoicing.DONE
    invoice, storno = docs(order)
    assert (invoice.number, storno.number) == ("E-OLD-1", "E-OLD-2")
    assert storno.corrects == invoice and invoice.is_reversed
    assert creates(fake) == []


def test_test_mode_orders_are_not_invoiced(fake, event, item):
    order = make_order(event, item, testmode=True)
    assert sync(order) == invoicing.DONE
    assert fake.requests == []
    assert docs(order) == []


def test_test_mode_orders_are_invoiced_when_turned_on(fake, event, item, django_capture_on_commit_callbacks):
    from pretix.base.services.orders import cancel_order

    event.settings.set(invoicing.TESTMODE_SETTING, True)
    order = make_order(event, item, testmode=True)
    assert sync(order) == invoicing.DONE
    [doc] = docs(order)
    assert doc.state == Doc.STATE_ISSUED
    with django_capture_on_commit_callbacks(execute=True), scopes_disabled():
        cancel_order(order.pk, send_mail=False)
    assert [d.kind for d in docs(order)] == [Doc.KIND_INVOICE, Doc.KIND_STORNO]


def test_free_orders_are_not_invoiced(fake, event, item):
    order = make_order(event, item, prices=(Decimal("0"),))
    assert sync(order) == invoicing.DONE
    assert creates(fake) == []


def test_wrong_currency_fails_visibly(fake, event, order):
    event.currency = "EUR"
    event.save()
    assert sync(order) == invoicing.STUCK
    [doc] = docs(order)
    assert doc.state == Doc.STATE_FAILED and "Only HUF" in doc.error
    assert creates(fake) == []


def test_taxed_items_fail_visibly(fake, order):
    with scopes_disabled():
        order.positions.update(tax_rate=Decimal("27"))
    assert sync(order) == invoicing.STUCK
    assert "VAT" in docs(order)[0].error
    assert creates(fake) == []


def test_missing_invoice_address_fails_visibly(fake, order):
    with scopes_disabled():
        order.invoice_address.delete()
    assert sync(order) == invoicing.STUCK
    assert "no invoice address" in docs(order)[0].error
    assert creates(fake) == []


def test_request_matches_szamlazz_schema(fake, order):
    with scopes_disabled():
        doc = Doc(order=order, kind=Doc.KIND_INVOICE, reference=order.code,
                  lines=invoicing.invoice_lines(order))
        xml = XmlSerializer(context=XmlContext()).render(invoicing.invoice_request(order, doc))
    schema = etree.XMLSchema(etree.parse(str(XSD / "szamla-letrehozas.xsd")))
    schema.assertValid(etree.fromstring(xml.encode()))


def test_payment_issues_invoice(fake, event, item, django_capture_on_commit_callbacks):
    order = make_order(event, item, status=Order.STATUS_PENDING)
    with scopes_disabled():
        payment = OrderPayment.objects.create(order=order, amount=order.total, provider="banktransfer",
                                              state=OrderPayment.PAYMENT_STATE_CREATED)
    with django_capture_on_commit_callbacks(execute=True), scopes_disabled():
        payment.confirm(send_mail=False)
    order.refresh_from_db()
    assert order.status == Order.STATUS_PAID
    [doc] = docs(order)
    assert doc.state == Doc.STATE_ISSUED
    with scopes_disabled():
        assert not SzamlazzOrder.objects.get(order=order).needs_sync


def test_payment_goes_through_when_szamlazz_is_down(fake, event, item, django_capture_on_commit_callbacks):
    order = make_order(event, item, status=Order.STATUS_PENDING)
    fake.lookups_unavailable = True
    with scopes_disabled():
        payment = OrderPayment.objects.create(order=order, amount=order.total, provider="banktransfer",
                                              state=OrderPayment.PAYMENT_STATE_CREATED)
    with django_capture_on_commit_callbacks(execute=True), scopes_disabled():
        payment.confirm(send_mail=False)
    order.refresh_from_db()
    assert order.status == Order.STATUS_PAID
    assert fake.invoices == []
    with scopes_disabled():
        assert SzamlazzOrder.objects.get(order=order).needs_sync


def test_cancelling_issues_storno(fake, order, django_capture_on_commit_callbacks):
    from pretix.base.services.orders import cancel_order

    sync(order)
    with django_capture_on_commit_callbacks(execute=True), scopes_disabled():
        cancel_order(order.pk, send_mail=False)
    assert [d.kind for d in docs(order)] == [Doc.KIND_INVOICE, Doc.KIND_STORNO]
    assert fake.stornos


def test_order_page_shows_invoice(client, admin, fake, order):
    sync(order)
    client.login(email="admin@example.com", password="admin")
    page = client.get("/control/event/csikszerda/popup/orders/ABC12/").content.decode()
    assert "Számlázz.hu" in page
    assert fake.invoices[0]["number"] in page
    assert "vevo@example.com" in page


def test_documents_page_lists_problems(client, admin, fake, event, item):
    order = make_order(event, item)
    fake.fail_next = ("error", "57", "Hibás XML")
    sync(order)
    make_order(event, item, code="NOINV")
    client.login(email="admin@example.com", password="admin")
    page = client.get("/control/event/csikszerda/popup/szamlazz/").content.decode()
    assert "57: Hibás XML" in page
    assert "NOINV" in page


def test_retry_button(client, admin, fake, order, django_capture_on_commit_callbacks):
    fake.fail_next = ("error", "57", "Hibás XML")
    sync(order)
    client.login(email="admin@example.com", password="admin")
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post("/control/event/csikszerda/popup/szamlazz/sync/ABC12/")
    assert response.status_code == 302
    assert docs(order)[0].state == Doc.STATE_ISSUED
    assert "pretix_szamlazz2.retry" in log_actions(order)


def backdate(order, days=30):
    with scopes_disabled():
        Order.objects.filter(pk=order.pk).update(datetime=now() - datetime.timedelta(days=days))
    order.refresh_from_db()


def test_installing_records_when(event):
    since = event.settings.get(invoicing.SINCE_SETTING, as_type=datetime.datetime)
    assert since is not None and since <= now()
    # Turning it off and on again keeps the first time.
    with scopes_disabled():
        event.disable_plugin("pretix_szamlazz2")
        event.enable_plugin("pretix_szamlazz2")
        event.save()
    event.settings.flush()
    assert event.settings.get(invoicing.SINCE_SETTING, as_type=datetime.datetime) == since


def test_older_orders_are_left_alone(fake, event, item, django_capture_on_commit_callbacks):
    from pretix.base.services.orders import cancel_order

    paid = make_order(event, item, code="OLDPD")
    pending = make_order(event, item, code="OLDPN", status=Order.STATUS_PENDING)
    backdate(paid)
    backdate(pending)
    with scopes_disabled():
        payment = OrderPayment.objects.create(order=pending, amount=pending.total, provider="banktransfer",
                                              state=OrderPayment.PAYMENT_STATE_CREATED)
    with django_capture_on_commit_callbacks(execute=True), scopes_disabled():
        payment.confirm(send_mail=False)
        cancel_order(paid.pk, send_mail=False)
    for order in (paid, pending):
        with scopes_disabled():
            assert not SzamlazzOrder.objects.filter(order=order).exists()  # nothing was queued
        assert sync(order) == invoicing.DONE  # and a job that runs anyway does nothing
        assert docs(order) == []
    assert fake.requests == []


def test_nothing_happens_while_the_old_plugin_is_enabled(fake, event, item, django_capture_on_commit_callbacks):
    # Set directly, so the old plugin's own handlers (which talk to the real szamlazz.hu) aren't involved.
    with scopes_disabled():
        Event.objects.filter(pk=event.pk).update(plugins="pretix_szamlazz,pretix_szamlazz2")
    event.refresh_from_db()
    order = make_order(event, item)
    with django_capture_on_commit_callbacks(execute=True):
        invoicing.request_sync(order)
    assert sync(order) == invoicing.DONE
    assert docs(order) == []
    assert fake.requests == []


def test_documents_page_ignores_older_orders(client, admin, fake, event, item):
    backdate(make_order(event, item, code="OLD01"))
    make_order(event, item, code="NEW01")
    client.login(email="admin@example.com", password="admin")
    page = client.get("/control/event/csikszerda/popup/szamlazz/").content.decode()
    assert "NEW01" in page
    assert "OLD01" not in page


def test_waits_for_an_agent_key(fake, event, order):
    event.settings.delete(invoicing.KEY_SETTING)
    assert sync(order) == invoicing.WAIT
    assert fake.requests == []
    with scopes_disabled():
        assert SzamlazzOrder.objects.get(order=order).last_error == invoicing.NO_KEY
    event.settings.set(invoicing.KEY_SETTING, "new-key")
    assert sync(order) == invoicing.DONE
    assert docs(order)[0].state == Doc.STATE_ISSUED
    keys = {el.text for _, root in fake.requests for el in root.iter() if el.tag.endswith("szamlaagentkulcs")}
    assert keys == {"new-key"}
    with scopes_disabled():
        assert SzamlazzOrder.objects.get(order=order).last_error == ""


def test_settings_page_stores_the_key(client, admin, event):
    client.login(email="admin@example.com", password="admin")
    url = "/control/event/csikszerda/popup/szamlazz/settings/"
    response = client.post(url, {"szamlazz2_agent_key": "secret-key", "szamlazz2_invoice_testmode": "on"})
    assert response.status_code == 302
    event.settings.flush()
    assert event.settings.get(invoicing.KEY_SETTING) == "secret-key"
    assert invoicing.invoices_testmode(event)
    page = client.get(url).content.decode()
    assert "secret-key" not in page  # shown redacted
    # Saving again without retyping it keeps the key.
    client.post(url, {"szamlazz2_agent_key": "*****"})
    event.settings.flush()
    assert event.settings.get(invoicing.KEY_SETTING) == "secret-key"


def request_for(order):
    with scopes_disabled():
        doc = Doc(order=order, kind=Doc.KIND_INVOICE, reference=order.code, lines=invoicing.invoice_lines(order))
        return invoicing.invoice_request(order, doc)


def set_address(order, **fields):
    with scopes_disabled():
        InvoiceAddress.objects.filter(order=order).update(**fields)


def test_private_buyer(fake, order):
    request = request_for(order)
    assert request.vevo.nev == "Kiss Anna" and request.vevo.alairo_neve is None
    assert request.vevo.adoalany == invoicing.ADOALANY_NONE and request.vevo.adoszam is None
    assert request.vevo.orszag == "Magyarország"
    assert request.fejlec.fizmod == "Bankkártya"


def test_hungarian_business(fake, order):
    set_address(order, is_business=True, company="Kórus Kft.", vat_id="12345676-2-41", vat_id_validated=True)
    request = request_for(order)
    assert request.vevo.nev == "Kórus Kft." and request.vevo.alairo_neve == "Kiss Anna"
    assert request.vevo.adoalany == invoicing.ADOALANY_HUNGARIAN_TAX_NUMBER
    assert request.vevo.adoszam == "12345676-2-41" and request.vevo.adoszam_eu is None


@pytest.mark.parametrize("vat_id, validated, error", [("", False, "gave no tax number"),
                                                       ("12345676-2-41", False, "hasn't been checked")])
def test_hungarian_business_needs_a_checked_tax_number(fake, order, vat_id, validated, error):
    set_address(order, is_business=True, company="Kórus Kft.", vat_id=vat_id, vat_id_validated=validated)
    assert sync(order) == invoicing.STUCK
    assert error in docs(order)[0].error
    assert creates(fake) == []


@pytest.mark.parametrize("country, vat_id, adoalany, eu_vat_id", [
    ("AT", "ATU12345678", invoicing.ADOALANY_EU_BUSINESS, "ATU12345678"),
    ("AT", "", invoicing.ADOALANY_EU_BUSINESS, None),
    ("GB", "", invoicing.ADOALANY_NON_EU_BUSINESS, None),
])
def test_foreign_business(fake, order, country, vat_id, adoalany, eu_vat_id):
    set_address(order, is_business=True, company="Chor GmbH", country=country, vat_id=vat_id)
    request = request_for(order)
    assert request.vevo.adoalany == adoalany and request.vevo.adoszam_eu == eu_vat_id and request.vevo.adoszam is None


def test_incomplete_address_fails_visibly(fake, order):
    set_address(order, zipcode="", street=" ")
    assert sync(order) == invoicing.STUCK
    assert "has no postcode, street address" in docs(order)[0].error
    assert creates(fake) == []


def test_payment_method_comes_from_the_payment(fake, order):
    with scopes_disabled():
        order.payments.update(provider="banktransfer")
    assert request_for(order).fejlec.fizmod == "Átutalás"


def test_unknown_payment_method_fails_visibly(fake, order):
    with scopes_disabled():
        order.payments.update(provider="manual")
    assert sync(order) == invoicing.STUCK
    assert "“manual” have no szamlazz.hu payment method" in docs(order)[0].error
    assert creates(fake) == []


def test_settings_page_warns_about_invoice_settings(client, admin, event):
    client.login(email="admin@example.com", password="admin")
    url = "/control/event/csikszerda/popup/szamlazz/settings/"
    assert "must give their tax number" in client.get(url).content.decode()
    for key, value in (("invoice_generate", "False"), ("invoice_address_asked", True),
                       ("invoice_address_required", True), ("invoice_name_required", True),
                       ("invoice_address_vatid", True), ("invoice_address_vatid_required_countries", ["HU"])):
        event.settings.set(key, value)
    assert "alert-warning" not in client.get(url).content.decode()


def test_editing_the_catalog_does_not_reissue(fake, event, order):
    sync(order)
    with scopes_disabled():
        order.positions.first().item.__class__.objects.filter(event=event).update(name="Átnevezett jegy")
        event.date_from = event.date_from + datetime.timedelta(days=1)
        event.save()
    assert sync(order) == invoicing.DONE
    assert len(docs(order)) == 1 and len(creates(fake)) == 1


def test_changing_the_price_reissues(fake, order):
    sync(order)
    with scopes_disabled():
        order.positions.update(price=Decimal("2500"))
        order.total = Decimal("2500")
        order.save()
        order.payments.update(amount=Decimal("2500"))
    assert sync(order) == invoicing.DONE
    assert [d.kind for d in docs(order)] == [Doc.KIND_INVOICE, Doc.KIND_STORNO, Doc.KIND_INVOICE]


def test_account_problem_waits_and_recovers(fake, order):
    fake.fail_next = ("error", "3", "Sikertelen bejelentkezés")
    assert sync(order) == invoicing.WAIT
    [doc] = docs(order)
    assert doc.state == Doc.STATE_PENDING
    with scopes_disabled():
        assert "Sikertelen bejelentkezés" in SzamlazzOrder.objects.get(order=order).last_error
        assert SzamlazzOrder.objects.get(order=order).needs_sync
    # Fixed: the next run (a retry or the periodic task) issues it.
    assert sync(order) == invoicing.DONE
    assert docs(order)[0].state == Doc.STATE_ISSUED
    with scopes_disabled():
        assert SzamlazzOrder.objects.get(order=order).last_error == ""


def test_refused_lookup_waits_and_recovers(fake, order):
    fake.lookup_error = ("3", "Sikertelen bejelentkezés")
    assert sync(order) == invoicing.WAIT
    assert creates(fake) == []
    with scopes_disabled():
        assert SzamlazzOrder.objects.get(order=order).needs_sync
    fake.lookup_error = None
    assert sync(order) == invoicing.DONE
    assert docs(order)[0].state == Doc.STATE_ISSUED


def test_invoice_reversed_on_szamlazz_while_unanswered(fake, order):
    fake.fail_next = "timeout_after"
    sync(order)
    fake.docs[-1]["reversed"] = True  # someone reversed it on szamlazz.hu directly
    backdate_sending(order)
    assert sync(order) == invoicing.STUCK
    [doc] = docs(order)
    assert doc.state == Doc.STATE_FAILED and "already been reversed" in doc.error
    assert len(fake.invoices) == 1


def test_late_answer_is_recorded(fake, order, monkeypatch):
    from pretix_szamlazz2 import szamlazz

    create_invoice = szamlazz.create_invoice
    calls = []

    def answer_late(request):
        result = create_invoice(request)
        if not calls:
            # Meanwhile another run checked this request and put it back to be sent.
            Doc.objects.filter(state=Doc.STATE_SENDING).update(state=Doc.STATE_PENDING)
        calls.append(result)
        return result

    monkeypatch.setattr(szamlazz, "create_invoice", answer_late)
    sync(order)
    assert "pretix_szamlazz2.late_answer" in log_actions(order)


def test_disabled_plugin_does_nothing(fake, event, order):
    with scopes_disabled():
        event.disable_plugin("pretix_szamlazz2")
        event.save()
    order.refresh_from_db()
    assert sync(order) == invoicing.DONE
    assert fake.requests == []


def test_periodic_task_only_picks_up_enabled_events(event, order, monkeypatch):
    from pretix_szamlazz2 import signals, tasks

    queued = []
    monkeypatch.setattr(tasks, "enqueue", queued.append)
    with scopes_disabled():
        SzamlazzOrder.objects.create(order=order, needs_sync=True, sync_requested=now() - datetime.timedelta(hours=1))
    signals.szamlazz_periodic(sender=None)
    assert [o.code for o in queued] == ["ABC12"]

    queued.clear()
    with scopes_disabled():
        event.disable_plugin("pretix_szamlazz2")
        event.save()
    signals.szamlazz_periodic(sender=None)
    assert queued == []


def test_migrations_match_models():
    with override_settings(MIGRATION_MODULES={}):
        call_command("makemigrations", "pretix_szamlazz2", "--check", "--dry-run")

import datetime
import xml.etree.ElementTree as ET
from decimal import Decimal
from typing import Optional

import pytest
import requests
from django.utils.timezone import now
from django_scopes import scopes_disabled

from pretix.base.models import (
    Event, InvoiceAddress, Item, Order, OrderPayment, OrderPosition, Organizer, Team, User,
)

NS_CREATE = "{http://www.szamlazz.hu/xmlszamla}"
NS_STORNO = "{http://www.szamlazz.hu/xmlszamlast}"
NS_LOOKUP = "{http://www.szamlazz.hu/xmlszamlaxml}"


class FakeResponse:
    def __init__(self, body: str = "", headers: Optional[dict] = None, status: int = 200):
        self.content = body.encode()
        self.text = body
        self.headers = headers or {}
        self.status_code = status


class FakeSzamlazz:
    """Stands in for https://www.szamlazz.hu/szamla/ and keeps the invoices it has issued.

    ``fail_next`` makes the next invoice or storno request misbehave:
    "timeout_before" (nothing created), "timeout_after" (created, but the answer is lost),
    "maintenance", or ("error", code, message).
    """

    def __init__(self):
        self.docs = []  # dicts: number, type, ref, order_number, reversed, gross, email, lines
        self.requests = []
        self.fail_next = None
        self.lookups_unavailable = False
        self.lookup_error = None  # (code, message): lookups are refused, e.g. a wrong key

    def find(self, number=None, order_number=None):
        matching = [d for d in self.docs if (number and d["number"] == number)
                    or (order_number and d["order_number"] == order_number)]
        return matching[-1] if matching else None

    @property
    def invoices(self):
        return [d for d in self.docs if d["type"] == "SZ"]

    @property
    def stornos(self):
        return [d for d in self.docs if d["type"] == "SS"]

    def post(self, url, files=None, timeout=None):
        assert url == "https://www.szamlazz.hu/szamla/"
        assert timeout and files
        ((action, body),) = files.items()
        root = ET.fromstring(body)
        self.requests.append((action, root))
        if action == "action-szamla_agent_xml":
            return self._lookup(root)
        failure, self.fail_next = self.fail_next, None
        if failure == "timeout_before":
            raise requests.Timeout("read timed out")
        if failure == "maintenance":
            return FakeResponse(headers={"szlahu_error_code": "1", "szlahu_error": "Rendszerkarbantart%C3%A1s"})
        if isinstance(failure, tuple):
            _, code, message = failure
            return FakeResponse(self._valasz(False, hibakod=code, hibauzenet=message),
                                headers={"szlahu_error_code": code, "szlahu_error": message})
        response = self._create(root) if action == "action-xmlagentxmlfile" else self._storno(root)
        if failure == "timeout_after":
            raise requests.Timeout("read timed out")
        return response

    def _number(self):
        return f"E-TEST-2026-{len(self.docs) + 1}"

    def _valasz(self, ok, **fields):
        inner = "".join(f"<{k}>{v}</{k}>" for k, v in fields.items())
        return (f'<?xml version="1.0" encoding="UTF-8"?><xmlszamlavalasz xmlns="http://www.szamlazz.hu/xmlszamlavalasz">'
                f'<sikeres>{"true" if ok else "false"}</sikeres>{inner}</xmlszamlavalasz>')

    def _create(self, root):
        tetelek = root.findall(f"{NS_CREATE}tetelek/{NS_CREATE}tetel")
        doc = {
            "number": self._number(),
            "type": "SZ",
            "ref": "",
            "order_number": root.findtext(f"{NS_CREATE}fejlec/{NS_CREATE}rendelesSzam"),
            "reversed": False,
            "gross": sum(Decimal(t.findtext(f"{NS_CREATE}bruttoErtek")) for t in tetelek),
            "email": root.findtext(f"{NS_CREATE}vevo/{NS_CREATE}email"),
            "lines": [t.findtext(f"{NS_CREATE}megnevezes") for t in tetelek],
            "buyer": root.findtext(f"{NS_CREATE}vevo/{NS_CREATE}nev"),
        }
        self.docs.append(doc)
        return FakeResponse(self._valasz(True, szamlaszam=doc["number"], szamlanetto=doc["gross"],
                                         szamlabrutto=doc["gross"],
                                         vevoifiokurl=f"<![CDATA[https://www.szamlazz.hu/szamla/?page=vevoifiokpay&partguid={doc['number']}]]>"))

    def _storno(self, root):
        number = root.findtext(f"{NS_STORNO}fejlec/{NS_STORNO}szamlaszam")
        original = self.find(number=number)
        if original is None:
            return FakeResponse(headers={"szlahu_error_code": "7", "szlahu_error": "nincs ilyen sz%C3%A1mla"})
        if original["reversed"]:
            return FakeResponse(self._valasz(False, hibakod="335", hibauzenet="already reversed"),
                                headers={"szlahu_error_code": "335", "szlahu_error": "already%20reversed"})
        original["reversed"] = True
        doc = dict(original, number=self._number(), type="SS", ref=number, reversed=False, gross=-original["gross"])
        self.docs.append(doc)
        return FakeResponse(self._valasz(True, szamlaszam=doc["number"], szamlabrutto=doc["gross"]))

    def _lookup(self, root):
        if self.lookups_unavailable:
            raise requests.ConnectionError("connection refused")
        if self.lookup_error:
            code, message = self.lookup_error
            return FakeResponse(
                '<?xml version="1.0" encoding="UTF-8"?>\n<xmlszamlavalasz xmlns="http://www.szamlazz.hu/xmlszamlavalasz">'
                f'<sikeres>false</sikeres><hibakod>{code}</hibakod><hibauzenet>{message}</hibauzenet></xmlszamlavalasz>')
        doc = self.find(number=root.findtext(f"{NS_LOOKUP}szamlaszam"),
                        order_number=root.findtext(f"{NS_LOOKUP}rendelesSzam"))
        if doc is None:
            # What the live API returns for an unknown order number (2026-12-14): the error is in the body.
            return FakeResponse(
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<xmlszamlavalasz xmlns="http://www.szamlazz.hu/xmlszamlavalasz" '
                'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
                '<sikeres>false</sikeres>\n<hibakod><![CDATA[7]]></hibakod>\n'
                '<hibauzenet><![CDATA[Hiányzó adat: számla xml (ismeretlen számlaszám, rendelésszám vagy '
                'hiányzó adat)]]></hibauzenet>\n</xmlszamlavalasz>')
        return FakeResponse(
            '<?xml version="1.0" encoding="UTF-8"?><szamla xmlns="http://www.szamlazz.hu/szamla">'
            f'<alap><szamlaszam>{doc["number"]}</szamlaszam><tipus>{doc["type"]}</tipus>'
            f'{"<hivszamlaszam>%s</hivszamlaszam>" % doc["ref"] if doc["ref"] else ""}'
            f'<kelt>2026-06-13</kelt><rendelesszam>{doc["order_number"]}</rendelesszam>'
            f'<sztornozott>{"true" if doc["reversed"] else "false"}</sztornozott></alap>'
            f'<vevo><nev>x</nev><email>{doc["email"]}</email></vevo>'
            f'<osszegek><totalossz><netto>{doc["gross"]}</netto><afa>0</afa><brutto>{doc["gross"]}</brutto></totalossz></osszegek>'
            '</szamla>')


@pytest.fixture
def fake(monkeypatch):
    fake = FakeSzamlazz()
    monkeypatch.setattr("pretix_szamlazz2.szamlazz.requests.post", fake.post)
    return fake


@pytest.fixture
def event():
    with scopes_disabled():
        organizer = Organizer.objects.create(name="Csíkszerda", slug="csikszerda")
        event = Event.objects.create(
            organizer=organizer, name="Popup", slug="popup", currency="HUF",
            date_from=datetime.datetime(2026, 10, 16, 19, 0, tzinfo=datetime.timezone.utc),
        )
        # As in the control panel: runs the plugin's installed() hook.
        event.enable_plugin("pretix_szamlazz2")
        event.save()
        event.settings.set("szamlazz2_agent_key", "test-agent-key")
        return event


@pytest.fixture
def item(event):
    with scopes_disabled():
        return Item.objects.create(event=event, name="Jegy", default_price=Decimal("3000"))


def make_order(event, item, prices=(Decimal("3000"),), status=Order.STATUS_PAID, code="ABC12", testmode=False,
               email: Optional[str] = "vevo@example.com"):
    with scopes_disabled():
        order = Order.objects.create(
            code=code, event=event, email=email, status=status, testmode=testmode,
            datetime=now(), expires=now() + datetime.timedelta(days=1), total=sum(prices, Decimal("0")),
            locale="en", sales_channel=event.organizer.sales_channels.get(identifier="web"),
        )
        for i, price in enumerate(prices, start=1):
            OrderPosition.objects.create(order=order, item=item, price=price, positionid=i)
        if status == Order.STATUS_PAID and order.total > 0:
            OrderPayment.objects.create(order=order, amount=order.total, provider="stripe",
                                        state=OrderPayment.PAYMENT_STATE_CONFIRMED)
        InvoiceAddress.objects.create(order=order, name_parts={"_scheme": "full", "full_name": "Kiss Anna"},
                                      street="Fő utca 1.", zipcode="1011", city="Budapest", country="HU")
        return order


@pytest.fixture
def order(event, item):
    return make_order(event, item)


@pytest.fixture
def admin(event):
    with scopes_disabled():
        user = User(email="admin@example.com")
        user.set_password("admin")
        user.save()
        team = Team.objects.create(organizer=event.organizer, all_event_permissions=True,
                                   all_organizer_permissions=True, all_events=True)
        team.members.add(user)
        return user

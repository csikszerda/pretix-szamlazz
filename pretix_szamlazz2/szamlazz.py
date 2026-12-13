"""Számla Agent client: https://docs.szamlazz.hu/agent

Requests are built from the dataclasses generated from szamlazz.hu's XSDs. Responses are read with
ElementTree, taking only the fields we use, so a response that leaves out an element the XSD calls
required doesn't stop us from learning whether an invoice exists.
"""

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional
from urllib.parse import unquote_plus

import requests
from xsdata.formats.dataclass.context import XmlContext
from xsdata.formats.dataclass.serializers import XmlSerializer

from .szamlazz_types import SzamlaLetrehozas, SzamlaSztorno, SzamlaXmlLekeres

URL = "https://www.szamlazz.hu/szamla/"
# Connect, read. Creating an e-invoice can take a while on their side.
TIMEOUT = (10, 90)

# Error codes from https://docs.szamlazz.hu/agent/basics/error-codes
ERROR_MAINTENANCE = "1"
# Returned by the XML lookup when there is no such invoice (and when a required field is missing,
# which our requests never do).
ERROR_NOT_FOUND = "7"

xml_serializer = XmlSerializer(context=XmlContext())

NS_VALASZ = "{http://www.szamlazz.hu/xmlszamlavalasz}"
NS_SZAMLA = "{http://www.szamlazz.hu/szamla}"


class SzamlazzError(Exception):
    """szamlazz.hu answered and refused the request. Retrying the same request won't help."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}" if code else message)
        self.code = code
        self.message = message


class SzamlazzUnavailable(Exception):
    """No usable answer (network error, timeout, maintenance, garbled response).

    For requests that create something, the outcome is unknown: it may or may not have happened.
    """


@dataclass
class Issued:
    number: str
    gross: Optional[Decimal]
    customer_url: str


@dataclass
class FoundInvoice:
    number: str
    type: str  # "SZ" invoice, "SS" storno, ...
    referenced_number: str  # for a storno: the invoice it reverses
    order_number: str
    reversed: bool
    issue_date: str  # YYYY-MM-DD
    email: str
    gross: Optional[Decimal]


def _post(form_field: str, request: object) -> requests.Response:
    try:
        response = requests.post(URL, files={form_field: xml_serializer.render(request)}, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise SzamlazzUnavailable(f"szamlazz.hu could not be reached: {e}") from e
    code = response.headers.get("szlahu_error_code", "")
    if code:
        message = unquote_plus(response.headers.get("szlahu_error", ""))
        if code == ERROR_MAINTENANCE:
            raise SzamlazzUnavailable(f"szamlazz.hu maintenance: {message}")
        raise SzamlazzError(code, message)
    if response.status_code >= 500:
        raise SzamlazzUnavailable(f"szamlazz.hu returned HTTP {response.status_code}")
    return response


def _text(el: Optional[ET.Element], path: str, ns: str) -> str:
    if el is None:
        return ""
    found = el.find("/".join(ns + p for p in path.split("/")))
    return (found.text or "").strip() if found is not None else ""


def _decimal(value: str) -> Optional[Decimal]:
    try:
        return Decimal(value) if value else None
    except ArithmeticError:
        return None


def _parse_xml(response: requests.Response) -> ET.Element:
    try:
        return ET.fromstring(response.content)
    except ET.ParseError as e:
        raise SzamlazzUnavailable(f"Unreadable response from szamlazz.hu: {response.text[:300]}") from e


def _issued(response: requests.Response) -> Issued:
    root = _parse_xml(response)
    if root.tag != NS_VALASZ + "xmlszamlavalasz":
        raise SzamlazzUnavailable(f"Unexpected response from szamlazz.hu: {response.text[:300]}")
    if _text(root, "sikeres", NS_VALASZ) != "true":
        code = _text(root, "hibakod", NS_VALASZ)
        message = _text(root, "hibauzenet", NS_VALASZ)
        if code == ERROR_MAINTENANCE:
            raise SzamlazzUnavailable(f"szamlazz.hu maintenance: {message}")
        raise SzamlazzError(code, message)
    number = _text(root, "szamlaszam", NS_VALASZ) or unquote_plus(response.headers.get("szlahu_szamlaszam", ""))
    if not number:
        raise SzamlazzUnavailable(f"szamlazz.hu reported success without an invoice number: {response.text[:300]}")
    return Issued(
        number=number,
        gross=_decimal(_text(root, "szamlabrutto", NS_VALASZ) or response.headers.get("szlahu_bruttovegosszeg", "")),
        customer_url=_text(root, "vevoifiokurl", NS_VALASZ) or unquote_plus(response.headers.get("szlahu_vevoifiokurl", "")),
    )


def create_invoice(request: SzamlaLetrehozas) -> Issued:
    return _issued(_post("action-xmlagentxmlfile", request))


def reverse_invoice(request: SzamlaSztorno) -> Issued:
    return _issued(_post("action-szamla_agent_st", request))


def find_invoice(key: str, *, number: Optional[str] = None, order_number: Optional[str] = None) -> Optional[FoundInvoice]:
    """Look an invoice up by its number or by the order number it was issued with. None if there is none."""
    try:
        response = _post("action-szamla_agent_xml", SzamlaXmlLekeres(
            szamlaagentkulcs=key,
            szamlaszam=number,
            rendeles_szam=None if number else order_number,
        ))
    except SzamlazzError as e:
        if e.code == ERROR_NOT_FOUND:
            return None
        raise
    root = _parse_xml(response)
    if root.tag == NS_VALASZ + "xmlszamlavalasz" and _text(root, "sikeres", NS_VALASZ) != "true":
        # This is how szamlazz.hu actually reports errors here, including "no such invoice" (checked
        # against the live API on 2026-12-14): in the body, not in the szlahu_error_code header.
        code = _text(root, "hibakod", NS_VALASZ)
        if code == ERROR_NOT_FOUND:
            return None
        message = _text(root, "hibauzenet", NS_VALASZ)
        if code == ERROR_MAINTENANCE:
            raise SzamlazzUnavailable(f"szamlazz.hu maintenance: {message}")
        raise SzamlazzError(code, message)
    if root.tag != NS_SZAMLA + "szamla":
        raise SzamlazzUnavailable(f"Unexpected response from szamlazz.hu: {response.text[:300]}")
    alap = root.find(NS_SZAMLA + "alap")
    return FoundInvoice(
        number=_text(alap, "szamlaszam", NS_SZAMLA),
        type=_text(alap, "tipus", NS_SZAMLA),
        referenced_number=_text(alap, "hivszamlaszam", NS_SZAMLA),
        order_number=_text(alap, "rendelesszam", NS_SZAMLA),
        reversed=_text(alap, "sztornozott", NS_SZAMLA) == "true",
        issue_date=_text(alap, "kelt", NS_SZAMLA),
        email=_text(root, "vevo/email", NS_SZAMLA),
        gross=_decimal(_text(root, "osszegek/totalossz/brutto", NS_SZAMLA)),
    )

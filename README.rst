Pretix Számlázz.hu Plugin
=========================

A `pretix`_ plugin that issues Hungarian invoices through the `Számlázz.hu Számla Agent`_ API. pretix's
own invoices aren't accepted by the Hungarian tax authority, so events using this plugin have pretix
invoicing turned off and szamlazz.hu issues (and emails) the invoices instead.

This plugin is only set up to do the basic invoicing for Csíkszerda: tax-exempt (AAM) items in HUF,
paid by card, with Csíkszerda's email texts. If you use it, make sure you adjust it to your needs!
We take no responsibility for any problems if you use it.

This package contains two pretix plugins:

* ``pretix_szamlazz2`` ("Számlázz.hu invoices"): the current plugin, described below.
* ``pretix_szamlazz`` ("Pretix Szamlazz.hu Plugin"): the original one, kept unchanged for the events it
  already invoiced, so their orders are never touched by the new code. It will be removed once those
  events no longer need it. Don't enable it on new events.

What it does
------------

* **Paid orders** get an invoice, emailed to the customer by szamlazz.hu.
* **Cancelled orders** get a storno invoice for their invoice.
* **Changed orders** (products, prices, partial cancellation) get a storno invoice for the old invoice
  and a new invoice, whose order number on szamlazz.hu is ``CODE-2``, ``CODE-3``, ...
* Free orders and test mode orders aren't invoiced.
* Orders that can't be invoiced as configured (another currency, items with VAT, no invoice address)
  are flagged with the reason instead of sending a wrong invoice.

The work happens in a background job after the order change is saved, so a slow or unavailable
szamlazz.hu never blocks a payment or cancellation. Each invoice is recorded before it is sent; if the
answer is lost (timeout, crash), the next attempt asks szamlazz.hu whether it exists before sending
again, so nothing is issued twice. Temporary failures are retried automatically, and pretix's periodic
task picks up anything left over. If szamlazz.hu rejects an invoice, the error is shown and a person
has to retry it.

Where to see it
---------------

* **Order page:** a Számlázz.hu box lists the order's invoices and storno invoices with their numbers,
  status, when they were sent and to whom, a link to open them on szamlazz.hu, any error, and a
  *Retry* / *Check and update now* button.
* **Event navigation → Számlázz.hu:** every document of the event, filterable by status, plus paid
  orders that have no invoice on record.
* **Order history:** every invoice issued, failed or linked is logged.

Configuration
-------------

* Enable the plugin for the event.
* Enter the event's Számla Agent key under event settings → Számlázz.hu. Until it is set, orders wait
  (the order page says so) and are invoiced once it is. Copying an event copies the key.
* Test mode orders are only invoiced if "Invoice test mode orders" is on there; use that only with the
  key of a szamlazz.hu test account.
* pretix's invoice settings: generate invoices "no"; ask for and require the invoice address and the
  customer name; ask for the VAT ID and require it in Hungary. The Számlázz.hu settings page warns
  about any of these that aren't set.
* The invoice settings (e-invoice, email texts, reply-to address, payment method names) are in
  ``pretix_szamlazz2/invoicing.py``.

Buyers and tax numbers
----------------------

Private customers are invoiced as private persons. Business customers are invoiced to their company,
with their tax status for szamlazz.hu (``adoalany``) taken from their country: Hungarian businesses
with their tax number, EU businesses with their EU VAT number if they gave one, others without.

Hungarian businesses enter their tax number (adószám, ``12345678-1-23``) in pretix's VAT ID field.
pretix itself only accepts EU VAT numbers there and checks them with VIES, which rejects Hungarian tax
numbers and businesses without an EU VAT number. Csíkszerda's pretix carries a patch that accepts
Hungarian tax numbers for Hungary instead and checks them offline (check digit, VAT status digit,
county code). Like pretix's other checks, it runs when the form is sent and shows the error next to
the field.

Older orders and the original plugin
------------------------------------

The plugin only handles orders placed after it was first enabled on their event. Orders from before
that, such as those invoiced by the original plugin, never get an invoice, storno or email from it,
whatever happens to them. It also does nothing on an event where the original plugin is still
enabled, so the two can't both invoice an order. The order page says when an order is left alone.

Before issuing the first invoice for an order, the plugin asks szamlazz.hu whether one already exists
for the order number. If so, someone else issued it, normally the original plugin while both were
enabled: the plugin records it and leaves the order alone from then on, like the older orders.

Whether an invoice still fits its order is decided by what was sold and for how much, not by names or
dates, so renaming a product or moving the event doesn't reissue invoices.

Duplicates
----------

Each invoice is recorded before it is sent. If the answer is lost, the plugin waits 30 minutes, then
asks szamlazz.hu whether the invoice exists before sending it again. As a second line of defence, turn
on szamlazz.hu's account setting that rejects repeated order numbers ("Disable order number repetition",
see https://docs.szamlazz.hu/agent/generating_invoice/settings_and_rules/order-number). The plugin's
order numbers (``CODE``, then ``CODE-2`` and so on for reissued invoices) never repeat.

If szamlazz.hu refuses a request because of the account (wrong key, blocked login, e-invoicing not
enabled), orders wait with the reason on the order page and go through once the account is fixed.

Development
-----------

The tests use a fake szamlazz.hu and run against an installed pretix::

    pytest

Type checking uses `pyrefly`_, which understands Django models (needs ``django-stubs``)::

    pyrefly check

With Nix, ``default.nix`` builds the plugin and runs the type check and the tests (``callPackage`` it from pretix's
Python package set, e.g. ``pkgs.pretix.python.pkgs.callPackage ./default.nix {}``).

The request types in ``pretix_szamlazz2/szamlazz_types`` are generated from the XSDs in ``xsd/`` with
``make xsd-gen`` (needs ``xsdata[cli]``).

Translations: ``django-admin makemessages -l hu`` in ``pretix_szamlazz2``, then edit
``locale/hu/LC_MESSAGES/django.po``.

License
-------

Copyright 2024 Patrick Chilton

Released under the terms of the Apache License 2.0

.. _pretix: https://github.com/pretix/pretix
.. _pyrefly: https://pyrefly.org/
.. _Számlázz.hu Számla Agent: https://docs.szamlazz.hu/agent

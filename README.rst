Pretix Számlázz.hu Plugin
=========================

A `pretix`_ plugin that issues Hungarian invoices through the `Számlázz.hu Számla Agent`_ API. pretix's
own invoices aren't accepted by the Hungarian tax authority, so events using this plugin have pretix
invoicing turned off and szamlazz.hu issues (and emails) the invoices instead.

This plugin is only set up to do the basic invoicing for Csíkszerda: tax-exempt (AAM) items in HUF,
paid by card, with Csíkszerda's email texts. If you use it, make sure you adjust it to your needs!
We take no responsibility for any problems if you use it.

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

* Set the ``SZAMLA_AGENT_KEY`` environment variable for the pretix web and worker processes.
* Enable the plugin for the event, and turn off pretix's own invoice generation.
* The invoice settings (e-invoice, payment method, email texts, reply-to address) are in
  ``pretix_szamlazz/invoicing.py``.

Orders from before this version
-------------------------------

Earlier versions didn't keep a record of the invoices they issued. When such an order changes, the
plugin first looks it up on szamlazz.hu and links the invoice it finds, so it never issues a second
one. To link them all up front (and get a report of orders whose invoices don't match), run::

    pretix-manage szamlazz_import --dry-run   # only report
    pretix-manage szamlazz_import             # record what was found

This only reads from szamlazz.hu. Paid orders without an invoice are reported, not invoiced; use the
button on the order page for those.

Development
-----------

The tests use a fake szamlazz.hu and run against an installed pretix::

    pytest

Type checking uses `pyrefly`_, which understands Django models (needs ``django-stubs``)::

    pyrefly check

With Nix, ``default.nix`` builds the plugin and runs the type check and the tests (``callPackage`` it from pretix's
Python package set, e.g. ``pkgs.pretix.python.pkgs.callPackage ./default.nix {}``).

The request types in ``pretix_szamlazz/szamlazz_types`` are generated from the XSDs in ``xsd/`` with
``make xsd-gen`` (needs ``xsdata[cli]``).

Translations: ``django-admin makemessages -l hu`` in ``pretix_szamlazz``, then edit
``locale/hu/LC_MESSAGES/django.po``.

License
-------

Copyright 2024 Patrick Chilton

Released under the terms of the Apache License 2.0

.. _pretix: https://github.com/pretix/pretix
.. _pyrefly: https://pyrefly.org/
.. _Számlázz.hu Számla Agent: https://docs.szamlazz.hu/agent

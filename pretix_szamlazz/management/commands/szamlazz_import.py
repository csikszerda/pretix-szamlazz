import time

from django.core.management.base import BaseCommand
from django.db import transaction
from django_scopes import scopes_disabled

from pretix.base.models import Event, Order

from ... import invoicing, szamlazz
from ...models import SzamlazzDocument, SzamlazzOrder


class Command(BaseCommand):
    help = ("Link invoices that szamlazz.hu already has to orders that have no record of them yet, and report "
            "orders whose invoices don't match. Only reads from szamlazz.hu; never issues anything.")

    def add_arguments(self, parser):
        parser.add_argument("--event", action="append", default=[], help="Event slug (repeatable). Default: all "
                                                                         "events with the plugin enabled.")
        parser.add_argument("--dry-run", action="store_true", help="Look up and report, but don't record anything.")
        parser.add_argument("--delay", type=float, default=0.3, help="Seconds between szamlazz.hu requests.")

    def handle(self, *args, event, dry_run, delay, **options):
        with scopes_disabled():
            events = Event.objects.filter(plugins__contains="pretix_szamlazz").order_by("date_from")
            if event:
                events = events.filter(slug__in=event)
            problems = []
            for ev in events:
                orders = (Order.objects.filter(event=ev, testmode=False, status__in=(Order.STATUS_PAID, Order.STATUS_CANCELED))
                          .exclude(szamlazz_documents__isnull=False)
                          .exclude(szamlazz__checked_existing=True)
                          .order_by("datetime"))
                self.stdout.write(f"{ev.slug}: {orders.count()} orders to look up")
                for order in orders:
                    try:
                        found = szamlazz.find_invoice(order_number=order.code)
                    except (szamlazz.SzamlazzUnavailable, szamlazz.SzamlazzError) as e:
                        problems.append(f"{ev.slug} {order.code}: lookup failed: {e}")
                        continue
                    finally:
                        time.sleep(delay)
                    if found:
                        what = f"{found.type} {found.number}" + (f" (reverses {found.referenced_number})" if found.referenced_number else "")
                        what += f", {found.gross} Ft" + (", reversed" if found.reversed else "")
                    else:
                        what = "no invoice"
                    self.stdout.write(f"  {order.code} [{order.get_status_display()}, {order.total} Ft]: {what}")

                    is_reversed = bool(found) and (found.type == "SS" or found.reversed)
                    if order.status == Order.STATUS_PAID and order.total > 0:
                        if not found or is_reversed:
                            problems.append(f"{ev.slug} {order.code}: paid, but has no valid invoice")
                        elif found.gross is not None and found.gross != order.total:
                            problems.append(f"{ev.slug} {order.code}: invoice {found.number} is for {found.gross} Ft, "
                                            f"the order total is {order.total} Ft")
                    elif order.status == Order.STATUS_CANCELED and found and not is_reversed:
                        problems.append(f"{ev.slug} {order.code}: cancelled, but invoice {found.number} isn't reversed")

                    if dry_run:
                        continue
                    with transaction.atomic():
                        state = invoicing._lock(order.pk)
                        if state.checked_existing or SzamlazzDocument.objects.filter(order=order).exists():
                            continue
                        if found:
                            invoicing.import_found(order, found)
                        state.checked_existing = True
                        state.save(update_fields=["checked_existing"])

            self.stdout.write("")
            if problems:
                self.stdout.write(self.style.WARNING(f"{len(problems)} orders need a look:"))
                for p in problems:
                    self.stdout.write(f"  {p}")
            else:
                self.stdout.write(self.style.SUCCESS("All looked-up orders match their szamlazz.hu invoices."))
            if dry_run:
                self.stdout.write("Dry run: nothing was recorded.")

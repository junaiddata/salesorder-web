"""Fill AlabamaCustomer.salesman from the salesman names already in Alabama's own files.

For each Alabama customer the salesman text on its MOST RECENT Alabama record is used (sales summary line, delivery
order, SAP quotation, SAP sales order). That text goes through the existing Settings mapping (AlabamaSalesmanMapping,
e.g. 'A. KADER' -> 'KADER') and is then matched, by name, to a so.Salesman. Nothing is guessed:

  * a name that matches no so.Salesman, or matches more than one, leaves the customer without a salesman;
  * a customer that already has a salesman is never changed;
  * so.Salesman, the mapping table and Junaid customers are only read.

Default is a DRY RUN that prints, per salesman name found in the files, what it maps to and how many customers it
would cover (the "no match" rows are the ones that need a mapping row on the Alabama Settings page).

  python manage.py fill_alabama_customer_salesmen                       # report only
  python manage.py fill_alabama_customer_salesmen --report /tmp/s.csv   # report + CSV
  python manage.py fill_alabama_customer_salesmen --apply               # fill the empty salesmen
"""
import csv
from collections import Counter, defaultdict

from django.core.management.base import BaseCommand
from django.db import transaction

from alabama.customer_sync import SalesmanResolver
from alabama.models import (
    AlabamaCustomer, AlabamaDeliveryOrder, AlabamaSalesLine, AlabamaSalesOrder, AlabamaSAPQuotation,
)


def _key(text):
    return (text or '').strip().upper()


_usable = SalesmanResolver.usable


def latest_salesman_text_by_code():
    """{CUSTOMER CODE: (date, salesman text)} taken from the most recent usable record across the Alabama sources."""
    latest = {}

    def see(code, text, when):
        code = _key(code)
        if not code or not _usable(text):
            return
        when = when.toordinal() if when else 0
        if code not in latest or when >= latest[code][0]:
            latest[code] = (when, text.strip())

    for code, text, when in AlabamaSalesLine.objects.filter(sales_employee__isnull=False) \
            .values_list('customer__customer_code', 'sales_employee', 'posting_date').iterator(chunk_size=2000):
        see(code, text, when)
    for code, text, when in AlabamaDeliveryOrder.objects.filter(sales_person__isnull=False) \
            .values_list('customer__customer_code', 'sales_person', 'date').iterator(chunk_size=2000):
        see(code, text, when)
    for model in (AlabamaSAPQuotation, AlabamaSalesOrder):
        for code, text, when in model.objects.filter(salesman_name__isnull=False).exclude(customer_code__isnull=True) \
                .values_list('customer_code', 'salesman_name', 'posting_date').iterator(chunk_size=2000):
            see(code, text, when)
    return {code: v[1] for code, v in latest.items()}


class Command(BaseCommand):
    help = 'Fill empty AlabamaCustomer.salesman from the salesman names in Alabama files (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write the salesmen (default: report only).')
        parser.add_argument('--report', help='Write a CSV with one row per salesman name found.')

    def handle(self, *args, **opts):
        from so.models import Salesman

        resolver = SalesmanResolver()
        resolve = resolver.resolve

        texts = latest_salesman_text_by_code()
        customers = {_key(c.customer_code): c for c in AlabamaCustomer.objects.all()}

        per_text = defaultdict(lambda: {'customers': 0, 'would_fill': 0})
        to_fill = {}
        for code, text in texts.items():
            cust = customers.get(code)
            if cust is None:
                continue
            canonical, sid, note = resolve(text)
            stat = per_text[text]
            stat['customers'] += 1
            stat['canonical'], stat['sid'], stat['note'] = canonical, sid, note
            if sid and cust.salesman_id is None:
                stat['would_fill'] += 1
                to_fill[cust.pk] = sid

        sm_names = dict(Salesman.objects.values_list('pk', 'salesman_name'))
        rows = []
        for text, st in sorted(per_text.items(), key=lambda kv: -kv[1]['customers']):
            rows.append({'salesman_in_files': text, 'maps_to': st['canonical'],
                         'matched_salesman': sm_names.get(st['sid'], ''), 'customers': st['customers'],
                         'would_fill': st['would_fill'], 'note': st['note'] or 'ok'})
        self.stdout.write(f"{'salesman in files':<28}{'maps to':<22}{'so.Salesman':<26}{'cust':>6}{'fill':>6}  note")
        for r in rows:
            self.stdout.write(f"{r['salesman_in_files'][:27]:<28}{r['maps_to'][:21]:<22}"
                              f"{r['matched_salesman'][:25]:<26}{r['customers']:>6}{r['would_fill']:>6}  {r['note']}")
        if opts.get('report'):
            with open(opts['report'], 'w', newline='', encoding='utf-8-sig') as fh:
                w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ['salesman_in_files'])
                w.writeheader()
                w.writerows(rows)
            self.stdout.write(f"Report written to {opts['report']}")

        no_text = sum(1 for k, c in customers.items() if k not in texts)
        already = sum(1 for c in customers.values() if c.salesman_id)
        unmatched = sum(st['customers'] for st in per_text.values() if not st['sid'])
        label = 'APPLIED' if opts['apply'] else 'DRY RUN (nothing written)'
        self.stdout.write(f"\n{label}: {len(to_fill)} customer(s) get a salesman; {already} already have one; "
                          f"{unmatched} customer(s) have a name with no matching salesman; "
                          f"{no_text} customer(s) appear in no Alabama file with a salesman.")
        if not opts['apply'] or not to_fill:
            return
        with transaction.atomic():
            by_salesman = defaultdict(list)
            for cust_pk, sid in to_fill.items():
                by_salesman[sid].append(cust_pk)
            for sid, pks in by_salesman.items():
                # only customers that still have no salesman: never overwrite one
                AlabamaCustomer.objects.filter(pk__in=pks, salesman__isnull=True).update(salesman_id=sid)
        self.stdout.write('Done.')

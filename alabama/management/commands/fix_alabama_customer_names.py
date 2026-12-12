"""Correct Alabama customer names that were copied from Junaid, using the names already in Alabama's own SAP data
(SAP quotation + SAP sales order uploads, which store the real customer name next to the customer code).

Only writes AlabamaCustomer.customer_name. so.Customer (Junaid) is only read, for the comparison report.
Default is a DRY RUN; nothing is written unless --apply is given. Safe to re-run.

  python manage.py fix_alabama_customer_names                       # report only
  python manage.py fix_alabama_customer_names --report names.csv    # report + write a CSV to review
  python manage.py fix_alabama_customer_names --apply               # write the corrected names
"""
import csv
from collections import Counter, defaultdict

from django.core.management.base import BaseCommand
from django.db import transaction

from alabama.customer_sync import PLACEHOLDER_NAMES, clean_name, norm_name
from alabama.models import AlabamaCustomer, AlabamaSalesOrder, AlabamaSAPQuotation


def _key(code):
    return (code or '').strip().upper()


class Command(BaseCommand):
    help = 'Fix AlabamaCustomer names from Alabama SAP quotation / sales order data (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write the corrected names (default: report only).')
        parser.add_argument('--report', help='Write a CSV of every customer: current name, SAP name, Junaid name, action.')

    def handle(self, *args, **opts):
        from so.models import Customer as JunaidCustomer

        # code -> Counter(name) over both SAP sources (blank / placeholder names ignored)
        seen = defaultdict(Counter)
        latest = {}
        for model in (AlabamaSAPQuotation, AlabamaSalesOrder):
            for code, name, pk in model.objects.exclude(customer_code__isnull=True).exclude(customer_code='') \
                    .values_list('customer_code', 'customer_name', 'pk').iterator(chunk_size=2000):
                name = clean_name(name)
                if name in PLACEHOLDER_NAMES:
                    continue
                seen[_key(code)][name] += 1
                latest[(_key(code), name)] = max(latest.get((_key(code), name), 0), pk)

        junaid = dict(JunaidCustomer.objects.values_list('pk', 'customer_name'))
        rows, to_update, to_verify = [], [], []
        stats = Counter()
        for c in AlabamaCustomer.objects.all().order_by('customer_code'):
            options = seen.get(_key(c.customer_code))
            junaid_name = junaid.get(c.legacy_customer_id, '') if c.legacy_customer_id else ''
            if not options:
                action, sap_name = 'no SAP name - kept (fixed by the next upload)', ''
                stats['no_source'] += 1
            else:
                # most frequent spelling wins; a tie goes to the most recently uploaded one
                sap_name = max(options, key=lambda n: (options[n], latest.get((_key(c.customer_code), n), 0)))
                if len(options) > 1 and len({norm_name(n) for n in options}) > 1:
                    stats['several_names'] += 1
                if norm_name(sap_name) == norm_name(c.customer_name):
                    action = 'already correct'
                    stats['ok'] += 1
                    if not c.name_verified:
                        to_verify.append(c.pk)
                else:
                    action = 'rename'
                    stats['rename'] += 1
                    to_update.append((c, sap_name))
            rows.append([c.customer_code, c.customer_name, sap_name, junaid_name, 'yes' if c.name_verified else 'no', action,
                         '; '.join(f'{n} x{k}' for n, k in options.most_common()) if options and len(options) > 1 else ''])

        for c, new in to_update[:40]:
            self.stdout.write(f'  {c.customer_code}: "{c.customer_name}" -> "{new}"')
        if len(to_update) > 40:
            self.stdout.write(f'  ... and {len(to_update) - 40} more')

        if opts['report']:
            with open(opts['report'], 'w', newline='', encoding='utf-8-sig') as fh:
                w = csv.writer(fh)
                w.writerow(['customer_code', 'alabama_name_now', 'sap_name', 'junaid_name', 'verified_now', 'action', 'other_sap_spellings'])
                w.writerows(rows)
            self.stdout.write(f'Report written to {opts["report"]}')

        if opts['apply'] and (to_update or to_verify):
            with transaction.atomic():
                for c, new in to_update:
                    c.customer_name = new
                    c.name_verified = True
                    c.save(update_fields=['customer_name', 'name_verified', 'updated_at'])
                AlabamaCustomer.objects.filter(pk__in=to_verify).update(name_verified=True)

        self.stdout.write(
            f'{"APPLIED" if opts["apply"] else "DRY RUN (nothing written)"}: {stats["rename"]} to rename, '
            f'{stats["ok"]} already correct, {stats["no_source"]} with no SAP name, '
            f'{stats["several_names"]} code(s) with more than one SAP spelling. '
            f'Customers still unverified (name not from an Alabama source): {AlabamaCustomer.objects.filter(name_verified=False).count()}.'
        )

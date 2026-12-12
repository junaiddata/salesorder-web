"""Print the Alabama customer name on existing in-app ALABAMA quotations whose shared customer row still carries a
different (Junaid) name.

Only quotations with division='ALABAMA' and no display name yet are touched, and only their `customer_display_name`
(the same field the PDF / lists / emails already prefer). Walk-in / CASH customers are skipped. The Junaid customer
row, the quotation's customer link and every Junaid quotation are never modified. Dry run unless --apply.

  python manage.py fix_alabama_quotation_names           # report only
  python manage.py fix_alabama_quotation_names --apply   # write the display names
"""
from django.core.management.base import BaseCommand
from django.db import transaction

from alabama.customer_sync import alabama_print_name
from so.models import Quotation
from so.quotation_customer_details import is_walkin_customer


class Command(BaseCommand):
    help = 'Set the Alabama customer name as display name on existing ALABAMA quotations (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **opts):
        todo = []
        qs = Quotation.objects.filter(division='ALABAMA').filter(customer_display_name__isnull=True) \
            | Quotation.objects.filter(division='ALABAMA', customer_display_name='')
        for q in qs.select_related('customer').iterator(chunk_size=500):
            if is_walkin_customer(q.customer):
                continue
            name = alabama_print_name(q.customer)
            if name:
                todo.append((q, name))
        for q, name in todo[:40]:
            self.stdout.write(f'  {q.quotation_number}: "{q.customer.customer_name}" -> "{name}"')
        if len(todo) > 40:
            self.stdout.write(f'  ... and {len(todo) - 40} more')
        if opts['apply'] and todo:
            with transaction.atomic():
                for q, name in todo:
                    Quotation.objects.filter(pk=q.pk).update(customer_display_name=name[:255])
        self.stdout.write(f'{"APPLIED" if opts["apply"] else "DRY RUN (nothing written)"}: {len(todo)} quotation(s).')

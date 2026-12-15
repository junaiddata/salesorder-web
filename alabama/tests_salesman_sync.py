"""Alabama customers get their salesman from Alabama's own files, through the existing Settings mapping."""
from datetime import date
from io import StringIO

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase

from alabama.customer_sync import SalesmanResolver, sync_customers_from_rows
from alabama.models import (
    AlabamaCustomer, AlabamaSalesLine, AlabamaSalesmanMapping, AlabamaSAPQuotation, AlabamaSalesOrder,
)
from so.models import Customer, Role, Salesman
from alabama.tests_customer_separation import _admin, _xlsx


class SalesmanSyncTests(TestCase):
    def setUp(self):
        self.kader = Salesman.objects.create(salesman_name='KADER')
        self.aijaz = Salesman.objects.create(salesman_name='AIJAZ')
        Salesman.objects.create(salesman_name='DUP')
        Salesman.objects.create(salesman_name='DUP')
        AlabamaSalesmanMapping.objects.create(raw_name='a. kader', normalized_name='KADER')

    def test_resolver(self):
        r = SalesmanResolver()
        self.assertEqual(r.resolve('A. KADER')[1], self.kader.pk)       # through the Settings mapping
        self.assertEqual(r.resolve('aijaz')[1], self.aijaz.pk)          # direct match, any case
        self.assertIsNone(r.resolve('A.MR.FAISAL')[1])                  # no such salesman: nothing guessed
        self.assertIsNone(r.resolve('DUP')[1])                          # ambiguous: nothing guessed
        self.assertFalse(r.usable('-No Sales Employee-'))
        self.assertTrue(r.usable('KADER'))

    def test_sync_creates_names_and_fills_only_empty_salesmen(self):
        junaid = Customer.objects.create(customer_code='C1', customer_name='Junaid Name')
        AlabamaCustomer.objects.create(customer_code='C1', customer_name='Junaid Name')
        keep = AlabamaCustomer.objects.create(customer_code='C2', customer_name='Two', salesman=self.aijaz)
        touched, filled = sync_customers_from_rows([
            ('C1', 'Alabama Name', 'A. KADER'), ('C2', 'Two', 'A. KADER'), ('NEW', 'Brand New', 'A.MR.FAISAL'),
            ('C1', 'Alabama Name', 'A. KADER'), ('', 'x', 'KADER')])
        self.assertEqual((touched, filled), (3, 1))
        c1 = AlabamaCustomer.objects.get(customer_code='C1')
        self.assertEqual((c1.customer_name, c1.name_verified, c1.salesman_id), ('Alabama Name', True, self.kader.pk))
        keep.refresh_from_db()
        self.assertEqual(keep.salesman_id, self.aijaz.pk)                # an existing salesman is never changed
        self.assertIsNone(AlabamaCustomer.objects.get(customer_code='NEW').salesman_id)
        junaid.refresh_from_db()
        self.assertEqual(junaid.customer_name, 'Junaid Name')            # Junaid untouched

    def test_sync_never_raises(self):
        self.assertEqual(sync_customers_from_rows(None), (0, 0))

    def test_fill_command_dry_run_then_apply(self):
        c = AlabamaCustomer.objects.create(customer_code='C1', customer_name='One')
        d = AlabamaCustomer.objects.create(customer_code='C2', customer_name='Two')
        AlabamaSAPQuotation.objects.create(q_number='Q1', customer_code='C1', customer_name='One',
                                           salesman_name='A. KADER', posting_date=date(2026, 1, 1))
        AlabamaSAPQuotation.objects.create(q_number='Q2', customer_code='C1', customer_name='One',
                                           salesman_name='AIJAZ', posting_date=date(2026, 3, 1))   # the most recent wins
        AlabamaSalesOrder.objects.create(so_number='S1', customer_code='C2', customer_name='Two',
                                         salesman_name='A.MR.FAISAL', posting_date=date(2026, 2, 1))
        out = StringIO()
        call_command('fill_alabama_customer_salesmen', stdout=out)
        self.assertIn('DRY RUN', out.getvalue())
        self.assertIsNone(AlabamaCustomer.objects.get(pk=c.pk).salesman_id)
        call_command('fill_alabama_customer_salesmen', '--apply', stdout=StringIO())
        self.assertEqual(AlabamaCustomer.objects.get(pk=c.pk).salesman_id, self.aijaz.pk)
        self.assertIsNone(AlabamaCustomer.objects.get(pk=d.pk).salesman_id)                         # no match: left empty
        self.assertEqual(Salesman.objects.count(), 4)                                                # so.Salesman untouched

    def test_sap_quotation_upload_updates_alabama_customers(self):
        AlabamaCustomer.objects.create(customer_code='C100', customer_name='Junaid Side Name')
        self.client.force_login(_admin())
        rows = [{'Document Number': 'Q9', 'Posting Date': '2026-01-05', 'Customer/Supplier No.': 'C100',
                 'Customer/Supplier Name': 'Alabama Side Name', 'Sales Employee Name': 'A. KADER',
                 'Manufacturer Name': 'BR', 'BP Reference No.': 'R', 'Item No.': 'I1',
                 'Item/Service Description': 'thing', 'Quantity': 1, 'Price': 5, 'Row Total': 5,
                 'Document Total': 5, 'Status': 'Open', 'Bill To': 'x'}]
        self.client.post('/alabama/quotations/upload/', {'excel_file': _xlsx(rows)})
        self.assertEqual(AlabamaSAPQuotation.objects.count(), 1)
        c = AlabamaCustomer.objects.get(customer_code='C100')
        self.assertEqual((c.customer_name, c.name_verified, c.salesman_id), ('Alabama Side Name', True, self.kader.pk))

    def test_sap_sales_order_upload_updates_alabama_customers(self):
        AlabamaCustomer.objects.create(customer_code='C100', customer_name='Junaid Side Name')
        self.client.force_login(_admin())
        rows = [{'Document Number': 'SO9', 'Posting Date': '2026-01-05', 'BP Reference No.': 'R',
                 'Customer/Supplier No.': 'C100', 'Customer/Supplier Name': 'Alabama Side Name',
                 'Row Status': 'Open', 'Job Type': 'x', 'Item No.': 'I1', 'Item/Service Description': 'thing',
                 'Manufacture': 'BR', 'Quantity': 1, 'Row Total': 5, 'Remaining Open Quantity': 1,
                 'Pending Amount': 5, 'Sales Employee': 'A. KADER'}]
        self.client.post('/alabama/sales-orders/upload/', {'excel_file': _xlsx(rows)})
        self.assertEqual(AlabamaSalesOrder.objects.count(), 1)
        c = AlabamaCustomer.objects.get(customer_code='C100')
        self.assertEqual((c.customer_name, c.name_verified, c.salesman_id), ('Alabama Side Name', True, self.kader.pk))

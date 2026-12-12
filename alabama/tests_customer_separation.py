"""Alabama has its own customer table (AlabamaCustomer): uploads look customers up / create them there by customer
code and never read or change a Junaid so.Customer."""
from datetime import date
from io import BytesIO, StringIO

import pandas as pd
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from alabama.models import AlabamaCustomer, AlabamaDeliveryOrder, AlabamaSalesLine
from so.models import Customer, Role


def _admin():
    user = User.objects.create_user('alaboss', 'a@x.com', 'x')
    Role.objects.update_or_create(user=user, defaults={'role': 'Admin', 'company': 'Alabama'})
    return User.objects.get(pk=user.pk)


def _xlsx(rows):
    buf = BytesIO()
    pd.DataFrame(rows).to_excel(buf, index=False)
    return SimpleUploadedFile('f.xlsx', buf.getvalue(),
                              content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


SALES_ROW = {
    'Document Type': 'Invoice', 'Document Number': 'INV1', 'PostingDate': '2026-01-05',
    'Customer Code': 'C100', 'Customer Name': 'Alabama Side Name', 'Sales Employee': 'KADER',
    'ItemCode': 'ITM1', 'Item Description': 'thing', 'Item Manufacturer': 'BR',
    'Quantity': 2, 'Net Sales': 100, 'Gross Profit': 20,
}
DO_ROW = {
    'DO': 'DO1', 'DATE': '2026-01-05', 'CUSTOMER CODE': 'C100', 'CUSTOMER': 'Alabama Side Name',
    'Sales Person': 'KADER', 'CITY': 'Dubai', 'AREA': 'A', 'LPO': 'L', 'Remarks': '', 'INVOICE': 'INV1',
    'AMOUNT': 100, 'Item No.': 'ITM1', 'Item/Service Description': 'thing', 'Quantity': 2, 'Price': 50,
}


class AlabamaCustomerSeparationTests(TestCase):
    def setUp(self):
        self.client.force_login(_admin())
        # A Junaid customer that happens to share the code with the Alabama upload.
        self.junaid = Customer.objects.create(customer_code='C100', customer_name='Junaid Side Name')

    def test_sales_upload_creates_alabama_customer_and_leaves_junaid_alone(self):
        resp = self.client.post('/alabama/sales-summary/upload/', {'excel_file': _xlsx([SALES_ROW])})
        self.assertEqual(AlabamaSalesLine.objects.count(), 1, getattr(resp, 'context', None) and resp.context.get('error'))
        line = AlabamaSalesLine.objects.get()
        self.assertIsInstance(line.customer, AlabamaCustomer)
        self.assertEqual(line.customer.customer_name, 'Alabama Side Name')
        self.assertEqual(Customer.objects.count(), 1)
        self.assertEqual(Customer.objects.get().customer_name, 'Junaid Side Name')   # untouched

    def test_sales_upload_reuses_the_alabama_customer_by_code(self):
        existing = AlabamaCustomer.objects.create(customer_code='C100', customer_name='Existing Alabama')
        self.client.post('/alabama/sales-summary/upload/', {'excel_file': _xlsx([SALES_ROW])})
        self.assertEqual(AlabamaCustomer.objects.count(), 1)
        self.assertEqual(AlabamaSalesLine.objects.get().customer_id, existing.pk)
        self.assertEqual(AlabamaCustomer.objects.get().customer_name, 'Alabama Side Name')   # the file's name is the truth

    def test_junaid_customer_created_later_is_not_seen_by_alabama(self):
        Customer.objects.create(customer_code='ONLY-JUNAID', customer_name='Only Junaid')
        self.assertFalse(AlabamaCustomer.objects.filter(customer_code='ONLY-JUNAID').exists())

    def test_delivery_order_upload_uses_alabama_customer(self):
        self.client.post('/alabama/delivery-orders/upload/', {'excel_file': _xlsx([DO_ROW])})
        do = AlabamaDeliveryOrder.objects.get()
        self.assertIsInstance(do.customer, AlabamaCustomer)
        self.assertEqual(do.customer.customer_code, 'C100')
        self.assertEqual(Customer.objects.count(), 1)
        self.assertEqual(Customer.objects.get().customer_name, 'Junaid Side Name')

    def test_customer_analysis_reads_alabama_customers(self):
        ac = AlabamaCustomer.objects.create(customer_code='C9', customer_name='Alabama Only Co')
        AlabamaSalesLine.objects.create(document_type='Invoice', document_number='I9', posting_date=date.today(),
                                        customer=ac, quantity=1, net_sales=500, gross_profit=50)
        resp = self.client.get('/alabama/customer-analysis/')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Alabama Only Co')
        self.assertEqual(self.client.get('/alabama/customer-analysis/?search=Alabama').status_code, 200)


class AlabamaCustomerNameFixTests(TestCase):
    """Names copied from Junaid are corrected from Alabama's own files; Junaid is never touched."""

    def setUp(self):
        self.client.force_login(_admin())
        self.junaid = Customer.objects.create(customer_code='C100', customer_name='Junaid Side Name')
        # what the migration leaves behind: an Alabama copy that still carries Junaid's name
        self.ac = AlabamaCustomer.objects.create(customer_code='C100', customer_name='Junaid Side Name',
                                                 legacy_customer_id=self.junaid.pk)

    def test_sales_upload_replaces_the_copied_name(self):
        self.client.post('/alabama/sales-summary/upload/', {'excel_file': _xlsx([SALES_ROW])})
        self.ac.refresh_from_db()
        self.assertEqual(self.ac.customer_name, 'Alabama Side Name')
        self.assertEqual(AlabamaSalesLine.objects.get().customer_id, self.ac.pk)
        self.assertEqual(Customer.objects.get().customer_name, 'Junaid Side Name')

    def test_delivery_order_upload_replaces_the_copied_name(self):
        self.client.post('/alabama/delivery-orders/upload/', {'excel_file': _xlsx([DO_ROW])})
        self.ac.refresh_from_db()
        self.assertEqual(self.ac.customer_name, 'Alabama Side Name')
        self.assertEqual(Customer.objects.get().customer_name, 'Junaid Side Name')

    def test_same_name_with_different_spacing_or_case_is_not_rewritten(self):
        from alabama.customer_sync import get_or_create_alabama_customer
        got = get_or_create_alabama_customer('C100', '  JUNAID  side name ')
        self.assertEqual(got.customer_name, 'Junaid Side Name')                    # spelling variant: name kept
        self.assertTrue(AlabamaCustomer.objects.get(pk=self.ac.pk).name_verified)  # but now confirmed by a file
        stamp = AlabamaCustomer.objects.get(pk=self.ac.pk).updated_at
        get_or_create_alabama_customer('C100', 'junaid side name')
        self.assertEqual(AlabamaCustomer.objects.get(pk=self.ac.pk).updated_at, stamp)   # already verified: no write

    def test_blank_or_placeholder_name_never_overwrites(self):
        from alabama.customer_sync import get_or_create_alabama_customer
        for blank in ('', '   ', '—', None):
            get_or_create_alabama_customer('C100', blank)
        self.assertEqual(AlabamaCustomer.objects.get(pk=self.ac.pk).customer_name, 'Junaid Side Name')

    def _sap_data(self):
        from alabama.models import AlabamaSAPQuotation
        for i, name in enumerate(['Alabama Side Name', 'Alabama Side Name', 'Other Spelling']):
            AlabamaSAPQuotation.objects.create(q_number=f'Q{i}', customer_code='c100 ', customer_name=name)
        AlabamaSAPQuotation.objects.create(q_number='Qblank', customer_code='C100', customer_name='—')

    def test_repair_command_dry_run_writes_nothing_then_apply_fixes(self):
        from django.core.management import call_command
        self._sap_data()
        out = StringIO()
        call_command('fix_alabama_customer_names', stdout=out)
        self.assertIn('DRY RUN', out.getvalue())
        self.assertEqual(AlabamaCustomer.objects.get(pk=self.ac.pk).customer_name, 'Junaid Side Name')
        call_command('fix_alabama_customer_names', '--apply', stdout=StringIO())
        self.assertEqual(AlabamaCustomer.objects.get(pk=self.ac.pk).customer_name, 'Alabama Side Name')   # most frequent
        self.assertEqual(Customer.objects.get().customer_name, 'Junaid Side Name')                       # untouched

    def test_repair_command_keeps_customers_without_a_sap_name(self):
        from django.core.management import call_command
        call_command('fix_alabama_customer_names', '--apply', stdout=StringIO())
        self.assertEqual(AlabamaCustomer.objects.get(pk=self.ac.pk).customer_name, 'Junaid Side Name')


class AlabamaVerifiedAndMasterUploadTests(TestCase):
    def setUp(self):
        self.client.force_login(_admin())

    def test_upload_marks_name_verified(self):
        AlabamaCustomer.objects.create(customer_code='C100', customer_name='Junaid Side Name')
        self.client.post('/alabama/sales-summary/upload/', {'excel_file': _xlsx([SALES_ROW])})
        self.assertTrue(AlabamaCustomer.objects.get(customer_code='C100').name_verified)

    def test_new_customer_from_upload_is_verified_but_blank_name_is_not(self):
        from alabama.customer_sync import get_or_create_alabama_customer
        self.assertTrue(get_or_create_alabama_customer('N1', 'Real Name').name_verified)
        self.assertFalse(get_or_create_alabama_customer('N2', '—').name_verified)

    def test_repair_command_marks_verified(self):
        from django.core.management import call_command
        from alabama.models import AlabamaSAPQuotation
        AlabamaCustomer.objects.create(customer_code='C1', customer_name='Same Co')
        AlabamaSAPQuotation.objects.create(q_number='Q1', customer_code='C1', customer_name='SAME CO')
        call_command('fix_alabama_customer_names', '--apply', stdout=StringIO())
        self.assertTrue(AlabamaCustomer.objects.get(customer_code='C1').name_verified)

    def test_customer_master_upload_creates_updates_and_verifies(self):
        AlabamaCustomer.objects.create(customer_code='C100', customer_name='Junaid Side Name')
        Customer.objects.create(customer_code='C100', customer_name='Junaid Side Name')
        rows = [{'Customer Code': 'C100', 'Customer Name': 'Right Alabama Name', 'Phone': '050'},
                {'Customer Code': 'NEW1', 'Customer Name': 'Brand New Co'}]
        self.client.post('/alabama/customers/upload/', {'excel_file': _xlsx(rows)})
        c = AlabamaCustomer.objects.get(customer_code='C100')
        self.assertEqual((c.customer_name, c.name_verified, c.phone_number), ('Right Alabama Name', True, '050'))
        self.assertTrue(AlabamaCustomer.objects.get(customer_code='NEW1').name_verified)
        self.assertEqual(Customer.objects.get().customer_name, 'Junaid Side Name')

    def test_customer_master_upload_is_for_alabama_admin_only(self):
        user = User.objects.create_user('alasales2', 'b@x.com', 'x')
        Role.objects.update_or_create(user=user, defaults={'role': 'Salesman', 'company': 'Alabama'})
        self.client.force_login(User.objects.get(pk=user.pk))
        self.client.post('/alabama/customers/upload/',
                         {'excel_file': _xlsx([{'Customer Code': 'X', 'Customer Name': 'Nope'}])})
        self.assertFalse(AlabamaCustomer.objects.filter(customer_code='X').exists())

    def test_customer_master_upload_allowed_for_so_user(self):
        user = User.objects.create_user('so', 'so@x.com', 'x')
        self.client.force_login(User.objects.get(pk=user.pk))
        self.client.post('/alabama/customers/upload/',
                         {'excel_file': _xlsx([{'Customer Code': 'SO1', 'Customer Name': 'Added By So'}])})
        self.assertTrue(AlabamaCustomer.objects.get(customer_code='SO1').name_verified)


class AlabamaQuotationNameTests(TestCase):
    """In-app ALABAMA quotations print Alabama's name for the customer code; Junaid quotations are never changed."""

    def setUp(self):
        from so.models import Quotation
        self.Quotation = Quotation
        self.cust = Customer.objects.create(customer_code='C100', customer_name='Junaid Side Name')
        self.walkin = Customer.objects.create(customer_code='CASH1', customer_name='CASH CUSTOMER - DEIRA')
        AlabamaCustomer.objects.create(customer_code='C100', customer_name='Alabama Side Name', name_verified=True)
        AlabamaCustomer.objects.create(customer_code='CASH1', customer_name='Some Other Cash')
        self.a = Quotation.objects.create(customer=self.cust, division='ALABAMA')
        self.a_walkin = Quotation.objects.create(customer=self.walkin, division='ALABAMA')
        self.j = Quotation.objects.create(customer=self.cust, division='JUNAID')

    def test_helper(self):
        from alabama.customer_sync import alabama_print_name
        self.assertEqual(alabama_print_name(self.cust), 'Alabama Side Name')
        same = Customer.objects.create(customer_code='S1', customer_name='Same')
        AlabamaCustomer.objects.create(customer_code='S1', customer_name='SAME')
        self.assertIsNone(alabama_print_name(same))
        self.assertIsNone(alabama_print_name(Customer(customer_code='NOPE', customer_name='x')))

    def test_backfill_dry_run_then_apply_touches_only_alabama_display_names(self):
        from django.core.management import call_command
        call_command('fix_alabama_quotation_names', stdout=StringIO())
        self.a.refresh_from_db()
        self.assertFalse(self.a.customer_display_name)
        call_command('fix_alabama_quotation_names', '--apply', stdout=StringIO())
        for q in (self.a, self.a_walkin, self.j):
            q.refresh_from_db()
        self.assertEqual(self.a.customer_display_name, 'Alabama Side Name')
        self.assertFalse(self.a_walkin.customer_display_name)        # walk-in skipped
        self.assertFalse(self.j.customer_display_name)               # Junaid untouched
        self.assertEqual(self.a.customer_id, self.cust.pk)           # link unchanged
        self.cust.refresh_from_db()
        self.assertEqual(self.cust.customer_name, 'Junaid Side Name')

    def test_backfill_keeps_an_existing_display_name(self):
        from django.core.management import call_command
        self.Quotation.objects.filter(pk=self.a.pk).update(customer_display_name='Typed By User')
        call_command('fix_alabama_quotation_names', '--apply', stdout=StringIO())
        self.a.refresh_from_db()
        self.assertEqual(self.a.customer_display_name, 'Typed By User')


class AlabamaCreateQuotationNameTests(TestCase):
    """The create-quotation form: an Alabama user gets Alabama's name printed; a Junaid user is unchanged."""

    def setUp(self):
        from so.models import Items, Salesman
        self.salesman = Salesman.objects.create(salesman_name='SM')
        self.item = Items.objects.create(item_code='X1', item_description='x', item_firm='F', item_price=10)
        self.cust = Customer.objects.create(customer_code='C100', customer_name='Junaid Side Name', salesman=self.salesman)
        AlabamaCustomer.objects.create(customer_code='C100', customer_name='Alabama Side Name', name_verified=True)

    def _post(self, username):
        from django.urls import reverse
        user = User.objects.create_user(username, f'{username}@x.com', 'x')
        Role.objects.update_or_create(user=user, defaults={'role': 'Admin', 'company': 'Alabama' if 'alabama' in username else 'Junaid'})
        self.client.force_login(User.objects.get(pk=user.pk))
        data = {'customer': self.cust.id, 'salesman': self.salesman.id, 'remarks': '',
                'customer_contact_number': '0501234567', 'customer_email': 'buyer@acmetrading.ae',
                'item': [str(self.item.id)], 'quantity': ['1'], 'price': ['10'], 'unit': ['pcs']}
        return self.client.post(reverse('create_quotation'), data)

    def test_alabama_quotation_gets_alabama_name(self):
        from so.models import Quotation
        self._post('alabama_user')
        q = Quotation.objects.get()
        self.assertEqual(q.division, 'ALABAMA')
        self.assertEqual(q.customer_display_name, 'Alabama Side Name')
        self.assertEqual(q.customer_id, self.cust.pk)

    def test_junaid_quotation_is_unchanged(self):
        from so.models import Quotation
        self._post('junaid_user')
        q = Quotation.objects.get()
        self.assertEqual(q.division, 'JUNAID')
        self.assertFalse(q.customer_display_name)

"""Alabama quotations / sales orders link to Alabama's own customer table (by customer code); Junaid is untouched."""
import importlib

from django.apps import apps
from django.test import TestCase

from alabama.models import AlabamaCustomer
from so.models import Customer, Quotation, SalesOrder


class DocumentCustomerLinkTests(TestCase):
    def setUp(self):
        self.cust = Customer.objects.create(customer_code='C100', customer_name='Junaid Side Name')
        self.walkin = Customer.objects.create(customer_code='CASH1', customer_name='CASH CUSTOMER')

    def test_alabama_quotation_gets_alabama_customer_and_name(self):
        AlabamaCustomer.objects.create(customer_code='C100', customer_name='Alabama Side Name', name_verified=True)
        q = Quotation.objects.create(customer=self.cust, division='ALABAMA')
        q.refresh_from_db()
        self.assertEqual(q.alabama_customer.customer_code, 'C100')
        self.assertEqual(q.customer_print_name, 'Alabama Side Name')
        self.assertEqual(q.customer.customer_name, 'Junaid Side Name')         # shared record untouched

    def test_missing_alabama_customer_is_created_not_verified(self):
        q = Quotation.objects.create(customer=self.cust, division='ALABAMA')
        ac = AlabamaCustomer.objects.get(customer_code='C100')
        self.assertEqual((q.alabama_customer_id, ac.customer_name, ac.name_verified), (ac.pk, 'Junaid Side Name', False))

    def test_junaid_documents_are_never_linked(self):
        AlabamaCustomer.objects.create(customer_code='C100', customer_name='Alabama Side Name')
        q = Quotation.objects.create(customer=self.cust, division='JUNAID')
        o = SalesOrder.objects.create(customer=self.cust, division='JUNAID')
        self.assertIsNone(q.alabama_customer_id)
        self.assertIsNone(o.alabama_customer_id)
        self.assertEqual(q.customer_print_name, 'Junaid Side Name')
        self.assertEqual(o.customer_print_name, 'Junaid Side Name')

    def test_display_name_wins_and_walkin_is_not_linked(self):
        AlabamaCustomer.objects.create(customer_code='C100', customer_name='Alabama Side Name')
        q = Quotation.objects.create(customer=self.cust, division='ALABAMA', customer_display_name='Typed Name')
        self.assertEqual(q.customer_print_name, 'Typed Name')
        w = Quotation.objects.create(customer=self.walkin, division='ALABAMA', customer_display_name='Mr Ahmed')
        self.assertIsNone(w.alabama_customer_id)
        self.assertFalse(AlabamaCustomer.objects.filter(customer_code='CASH1').exists())

    def test_alabama_sales_order_links_and_follows_a_customer_change(self):
        AlabamaCustomer.objects.create(customer_code='C100', customer_name='Alabama Side Name')
        other = Customer.objects.create(customer_code='C200', customer_name='Other Junaid')
        AlabamaCustomer.objects.create(customer_code='C200', customer_name='Other Alabama')
        o = SalesOrder.objects.create(customer=self.cust, division='ALABAMA')
        self.assertEqual(o.customer_print_name, 'Alabama Side Name')
        o.customer = other
        o.save()
        o.refresh_from_db()
        self.assertEqual(o.alabama_customer.customer_code, 'C200')
        self.assertEqual(o.customer_print_name, 'Other Alabama')

    def test_save_with_update_fields_is_left_alone(self):
        q = Quotation.objects.create(customer=self.cust, division='ALABAMA')
        AlabamaCustomer.objects.filter(customer_code='C100').update(customer_name='Renamed')
        q.status = 'Sent'
        q.save(update_fields=['status'])
        q.refresh_from_db()
        self.assertEqual(q.customer_print_name, 'Renamed')                      # the link follows the Alabama name live

    def test_backfill_links_existing_alabama_rows_only(self):
        ac = AlabamaCustomer.objects.create(customer_code='C100', customer_name='Alabama Side Name')
        q = Quotation.objects.create(customer=self.cust, division='ALABAMA')
        j = Quotation.objects.create(customer=self.cust, division='JUNAID')
        Quotation.objects.filter(pk=q.pk).update(alabama_customer=None)         # as if it pre-dated the link
        AlabamaCustomer.objects.filter(pk=ac.pk).delete()
        importlib.import_module('so.migrations.0147_backfill_alabama_customer_link').link(apps, None)
        q.refresh_from_db(); j.refresh_from_db()
        self.assertEqual(q.alabama_customer.customer_code, 'C100')
        self.assertIsNone(j.alabama_customer_id)
        self.assertEqual(Customer.objects.count(), 2)


class AlabamaCustomerDropdownTests(TestCase):
    """The customer dropdown of Alabama documents shows Alabama's names (same customers, same ids); Junaid's is unchanged."""

    def setUp(self):
        from so.models import Salesman
        self.sm = Salesman.objects.create(salesman_name='S1')
        self.c1 = Customer.objects.create(customer_code='C100', customer_name='Junaid Side Name', salesman=self.sm)
        self.c2 = Customer.objects.create(customer_code='C200', customer_name='Plain Co', salesman=self.sm)
        self.c3 = Customer.objects.create(customer_code='C300', customer_name='A NEW CUSTOMER', salesman=self.sm)
        AlabamaCustomer.objects.create(customer_code='C100', customer_name='Alabama Side Name')
        AlabamaCustomer.objects.create(customer_code='C200', customer_name='   ')       # blank: keep the shared name
        AlabamaCustomer.objects.create(customer_code='ZZ', customer_name='Alabama Only')  # not offered (no shared row)

    def _get(self, **extra):
        resp = self.client.get('/get_customers_by_salesman/', {'salesman_id': self.sm.id, **extra})
        return resp.json()['customers']

    def test_alabama_dropdown_shows_alabama_names_same_ids(self):
        got = self._get(division='ALABAMA')
        self.assertEqual([c['customer_name'] for c in got], ['A NEW CUSTOMER', 'Alabama Side Name', 'Plain Co'])
        self.assertEqual({c['id'] for c in got}, {self.c1.id, self.c2.id, self.c3.id})
        self.assertTrue(all(set(c) == {'id', 'customer_name'} for c in got))

    def test_junaid_dropdown_is_unchanged(self):
        got = self._get()
        self.assertEqual([c['customer_name'] for c in got], ['A NEW CUSTOMER', 'Junaid Side Name', 'Plain Co'])
        self.assertEqual(self._get(division='JUNAID'), got)
        self.assertTrue(all(set(c) == {'id', 'customer_name'} for c in got))

    def test_pages_send_the_division_to_the_dropdown(self):
        from django.contrib.auth.models import User
        from django.template.loader import render_to_string
        for division, expect in (('ALABAMA', "QUOTE_CUSTOMERS = 'ALABAMA'"), ('', "QUOTE_CUSTOMERS = ''")):
            html = render_to_string('so/create_sales_order.html',
                                    {'salesmen': [], 'firms': [], 'customers': [], 'customer_division': division,
                                     'default_division': 'ALABAMA'})
            self.assertIn(expect, html)

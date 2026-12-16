"""Item Monthly Sales > Proposed Qty for 2027 > Customer wise view."""
import io
from datetime import date
from decimal import Decimal as D

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from .models import (ItemAverageQty, ItemAveragePrice, Items, Role, SAPARCreditMemo, SAPARCreditMemoItem,
                     SAPARInvoice, SAPARInvoiceItem)

PAGE = reverse('item_monthly_sales_customers')


@override_settings(ALLOWED_HOSTS=['testserver'])
class CustomerWiseTests(TestCase):
    def setUp(self):
        self.a = Items.objects.create(item_code='A1', item_description='Pipe', item_firm='ACME')
        self.b = Items.objects.create(item_code='B1', item_description='Valve', item_firm='ZED')
        # Alpha bought A1 in all three years, Beta in 2026 only, Gamma only B1 in 2024
        self.doc(SAPARInvoice, SAPARInvoiceItem, 'I1', 2024, self.a, 30, 'KADER', 'C001', 'Alpha')
        self.doc(SAPARInvoice, SAPARInvoiceItem, 'I2', 2025, self.a, 60, 'KADER', 'C001', 'Alpha')
        self.doc(SAPARInvoice, SAPARInvoiceItem, 'I3', 2026, self.a, 90, 'KADER', 'C001', 'Alpha')
        self.doc(SAPARInvoice, SAPARInvoiceItem, 'I4', 2026, self.a, 30, 'OTHER', 'C002', 'Beta')
        self.doc(SAPARInvoice, SAPARInvoiceItem, 'I5', 2024, self.b, 9, 'OTHER', 'C003', 'Gamma')
        self.admin = self.user('boss', 'Admin')
        self.salesman = self.user('kader', 'Salesman')
        self.client.force_login(self.admin)

    def doc(self, head_model, line_model, number, year, item, qty, salesman, code, name):
        is_invoice = head_model is SAPARInvoice
        head = head_model.objects.create(
            **{('invoice_number' if is_invoice else 'credit_memo_number'): number},
            posting_date=date(year, 5, 5), customer_code=code, customer_name=name, salesman_name=salesman, store='HO')
        line_model.objects.create(
            **{('invoice' if is_invoice else 'credit_memo'): head}, item=item, item_code=item.item_code,
            item_description=item.item_description, quantity=D(qty), price=D(2), line_total=D(qty * 2))

    def user(self, name, role):
        u = User.objects.create_user(name, password='x')
        Role.objects.create(user=u, role=role)
        return u

    def customers(self, **params):
        resp = self.client.get(PAGE, params)
        self.assertEqual(resp.status_code, 200)
        return {c['code']: c for c in resp.context['page_obj'].object_list}, resp

    def test_proposed_qty_is_the_three_year_average_and_budget_uses_the_price(self):
        got, resp = self.customers()
        self.assertEqual(set(got), {'C001', 'C002', 'C003'})       # at least one year is enough
        self.assertEqual((got['C001']['proposed'], got['C001']['budget']), (D(60), D('120.00')))
        self.assertEqual(got['C001']['years'], [D(30), D(60), D(90)])
        self.assertEqual((got['C002']['proposed'], got['C002']['budget']), (D(10), D('20.00')))   # 30 / 3, not 30
        self.assertEqual(got['C003']['proposed'], D(3))
        self.assertEqual(got['C003']['budget'], D(0))                # B1 has no price
        self.assertEqual(got['C003']['unpriced'], 1)
        self.assertEqual(resp.context['grand']['proposed'], D(73))
        self.assertEqual(resp.context['grand']['budget'], D('140.00'))
        self.assertEqual(list(c['code'] for c in resp.context['page_obj'].object_list), ['C001', 'C002', 'C003'])

    def test_customers_add_up_to_the_item_avg_qty_of_the_item_wise_tab(self):
        got, _ = self.customers(brand='ACME')
        rows = self.client.get(reverse('item_monthly_sales'), {'view': '2027'}).context['rows']
        avg = {r['item_code']: r['avg_qty'] for r in rows}
        self.assertEqual(sum(c['proposed'] for c in got.values()), avg['A1'])

    def test_returns_and_cancelled_documents(self):
        self.doc(SAPARCreditMemo, SAPARCreditMemoItem, 'CM1', 2025, self.a, -6, 'KADER', 'C001', 'Alpha')
        self.doc(SAPARInvoice, SAPARInvoiceItem, 'X1', 2026, self.a, 300, 'KADER', 'C002', 'Beta')
        SAPARInvoice.objects.filter(invoice_number='X1').update(cancel_status='csYes')
        got, _ = self.customers()
        self.assertEqual(got['C001']['years'], [D(30), D(54), D(90)])
        self.assertEqual(got['C002']['years'], [D(0), D(0), D(30)])

    def test_typed_avg_qty_is_shared_by_what_each_customer_bought(self):
        ItemAverageQty.objects.create(item_code='A1', year=2027, qty=D(140))
        got, _ = self.customers(brand='ACME')
        self.assertEqual((got['C001']['proposed'], got['C002']['proposed']), (D(120), D(20)))
        # a filtered view is not the whole company: the typed qty does not apply
        got, _ = self.customers(brand='ACME', store='HO')
        self.assertEqual(got['C001']['proposed'], D(60))

    def test_typed_price_and_filters(self):
        ItemAveragePrice.objects.create(item_code='A1', year=2027, price=D('3.50'))
        got, _ = self.customers()
        self.assertEqual(got['C001']['budget'], D('210.00'))
        self.assertEqual(set(self.customers(brand='ZED')[0]), {'C003'})
        self.assertEqual(set(self.customers(q='pipe')[0]), {'C001', 'C002'})
        self.assertEqual(set(self.customers(cq='bet')[0]), {'C002'})
        self.assertEqual(set(self.customers(salesman='OTHER')[0]), {'C002', 'C003'})

    def test_customer_detail(self):
        resp = self.client.get(PAGE, {'customer': 'C001'})
        self.assertEqual(resp.context['chosen']['name'], 'Alpha')
        self.assertEqual([r['item_code'] for r in resp.context['detail']], ['A1'])
        self.assertEqual(resp.context['detail_total']['budget'], D('120.00'))
        self.assertContains(resp, 'Back to all customers')
        resp = self.client.get(PAGE, {'customer': 'NOPE'})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'no sales in the selected filters')

    def test_salesman_sees_only_their_own_customers_but_company_prices(self):
        self.doc(SAPARInvoice, SAPARInvoiceItem, 'I6', 2026, self.a, 30, 'OTHER', 'C002', 'Beta')
        self.client.force_login(self.salesman)
        got, resp = self.customers(salesman='OTHER')            # the salesman filter is ignored for them
        self.assertEqual(set(got), {'C001'})
        self.assertEqual(got['C001']['budget'], D('120.00'))     # price = the company's last month price
        self.assertTrue(resp.context['only_plan'])
        self.assertNotContains(resp, 'id="salesman-trigger"')

    def test_other_users_and_alabama(self):
        self.client.force_login(self.user('alabamakadhar', 'Salesman'))
        self.assertEqual(self.client.get(PAGE).status_code, 403)
        self.client.force_login(self.user('clerk', 'Staff'))
        resp = self.client.get(PAGE)
        self.assertEqual(resp.status_code, 302)
        self.assertIn('view=qty', resp['Location'])
        self.client.logout()
        self.assertEqual(self.client.get(PAGE).status_code, 302)

    def test_link_between_the_two_views(self):
        html = self.client.get(reverse('item_monthly_sales'), {'view': '2027', 'brand': 'ACME'}).content.decode()
        self.assertIn(PAGE + '?', html)
        self.assertIn('Customer wise', html)
        html = self.client.get(PAGE, {'brand': 'ACME'}).content.decode()
        self.assertIn('view=2027', html)
        # the other tabs have no such switch
        for view in ('amount', 'price', 'qty'):
            self.assertNotIn('Customer wise', self.client.get(reverse('item_monthly_sales'), {'view': view}).content.decode())

    def test_excel_and_pdf(self):
        from pypdf import PdfReader
        resp = self.client.get(PAGE, {'export': 'xlsx'})
        self.assertIn('customer_wise_2027_', resp['Content-Disposition'])
        wb = load_workbook(io.BytesIO(resp.content))
        self.assertEqual(wb.sheetnames, ['Customers', 'Customer items'])
        summary = list(wb['Customers'].iter_rows(min_row=5, values_only=True))
        self.assertEqual(summary[0][:2], ('C001', 'Alpha'))
        self.assertEqual(summary[0][-2:], (60, 120))
        self.assertEqual(summary[-1][0], 'Total')
        self.assertEqual(summary[-1][-2:], (73, 140))
        items = list(wb['Customer items'].iter_rows(min_row=5, values_only=True))
        self.assertEqual(len(items), 3)
        one = load_workbook(io.BytesIO(self.client.get(PAGE, {'export': 'xlsx', 'customer': 'C002'}).content))
        self.assertEqual(len(list(one['Customer items'].iter_rows(min_row=5, values_only=True))), 1)
        for params, wanted in (({}, 'Alpha'), ({'customer': 'C001'}, 'A1')):
            resp = self.client.get(PAGE, {'export': 'pdf', **params})
            self.assertEqual(resp.status_code, 200)
            text = ' '.join(' '.join(p.extract_text() for p in PdfReader(io.BytesIO(resp.content)).pages).split())
            self.assertIn(wanted, text)
            self.assertIn('120.00', text)

    # ---- popup (JSON of the items of one customer)
    ITEMS = reverse('item_monthly_sales_customer_items')

    def test_popup_data_matches_the_detail(self):
        resp = self.client.get(self.ITEMS, {'customer': 'C001'})
        self.assertEqual(resp.status_code, 200)
        d = resp.json()
        self.assertEqual((d['name'], d['code'], d['years'], d['year']), ('Alpha', 'C001', [2024, 2025, 2026], 2027))
        self.assertEqual(d['rows'], [{'item': 'A1', 'desc': 'Pipe', 'brand': 'ACME', 'qty': ['30', '60', '90'],
                                      'proposed': '60', 'price': '2.00', 'budget': '120.00'}])
        self.assertEqual(d['total'], {'qty': ['30', '60', '90'], 'proposed': '60', 'budget': '120.00'})
        self.assertEqual(d['unpriced'], 0)

    def test_popup_follows_the_filters_and_formats_thousands(self):
        self.doc(SAPARInvoice, SAPARInvoiceItem, 'I7', 2026, self.a, 6000, 'KADER', 'C001', 'Alpha')
        d = self.client.get(self.ITEMS, {'customer': 'C001', 'brand': 'ACME'}).json()
        self.assertEqual(d['rows'][0]['qty'], ['30', '60', '6,090'])
        self.assertEqual(d['rows'][0]['budget'], '4,120.00')
        self.assertEqual(self.client.get(self.ITEMS, {'customer': 'C001', 'brand': 'ZED'}).status_code, 404)
        self.assertEqual(self.client.get(self.ITEMS, {'customer': 'NOPE'}).status_code, 404)

    def test_popup_access(self):
        self.client.force_login(self.salesman)
        self.assertEqual(self.client.get(self.ITEMS, {'customer': 'C001'}).status_code, 200)
        self.assertEqual(self.client.get(self.ITEMS, {'customer': 'C002'}).status_code, 404)    # not their customer
        self.client.force_login(self.user('alabamakadhar', 'Salesman'))
        self.assertEqual(self.client.get(self.ITEMS, {'customer': 'C001'}).status_code, 403)
        self.client.force_login(self.user('clerk', 'Staff'))
        self.assertEqual(self.client.get(self.ITEMS, {'customer': 'C001'}).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(self.ITEMS, {'customer': 'C001'}).status_code, 302)

    def test_list_opens_the_popup_and_amounts_have_commas(self):
        self.doc(SAPARInvoice, SAPARInvoiceItem, 'I8', 2026, self.a, 6000, 'KADER', 'C001', 'Alpha')
        html = self.client.get(PAGE).content.decode()
        self.assertIn('class="link cust-open" data-customer="C001"', html)
        self.assertIn('id="cm-bg"', html)
        self.assertIn('4,120.00', html)
        self.assertIn('customer=C001', self.client.get(PAGE, {'customer': 'C001'}).content.decode())   # fallback kept

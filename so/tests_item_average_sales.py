"""Item Average Sales: 3-year average sold qty x average of the yearly last month prices."""
import io
from datetime import date
from decimal import Decimal as D

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from .models import (ItemAveragePrice, ItemBudget, Items, Role, SAPARCreditMemo, SAPARCreditMemoItem, SAPARInvoice,
                     SAPARInvoiceItem)

PAGE = reverse('item_average_sales')
SAVE = reverse('item_average_sales_price')


@override_settings(ALLOWED_HOSTS=['testserver'])
class ItemAverageSalesTests(TestCase):
    def setUp(self):
        self.a = Items.objects.create(item_code='A1', item_description='Pipe', item_firm='ACME')
        self.b = Items.objects.create(item_code='B1', item_description='Valve', item_firm='ZED')
        Items.objects.create(item_code='C1', item_description='Never sold', item_firm='ACME')
        self.invoice('I1', 2024, self.a, 100, 10, description='Old pipe name')
        self.invoice('I2', 2025, self.a, 200, 12)
        self.invoice('I3', 2026, self.a, 600, 15)
        self.invoice('I4', 2026, self.b, 10, 3, salesman='OTHER')
        self.invoice('X1', 2026, self.a, 50, 99, cancel_status='csYes')                       # cancelled ...
        self.invoice('X2', 2026, self.a, 50, -99, cancel_status='csCancellation')             # ... and its reversal
        self.invoice('X3', 2023, self.a, 1000, 1)                                             # outside the years
        self.login('boss', 'Admin')

    def login(self, name, role):
        user = User.objects.create_user(name, password='x')
        Role.objects.create(user=user, role=role)
        self.client.force_login(user)

    def invoice(self, number, year, item, qty, price, salesman='KADER', description=None, cancel_status='csNo',
                credit=False, month=3):
        head_model, line_model = ((SAPARCreditMemo, SAPARCreditMemoItem) if credit
                                  else (SAPARInvoice, SAPARInvoiceItem))
        head = head_model.objects.create(
            **{('credit_memo_number' if credit else 'invoice_number'): number},
            posting_date=date(year, month, 5), customer_name='Cust', salesman_name=salesman, store='HO',
            cancel_status=cancel_status)
        line_model.objects.create(
            **{('credit_memo' if credit else 'invoice'): head}, item=item, item_code=item.item_code,
            item_description=description or item.item_description, quantity=D(qty), price=D(price),
            line_total=D(qty * price))

    def rows(self, **params):
        resp = self.client.get(PAGE, params)
        self.assertEqual(resp.status_code, 200)
        return {r['item_code']: r for r in resp.context['rows']}

    def test_averages_and_selling_amount(self):
        rows = self.rows()
        self.assertEqual(list(rows), ['A1', 'B1'])      # highest amount first, never-sold item left out
        a = rows['A1']
        self.assertEqual(a['qty'], [D(100), D(200), D(600)])
        self.assertEqual(a['price'], [D('10.00'), D('12.00'), D('15.00')])
        self.assertEqual((a['avg_qty'], a['avg_price'], a['amount']), (D('300.00'), D('12.33'), D('3699.00')))
        b = rows['B1']                                   # sold in one year only: still divided by 3
        self.assertEqual((b['avg_qty'], b['avg_price'], b['amount']), (D('3.33'), D('3.00'), D('9.99')))

    def test_cancelled_sales_are_not_in_the_qty(self):
        self.assertEqual(self.rows()['A1']['qty'][2], D(600))     # X1 / X2 of setUp add nothing

    def test_returns_reduce_qty_but_not_the_price(self):
        self.invoice('CM1', 2025, self.a, -50, 12, credit=True)
        a = self.rows()['A1']
        self.assertEqual((a['qty'][1], a['price'][1]), (D(150), D('12.00')))
        self.assertEqual((a['avg_qty'], a['avg_price']), (D('283.33'), D('12.33')))

    def test_price_is_the_average_of_the_last_month_with_a_sale(self):
        self.invoice('N1', 2025, self.a, 10, 20, month=11)
        self.invoice('N2', 2025, self.a, 30, 24, month=11)
        self.invoice('N3', 2025, self.a, 5, 0, month=12)                         # free: not a price
        self.invoice('N4', 2025, self.a, -5, 20, month=12, credit=True)          # return: not a price
        a = self.rows()['A1']
        self.assertEqual((a['price'][1], a['month'][1]), (D('23.00'), 'Nov'))
        self.assertEqual(a['avg_price'], D('16.00'))                             # (10 + 23 + 15) / 3

    def test_item_with_only_returns_has_no_amount(self):
        self.invoice('CM2', 2025, Items.objects.get(item_code='C1'), -3, 5, credit=True)
        c = self.rows()['C1']
        self.assertEqual((c['avg_qty'], c['avg_price'], c['amount']), (D('-1.00'), None, None))

    def test_search_and_brand_keep_every_year(self):
        self.assertEqual(list(self.rows(q='old pipe')), ['A1'])         # description used in 2024 only
        self.assertEqual(self.rows(q='old pipe')['A1']['qty'], [D(100), D(200), D(600)])
        self.assertEqual(list(self.rows(brand='ZED')), ['B1'])

    def test_a_year_in_the_address_changes_nothing(self):
        self.assertEqual(self.rows(year=2024)['A1']['amount'], D('3699.00'))

    def test_salesman_sees_only_own_sales(self):
        self.login('kader', 'Salesman')
        self.assertEqual(list(self.rows()), ['A1'])
        self.assertEqual(list(self.rows(salesman='OTHER')), [])

    def test_login_required(self):
        self.client.logout()
        self.assertEqual(self.client.get(PAGE).status_code, 302)

    def test_excel_and_pdf(self):
        from pypdf import PdfReader
        resp = self.client.get(PAGE, {'export': 'xlsx'})
        sheet = list(load_workbook(io.BytesIO(resp.content)).worksheets[0].iter_rows(values_only=True))
        self.assertEqual((sheet[0][-3], sheet[0][-1]), ('Selling Amount', 'Budget Amount 2027'))
        self.assertTrue(sheet[0][-2].startswith('Current Year Avg Selling Price 2026'))   # '... to date' in 2026
        self.assertEqual(sheet[1][0], 'A1')
        self.assertEqual(sheet[1][-5:], (300, 12.33, 3699, 15, 4500))
        resp = self.client.get(PAGE, {'export': 'pdf'})
        text = '\n'.join(p.extract_text() for p in PdfReader(io.BytesIO(resp.content)).pages)
        self.assertIn('3,699.00', text)
        self.assertIn('(Mar)', text)

    def test_budget_price_starts_with_the_current_year_average(self):
        self.invoice('N1', 2026, self.a, 200, 19, month=11)      # (600 x 15 + 200 x 19) / 800
        a = self.rows()['A1']
        self.assertEqual((a['current_price'], a['budget_price'], a['edited']), (D('16.00'), D('16.00'), False))
        self.assertEqual(a['budget_amount'], D('5866.72'))        # 366.67 x 16.00
        self.assertEqual(a['amount'], D('5012.38'))               # the 3-year figures: 366.67 x 13.67

    def test_saved_price_changes_the_budget_amount_only(self):
        resp = self.client.post(SAVE, {'item': 'A1', 'price': '20.5'})
        self.assertEqual(resp.json(), {'ok': True, 'price': '20.50'})
        a = self.rows()['A1']
        self.assertEqual((a['budget_price'], a['budget_amount'], a['edited']), (D('20.50'), D('6150.00'), True))
        self.assertEqual((a['current_price'], a['avg_price'], a['amount']), (D('15.00'), D('12.33'), D('3699.00')))
        self.assertFalse(ItemBudget.objects.exists())             # Item Monthly Sales budgets are untouched
        self.client.post(SAVE, {'item': 'A1', 'price': ''})
        a = self.rows()['A1']
        self.assertEqual((a['budget_price'], a['edited']), (D('15.00'), False))
        self.assertFalse(ItemAveragePrice.objects.exists())

    def test_item_not_sold_this_year_has_no_budget_price_until_typed(self):
        c = Items.objects.get(item_code='C1')
        self.invoice('O1', 2024, c, 30, 4)
        row = self.rows()['C1']
        self.assertEqual((row['current_price'], row['budget_price'], row['budget_amount']), (None, None, None))
        self.client.post(SAVE, {'item': 'C1', 'price': '5'})
        self.assertEqual(self.rows()['C1']['budget_amount'], D('50.00'))

    def test_bad_values_are_refused(self):
        for data in ({'item': 'A1', 'price': '-1'}, {'item': 'A1', 'price': '1,5'}, {'item': 'A1', 'price': 'abc'},
                     {'item': 'NOPE', 'price': '1'}, {'price': '1'}, {'item': 'A1'}):
            self.assertEqual(self.client.post(SAVE, data).status_code, 400, data)
        self.assertEqual(self.client.get(SAVE).status_code, 405)
        self.assertFalse(ItemAveragePrice.objects.exists())

    def test_only_an_admin_can_edit(self):
        self.assertContains(self.client.get(PAGE), 'class="price-input')
        self.login('kader', 'Salesman')
        self.assertNotContains(self.client.get(PAGE), 'class="price-input')
        self.assertEqual(self.client.post(SAVE, {'item': 'A1', 'price': '1'}).status_code, 403)
        self.assertFalse(ItemAveragePrice.objects.exists())

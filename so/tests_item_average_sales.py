"""Item Average Sales: 3-year average sold qty x average of the yearly last month prices."""
import io
from datetime import date
from decimal import Decimal as D

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from .models import (ItemAverageCost, ItemAveragePrice, ItemAverageQty, ItemBudget, Items, Role, SAPARCreditMemo, SAPARCreditMemoItem,
                     SAPARInvoice, SAPARInvoiceItem)

PAGE = reverse('item_average_sales')
SAVE = reverse('item_average_sales_price')
SAVE_COST = reverse('item_average_sales_cost')
SAVE_QTY = reverse('item_average_sales_qty')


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
        self.assertEqual((sheet[0][-6], sheet[0][-4], sheet[0][-3], sheet[0][-1]),
                         ('Selling Amount', 'Purchase Cost 2027', 'Total Purchase Cost 2027', 'Budget Amount 2027'))
        self.assertEqual(sheet[0][-2], 'Avg Selling Price 2027')
        self.assertEqual(sheet[1][0], 'A1')
        self.assertEqual(sheet[1][-8:], (300, 12.33, 3699, None, None, None, 15, 4500))
        resp = self.client.get(PAGE, {'export': 'pdf'})
        text = '\n'.join(p.extract_text() for p in PdfReader(io.BytesIO(resp.content)).pages)
        self.assertIn('3,699.00', text)
        self.assertIn('(Mar)', text)

    def test_totals_cover_every_filtered_item_on_all_pages(self):
        for n in range(12):                                      # more items than one page of 10
            item = Items.objects.create(item_code=f'P{n:02}', item_description='Fitting', item_firm='ACME')
            self.invoice(f'P{n}', 2026, item, 3, 2)              # avg qty 1, amount 2, budget 2
        old = Items.objects.get(item_code='C1')                  # ACME, not sold in 2026: no 2027 price
        self.invoice('O1', 2024, old, 30, 4)
        resp = self.client.get(PAGE, {'brand': 'ACME', 'page_size': 10})
        self.assertEqual(len(resp.context['rows']), 10)
        totals = resp.context['totals']
        self.assertEqual((totals['items'], totals['qty']), (14, [D(130), D(200), D(636)]))
        self.assertEqual((totals['avg_qty'], totals['amount'], totals['budget_amount'], totals['unpriced']),
                         (D('322.00'), D('3763.00'), D('4524.00'), 1))
        self.assertContains(resp, 'data-total="4,524.00" data-items="14" data-missing="1"')
        self.assertContains(resp, '3,763.00')
        second = self.client.get(PAGE, {'brand': 'ACME', 'page_size': 10, 'page': 2})
        self.assertEqual(second.context['totals'], totals)

    def test_totals_follow_saved_prices_and_user_access(self):
        self.client.post(SAVE, {'item': 'A1', 'price': '20'})
        self.assertEqual(self.client.get(PAGE).context['totals']['budget_amount'], D('6009.99'))
        self.login('kader', 'Salesman')                          # sees A1 only, and the totals too
        resp = self.client.get(PAGE)
        self.assertEqual((resp.context['totals']['items'], resp.context['totals']['budget_amount']), (1, D('6000.00')))
        self.assertContains(resp, '6,000.00')

    def test_totals_without_sales(self):
        resp = self.client.get(PAGE, {'q': 'nothing matches this'})
        totals = resp.context['totals']
        self.assertEqual((totals['items'], totals['amount'], totals['budget_amount']), (0, None, None))
        self.assertContains(resp, 'data-total="" data-items="0"')

    def sheet(self, **params):
        resp = self.client.get(PAGE, {'export': 'xlsx', **params})
        self.assertEqual(resp.status_code, 200)
        return load_workbook(io.BytesIO(resp.content)).worksheets[0]

    def pdf_text(self, **params):
        from pypdf import PdfReader
        resp = self.client.get(PAGE, {'export': 'pdf', **params})
        self.assertEqual(resp.status_code, 200)
        return '\n'.join(p.extract_text() for p in PdfReader(io.BytesIO(resp.content)).pages)

    def test_export_only_the_chosen_fields(self):
        self.client.post(SAVE, {'item': 'A1', 'price': '20'})
        ws = self.sheet(col=['budget_price', 'brand', 'price2026'])          # table order, not asked order
        self.assertEqual([c.value for c in ws[1]],
                         ['Item Code', 'Brand', ws['C1'].value, 'Avg Selling Price 2027'])
        self.assertTrue(ws['C1'].value.startswith('Last Month Price 2026'))
        self.assertEqual([c.value for c in ws[2]], ['A1', 'ACME', 15, 20])
        self.assertIn('(Mar)', ws['C2'].number_format)                        # formats move with their column
        self.assertIn('(edited)', ws['D2'].number_format)
        self.assertEqual((ws.freeze_panes, ws.max_row), ('C2', 3))
        text = self.pdf_text(col=['amount'])
        self.assertIn('3,699.00', text)
        for hidden in ('Pipe', 'ACME', '6,000.00', 'Total'):
            self.assertNotIn(hidden, text)

    def test_export_totals_row(self):
        old = Items.objects.get(item_code='C1')                              # no 2027 price
        self.invoice('O1', 2024, old, 30, 4)
        ws = self.sheet(totals='1')
        total = [c.value for c in ws[ws.max_row]]
        self.assertEqual(total, ['Total', None, None, 130, None, 200, None, 610, None, 313.33, None, 3748.99,
                                 None, None, None, None, 4509.99])
        self.assertEqual(ws.auto_filter.ref, 'A1:Q4')                        # totals stay out of the filter
        self.assertTrue(all(c.value is None for c in ws[ws.max_row - 1]))
        text = self.pdf_text(totals='1', col=['qty2026', 'budget_amount'])
        self.assertIn('Total', text)
        self.assertIn('4,509.99', text)
        self.assertIn('nothing in the budget total): 1', text)
        self.assertNotIn('4,509.99', self.pdf_text())                        # no totals unless asked for

    def test_export_with_odd_choices(self):
        self.assertEqual(self.sheet(col=['nope']).max_column, 17)            # nothing known: everything
        self.assertEqual(self.sheet(col=['description']).max_column, 2)
        for fields in (['description'], ['brand'], ['qty2024']):
            self.assertIn('A1', self.pdf_text(col=fields, totals='1'))
        for export in ('xlsx', 'pdf'):
            resp = self.client.get(PAGE, {'export': export, 'totals': '1', 'q': 'nothing matches this'})
            self.assertEqual(resp.status_code, 200)

    def test_page_offers_the_field_choice(self):
        resp = self.client.get(PAGE, {'brand': 'ACME', 'col': 'brand', 'totals': '1'})
        self.assertContains(resp, 'class="export-field"', count=16)
        self.assertContains(resp, 'href="?brand=ACME&export=pdf"')           # old choices are not carried along

    def master_cost(self, code, cost):
        Items.objects.filter(item_code=code).update(item_cost=cost)

    def test_purchase_cost_starts_with_the_current_item_cost(self):
        self.master_cost('A1', 11.499999)                            # a float in the master: shown as 11.50
        self.master_cost('B1', 0)                                    # 0 means no cost
        rows = self.rows()
        a = rows['A1']
        self.assertEqual((a['current_cost'], a['budget_cost'], a['cost_edited']), (D('11.50'), D('11.50'), False))
        self.assertEqual((rows['B1']['current_cost'], rows['B1']['budget_cost']), (None, None))
        self.assertEqual((a['amount'], a['budget_price'], a['budget_amount']), (D('3699.00'), D('15.00'), D('4500.00')))
        resp = self.client.get(PAGE)
        self.assertEqual((a['purchase_amount'], rows['B1']['purchase_amount']), (D('3450.00'), None))   # 300 x 11.50
        self.assertContains(resp, 'data-total="3,450.00" data-items="2" data-missing="1"')
        self.assertContains(resp, 'Total Purchase Cost<br>2027')
        self.assertContains(resp, 'purchase-amt">3,450.00</td>')
        self.assertNotContains(resp, 'Purchased')
        self.master_cost('A1', 13)                                   # the page follows the master
        self.assertEqual(self.rows()['A1']['budget_cost'], D('13.00'))
        for cost in (-4, 0.001):
            self.master_cost('A1', cost)
            self.assertIsNone(self.rows()['A1']['budget_cost'])

    def test_saved_cost_changes_the_purchase_figures_only(self):
        self.master_cost('A1', 11.5)
        resp = self.client.post(SAVE_COST, {'item': 'A1', 'cost': '12'})
        self.assertEqual(resp.json(), {'ok': True, 'cost': '12.00'})
        self.client.post(SAVE_COST, {'item': 'B1', 'cost': '2'})     # an item never purchased
        rows = self.rows()
        a = rows['A1']
        self.assertEqual((a['current_cost'], a['budget_cost'], a['cost_edited']), (D('11.50'), D('12.00'), True))
        self.assertEqual((a['budget_price'], a['budget_amount'], a['edited']), (D('15.00'), D('4500.00'), False))
        self.assertEqual(rows['B1']['budget_cost'], D('2.00'))
        b = rows['B1']
        total = a['purchase_amount'] + b['purchase_amount']
        self.assertEqual((a['purchase_amount'], b['purchase_amount']), (D('3600.00'), b['avg_qty'] * 2))
        self.assertContains(self.client.get(PAGE), f'data-total="{total:,.2f}" data-items="2" data-missing="0"')
        self.assertFalse(ItemAveragePrice.objects.exists())
        self.assertEqual(Items.objects.get(item_code='A1').item_cost, 11.5)
        self.client.post(SAVE_COST, {'item': 'A1', 'cost': ''})
        a = self.rows()['A1']
        self.assertEqual((a['budget_cost'], a['cost_edited']), (D('11.50'), False))
        self.assertEqual(list(ItemAverageCost.objects.values_list('item_code', flat=True)), ['B1'])

    def test_cost_in_excel_and_pdf(self):
        self.master_cost('A1', 11.5)
        self.client.post(SAVE_COST, {'item': 'A1', 'cost': '12'})
        ws = self.sheet(col=['current_cost', 'budget_cost'], totals='1')
        self.assertEqual([c.value for c in ws[2]], ['A1', 11.5, 12])
        self.assertEqual(ws['B1'].value, 'Current Cost')
        self.assertIn('(edited)', ws['C2'].number_format)
        self.assertEqual([c.value for c in ws[ws.max_row]], ['Total', None, None])
        info = ' '.join(str(r[1]) for r in ws.parent['Filter'].iter_rows(values_only=True))
        self.assertIn('Total Purchase Amount 2027 (sum of Total Purchase Cost 2027): 3,600.00', info)
        ws = self.sheet(col=['avg_qty', 'budget_cost', 'purchase_amount'], totals='1')
        self.assertEqual(ws['D1'].value, 'Total Purchase Cost 2027')
        self.assertEqual([c.value for c in ws[2]], ['A1', 300, 12, 3600])
        self.assertEqual(ws.cell(row=ws.max_row, column=4).value, 3600)
        text = ' '.join(self.pdf_text(totals='1').split())
        for part in ('11.50', '12.00', '3,600.00', 'sum of Total Purchase Cost 2027): 3,600.00'):
            self.assertIn(part, text)

    def test_costs_are_for_admins_only(self):
        self.master_cost('A1', 11.57)
        self.login('kader', 'Salesman')
        resp = self.client.get(PAGE)
        self.assertNotIn('current_cost', resp.context['rows'][0])
        for hidden in ('11.57', 'Purchase Cost', 'Current<br>Cost', 'id="purchase-total"', 'value="budget_cost"',
                       'value="purchase_amount"', '3,471.00'):
            self.assertNotContains(resp, hidden)
        for params in ({}, {'col': ['current_cost', 'budget_cost', 'purchase_amount'], 'totals': '1'}):
            ws = self.sheet(**params)
            cells = [str(c.value) for s in ws.parent for row in s.iter_rows() for c in row]
            self.assertFalse([v for v in cells if '11.57' in v or 'Purchase' in v or 'Current Cost' in v])
            text = self.pdf_text(**params)
            self.assertNotIn('11.57', text)
            self.assertNotIn('Purchase', text)
            self.assertNotIn('Current Cost', text)
        self.assertEqual(self.client.post(SAVE_COST, {'item': 'A1', 'cost': '1'}).status_code, 403)
        self.assertFalse(ItemAverageCost.objects.exists())

    def test_bad_costs_are_refused(self):
        for data in ({'item': 'A1', 'cost': '-1'}, {'item': 'A1', 'cost': 'abc'}, {'item': 'NOPE', 'cost': '1'},
                     {'cost': '1'}, {'item': 'A1'}, {'item': 'A1', 'price': '1'}):
            self.assertEqual(self.client.post(SAVE_COST, data).status_code, 400, data)
        self.assertEqual(self.client.get(SAVE_COST).status_code, 405)
        self.assertFalse(ItemAverageCost.objects.exists())

    def test_typed_qty_replaces_the_average_in_every_amount(self):
        self.master_cost('A1', 11.5)
        resp = self.client.post(SAVE_QTY, {'item': 'A1', 'qty': '1,000'})
        self.assertEqual(resp.json(), {'ok': True, 'qty': '1000.00'})
        a = self.rows()['A1']
        self.assertEqual((a['calc_qty'], a['avg_qty'], a['qty_edited']), (D('300.00'), D('1000.00'), True))
        self.assertEqual((a['amount'], a['budget_amount']), (D('12330.00'), D('15000.00')))
        self.assertEqual((a['qty'], a['avg_price'], a['budget_cost']), ([D(100), D(200), D(600)], D('12.33'), D('11.50')))
        resp = self.client.get(PAGE)
        totals = resp.context['totals']
        self.assertEqual((totals['avg_qty'], totals['amount'], totals['budget_amount']),
                         (D('1003.33'), D('12339.99'), D('15009.99')))
        self.assertContains(resp, 'id="qty-total" data-total="1,003.33"')
        self.assertContains(resp, 'id="amount-total" data-total="12,339.99"')
        self.assertContains(resp, 'data-default="300.00" value="1000.00"')
        self.assertEqual(a['purchase_amount'], D('11500.00'))                    # the typed qty x cost
        self.assertContains(resp, 'data-total="11,500.00" data-items="2"')
        ws = self.sheet(col=['avg_qty', 'amount', 'budget_amount'], totals='1')
        self.assertEqual([c.value for c in ws[2]], ['A1', 1000, 12330, 15000])
        self.assertIn('(edited)', ws['B2'].number_format)
        self.assertEqual([c.value for c in ws[ws.max_row]], ['Total', 1003.33, 12339.99, 15009.99])
        self.assertIn('15,009.99', self.pdf_text(totals='1'))
        self.client.post(SAVE_QTY, {'item': 'A1', 'qty': ''})
        a = self.rows()['A1']
        self.assertEqual((a['avg_qty'], a['qty_edited'], a['amount']), (D('300.00'), False, D('3699.00')))
        self.assertFalse(ItemAverageQty.objects.exists())

    def test_typed_qty_is_only_for_the_whole_company_view(self):
        self.client.post(SAVE_QTY, {'item': 'A1', 'qty': '1000'})
        for params in ({'store': 'HO'}, {'salesman': 'KADER'}):
            resp = self.client.get(PAGE, params)
            a = {r['item_code']: r for r in resp.context['rows']}['A1']
            self.assertEqual((a['avg_qty'], a['qty_edited']), (D('300.00'), False), params)
            self.assertNotContains(resp, 'data-kind="qty"')
            self.assertContains(resp, 'data-kind="price"')
        for params in ({'brand': 'ACME'}, {'q': 'pipe'}):                       # these only pick items
            self.assertEqual(self.rows(**params)['A1']['avg_qty'], D('1000.00'), params)
        self.login('kader', 'Salesman')                                          # own sales: own average
        resp = self.client.get(PAGE)
        self.assertEqual(resp.context['rows'][0]['avg_qty'], D('300.00'))
        self.assertNotContains(resp, 'data-kind="qty"')
        self.assertEqual(self.client.post(SAVE_QTY, {'item': 'A1', 'qty': '1'}).status_code, 403)
        self.assertEqual(ItemAverageQty.objects.get().qty, D('1000.00'))

    def test_bad_quantities_are_refused(self):
        for data in ({'item': 'A1', 'qty': '-1'}, {'item': 'A1', 'qty': 'abc'}, {'item': 'NOPE', 'qty': '1'},
                     {'qty': '1'}, {'item': 'A1'}):
            self.assertEqual(self.client.post(SAVE_QTY, data).status_code, 400, data)
        self.assertEqual(self.client.get(SAVE_QTY).status_code, 405)
        self.assertFalse(ItemAverageQty.objects.exists())

    def test_budget_price_starts_with_the_current_year_last_month_price(self):
        self.invoice('N1', 2026, self.a, 200, 19, month=11)      # March sold at 15, November at 19
        a = self.rows()['A1']
        self.assertEqual((a['price'][2], a['budget_price'], a['edited']), (D('19.00'), D('19.00'), False))
        self.assertEqual(a['budget_amount'], D('6966.73'))        # 366.67 x 19.00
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

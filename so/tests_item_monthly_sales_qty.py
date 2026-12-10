"""Item Monthly Sales > Sold Qty tab and the proposed 2027 budgets of all three tabs."""
import io
import re
from datetime import date
from decimal import Decimal as D

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from .models import (ItemAveragePrice, ItemBudget, ItemClosingStock, ItemPlanPercent, ItemPlanPercentLog, Items, Role, SAPARCreditMemo, SAPARCreditMemoItem, SAPARInvoice,
                     SAPARInvoiceItem)

PAGE = reverse('item_monthly_sales')
SAVE = reverse('item_monthly_sales_budget')


@override_settings(ALLOWED_HOSTS=['testserver'])
class SoldQtyTests(TestCase):
    def setUp(self):
        self.a = Items.objects.create(item_code='A1', item_description='Pipe', item_firm='ACME')
        self.b = Items.objects.create(item_code='B1', item_description='Valve', item_firm='ZED')
        self.c = Items.objects.create(item_code='C1', item_description='Never sold', item_firm='ACME')
        self._doc(SAPARInvoice, SAPARInvoiceItem, 'I1', 1, self.a, 10, 'KADER')
        self._doc(SAPARInvoice, SAPARInvoiceItem, 'I2', 3, self.a, 5, 'KADER')
        self._doc(SAPARCreditMemo, SAPARCreditMemoItem, 'CM1', 3, self.a, -2, 'KADER')       # return
        self._doc(SAPARInvoice, SAPARInvoiceItem, 'I3', 4, self.a, 7, 'KADER')
        self._doc(SAPARInvoice, SAPARInvoiceItem, 'I4', 4, self.a, -7, 'KADER')              # cancellation document
        self._doc(SAPARInvoice, SAPARInvoiceItem, 'I5', 5, self.b, 100, 'OTHER')
        self.admin = self._user('boss', 'Admin')
        self.salesman = self._user('kader', 'Salesman')
        self.root = User.objects.create_user('root', password='x', is_superuser=True)        # no Role row
        self.client.force_login(self.admin)

    def _doc(self, head_model, line_model, number, month, item, qty, salesman):
        is_invoice = head_model is SAPARInvoice
        head = head_model.objects.create(
            **{('invoice_number' if is_invoice else 'credit_memo_number'): number},
            posting_date=date(2026, month, 5), customer_name='Cust', salesman_name=salesman, store='HO')
        line_model.objects.create(
            **{('invoice' if is_invoice else 'credit_memo'): head}, item=item, item_code=item.item_code,
            item_description=item.item_description, quantity=D(qty), price=D(2), line_total=D(qty * 2))

    def _user(self, name, role):
        u = User.objects.create_user(name, password='x')
        Role.objects.create(user=u, role=role)
        return u

    def rows(self, **params):
        resp = self.client.get(PAGE, {'view': 'qty', 'year': 2026, **params})
        self.assertEqual(resp.status_code, 200)
        return {r['item_code']: r for r in resp.context['rows']}

    def excel(self, **params):
        resp = self.client.get(PAGE, {'view': 'qty', 'year': 2026, 'export': 'xlsx', **params})
        self.assertEqual(resp.status_code, 200)
        return list(load_workbook(io.BytesIO(resp.content)).worksheets[0].iter_rows(values_only=True))

    def pdf_text(self, **params):
        from pypdf import PdfReader
        resp = self.client.get(PAGE, {'view': 'qty', 'year': 2026, 'export': 'pdf', **params})
        self.assertEqual(resp.status_code, 200)
        return '\n'.join(p.extract_text() for p in PdfReader(io.BytesIO(resp.content)).pages)

    def save(self, item, qty, client=None):
        return (client or self.client).post(SAVE, {'item': item, 'qty': qty})

    def test_net_qty_and_items_without_sales(self):
        rows = self.rows()
        self.assertEqual(list(rows), ['B1', 'A1', 'C1'])    # most sold first, never sold last
        self.assertEqual(rows['A1']['m'][:4], [D(10), D(0), D(3), D(0)])
        self.assertEqual(rows['A1']['total'], D(13))
        self.assertFalse(rows['C1']['sold'])

    def test_cancelled_documents_are_not_counted(self):
        # stored as the SAP sync stores them: a cancelled invoice and its cancellation both have a positive qty
        self._doc(SAPARInvoice, SAPARInvoiceItem, 'X1', 1, self.a, 40, 'KADER')
        self._doc(SAPARInvoice, SAPARInvoiceItem, 'X2', 1, self.a, 40, 'KADER')
        self._doc(SAPARCreditMemo, SAPARCreditMemoItem, 'X3', 3, self.a, -6, 'KADER')
        self._doc(SAPARCreditMemo, SAPARCreditMemoItem, 'X4', 3, self.a, 6, 'KADER')
        for number, status in (('X1', 'csYes'), ('X2', 'csCancellation')):
            SAPARInvoice.objects.filter(invoice_number=number).update(cancel_status=status)
        for number, status in (('X3', 'csYes'), ('X4', 'csCancellation')):
            SAPARCreditMemo.objects.filter(credit_memo_number=number).update(cancel_status=status)
        SAPARInvoice.objects.filter(invoice_number='I1').update(cancel_status='csNo')
        row = self.rows()['A1']                              # other documents have no status: still counted
        self.assertEqual((row['m'][0], row['m'][2], row['total']), (D(10), D(3), D(13)))

    def test_filters(self):
        self.assertEqual(set(self.rows(brand='ACME')), {'A1', 'C1'})
        self.assertEqual(set(self.rows(q='never')), {'C1'})
        self.assertEqual(self.rows(q='pipe')['A1']['total'], D(13))
        by_salesman = self.rows(salesman='KADER')
        self.assertFalse(by_salesman['B1']['sold'])         # still listed, without sales
        self.assertEqual(by_salesman['A1']['total'], D(13))

    def test_salesman_sees_only_own_sales_but_the_whole_budget(self):
        self.scoped_user()
        self.save('B1', '50')
        self.client.force_login(self.salesman)
        rows = self.rows()
        self.assertFalse(rows['B1']['sold'])
        self.assertEqual(rows['B1']['budget'], 50)
        html = self.client.get(PAGE, {'view': 'qty', 'year': 2026}).content.decode()
        self.assertNotIn('class="budget-input"', html)
        self.assertNotIn(SAVE, html)

    def test_admin_saves_changes_and_clears(self):
        self.assertIn('class="budget-input"', self.client.get(PAGE, {'view': 'qty'}).content.decode())
        self.assertEqual(self.save('C1', '1,500').json(), {'ok': True, 'qty': 1500})
        self.save('C1', '20')
        budget = ItemBudget.objects.get()
        self.assertEqual((budget.item_code, budget.year, budget.qty, budget.updated_by), ('C1', 2027, 20, self.admin))
        self.assertEqual(self.save('C1', '0').json()['qty'], 0)
        self.assertEqual(self.save('C1', '').json(), {'ok': True, 'qty': None})
        self.assertFalse(ItemBudget.objects.exists())

    def test_only_role_admin_can_save(self):
        for user in (self.salesman, self.root):
            self.client.force_login(user)
            self.assertEqual(self.save('A1', '5').status_code, 403, user.username)
        self.assertFalse(ItemBudget.objects.exists())

    def test_bad_requests_are_rejected(self):
        for value in ('-1', '1.5', '1,5', 'abc', '1e3', '1000000000'):
            self.assertEqual(self.save('A1', value).status_code, 400, value)
        self.assertEqual(self.save('NOPE', '5').status_code, 400)
        self.assertEqual(self.client.post(SAVE, {'item': 'A1'}).status_code, 400)   # missing qty never deletes
        self.assertEqual(self.client.get(SAVE).status_code, 405)
        self.assertFalse(ItemBudget.objects.exists())

    def test_save_needs_the_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        self.assertEqual(self.save('A1', '5', client).status_code, 403)
        client.get(PAGE, {'view': 'qty'})
        resp = client.post(SAVE, {'item': 'A1', 'qty': '5'}, HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value)
        self.assertEqual(resp.status_code, 200)

    def test_excel_has_all_items_and_the_budget_last(self):
        self.save('C1', '40')
        sheet = self.excel()
        self.assertEqual(sheet[0][15:], ('Total Qty', 'Avg Qty (3 yrs)', 'Proposed Budget Qty 2027'))
        by_code = {r[0]: r for r in sheet[1:]}
        self.assertEqual(set(by_code), {'A1', 'B1', 'C1'})
        self.assertEqual(by_code['A1'][15:], (13, 4.33, None))
        self.assertEqual(by_code['C1'][15:], (None, None, 40))

    def test_avg_qty_is_the_item_average_sales_figure(self):
        self.scoped_user()
        for year, number, qty, salesman in ((2024, 'O1', 100, 'KADER'), (2025, 'O2', 200, 'OTHER'),
                                            (2023, 'O3', 999, 'KADER')):                    # 2023 is not counted
            self._doc(SAPARInvoice, SAPARInvoiceItem, number, 2, self.a, qty, salesman)
            SAPARInvoice.objects.filter(invoice_number=number).update(posting_date=date(year, 2, 5))
        self._doc(SAPARInvoice, SAPARInvoiceItem, 'X1', 6, self.a, 50, 'KADER')
        SAPARInvoice.objects.filter(invoice_number='X1').update(cancel_status='csYes')
        for year in (2024, 2025, 2026):                                  # the selected year changes nothing
            rows = self.rows(year=year)
            self.assertEqual((rows['A1']['avg_qty'], rows['B1']['avg_qty'], rows['C1']['avg_qty']),
                             (D('104.33'), D('33.33'), None), year)       # (100 + 200 + 13) / 3
        average = self.client.get(reverse('item_average_sales')).context['rows']
        self.assertEqual({r['item_code']: r['avg_qty'] for r in average},
                         {code: r['avg_qty'] for code, r in self.rows().items() if r['avg_qty'] is not None})
        self.assertEqual(self.rows(salesman='KADER')['A1']['avg_qty'], D('37.67'))
        self.assertEqual(self.rows(q='pipe')['A1']['avg_qty'], D('104.33'))
        self.client.force_login(self.salesman)                            # sees own sales only
        self.assertEqual(self.rows()['A1']['avg_qty'], D('37.67'))
        self.assertIsNone(self.rows()['B1']['avg_qty'])

    def test_avg_qty_is_shown_on_the_sold_qty_tab_only(self):
        for view in ('qty', 'amount', 'price'):
            html = self.client.get(PAGE, {'view': view, 'year': 2026}).content.decode()
            self.assertEqual('Avg Qty (3 yrs)' in html, view == 'qty', view)
        self.assertIn('4.33', self.client.get(PAGE, {'view': 'qty', 'year': 2026}).content.decode())
        self.assertIn('4.33', self.pdf_text())
        for export in ('xlsx', 'pdf'):
            resp = self.client.get(PAGE, {'view': 'qty', 'export': export, 'q': 'nothing matches this'})
            self.assertEqual(resp.status_code, 200)

    def sale_2025(self):
        self._doc(SAPARInvoice, SAPARInvoiceItem, 'P1', 2, self.a, 90, 'KADER')
        SAPARInvoice.objects.filter(invoice_number='P1').update(posting_date=date(2025, 2, 5))

    def test_2027_tab_shows_the_2025_sales(self):
        self.sale_2025()
        self.save('A1', '500')
        for year in ({}, {'year': 2026}, {'year': 'x'}):                 # a year in the address changes nothing
            resp = self.client.get(PAGE, {'view': '2027', **year})
            self.assertEqual((resp.status_code, resp.context['selected_year']), (200, 2025))
            rows = {r['item_code']: r for r in resp.context['rows']}
            self.assertEqual(set(rows), {'A1', 'B1', 'C1'})
            a = rows['A1']
            self.assertEqual((a['m'][1], a['total'], a['avg_qty'], a['budget']), (D(90), D(90), D('34.33'), 500))
        html = resp.content.decode()
        for part in ('<th>Feb</th>', '>Total Qty</th>', 'name="view" value="2027"', 'class="budget-input"',
                     'class="on">Proposed Qty for 2027</a>', '?view=2027">Clear'):
            self.assertIn(part, html)
        self.assertNotIn('name="year"', html)
        self.assertNotIn('class="on">Sold Qty</a>', html)
        sold = self.client.get(PAGE, {'view': 'qty', 'year': 2026}).content.decode()
        self.assertIn('name="year"', sold)
        self.assertIn('class="on">Sold Qty</a>', sold)

    def test_2027_tab_filters_and_user_access(self):
        self.sale_2025()
        rows = self.client.get(PAGE, {'view': '2027', 'brand': 'ZED'}).context['rows']
        self.assertEqual([r['item_code'] for r in rows], ['B1'])

    def test_a_salesman_has_the_2027_tab_only_with_company_figures(self):
        self.sale_2025()
        self.percent('10', 'ACME')
        self.client.post(reverse('item_monthly_sales_closing_stock'), {'item': 'A1', 'stock': '7'})
        Items.objects.filter(item_code='A1').update(item_cost=11.57)
        admin = self.prices()
        self.assertTrue(admin['A1']['sold'])
        User.objects.filter(pk=self.salesman.pk).update(username='nobody')     # a salesman without any sale of their own
        self.client.force_login(User.objects.get(pk=self.salesman.pk))
        resp = self.client.get(PAGE, {'view': '2027'})
        rows = {r['item_code']: r for r in resp.context['rows']}
        for code, row in admin.items():                     # the same figures as the admin, costs aside
            for key in ('total', 'avg_qty', 'budget_price', 'sales_total', 'sales_avg', 'closing_stock', 'm'):
                self.assertEqual(rows[code][key], row[key], (code, key))
        self.assertNotIn('current_cost', rows['A1'])
        html = resp.content.decode()
        for hidden in ('11.57', 'Current<br>Cost', 'class="budget-input"', 'id="pct-panel"', '>Sales Amount</a>',
                       '>Average Unit Selling Price</a>', '>Sold Qty</a>'):
            self.assertNotIn(hidden, html)
        self.assertIn('>Proposed Qty for 2027</a>', html)
        self.assertIn('<div class="field" style="display:none">', html)                # no salesman filter
        ws = self.plan_sheet(totals='1')
        self.assertFalse([c for row in ws.iter_rows() for c in row if 'Cost' in str(c.value)])
        self.assertEqual({r[0].value: r[15].value for r in ws.iter_rows(min_row=2)}['A1'], 90)
        text, _ = self.plan_pdf(brand='ACME')
        self.assertIn('A1', text)
        self.assertNotIn('Cost', text)
        # every other way in leads to the 2027 tab; the drill-down and the saves are refused
        for params, query in (({}, '?view=2027'), ({'view': 'qty', 'export': 'xlsx'}, '?view=2027'),
                              ({'view': 'price', 'brand': 'ACME', 'year': '2024'}, '?brand=ACME&view=2027'),
                              ({'view': '2027', 'salesman': 'KADER'}, '?view=2027')):
            resp = self.client.get(PAGE, params)
            self.assertEqual((resp.status_code, resp['Location']), (302, PAGE + query), params)
        self.assertEqual(self.client.get(reverse('item_monthly_sales_lines'), {'item': 'A1', 'month': 2}).status_code, 403)
        self.assertEqual(self.percent('5', 'ACME').status_code, 403)
        # Item Average Sales still limits the salesman to their own sales
        self.assertEqual(self.client.get(reverse('item_average_sales')).status_code, 200)

    def test_salesman_home_links_to_the_2027_tab(self):
        link = reverse('item_monthly_sales') + '?view=2027'
        self.client.force_login(self.salesman)
        self.assertContains(self.client.get(reverse('sales_home')), f'href="{link}"')
        self.client.force_login(self._user('alabamasiyab', 'Salesman'))
        self.assertNotContains(self.client.get(reverse('sales_home')), link)

    def test_alabama_accounts_cannot_open_the_page(self):
        self.sale_2025()
        for name, role in (('alabamakadhar', 'Salesman'), ('alabamaadmin', 'Admin')):
            self.client.force_login(self._user(name, role))
            for params in ({}, {'view': 'qty'}, {'view': '2027'}, {'view': '2027', 'export': 'xlsx'}):
                self.assertEqual(self.client.get(PAGE, params).status_code, 403, (name, params))
            self.assertEqual(self.client.get(reverse('item_monthly_sales_lines'), {'item': 'A1'}).status_code, 403)
            for url, data in (('item_monthly_sales_price', {'item': 'A1', 'price': '1'}),
                              ('item_monthly_sales_percent', {'percent': '5', 'brand': 'ACME'}),
                              ('item_monthly_sales_closing_stock', {'item': 'A1', 'stock': '1'}),
                              ('item_monthly_sales_budget', {'item': 'A1', 'qty': '1'})):
                self.assertEqual(self.client.post(reverse(url), data).status_code, 403, (name, url))
        self.assertFalse(ItemClosingStock.objects.exists() or ItemPlanPercent.objects.exists() or ItemBudget.objects.exists())

    def test_other_roles_keep_the_other_tabs_without_the_2027_tab(self):
        self.sale_2025()
        self.scoped_user()
        self.client.force_login(self.salesman)
        resp = self.client.get(PAGE, {'view': '2027'})
        self.assertEqual((resp.status_code, resp['Location']), (302, PAGE + '?view=qty'))
        for view in ('amount', 'price', 'qty'):
            html = self.client.get(PAGE, {'view': view}).content.decode()
            self.assertNotIn('Proposed Qty for 2027', html, view)
            self.assertIn('>Sold Qty</a>', html, view)

    def scoped_user(self):
        """Make 'kader' a user who is neither admin nor salesman: the other tabs, limited to their own sales."""
        Role.objects.filter(user=self.salesman).update(role='Staff')

    def test_2027_tab_excel_and_pdf(self):
        from pypdf import PdfReader
        self.sale_2025()
        resp = self.client.get(PAGE, {'view': '2027', 'export': 'xlsx'})
        self.assertIn('item_monthly_2027_plan_sales_2025_', resp['Content-Disposition'])
        sheet = list(load_workbook(io.BytesIO(resp.content)).worksheets[0].iter_rows(values_only=True))
        self.assertEqual((sheet[0][3], sheet[0][15]), ('Jan', 'Total Qty'))
        self.assertEqual(sheet[0][16:], ('Avg Qty (3 yrs)', 'Variance',
                                         'Last Month Avg Selling Price', 'Current Cost',
                                         'Purchase Cost 2027', 'Proposed Sales Budget 2027 (Total Qty x Price)',
                                         'Proposed Sales Budget 2027 (Avg Qty x Price)', 'Closing Stock 2026'))
        by_code = {r[0]: r for r in sheet[1:]}
        self.assertEqual(by_code['A1'][15:], (90, 34.33, -55.67, 2, None, None, 180, 68.66, None))
        self.assertEqual(by_code['C1'][15:], (None,) * 9)
        self.assertEqual({r[0]: r[15] for r in sheet[1:]}['A1'], 90)
        resp = self.client.get(PAGE, {'view': '2027', 'export': 'pdf'})
        text = ' '.join(' '.join(p.extract_text() for p in PdfReader(io.BytesIO(resp.content)).pages).split())
        self.assertIn('Year: 2025', text)
        self.assertNotIn('Feb 2025', text)
        self.assertIn('90', text)

    def test_variance_is_avg_qty_less_total_qty_on_the_2027_tab_only(self):
        self.sale_2025()
        self.save('C1', '40')
        resp = self.client.get(PAGE, {'view': '2027'})
        rows = {r['item_code']: r for r in resp.context['rows']}
        self.assertEqual(rows['A1']['variance'], D('-55.67'))            # 34.33 - 90
        self.assertEqual(rows['B1']['variance'], D('33.33'))             # nothing sold in 2025
        self.assertIsNone(rows['C1']['variance'])                        # no sales at all
        self.assertIn('>Variance</th>', resp.content.decode())
        self.assertIn('-55.67', self.client.get(PAGE, {'view': '2027'}).content.decode())
        for view in ('qty', 'amount', 'price'):
            self.assertNotIn('Variance', self.client.get(PAGE, {'view': view}).content.decode(), view)
        self.assertEqual(self.excel()[0][-2:], ('Avg Qty (3 yrs)', 'Proposed Budget Qty 2027'))
        self.assertNotIn('Variance', self.pdf_text())
        from pypdf import PdfReader
        resp = self.client.get(PAGE, {'view': '2027', 'export': 'pdf'})
        text = '\n'.join(p.extract_text() for p in PdfReader(io.BytesIO(resp.content)).pages)
        for part in ('Variance', '-55.67'):
            self.assertIn(part, text)
        self.assertNotIn('33.33', text)      # B1: not sold in 2025, so only listed when its brand is selected
        resp = self.client.get(PAGE, {'view': '2027', 'export': 'pdf', 'brand': 'ZED'})
        self.assertIn('33.33', PdfReader(io.BytesIO(resp.content)).pages[0].extract_text())
        sheet = load_workbook(io.BytesIO(self.client.get(PAGE, {'view': '2027', 'export': 'xlsx'}).content))
        self.assertNotIn('Proposed Budget Qty 2027', [c.value for c in sheet.worksheets[0][1]])    # not on this tab
        self.assertEqual({r[0]: r[-1] for r in self.excel()[1:]}['C1'], 40)                       # but kept on Sold Qty

    def test_costs_on_the_2027_tab(self):
        from pypdf import PdfReader
        save_cost = reverse('item_average_sales_cost')
        self.sale_2025()
        Items.objects.filter(item_code='A1').update(item_cost=11.5)
        Items.objects.filter(item_code='C1').update(item_cost=3.25)     # never sold: has a cost all the same
        self.save('A1', '500')
        self.assertEqual(self.client.post(save_cost, {'item': 'A1', 'cost': '12'}).status_code, 200)
        resp = self.client.get(PAGE, {'view': '2027'})
        rows = {r['item_code']: r for r in resp.context['rows']}
        self.assertEqual((rows['A1']['current_cost'], rows['A1']['budget_cost'], rows['A1']['budget']),
                         (D('11.50'), D('12.00'), 500))
        self.assertEqual((rows['C1']['budget_cost'], rows['B1']['budget_cost']), (D('3.25'), None))
        html = resp.content.decode()
        self.assertIn('12.00<span class="budget-status">edited</span>', html)      # view only here
        self.assertEqual((html.count('data-field="qty"'), html.count('data-field="price"')), (0, 3))
        self.assertNotIn('cost-input', html)
        self.assertNotIn(save_cost, html)
        self.client.post(save_cost, {'item': 'A1', 'cost': '13'})                  # follows Item Average Sales
        a = {r['item_code']: r for r in self.client.get(PAGE, {'view': '2027'}).context['rows']}['A1']
        self.assertEqual(a['budget_cost'], D('13.00'))
        self.client.post(save_cost, {'item': 'A1', 'cost': ''})
        a = {r['item_code']: r for r in self.client.get(PAGE, {'view': '2027'}).context['rows']}['A1']
        self.assertEqual((a['budget_cost'], a['cost_edited']), (D('11.50'), False))
        self.client.post(save_cost, {'item': 'A1', 'cost': '12'})
        # the same saved cost on Item Average Sales
        average = {r['item_code']: r for r in self.client.get(reverse('item_average_sales')).context['rows']}
        self.assertEqual(average['A1']['budget_cost'], D('12.00'))
        ws = load_workbook(io.BytesIO(self.client.get(PAGE, {'view': '2027', 'export': 'xlsx'}).content)).worksheets[0]
        by_code = {r[0].value: r for r in ws.iter_rows(min_row=2)}
        self.assertEqual([c.value for c in by_code['A1'][19:]], [11.5, 12, 180, 68.66, None])
        self.assertIn('(edited)', by_code['A1'][20].number_format)
        pdf = PdfReader(io.BytesIO(self.client.get(PAGE, {'view': '2027', 'export': 'pdf'}).content))
        self.assertGreater(float(pdf.pages[0].mediabox.width), 1100)    # A3
        text = ' '.join(' '.join(p.extract_text() for p in pdf.pages).split())
        for part in ('Current Cost', '11.50', '12.00'):
            self.assertIn(part, text)
        pdf = PdfReader(io.BytesIO(self.client.get(PAGE, {'view': '2027', 'export': 'pdf', 'brand': 'ACME'}).content))
        self.assertIn('3.25', ' '.join(p.extract_text() for p in pdf.pages))    # C1, listed with its brand
        for view in ('qty', 'amount', 'price'):
            html = self.client.get(PAGE, {'view': view, 'year': 2026}).content.decode()
            self.assertNotIn('Current<br>Cost', html, view)
            self.assertNotIn(save_cost, html, view)

    def test_costs_on_the_2027_tab_are_for_role_admins_only(self):
        from pypdf import PdfReader
        self.sale_2025()
        Items.objects.filter(item_code='A1').update(item_cost=11.57)
        self.client.force_login(self.root)       # may open the tab, but has no Role = Admin
        resp = self.client.get(PAGE, {'view': '2027'})
        self.assertNotIn('current_cost', resp.context['rows'][0])
        html = resp.content.decode()
        for hidden in ('11.57', 'cost-input"', 'Current<br>Cost', reverse('item_average_sales_cost')):
            self.assertNotIn(hidden, html)
        ws = load_workbook(io.BytesIO(self.client.get(PAGE, {'view': '2027', 'export': 'xlsx'}).content))
        cells = [str(c.value) for s in ws for row in s.iter_rows() for c in row]
        self.assertFalse([v for v in cells if 'Cost' in v or '11.57' in v])
        pdf = PdfReader(io.BytesIO(self.client.get(PAGE, {'view': '2027', 'export': 'pdf'}).content))
        self.assertGreater(float(pdf.pages[0].mediabox.width), 1100)    # A3: the two sales budgets need the room
        text = '\n'.join(p.extract_text() for p in pdf.pages)
        self.assertNotIn('Cost', text)
        self.assertNotIn('11.57', text)

    def test_qty_typed_on_item_average_sales_is_used_here(self):
        self.scoped_user()
        save_qty = reverse('item_average_sales_qty')
        self.sale_2025()
        self.assertEqual(self.client.post(save_qty, {'item': 'A1', 'qty': '200'}).status_code, 200)
        for view in ('qty', '2027'):
            resp = self.client.get(PAGE, {'view': view})
            a = {r['item_code']: r for r in resp.context['rows']}['A1']
            self.assertEqual((a['avg_qty'], a['avg_edited']), (D('200.00'), True), view)
            self.assertEqual(a['variance'], D(200) - a['total'], view)
            self.assertIn('200<span class="budget-status">edited</span>', resp.content.decode())
            ws = load_workbook(io.BytesIO(self.client.get(PAGE, {'view': view, 'export': 'xlsx'}).content)).worksheets[0]
            row = {r[0].value: r for r in ws.iter_rows(min_row=2)}['A1']
            self.assertEqual(row[16].value, 200)
            self.assertIn('(edited)', row[16].number_format)
            self.assertIn('(edited)', self.pdf_text(view=view, year=2026))
        for params in ({'store': 'HO'}, {'salesman': 'KADER'}):
            self.assertEqual(self.rows(**params)['A1']['avg_qty'], D('34.33'), params)
        self.client.force_login(self.salesman)
        self.assertEqual(self.rows()['A1']['avg_qty'], D('34.33'))

    def test_sales_amount_totals_by_month_and_year(self):
        self.scoped_user()
        self.sale_2025()                                                   # A1: 90 x 2 in Feb 2025
        self._doc(SAPARInvoice, SAPARInvoiceItem, 'Y1', 6, self.a, 20, 'KADER')
        SAPARInvoice.objects.filter(invoice_number='Y1').update(posting_date=date(2024, 6, 5))
        for n in range(12):                                                # more items than one page
            item = Items.objects.create(item_code=f'P{n:02}', item_description='Fitting', item_firm='ACME')
            self._doc(SAPARInvoice, SAPARInvoiceItem, f'P{n:02}', 7, item, 1, 'KADER')
        resp = self.client.get(PAGE, {'view': 'amount', 'year': 2026, 'page_size': 10})
        self.assertEqual(len(resp.context['rows']), 10)
        totals = {y['year']: y['total'] for y in resp.context['year_totals']}
        months = resp.context['month_totals']
        self.assertEqual(totals[2024], D(40))
        self.assertEqual(totals[2025], D(180))
        self.assertEqual(totals[2026], resp.context['grand_total'])
        self.assertEqual(sum(months), resp.context['grand_total'])
        self.assertEqual(months[6], D(24))                                 # July: the 12 items of all pages
        html = resp.content.decode()
        for part in ('Total Sales 2024', 'Total Sales 2026 to date', 'Total (all 14 items)'):
            self.assertIn(part, html)
        self.assertLess(html.index('Total (all 14 items)'), html.index('class="item-code item-open"'))   # on top
        # another selected year gives the same year totals; filters apply to all of them
        other = self.client.get(PAGE, {'year': 2025}).context
        self.assertEqual({y['year']: y['total'] for y in other['year_totals']}, totals)
        zed = self.client.get(PAGE, {'brand': 'ZED', 'year': 2026}).context
        self.assertEqual([y['total'] for y in zed['year_totals']], [D(0), D(0), D(200)])
        self.client.force_login(self.salesman)
        own = self.client.get(PAGE, {'year': 2026}).context
        self.assertEqual(own['year_totals'][-1]['total'], resp.context['grand_total'] - D(200))   # without OTHER's B1

    def test_sales_amount_totals_in_excel_and_pdf_only_on_that_tab(self):
        from pypdf import PdfReader
        self.sale_2025()
        resp = self.client.get(PAGE, {'view': 'amount', 'year': 2026, 'export': 'xlsx'})
        wb = load_workbook(io.BytesIO(resp.content))
        ws = wb.worksheets[0]
        last = [c.value for c in ws[ws.max_row]]
        self.assertEqual((last[0], last[3], last[15]), ('Total', 20, 226))
        self.assertEqual(ws.auto_filter.ref, 'A1:Q3')                      # the totals row is outside the filter
        self.assertIn(('Total 2025', 180), list(wb['Filter'].iter_rows(values_only=True)))
        resp = self.client.get(PAGE, {'view': 'amount', 'year': 2026, 'export': 'pdf'})
        text = ' '.join(' '.join(p.extract_text() for p in PdfReader(io.BytesIO(resp.content)).pages).split())
        self.assertIn('Total 2025: 180.00', text)
        self.assertLess(text.index('Total (all items)'), text.index('A1'))
        for view in ('price', 'qty', '2027'):
            resp = self.client.get(PAGE, {'view': view, 'year': 2026})
            self.assertNotIn('class="year-totals"', resp.content.decode(), view)
            self.assertNotIn('Total (all', resp.content.decode(), view)
        for export in ('xlsx', 'pdf'):
            resp = self.client.get(PAGE, {'view': 'amount', 'export': export, 'q': 'nothing matches this'})
            self.assertEqual(resp.status_code, 200)

    def plan_sheet(self, **params):
        resp = self.client.get(PAGE, {'view': '2027', 'export': 'xlsx', **params})
        self.assertEqual(resp.status_code, 200)
        return load_workbook(io.BytesIO(resp.content)).worksheets[0]

    def plan_pdf(self, **params):
        from pypdf import PdfReader
        resp = self.client.get(PAGE, {'view': '2027', 'export': 'pdf', **params})
        self.assertEqual(resp.status_code, 200)
        pages = PdfReader(io.BytesIO(resp.content)).pages
        return ' '.join(' '.join(p.extract_text() for p in pages).split()), float(pages[0].mediabox.width)

    def test_2027_downloads_can_be_limited_to_some_fields(self):
        self.sale_2025()
        self.save('A1', '500')
        ws = self.plan_sheet(col=['sales_total', 'm2', 'brand'])                # table order, not asked order
        self.assertEqual([c.value for c in ws[1]],
                         ['Item Code', 'Brand', 'Feb', 'Proposed Sales Budget 2027 (Total Qty x Price)'])
        self.assertEqual([c.value for c in ws[2]], ['A1', 'ACME', 90, 180])
        self.assertEqual((ws.freeze_panes, ws.column_dimensions['C'].width), ('C2', 11))
        self.assertEqual(self.plan_sheet(col=['nope']).max_column, self.plan_sheet().max_column)
        self.assertEqual(self.plan_sheet(col=['current_cost']).max_column, 2)        # admin: item code + cost
        text, width = self.plan_pdf(col=['sales_avg'])
        self.assertIn('68.66', text)
        self.assertNotIn('Variance', text)
        self.assertNotIn('ACME', text)
        self.assertLess(width, 900)                                              # few fields fit on A4
        self.assertGreater(self.plan_pdf()[1], 900)                              # everything plus costs: A3

    def test_2027_downloads_can_end_with_totals(self):
        self.sale_2025()
        self.save('A1', '500')
        self.save('C1', '40')
        every = self.client.get(PAGE, {'view': '2027', 'page_size': 200}).context['rows']
        avg = sum(r['avg_qty'] for r in every if r['avg_qty'] is not None)
        ws = self.plan_sheet(col=['m2', 'total', 'avg_qty', 'variance', 'budget_cost', 'sales_total'], totals='1')
        total = [c.value for c in ws[ws.max_row]]
        self.assertEqual((total[0], total[1], total[2], total[5], total[6]), ('Total', 90, 90, None, 180))
        self.assertAlmostEqual(total[3], float(avg))
        self.assertAlmostEqual(total[4], float(avg) - 90)
        self.assertEqual(ws.auto_filter.ref, f'A1:G{ws.max_row - 2}')            # totals stay out of the filter
        text, _width = self.plan_pdf(totals='1', col=['avg_qty'])                # same total as Excel, although
        self.assertIn(f'Total {avg:,.2f}', text)                                 # the PDF lists fewer items
        self.assertIn('include items not listed', text)
        self.assertNotIn('Total', self.plan_pdf(col=['sales_avg'])[0])              # no totals unless asked for
        for export in ('xlsx', 'pdf'):
            resp = self.client.get(PAGE, {'view': '2027', 'export': export, 'totals': '1', 'q': 'nothing matches'})
            self.assertEqual(resp.status_code, 200)

    def test_2027_field_choice_is_offered_only_there_and_hides_costs(self):
        resp = self.client.get(PAGE, {'view': '2027', 'brand': 'ACME', 'col': 'brand', 'totals': '1'})
        self.assertContains(resp, 'id="export-modal"')
        self.assertContains(resp, 'class="export-field', count=23)
        self.assertContains(resp, 'class="export-field export-month"', count=12)
        self.assertContains(resp, 'href="?view=2027&amp;brand=ACME&export=pdf"')   # old choices are not kept
        for view in ('qty', 'amount', 'price'):
            other = self.client.get(PAGE, {'view': view}).content.decode()
            self.assertNotIn('export-modal', other, view)
            self.assertNotIn(' export-link', other, view)
        self.assertEqual(len([c for c in load_workbook(io.BytesIO(self.client.get(
            PAGE, {'view': 'qty', 'export': 'xlsx', 'col': 'brand', 'totals': '1'}).content)).worksheets[0][1]]), 18)
        self.client.force_login(self.root)       # may open the tab without costs
        resp = self.client.get(PAGE, {'view': '2027'})
        self.assertContains(resp, 'class="export-field', count=21)
        self.assertNotContains(resp, 'value="budget_cost"')
        ws = self.plan_sheet(col=['current_cost', 'budget_cost'])                     # not allowed: ignored
        self.assertNotIn('Current Cost', [c.value for c in ws[1]])

    def test_proposed_sales_budget_columns_replace_the_budget_qty_on_the_2027_tab(self):
        from pypdf import PdfReader
        save_price = reverse('item_average_sales_price')
        self.sale_2025()
        self.save('A1', '500')                                                       # a saved Budget Qty
        resp = self.client.get(PAGE, {'view': '2027'})
        rows = {r['item_code']: r for r in resp.context['rows']}
        self.assertEqual((rows['A1']['sales_total'], rows['A1']['sales_avg']), (D('180.00'), D('68.66')))   # 90 / 34.33 x 2
        self.assertEqual((rows['B1']['sales_total'], rows['B1']['sales_avg']), (None, D('66.66')))          # no 2025 sales
        self.assertEqual((rows['C1']['sales_total'], rows['C1']['sales_avg']), (None, None))                # no price
        html = resp.content.decode()
        for part in ('Proposed Sales<br>Budget 2027<br><span class="th-sub">(Total Qty x Price)</span>', 'Proposed Sales<br>Budget 2027<br><span class="th-sub">(Avg Qty x Price)</span>',
                     'class="col-bud col-plan sales-total-amt">180.00</td>', 'class="col-bud col-plan sales-avg-amt">68.66</td>'):
            self.assertIn(part, html)
        self.assertNotIn('Proposed Budget Qty', html)
        self.assertIn('class="card table-card scroll-in-card"', html)                 # scrolls inside its card
        for view in ('qty', 'amount', 'price'):
            self.assertIn('class="card table-card"', self.client.get(PAGE, {'view': view}).content.decode(), view)
        self.assertNotIn('data-field="qty"', html)
        self.assertIn('id="sales-total-box" data-total="180.00"', html)
        self.assertIn('id="sales-avg-box" data-total="135.32"', html)                # 68.66 + 66.66 of every item
        small = self.client.get(PAGE, {'view': '2027', 'page_size': 10, 'brand': 'ZED'}).content.decode()
        self.assertIn('id="sales-avg-box" data-total="66.66"', small)                # the filters apply
        # the Avg Qty one is the Budget Amount 2027 of Item Average Sales, also after a typed price or quantity
        self.client.post(save_price, {'item': 'A1', 'price': '3'})
        self.client.post(reverse('item_average_sales_qty'), {'item': 'A1', 'qty': '100'})
        a = {r['item_code']: r for r in self.client.get(PAGE, {'view': '2027'}).context['rows']}['A1']
        self.assertEqual((a['sales_total'], a['sales_avg']), (D('270.00'), D('300.00')))
        average = {r['item_code']: r for r in self.client.get(reverse('item_average_sales')).context['rows']}
        self.assertEqual(average['A1']['budget_amount'], a['sales_avg'])
        # downloads, with the totals row
        ws = self.plan_sheet(col=['sales_total', 'sales_avg'], totals='1')
        self.assertEqual([c.value for c in ws[2]], ['A1', 270, 300])
        self.assertEqual([c.value for c in ws[ws.max_row]], ['Total', 270, 366.66])
        self.assertEqual(ws['B2'].number_format, '#,##0.00;[Red]-#,##0.00')
        text, _width = self.plan_pdf(totals='1', col=['sales_total', 'sales_avg'])
        self.assertIn('Total 270.00 366.66', text)
        # the Sold Qty tab keeps its budget quantity: the saved figure is untouched and still editable
        self.assertEqual(ItemBudget.objects.get(item_code='A1').qty, 500)
        sold = self.client.get(PAGE, {'view': 'qty', 'year': 2026}).content.decode()
        self.assertIn('data-field="qty"', sold)
        self.assertNotIn('Proposed Sales Budget', sold)
        self.assertNotIn('id="sales-total-box"', sold)
        self.client.force_login(self.root)                                           # not an editor: sees the amounts
        html = self.client.get(PAGE, {'view': '2027'}).content.decode()
        self.assertIn('class="col-bud col-plan sales-total-amt">270.00</td>', html)
        self.assertNotIn('data-field="price"', html)

    def test_closing_stock_column_on_the_2027_tab(self):
        save_stock = reverse('item_monthly_sales_closing_stock')
        self.sale_2025()
        rows = {r['item_code']: r for r in self.client.get(PAGE, {'view': '2027'}).context['rows']}
        self.assertEqual([r['closing_stock'] for r in rows.values()], [None] * 3)            # empty to start with
        html = self.client.get(PAGE, {'view': '2027'}).content.decode()
        self.assertEqual(html.count('data-field="stock"'), 3)
        self.assertIn('Closing<br>Stock 2026</th>', html)
        self.assertEqual(self.client.post(save_stock, {'item': 'A1', 'stock': '150'}).json(), {'ok': True, 'stock': '150.00'})
        self.assertEqual(self.client.post(save_stock, {'item': 'C1', 'stock': '0'}).json(), {'ok': True, 'stock': '0.00'})
        self.assertEqual(self.client.post(save_stock, {'item': 'B1', 'stock': '1,200.5'}).json()['stock'], '1200.50')
        rows = {r['item_code']: r for r in self.client.get(PAGE, {'view': '2027'}).context['rows']}
        self.assertEqual((rows['A1']['closing_stock'], rows['C1']['closing_stock']), (D('150.00'), D('0.00')))   # 0 is not empty
        html = self.client.get(PAGE, {'view': '2027'}).content.decode()
        self.assertIn('data-field="stock" data-url="%s" value="150"' % save_stock, html)
        self.assertIn('value="1200.5"', html)
        # company-wide: the filters do not change it, and no other column moves
        zed = {r['item_code']: r for r in self.client.get(PAGE, {'view': '2027', 'store': 'HO', 'salesman': 'OTHER'}).context['rows']}
        self.assertEqual(zed['A1']['closing_stock'], D('150.00'))
        self.assertEqual((rows['A1']['avg_qty'], rows['A1']['variance']), (D('34.33'), D('-55.67')))
        # downloads: the column, its total, and a PDF without a brand lists items that have one
        ws = self.plan_sheet(col=['closing_stock'], totals='1')
        self.assertEqual([c.value for c in ws[1]], ['Item Code', 'Closing Stock 2026'])
        self.assertEqual({r[0].value: r[1].value for r in ws.iter_rows(min_row=2, max_row=4)}, {'A1': 150, 'B1': 1200.5, 'C1': 0})
        self.assertEqual([c.value for c in ws[ws.max_row]], ['Total', 1350.5])
        text, _width = self.plan_pdf(col=['closing_stock'])
        self.assertIn('C1', text)                                                    # never sold, no budget, but has stock
        self.assertIn('1,200.5', text)
        # cleared = nothing entered again; the Sold Qty tab and Item Average Sales are not affected
        self.assertEqual(self.client.post(save_stock, {'item': 'A1', 'stock': ''}).json(), {'ok': True, 'stock': None})
        self.assertEqual(ItemClosingStock.objects.count(), 2)
        self.assertNotIn('data-field="stock"', self.client.get(PAGE, {'view': 'qty'}).content.decode())
        self.assertEqual(self.client.get(reverse('item_average_sales')).status_code, 200)

    def test_closing_stock_saving_is_admin_only_and_validated(self):
        save_stock = reverse('item_monthly_sales_closing_stock')
        for user in (self.salesman, self.root):
            self.client.force_login(user)
            self.assertEqual(self.client.post(save_stock, {'item': 'A1', 'stock': '5'}).status_code, 403, user.username)
        self.client.force_login(self.admin)
        for data in ({'item': 'A1', 'stock': '-1'}, {'item': 'A1', 'stock': 'abc'}, {'item': 'A1', 'stock': '1.234'},
                     {'item': 'NOPE', 'stock': '1'}, {'stock': '1'}, {'item': 'A1'}, {'item': 'A1', 'qty': '1'}):
            self.assertEqual(self.client.post(save_stock, data).status_code, 400, data)
        self.assertEqual(self.client.get(save_stock).status_code, 405)
        self.assertFalse(ItemClosingStock.objects.exists())
        self.client.post(save_stock, {'item': 'A1', 'stock': '7'})
        self.assertEqual(ItemClosingStock.objects.get().updated_by, self.admin)

    def costs(self, a='2', b='2'):
        """Purchase cost of A1 / B1 (C1 has none). 2 = their selling price, so the figures are easy to follow."""
        Items.objects.filter(item_code='A1').update(item_cost=float(a))
        Items.objects.filter(item_code='B1').update(item_cost=float(b))

    def percent(self, pct, *brands, client=None):
        return (client or self.client).post(reverse('item_monthly_sales_percent'), {'percent': pct, 'brand': list(brands)})

    def prices(self, **params):
        return {r['item_code']: r for r in self.client.get(PAGE, {'view': '2027', **params}).context['rows']}

    def test_percent_on_the_price_of_selected_brands(self):
        from pypdf import PdfReader
        self.sale_2025()
        self.costs()
        average = reverse('item_average_sales')
        page = lambda: re.sub(rb'csrfmiddlewaretoken" value="[^"]+', b'', self.client.get(average).content)
        before = page()
        self.assertEqual(self.percent('5', 'ACME').json(), {'ok': True, 'items': 1, 'skipped': 1, 'percent': '5'})   # C1 has no cost
        rows = self.prices()
        self.assertEqual((rows['A1']['budget_price'], rows['B1']['budget_price']), (D('2.10'), D('2.00')))   # B1: ZED
        self.assertIsNone(rows['C1']['budget_price'])                      # no cost and never sold: nothing
        self.assertEqual(rows['A1']['sales_total'], D('189.00'))           # 90 x 2.10
        self.assertEqual(rows['A1']['price_default'], D('2.10'))
        self.assertFalse(rows['A1']['price_edited'])
        html = self.client.get(PAGE, {'view': '2027'}).content.decode()
        self.assertIn('value="2.10"', html)
        self.assertNotIn('5%', html.split('<tbody>')[1])                    # nothing in the table says a % was added
        # nothing else moves: the saved prices, Item Average Sales and the other tabs
        self.assertFalse(ItemAveragePrice.objects.exists())
        self.assertEqual(page(), before)
        self.assertEqual(self.client.get(PAGE, {'view': 'qty'}).status_code, 200)
        # Excel and PDF show the final price only
        ws = self.plan_sheet(col=['budget_price', 'sales_total'])
        self.assertEqual({r[0].value: (r[1].value, r[2].value) for r in ws.iter_rows(min_row=2, max_row=4)},
                         {'A1': (2.1, 189), 'B1': (2, None), 'C1': (None, None)})
        text, _ = self.plan_pdf(col=['budget_price'])
        self.assertIn('2.10', text)
        self.assertNotIn('%', text)
        # applying again replaces it; two brands at once; 0 removes
        self.percent('10', 'ACME')
        self.assertEqual(self.prices()['A1']['budget_price'], D('2.20'))
        self.assertEqual(self.percent('-50', 'ACME', 'ZED').json()['items'], 2)
        rows = self.prices()
        self.assertEqual((rows['A1']['budget_price'], rows['B1']['budget_price']), (D('1.00'), D('1.00')))
        self.assertEqual(ItemPlanPercent.objects.count(), 2)
        self.percent('0', 'ZED')                       # 0%: the price is the cost
        self.assertEqual((self.prices()['B1']['budget_price'], ItemPlanPercent.objects.count()), (D('2.00'), 2))
        self.act('ACME', 'ZED', action='reset')
        self.assertFalse(ItemPlanPercent.objects.exists())

    def act(self, *brands, **data):
        return self.client.post(reverse('item_monthly_sales_percent'), {'brand': list(brands), **data})

    def a1(self):
        return self.prices()['A1']['budget_price']

    def panel(self, *brands):
        return self.client.get(PAGE, {'view': '2027', 'brand': list(brands)}).context['pct_status']

    def test_percent_from_the_original_or_the_current_price(self):
        self.sale_2025()                                                     # A1 original 2.00
        self.costs()
        self.act('ACME', percent='10')
        self.assertEqual(self.a1(), D('2.20'))
        self.act('ACME', percent='-5', mode='current')
        self.assertEqual(self.a1(), D('2.09'))                               # 5% below what was shown
        self.act('ACME', percent='-5', mode='current')
        self.assertEqual(self.a1(), D('1.99'))                               # again: 1.9855
        self.act('ACME', percent='-5', mode='cost')
        self.assertEqual(self.a1(), D('1.90'))                               # 5% below the cost
        before = ItemPlanPercentLog.objects.count()
        self.act('ACME', percent='0', mode='current')                        # changes nothing
        self.assertEqual((self.a1(), ItemPlanPercentLog.objects.count()), (D('1.90'), before))
        self.act('ACME', percent='400')
        resp = self.act('ACME', percent='50', mode='current')                # would be +650%
        self.assertEqual(resp.status_code, 400)
        self.assertIn('Nothing was changed', resp.json()['error'])
        self.assertEqual(self.a1(), D('10.00'))
        self.assertEqual(self.act('ACME', percent='5', mode='x').status_code, 400)

    def test_undo_and_reset(self):
        self.sale_2025()
        self.costs()
        self.assertEqual(self.panel('ACME'), {'current': 'none', 'last': '', 'any': False, 'undo': ''})
        self.assertEqual(self.act('ACME', action='undo').status_code, 400)    # nothing to undo
        self.act('ACME', percent='10')
        self.act('ACME', percent='7')
        status = self.panel('ACME')
        self.assertEqual((status['current'], status['undo']), ('Purchase Cost 2027 + 7%', '+7% from purchase cost'))
        self.assertIn('boss, +7% from purchase cost', status['last'])
        self.act('ACME', action='undo')
        self.assertEqual((self.a1(), self.panel('ACME')['current']), (D('2.20'), 'Purchase Cost 2027 + 10%'))
        self.act('ACME', action='undo')
        self.assertEqual((self.a1(), ItemPlanPercent.objects.count()), (D('2.00'), 0))
        self.assertEqual(self.act('ACME', action='undo').status_code, 400)
        # reset, and undo of a reset
        self.act('ACME', 'ZED', percent='10')
        self.act('ACME', action='reset')
        self.assertEqual((self.a1(), self.prices()['B1']['budget_price']), (D('2.00'), D('2.20')))    # ZED not touched
        self.assertEqual(self.panel('ACME', 'ZED')['current'], 'mixed (items have different percentages)')
        self.act('ACME', action='undo')
        self.assertEqual(self.a1(), D('2.20'))
        # undo only touches the selected brands, even when the change covered more
        self.act('ZED', action='undo')
        self.assertEqual((self.a1(), self.prices()['B1']['budget_price']), (D('2.20'), D('2.00')))

    def test_a_typed_price_is_not_undone_and_hover_shows_the_original(self):
        self.sale_2025()
        self.costs()
        self.act('ACME', 'ZED', percent='10')
        html = self.client.get(PAGE, {'view': '2027'}).content.decode()
        self.assertIn('title="Original: 2.00"', html)
        self.assertIn('value="2.20"', html)
        self.client.post(reverse('item_monthly_sales_price'), {'item': 'A1', 'price': '2.50'})
        self.assertIn('title="Original: 2.50"', self.client.get(PAGE, {'view': '2027'}).content.decode())
        self.act('ACME', 'ZED', action='undo')                               # B1 is undone, the typed A1 is left alone
        self.assertEqual((self.a1(), ItemPlanPercent.objects.count()), (D('2.50'), 0))
        # salesmen see neither the panel nor the percentage history, and cannot undo or reset
        self.act('ACME', percent='10')
        self.client.force_login(self.salesman)
        resp = self.client.get(PAGE, {'view': '2027', 'brand': 'ACME'})
        self.assertIsNone(resp.context['pct_status'])
        self.assertNotContains(resp, 'Currently applied')
        for action in ('undo', 'reset'):
            self.assertEqual(self.act('ACME', action=action).status_code, 403)

    def test_price_is_purchase_cost_plus_percentage(self):
        self.sale_2025()                                                  # A1 sells at 2.00
        self.costs(a='10', b='20.50')
        self.percent('25', 'ACME')
        a = self.prices()['A1']
        self.assertEqual((a['budget_price'], a['sales_total'], a['price_edited'], a['price_month']),
                         (D('12.50'), D('1125.00'), False, ''))           # 10 + 25%, not 2.00 + 25%
        self.percent('2.5', 'ZED')
        self.assertEqual(self.prices()['B1']['budget_price'], D('21.01'))  # 20.5125, half up
        # the typed Purchase Cost 2027 of Item Average Sales is the cost used; a later change of it follows
        self.client.post(reverse('item_average_sales_cost'), {'item': 'A1', 'cost': '8'})
        self.assertEqual(self.prices()['A1']['budget_price'], D('10.00'))
        self.assertEqual(ItemPlanPercent.objects.get(item_code='A1').basis, 'cost')
        # a typed selling price is replaced on this tab by an Apply from cost, and stays saved for the other page
        save_price = reverse('item_monthly_sales_price')
        self.client.post(save_price, {'item': 'A1', 'price': '30'})
        self.assertEqual(self.prices()['A1']['budget_price'], D('30.00'))
        self.percent('50', 'ACME')
        self.assertEqual(self.prices()['A1']['budget_price'], D('12.00'))
        self.assertEqual(ItemAveragePrice.objects.get(item_code='A1').price, D('30.00'))
        self.act('ACME', action='reset')
        self.assertEqual(self.prices()['A1']['budget_price'], D('30.00'))
        # no item of the brand has a cost: refused; a cost removed later falls back to the selling price
        Items.objects.filter(item_code='B1').update(item_cost=0)
        resp = self.percent('5', 'ZED')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('purchase cost', resp.json()['error'])
        self.assertEqual(self.prices()['B1']['budget_price'], D('2.00'))

    def test_a_percentage_saved_on_the_selling_price_keeps_working(self):
        self.sale_2025()
        self.costs(a='10')
        ItemPlanPercent.objects.create(item_code='A1', year=2027, percent=D('10'))      # saved before the cost formula
        self.assertEqual(self.a1(), D('2.20'))
        self.assertEqual(self.panel('ACME')['current'], 'mixed (items have different percentages)')   # C1 has none
        self.act('ACME', percent='-5', mode='current')
        self.assertEqual(self.a1(), D('2.09'))
        self.percent('10', 'ACME')
        self.assertEqual(self.a1(), D('11.00'))
        self.act('ACME', action='undo')                                   # back to the selling price kind
        self.assertEqual((self.a1(), ItemPlanPercent.objects.get(item_code='A1').basis), (D('2.09'), 'price'))

    def test_a_typed_price_cleared_returns_to_the_last_month_average(self):
        save_price = reverse('item_monthly_sales_price')
        self.sale_2025()
        self.costs(a='10')
        self.percent('10', 'ACME')
        html = self.client.get(PAGE, {'view': '2027'}).content.decode()
        self.assertIn('data-default="11.00" data-plain="2.00"', html)
        self.client.post(save_price, {'item': 'A1', 'price': '30'})
        self.assertEqual(self.client.post(save_price, {'item': 'A1', 'price': ''}).json(), {'ok': True, 'price': None})
        self.assertEqual(self.a1(), D('2.00'))

    def test_percent_panel_is_for_admins_and_validated(self):
        self.sale_2025()
        self.costs()
        resp = self.client.get(PAGE, {'view': '2027'})
        self.assertContains(resp, 'id="pct-panel"')
        self.assertContains(resp, 'id="pct-input" type="text" inputmode="decimal" maxlength="8" placeholder="e.g. 5" autocomplete="off" disabled')
        self.assertNotContains(self.client.get(PAGE, {'view': '2027', 'brand': 'ACME'}), 'autocomplete="off" disabled')
        self.assertContains(resp, 'id="pct-modal"')                           # the page's own dialog ...
        self.assertNotContains(resp, 'window.confirm')                        # ... not the browser pop-up
        for tab in ('amount', 'price', 'qty'):
            self.assertNotContains(self.client.get(PAGE, {'view': tab}), 'id="pct-panel"')
        for user in (self.salesman, self.root):
            self.client.force_login(user)
            self.assertEqual(self.percent('5', 'ACME').status_code, 403, user.username)
            if user is self.root:
                self.assertNotContains(self.client.get(PAGE, {'view': '2027'}), 'id="pct-panel"')
            self.assertEqual(self.client.post(reverse('item_monthly_sales_price'), {'item': 'A1', 'price': '1'}).status_code, 403)
        self.client.force_login(self.admin)
        for pct, brands in (('', ['ACME']), ('abc', ['ACME']), ('5', []), ('5', ['']), ('1.234', ['ACME']), ('501', ['ACME']),
                            ('-91', ['ACME']), ('nan', ['ACME']), ('5', ['NOSUCH'])):
            self.assertEqual(self.percent(pct, *brands).status_code, 400, (pct, brands))
        self.assertEqual(self.client.get(reverse('item_monthly_sales_percent')).status_code, 405)
        self.assertFalse(ItemPlanPercent.objects.exists())
        self.assertEqual(self.percent('-90', 'ACME').status_code, 200)
        self.assertEqual(self.percent('500', 'ACME').status_code, 200)

    def test_last_month_avg_selling_price_on_the_2027_tab(self):
        from pypdf import PdfReader
        save_price = reverse('item_average_sales_price')
        self.sale_2025()
        resp = self.client.get(PAGE, {'view': '2027'})
        rows = {r['item_code']: r for r in resp.context['rows']}
        self.assertEqual((rows['A1']['budget_price'], rows['A1']['price_month'], rows['A1']['price_edited']),
                         (D('2.00'), 'Apr', False))                                  # I3: the last 2026 sale
        self.assertEqual((rows['B1']['budget_price'], rows['B1']['price_month']), (D('2.00'), 'May'))
        self.assertIsNone(rows['C1']['budget_price'])                                # never sold
        html = resp.content.decode()
        self.assertEqual(html.count('data-field="price"'), 3)                        # an admin can type a price
        self.assertIn('>Last Month<br>Avg Selling<br>Price</th>', html)
        for view in ('qty', 'amount', 'price'):
            other = self.client.get(PAGE, {'view': view}).content.decode()
            self.assertNotIn('Last Month<br>Avg Selling<br>Price', other, view)
            self.assertNotIn('data-field="price"', other, view)
        # typed on this page = the Avg Selling Price 2027 of Item Average Sales, both ways
        self.assertEqual(self.client.post(save_price, {'item': 'A1', 'price': '20.5'}).json(),
                         {'ok': True, 'price': '20.50'})
        a = {r['item_code']: r for r in self.client.get(PAGE, {'view': '2027'}).context['rows']}['A1']
        self.assertEqual((a['budget_price'], a['price_default'], a['price_edited']), (D('20.50'), D('2.00'), True))
        average = {r['item_code']: r for r in self.client.get(reverse('item_average_sales')).context['rows']}
        self.assertEqual(average['A1']['budget_price'], D('20.50'))
        ws = load_workbook(io.BytesIO(self.client.get(PAGE, {'view': '2027', 'export': 'xlsx'}).content)).worksheets[0]
        by_code = {r[0].value: r for r in ws.iter_rows(min_row=2)}
        self.assertEqual(by_code['A1'][18].value, 20.5)
        self.assertIn('(edited)', by_code['A1'][18].number_format)
        self.assertIn('(May)', by_code['B1'][18].number_format)
        pdf = PdfReader(io.BytesIO(self.client.get(PAGE, {'view': '2027', 'export': 'pdf'}).content))
        text = ' '.join(' '.join(p.extract_text() for p in pdf.pages).split())
        self.assertIn('Last Month Avg Selling Price', text)
        self.assertIn('20.50 (edited)', text)
        # chosen on its own, and for a user who may not edit: the figure is shown, but with no box to change it
        self.assertEqual([c.value for c in self.plan_sheet(col=['budget_price'])[1]], ['Item Code', 'Last Month Avg Selling Price'])
        self.client.force_login(self.root)
        html = self.client.get(PAGE, {'view': '2027'}).content.decode()
        self.assertNotIn('data-field="price"', html)
        self.assertIn('20.50<span class="budget-status">edited</span>', html)
        self.assertEqual(self.client.post(save_price, {'item': 'A1', 'price': '1'}).status_code, 403)
        self.client.force_login(self.admin)
        self.client.post(save_price, {'item': 'A1', 'price': ''})                    # back to the last month avg
        a = {r['item_code']: r for r in self.client.get(PAGE, {'view': '2027'}).context['rows']}['A1']
        self.assertEqual((a['budget_price'], a['price_edited']), (D('2.00'), False))

    def test_pdf_without_brand_lists_only_items_with_sales_or_budget(self):
        text = self.pdf_text()
        self.assertIn('A1', text)
        self.assertNotIn('C1', text)
        self.assertIn('C1', self.pdf_text(brand='ACME'))
        self.save('C1', '4321')
        text = self.pdf_text()
        self.assertIn('C1', text)
        self.assertIn('4,321', text)

    # ---- Sales Amount / Average Unit Selling Price budgets

    LABEL = {'amount': 'Proposed Budget Sales Amount 2027',
             'price': 'Proposed Budget Average Unit Selling Price 2027',
             'qty': 'Proposed Budget Qty 2027'}

    def post(self, item, **value):
        return self.client.post(SAVE, {'item': item, **value})

    def budgets(self, view):
        resp = self.client.get(PAGE, {'view': view, 'year': 2026})
        return {r['item_code']: r['budget'] for r in resp.context['rows']}

    def test_each_tab_has_only_its_own_budget(self):
        self.post('A1', qty='7')
        self.post('A1', amount='1,200')
        self.post('A1', unit_price='2.5')
        self.assertEqual(ItemBudget.objects.count(), 1)
        for view, expected in (('qty', 7), ('amount', 1200), ('price', D('2.50'))):
            self.assertEqual(self.budgets(view)['A1'], expected, view)
            html = self.client.get(PAGE, {'view': view, 'year': 2026}).content.decode()
            for other, label in self.LABEL.items():
                self.assertEqual(label in html, other == view, (view, label))

    def test_clearing_one_budget_keeps_the_others(self):
        self.post('A1', qty='7')
        self.post('A1', amount='1200')
        self.post('A1', unit_price='2.50')
        self.assertEqual(self.post('A1', qty='').json(), {'ok': True, 'qty': None})
        budget = ItemBudget.objects.get()
        self.assertEqual((budget.qty, budget.amount, budget.unit_price), (None, 1200, D('2.50')))
        self.assertIsNone(self.budgets('qty')['A1'])
        self.post('A1', amount='')
        self.assertEqual(ItemBudget.objects.get().unit_price, D('2.50'))
        self.post('A1', unit_price='')
        self.assertFalse(ItemBudget.objects.exists())      # nothing left

    def test_amount_and_price_values(self):
        self.assertEqual(self.post('A1', unit_price='1,234.5').json(), {'ok': True, 'unit_price': '1234.50'})
        self.assertEqual(self.post('A1', amount='999999999999').status_code, 200)
        for bad in ({'amount': '10.5'}, {'amount': '-1'}, {'amount': '1000000000000'}, {'unit_price': '1.234'},
                    {'unit_price': '2,5'}, {'unit_price': '-2'}, {'unit_price': 'NaN'}, {'unit_price': '1000000000'},
                    {'qty': '1', 'amount': '1'}, {'other': '1'}):
            self.assertEqual(self.post('A1', **bad).status_code, 400, bad)
        budget = ItemBudget.objects.get()
        self.assertEqual((budget.qty, budget.amount, budget.unit_price), (None, 999999999999, D('1234.50')))

    def test_salesman_sees_but_cannot_change_amount_and_price(self):
        self.scoped_user()
        self.post('A1', amount='1200')
        self.post('A1', unit_price='2.50')
        self.client.force_login(self.salesman)
        for field in ('amount', 'unit_price'):
            self.assertEqual(self.post('A1', **{field: '9'}).status_code, 403, field)
        for view, shown in (('amount', '1,200'), ('price', '2.50')):
            html = self.client.get(PAGE, {'view': view, 'year': 2026}).content.decode()
            self.assertIn(shown, html)
            self.assertNotIn('class="budget-input"', html)
            self.assertNotIn(SAVE, html)

    def test_amount_and_price_tabs_still_list_only_sold_items(self):
        self.post('C1', amount='40')
        self.post('C1', unit_price='4')
        for view in ('amount', 'price'):
            self.assertEqual(set(self.budgets(view)), {'A1', 'B1'}, view)
        self.assertNotIn('C1', self.pdf_text())     # an amount / price budget is not a quantity budget

    def test_amount_and_price_excel_and_pdf_end_with_their_budget(self):
        from pypdf import PdfReader
        self.post('A1', amount='1234567')
        self.post('A1', unit_price='7.25')
        for view, column, value, shown in (('amount', 16, 1234567, '1,234,567'), ('price', 18, 7.25, '7.25')):
            params = {'view': view, 'year': 2026}
            resp = self.client.get(PAGE, {**params, 'export': 'xlsx'})
            sheet = list(load_workbook(io.BytesIO(resp.content)).worksheets[0].iter_rows(values_only=True))
            self.assertEqual((len(sheet[0]), sheet[0][column]), (column + 1, self.LABEL[view]))
            by_code = {r[0]: r for r in sheet[1:]}
            self.assertEqual((by_code['A1'][column], by_code['B1'][column]), (value, None))
            resp = self.client.get(PAGE, {**params, 'export': 'pdf'})
            text = ' '.join(' '.join(p.extract_text() for p in PdfReader(io.BytesIO(resp.content)).pages).split())
            self.assertIn(self.LABEL[view], text)
            self.assertIn(shown, text)

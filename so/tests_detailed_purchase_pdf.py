from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db.models import Sum
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from reportlab import rl_config

from .detailed_purchase_analysis_views import live_lines, live_orders
from .detailed_purchase_analysis_services import map_api_creditmemo, map_api_purchaseorder, save_detailed_purchaseorders
from .models import DetailedPurchaseCancelledInvoice, Items


def api_po(number, supplier, item, total, day='2026-03-05', status='bost_Close'):
    return {
        'DocNum': number, 'DocDate': day, 'CardCode': supplier, 'CardName': f'Supplier {supplier}',
        'DocumentStatus': status, 'Cancelled': 'tNO',
        'DocumentLines': [{'LineNum': 0, 'ItemCode': item, 'Quantity': 1, 'Price': total, 'LineTotal': total}],
    }


class DetailedPurchaseListFilterTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user('boss', password='x', is_staff=True))
        Items.objects.create(item_code='A1', item_description='a', item_firm='BrandX')
        Items.objects.create(item_code='B1', item_description='b', item_firm='BrandY')
        save_detailed_purchaseorders([map_api_purchaseorder(o) for o in (
            api_po(1, 'V1', 'A1', 100),
            api_po(2, 'V2', 'A1', 40, status='bost_Open'),
            api_po(3, 'V1', 'B1', 7, day='2026-04-01'),
            api_po(4, 'V1', 'NOPE', 3),
            api_po(5, 'V1', 'A1', 500, day='2025-01-10'),
        )])

    def page(self, **params):
        response = self.client.get(reverse('detailed_purchase_analysis_list'), params)
        self.assertEqual(response.status_code, 200)
        return response.context

    def total(self, **params):
        return self.page(**params)['totals']['row_total']

    def test_filters(self):
        self.assertEqual(self.total(), 150)                      # default year 2026
        self.assertEqual(self.total(year='all'), 650)
        self.assertEqual(self.total(year='2025'), 500)
        self.assertEqual(self.total(month=['4']), 7)
        self.assertEqual(self.total(status='O'), 40)
        self.assertEqual(self.total(q='V2'), 40)
        self.assertEqual(self.total(brand=['BrandX']), 140)
        self.assertEqual(self.total(brand=['__none__']), 3)
        self.assertEqual(self.total(start='2026-04-01', end='2026-04-30'), 7)

    def test_cancelled_pos_left_out(self):
        DetailedPurchaseCancelledInvoice.objects.create(po_number='1')  # closed PO of 100, BrandX
        self.assertEqual(self.total(), 50)
        self.assertEqual(self.total(status='C'), 10)
        context = self.page(brand=['BrandX'])
        self.assertEqual((context['po_count'], context['brand_summaries'][0]['value']), (1, 40))
        self.assertEqual(context['rank_rows'][0]['cells'][0]['doc_list'], ['2'])
        lines = self.page(view='lines')
        self.assertEqual(sorted(i.purchaseorder.po_number for i in lines['page_obj']), ['2', '3', '4'])
        self.assertIn('Row Total: 50.00', self.pdf_text(view='lines'))

    def test_cancelled_pos_hidden_on_every_page(self):
        DetailedPurchaseCancelledInvoice.objects.create(po_number='5')  # the only 2025 PO
        detail = 'detailed_purchase_analysis_detail'
        self.assertEqual(self.client.get(reverse(detail, args=['5'])).status_code, 404)
        self.assertEqual(self.client.get(reverse(detail, args=['1'])).status_code, 200)
        DetailedPurchaseCancelledInvoice.objects.create(po_number='1')  # 100 of A1
        cost = self.client.get(reverse('detailed_purchase_monthly_cost'), {'year': 2026, 'q': 'A1'})
        self.assertEqual(cost.context['rows'][0]['year_qty'], 1)
        report = self.client.get(reverse('purchase_import_local'), {'year': 2026})
        self.assertEqual({r['key']: r['total'] for r in report.context['summary']}['all'], 50)

    def test_brand_view(self):
        context = self.page(brand=['BrandX', 'BrandY'])
        self.assertEqual([s['value'] for s in context['brand_summaries']], [140, 7])
        self.assertEqual(len(context['rank_rows']), 1)
        self.assertEqual(context['rank_rows'][0]['cells'][0]['doc_list'], ['2', '1'])

    def test_brand_total_column(self):
        line = {'Quantity': 1, 'Price': 10, 'LineTotal': 10}
        save_detailed_purchaseorders([map_api_purchaseorder({  # one invoice holding both brands
            'DocNum': 6, 'DocDate': '2026-05-01', 'DocumentStatus': 'bost_Open',
            'DocumentLines': [{**line, 'LineNum': 0, 'ItemCode': 'A1'}, {**line, 'LineNum': 1, 'ItemCode': 'B1'}],
        })])
        total, x, y = self.page(brand=['BrandX', 'BrandY'])['summary_columns']
        self.assertEqual((x['po_count'], y['po_count'], total['po_count']), (3, 2, 4))
        self.assertEqual((total['open_po'], total['closed_po'], total['item_count']), (2, 2, 2))
        self.assertEqual((total['qty'], total['value'], total['share']), (5, 167, 100))
        self.assertEqual(total['value'], x['value'] + y['value'])
        # only the selected brands are totalled
        self.assertEqual(self.page(brand=['BrandY'])['summary_columns'][0]['value'], 17)
        self.assertIn('167.00', self.pdf_text(brand=['BrandX', 'BrandY']))

    def test_invoice_discount_is_shared_over_the_lines(self):
        line = {'Quantity': 10, 'Price': 265, 'LineTotal': 2650}
        save_detailed_purchaseorders([map_api_purchaseorder({  # 1% off the whole invoice
            'DocNum': 8, 'DocDate': '2026-06-18', 'DocumentStatus': 'bost_Close', 'TotalDiscount': 53,
            'DocumentLines': [{**line, 'LineNum': 0, 'ItemCode': 'A1'}, {**line, 'LineNum': 1, 'ItemCode': None}],
        })])
        month = {'year': 2026, 'month': ['6']}
        self.assertEqual(self.total(**month), Decimal('2623.50'))  # the service line keeps its own share
        context = self.page(brand=['BrandX'], **month)
        self.assertEqual(context['summary_columns'][0]['value'], Decimal('2623.50'))
        self.assertEqual(context['rank_rows'][0]['cells'][0]['value'], Decimal('2623.50'))
        self.assertContains(self.client.get(reverse('detailed_purchase_analysis_list'), {'view': 'lines', **month}), '262.35')
        self.assertIn('2,623.50', self.pdf_text(view='lines', **month))
        cost = self.client.get(reverse('detailed_purchase_monthly_cost'), {'year': 2026, 'q': 'A1'})
        self.assertEqual(cost.context['rows'][0]['months'][5]['last'], Decimal('262.35'))
        report = self.client.get(reverse('purchase_import_local'), {'year': 2026})
        june = {r['key']: r['months'][5] for r in report.context['summary']}['all']
        self.assertEqual(june, Decimal('2623.50'))
        self.assertContains(self.client.get(reverse('detailed_purchase_analysis_detail', args=['8'])), '-53.00')

    def export(self, **params):
        return self.client.get(reverse('detailed_purchase_analysis_export_pdf'), params)

    def pdf_text(self, **params):
        """Export with compression off so the text can be checked."""
        with patch.object(rl_config, 'pageCompression', 0):
            response = self.export(**params)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertTrue(response.content.startswith(b'%PDF'))
        return response.content.decode('latin-1')

    def test_export_button(self):
        url = reverse('detailed_purchase_analysis_export_pdf')
        list_url = reverse('detailed_purchase_analysis_list')
        self.assertContains(self.client.get(list_url, {'view': 'lines'}), url)
        self.assertContains(self.client.get(list_url, {'brand': 'BrandX'}), url)
        self.assertNotContains(self.client.get(list_url), url)

    def test_export_lines(self):
        text = self.pdf_text(view='lines', page_size=10)
        for expected in ('Supplier V1', 'Row Total: 150.00', 'BrandY'):
            self.assertIn(expected, text)
        self.assertNotIn('500.00', text)  # 2025 is outside the default year
        self.pdf_text(view='lines', q='nothing matches')

    def test_export_brand_comparison(self):
        text = self.pdf_text(brand=['BrandX', 'BrandY', '__none__', 'Absent & <Co>'])
        for expected in ('Brand comparison', 'BrandX', 'BrandY', 'Total Value', '140.00'):
            self.assertIn(expected, text)
        self.assertEqual(self.export().status_code, 400)  # no brand selected

    def test_export_hides_prices(self):
        self.client.force_login(User.objects.create_user('staffless', password='x'))
        for params in ({'view': 'lines'}, {'brand': ['BrandX']}):
            text = self.pdf_text(**params)
            for hidden in ('140.00', '100.00', 'Total Value', 'Row Total', 'Price'):
                self.assertNotIn(hidden, text)

    def test_export_limit_and_login(self):
        with patch('so.detailed_purchase_analysis_views.PDF_MAX_LINES', 1):
            self.assertEqual(self.export(view='lines').status_code, 400)
        self.client.logout()
        self.assertEqual(self.export(view='lines').status_code, 302)


class ApInvoiceMappingTests(TestCase):
    """Cancelled invoices and their cancellation documents must never be counted."""

    def test_cancelled_and_cancellation_documents_are_hidden(self):
        base = {'DocDate': '2026-03-01', 'DocumentStatus': 'bost_Close', 'DocumentLines': [
            {'LineNum': 0, 'ItemCode': 'A1', 'Quantity': 1, 'Price': 10, 'LineTotal': 10}]}
        save_detailed_purchaseorders([map_api_purchaseorder({**base, **extra}) for extra in (
            {'DocNum': 1, 'Cancelled': 'tNO', 'CancelStatus': 'csNo'},
            {'DocNum': 2, 'Cancelled': 'tYES', 'CancelStatus': 'csYes'},
            {'DocNum': 3, 'Cancelled': 'tNO', 'CancelStatus': 'csCancellation'},
        )])
        self.assertEqual(list(live_orders().values_list('po_number', flat=True)), ['1'])
        self.assertEqual(live_lines().count(), 1)

    def test_service_charge_lines_are_left_out(self):
        save_detailed_purchaseorders([map_api_purchaseorder({'DocNum': 9, 'DocDate': '2026-03-01', 'DocumentLines': [
            {'LineNum': 0, 'ItemCode': None, 'ItemDescription': 'Custom Duty', 'LineTotal': 500}]})])
        self.assertEqual(live_lines().count(), 0)

    def test_credit_memo_is_netted_but_not_counted_as_an_invoice(self):
        doc = {'DocNum': 7, 'DocDate': '2026-03-01', 'DocumentStatus': 'bost_Open', 'DocumentLines': [
            {'LineNum': 0, 'ItemCode': 'A1', 'Quantity': 10, 'Price': 5, 'LineTotal': 50,
             'RemainingOpenQuantity': 10, 'LineStatus': 'bost_Open'}]}
        memo = {**doc, 'DocumentLines': [{**doc['DocumentLines'][0], 'Quantity': 2, 'LineTotal': 10}]}
        # same DocNum on both: the credit memo must not overwrite the invoice
        save_detailed_purchaseorders([map_api_purchaseorder(doc), map_api_creditmemo(memo)])
        totals = live_lines().aggregate(q=Sum('quantity'), v=Sum('row_total'), p=Sum('pending_amount'))
        self.assertEqual((totals['q'], totals['v'], totals['p']), (8, 40, 50))

        user = User.objects.create_superuser('cn', 'cn@example.com', 'x')
        self.client.force_login(user)
        page = self.client.get(reverse('detailed_purchase_analysis_list'), {'year': 2026, 'view': 'lines'})
        self.assertEqual(page.context['po_count'], 1)
        self.assertContains(page, 'CN-7')
        self.assertContains(self.client.get(reverse('detailed_purchase_analysis_detail', args=['CN-7'])), 'Credit Memo CN-7')

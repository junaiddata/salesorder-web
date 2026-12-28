from datetime import date
from decimal import Decimal
from io import BytesIO

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from .detailed_purchase_analysis_views import NO_BRAND_LABEL
from .detailed_purchase_analysis_services import map_api_purchaseorder, save_detailed_purchaseorders
from .models import DetailedPurchaseCancelledInvoice, ImportBrandSupplier, Items


def api_po(number, supplier, item, total, day='2026-03-05', status='bost_Close', cancelled='tNO'):
    return {
        'DocNum': number, 'DocDate': day, 'CardCode': supplier, 'CardName': f'Supplier {supplier}',
        'DocumentStatus': status, 'Cancelled': cancelled,
        'DocumentLines': [{'LineNum': 0, 'ItemCode': item, 'Quantity': 1, 'Price': total, 'LineTotal': total}],
    }


class ImportLocalPurchaseTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user('boss', password='x', is_staff=True)
        self.client.force_login(self.admin)
        Items.objects.create(item_code='A1', item_description='a', item_firm='BrandX')
        Items.objects.create(item_code='B1', item_description='b', item_firm='BrandY')
        self.save(
            api_po(1, 'V1', 'A1', 100),                          # pair saved below -> Import
            api_po(2, 'V2', 'A1', 40, status='bost_Open'),       # same brand, other supplier -> Local
            api_po(3, 'V1', 'B1', 7, day='2026-04-01'),          # same supplier, other brand -> Local
            api_po(4, 'V1', 'A1', 999, cancelled='tYES'),        # cancelled -> not counted
            api_po(5, 'V1', 'NOPE', 3),                          # no brand -> Local
        )

    def save(self, *orders):
        save_detailed_purchaseorders([map_api_purchaseorder(o) for o in orders])

    def report(self, **params):
        response = self.client.get(reverse('purchase_import_local'), {'year': 2026, **params})
        self.assertEqual(response.status_code, 200)
        return response, {r['key']: r for r in response.context['summary']}

    def test_totals_by_brand_and_supplier_pair(self):
        ImportBrandSupplier.objects.create(brand='BrandX', supplier_code='V1')
        response, rows = self.report()
        self.assertEqual(rows['import']['months'][2], Decimal('100'))
        self.assertEqual(rows['local']['months'][2], Decimal('43'))
        self.assertEqual(rows['local']['months'][3], Decimal('7'))
        self.assertEqual(rows['all']['total'], Decimal('150'))
        self.assertEqual(response.context['no_brand']['total'], Decimal('3'))

    def test_status_filter(self):
        self.assertEqual(self.report(status='O')[1]['all']['total'], Decimal('40'))
        self.assertEqual(self.report(status='C')[1]['all']['total'], Decimal('110'))

    def test_cancel_flag_follows_sap_and_old_scripts_keep_it(self):
        old = map_api_purchaseorder(api_po(4, 'V1', 'A1', 999))
        del old['cancelled']
        save_detailed_purchaseorders([old])
        self.assertTrue(DetailedPurchaseCancelledInvoice.objects.filter(po_number='4').exists())
        self.save(api_po(4, 'V1', 'A1', 999))
        self.assertFalse(DetailedPurchaseCancelledInvoice.objects.exists())

    def test_settings_save_edit_remove(self):
        url = reverse('purchase_import_settings')
        page = self.client.get(url, {'brand': 'BrandX'})
        self.assertEqual([s['code'] for s in page.context['suppliers']], ['V1', 'V2'])
        self.client.post(url, {'brand': 'BrandX', 'supplier': ['V1', 'V2', 'UNKNOWN']})
        self.assertEqual(sorted(ImportBrandSupplier.objects.values_list('supplier_code', flat=True)), ['V1', 'V2'])
        self.client.post(url, {'brand': 'BrandX', 'supplier': ['V2']})
        self.assertEqual(list(ImportBrandSupplier.objects.values_list('supplier_code', flat=True)), ['V2'])
        self.client.post(url, {'brand': 'BrandX', 'action': 'remove'})
        self.assertFalse(ImportBrandSupplier.objects.exists())

    def test_only_price_users(self):
        self.client.force_login(User.objects.create_user('staffless', password='x'))
        self.assertEqual(self.client.get(reverse('purchase_import_settings')).status_code, 403)
        self.assertEqual(self.client.post(reverse('purchase_import_settings'), {'brand': 'BrandX', 'supplier': 'V1'}).status_code, 403)
        for params in ({}, {'export': 'xlsx'}):
            response = self.client.get(reverse('purchase_import_local'), params)
            self.assertContains(response, 'do not have permission')
            self.assertNotContains(response, '999')

    def test_excel_and_existing_page(self):
        response = self.client.get(reverse('purchase_import_local'), {'year': 2026, 'export': 'xlsx'})
        self.assertIn('spreadsheetml', response['Content-Type'])
        page = self.client.get(reverse('detailed_purchase_monthly_cost'), {'year': 2026})
        self.assertContains(page, reverse('purchase_import_local'))

    def popup(self, export, popup, month, **params):
        return self.client.get(reverse('purchase_import_local'),
                               {'year': 2026, 'export': export, 'popup': popup, 'month': month, **params})

    def sheet(self, response):
        self.assertIn('spreadsheetml', response['Content-Type'])
        return [list(r) for r in load_workbook(BytesIO(response.content)).active.values]

    def test_popup_excel_matches_popup_rows(self):
        ImportBrandSupplier.objects.create(brand='BrandX', supplier_code='V1')
        rows = self.sheet(self.popup('xlsx', 'local', 'total'))
        self.assertEqual(rows[:4], [
            ['Supplier', 'Brand', 'Type', 'Value'],
            ['Supplier V2', 'BrandX', 'Local', 40],
            ['Supplier V1', f'BrandY, {NO_BRAND_LABEL}', 'Local', 10],
            ['Total', None, None, 50],
        ])
        # one month, and the filters applied on the page
        self.assertEqual(self.sheet(self.popup('xlsx', 'all', '3'))[1:3],
                         [['Supplier V1', 'BrandY', 'Local', 7], ['Total', None, None, 7]])
        self.assertEqual(self.sheet(self.popup('xlsx', 'all', 'total', status='O'))[2], ['Total', None, None, 40])

    def test_popup_pdf_with_long_brand_list(self):
        for i in range(400):
            Items.objects.create(item_code=f'M{i}', item_description='m', item_firm=f'Long brand name {i}')
        self.save(*[api_po(100 + i, 'V9', f'M{i}', 1) for i in range(400)])
        response = self.popup('pdf', 'local', 'total')
        self.assertTrue(response.content.startswith(b'%PDF'))
        self.assertIn('Local_Year_total_2026_Purchases', response['Content-Disposition'])

    def test_popup_export_rejects_bad_selection_and_needs_price_permission(self):
        for popup, month in (('nope', 'total'), ('local', '12'), ('local', '')):
            self.assertEqual(self.popup('pdf', popup, month).status_code, 400)
        self.client.force_login(User.objects.create_user('staffless', password='x'))
        self.assertContains(self.popup('xlsx', 'all', 'total'), 'do not have permission')

    def test_saved_list_is_paged(self):
        for i in range(12):
            ImportBrandSupplier.objects.create(brand=f'Brand {i:02d}', supplier_code='V1', supplier_name='Supplier V1')
        url = reverse('purchase_import_settings')
        first = self.client.get(url, {'page_size': 5})
        self.assertEqual(first.context['saved_count'], 12)
        self.assertEqual([b for b, _ in first.context['page_obj']], [f'Brand {i:02d}' for i in range(5)])
        last = self.client.get(url, {'page_size': 5, 'page': 3})
        self.assertEqual(len(last.context['page_obj']), 2)
        # removing keeps the user on the same page, and a page that no longer exists falls back to the last one
        response = self.client.post(url, {'brand': 'Brand 10', 'action': 'remove', 'page': 3, 'page_size': 5})
        self.assertRedirects(response, f'{url}?page=3&page_size=5')
        self.assertEqual(self.client.get(url, {'page_size': 5, 'page': 9}).context['page_obj'].number, 3)

"""Alabama dashboard calendar: document counts say which kind of document, and weekly rows show a from - to range."""
from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase

from alabama.models import AlabamaSalesLine, AlabamaSAPQuotation
from alabama.models import AlabamaCustomer


class DashboardCalendarTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser('root', 'r@x.com', 'x'))
        self.customer = AlabamaCustomer.objects.create(customer_code='C1', customer_name='Cust')

    def line(self, doc_type, number, day, sales=10):
        AlabamaSalesLine.objects.create(document_type=doc_type, document_number=number, posting_date=day,
                                        customer=self.customer, quantity=1, net_sales=sales, gross_profit=1)

    def calendar(self, year, month):
        return self.client.get('/alabama/', {'cal_year': year, 'cal_month': month}).context

    def test_labels_name_the_document_types(self):
        self.line('Invoice', 'I1', date(2025, 12, 1))
        self.line('Invoice', 'I1', date(2025, 12, 1))      # second item line, same invoice
        self.line('Invoice', 'I2', date(2025, 12, 5))
        self.line('Credit Memo', 'M1', date(2025, 12, 5), sales=-4)
        ctx = self.calendar(2025, 12)
        days = {d['day']: d['doc_label'] for d in ctx['month_days'] if not d.get('is_empty_cell')}
        self.assertEqual(days[1], '1 invoice')
        self.assertEqual(days[2], '0 invoices')
        self.assertEqual(days[5], '1 invoice, 1 credit memo')
        self.assertEqual(ctx['weekly_totals'][0]['doc_label'], '2 invoices, 1 credit memo')
        self.assertEqual(ctx['calendar_grid_month_doc_label'], '2 invoices, 1 credit memo')

    def test_week_rows_show_from_and_to(self):
        labels = [w['label'] for w in self.calendar(2025, 12)['weekly_totals']]   # 1 Dec 2025 is a Monday
        self.assertEqual(labels, ['01 Dec – 06 Dec', '08 Dec – 13 Dec', '15 Dec – 20 Dec',
                                  '22 Dec – 27 Dec', '29 Dec – 31 Dec'])

    def test_month_starting_on_sunday_has_no_empty_week(self):
        self.line('Invoice', 'S1', date(2025, 6, 1), sales=50)    # 1 Jun 2025 is a Sunday
        ctx = self.calendar(2025, 6)
        self.assertEqual(ctx['weekly_totals'][0]['label'], '02 Jun – 07 Jun')
        self.assertEqual(ctx['weekly_totals'][0]['sales'], 0)     # Sunday stays out of weekly totals
        self.assertEqual(ctx['calendar_grid_month_sales'], 50)    # but stays in the month total

    def test_ajax_calendar_renders_the_new_text(self):
        self.line('Credit Memo', 'M1', date(2025, 12, 5), sales=-4)
        html = self.client.get('/alabama/', {'cal_year': 2025, 'cal_month': 12, 'ajax': 'calendar'}).content.decode()
        self.assertIn('01 Dec – 06 Dec', html)
        self.assertIn('1 credit memo', html)
        self.assertNotIn('Week of', html)


class CombinedQuotationCalendarTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser('root', 'r@x.com', 'x'))

    def weeks(self, month):
        resp = self.client.get('/alabama/quotations/combined/', {'qcal_year': 2025, 'qcal_month': month})
        return resp.context['combined_weekly_totals']

    def test_week_rows_show_from_and_to(self):
        AlabamaSAPQuotation.objects.create(q_number='Q1', posting_date=date(2025, 12, 5), customer_name='C',
                                           document_total=100)
        weeks = self.weeks(12)
        self.assertEqual([w['label'] for w in weeks], ['01 Dec – 06 Dec', '08 Dec – 13 Dec', '15 Dec – 20 Dec',
                                                       '22 Dec – 27 Dec', '29 Dec – 31 Dec'])
        self.assertEqual((weeks[0]['quotation_count'], weeks[0]['total_value']), (1, 100))

    def test_month_starting_on_sunday_has_no_empty_week(self):
        self.assertEqual(self.weeks(6)[0]['label'], '02 Jun – 07 Jun')    # 1 Jun 2025 is a Sunday

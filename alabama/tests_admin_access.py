"""Alabama admin sees and manages everything in the Alabama section, and gets nothing extra on the Junaid side."""
from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase

from alabama.models import AlabamaSalesLine, AlabamaSalesmanMapping, AlabamaSAPQuotation
from so.models import Quotation, Role
from alabama.models import AlabamaCustomer


def make_user(name, role, company):
    user = User.objects.create_user(name, f'{name}@x.com', 'x')
    Role.objects.update_or_create(user=user, defaults={'role': role, 'company': company})
    return User.objects.get(pk=user.pk)


class AlabamaAdminAccessTests(TestCase):
    def setUp(self):
        self.admin = make_user('alaboss', 'Admin', 'Alabama')
        self.salesman = make_user('alasales', 'Salesman', 'Alabama')
        self.junaid_admin = make_user('junboss', 'Admin', 'Junaid')
        self.customer = AlabamaCustomer.objects.create(customer_code='C1', customer_name='Cust')
        AlabamaSalesLine.objects.create(document_type='Invoice', document_number='I1', posting_date=date(2026, 1, 5),
                                        customer=self.customer, quantity=1, net_sales=100, gross_profit=37,
                                        sales_employee='alasales')
        AlabamaSAPQuotation.objects.create(q_number='Q1', posting_date=date(2026, 1, 5), customer_name='Cust',
                                           salesman_name='alasales', document_total=100)

    def context(self, user, url):
        self.client.force_login(user)
        return self.client.get(url).context

    def test_profit_pages(self):
        for url in ('/alabama/sales-summary/', '/alabama/ar-invoices/', '/alabama/credit-memos/',
                    '/alabama/quotations/Q1/'):
            self.assertTrue(self.context(self.admin, url)['is_admin'], url)
            self.assertFalse(self.context(self.salesman, url)['is_admin'], url)
            self.assertFalse(self.context(self.junaid_admin, url)['is_admin'], url)   # unchanged for Junaid admins

    def test_ar_export_has_gross_profit_only_for_admin(self):
        from io import BytesIO
        from openpyxl import load_workbook
        for user, expected in ((self.admin, True), (self.salesman, False)):
            self.client.force_login(user)
            sheet = load_workbook(BytesIO(self.client.get('/alabama/ar-invoices/export/excel/').content)).active
            self.assertEqual('Gross Profit' in [c.value for c in sheet[1]], expected, user.username)

    def test_salesman_name_matching(self):
        data = {'action': 'add_mapping', 'raw_name': 'A.K', 'normalized_name': 'K'}
        for user in (self.salesman, self.junaid_admin):
            self.client.force_login(user)
            self.client.post('/alabama/settings/', data)
            self.assertFalse(AlabamaSalesmanMapping.objects.filter(raw_name='A.K').exists(), user.username)
        self.assertTrue(self.context(self.admin, '/alabama/settings/')['can_manage_mappings'])
        self.client.post('/alabama/settings/', data)
        mapping = AlabamaSalesmanMapping.objects.get(raw_name='A.K')
        self.client.post('/alabama/settings/', {'action': 'delete_mapping', 'mapping_id': mapping.pk})
        self.assertFalse(AlabamaSalesmanMapping.objects.filter(raw_name='A.K').exists())

    def test_discount_decision_is_limited_to_alabama_quotations(self):
        from so.views_quotation import _can_decide_discount
        alabama, junaid = Quotation(division='ALABAMA'), Quotation(division='JUNAID')
        self.assertTrue(_can_decide_discount(self.admin, alabama))
        self.assertFalse(_can_decide_discount(self.admin, junaid))
        self.assertFalse(_can_decide_discount(self.salesman, alabama))
        self.assertFalse(_can_decide_discount(self.junaid_admin, alabama))
        self.assertTrue(_can_decide_discount(make_user('manager', 'Admin', 'Junaid'), junaid))

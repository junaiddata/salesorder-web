from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from so.models import Role, Salesman, Customer, Quotation
from .models import AlabamaQuotationComment, AlabamaSAPQuotation

User = get_user_model()


class QuotationCommentTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user('alabamaadmin', password='x')
        Role.objects.create(user=self.admin, role='Admin', company='Alabama')
        self.junaid_admin = User.objects.create_user('junaidadmin', password='x')
        Role.objects.create(user=self.junaid_admin, role='Admin', company='Junaid')
        self.sm = User.objects.create_user('kader', password='x')
        Role.objects.create(user=self.sm, role='Salesman', company='Alabama')
        self.other = User.objects.create_user('zzother', password='x')
        Role.objects.create(user=self.other, role='Salesman', company='Alabama')
        self.sap = AlabamaSAPQuotation.objects.create(q_number='Q1', customer_name='C', salesman_name='kader')

    def _post(self, user, text='hello', kind='SAP', ref='Q1'):
        self.client.force_login(user)
        return self.client.post(reverse('alabama:add_quotation_comment', args=[kind, ref]), {'text': text, 'next': '/x/'})

    def test_admin_and_own_salesman_can_comment(self):
        self._post(self.admin, 'a')
        self._post(self.sm, 's')
        roles = list(AlabamaQuotationComment.objects.values_list('author_role', flat=True))
        self.assertEqual(roles, ['Admin', 'Salesman'])

    def test_others_blocked(self):
        self._post(self.other)
        self._post(self.junaid_admin)
        self.assertEqual(AlabamaQuotationComment.objects.count(), 0)

    def test_empty_rejected_and_get_not_allowed(self):
        self._post(self.admin, '   ')
        self.assertEqual(AlabamaQuotationComment.objects.count(), 0)
        self.client.force_login(self.admin)
        r = self.client.get(reverse('alabama:add_quotation_comment', args=['SAP', 'Q1']))
        self.assertEqual(r.status_code, 405)

    def test_sap_detail_shows_panel_only_to_allowed(self):
        self._post(self.admin, 'visible-text')
        self.client.force_login(self.sm)
        self.assertContains(self.client.get(reverse('alabama:quotation_detail', args=['Q1'])), 'visible-text')
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(reverse('alabama:quotation_detail', args=['Q1'])), 'visible-text')

    def test_app_quotation_scope_and_page(self):
        cust = Customer.objects.create(customer_name='Cust', customer_code='C1')
        sal = Salesman.objects.create(salesman_name='kader')
        q = Quotation.objects.create(customer=cust, salesman=sal, division='ALABAMA')
        self._post(self.sm, 'mine', kind='APP', ref=str(q.pk))
        self._post(self.other, 'nope', kind='APP', ref=str(q.pk))
        self.assertEqual(list(AlabamaQuotationComment.objects.values_list('text', flat=True)), ['mine'])
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('view_quotation_details', args=[q.pk])), 'id="alabama-comments"')
        jq = Quotation.objects.create(customer=cust, salesman=sal, division='JUNAID')
        self.assertNotContains(self.client.get(reverse('view_quotation_details', args=[jq.pk])), 'id="alabama-comments"')

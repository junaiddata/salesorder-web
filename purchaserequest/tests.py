from datetime import timedelta
from io import BytesIO

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from so.models import Items, Role

from .models import Branch, Department, PurchaseRequest


class PurchaseRequestTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('sales1', password='x')
        self.other = User.objects.create_user('sales2', password='x')
        self.admin = User.objects.create_user('boss', password='x')
        Role.objects.create(user=self.admin, role='Admin')
        self.item = Items.objects.create(item_code='BM-101', item_description='Basin mixer <chrome>',
                                         item_upvc='629000', item_firm='ACME', total_available_stock=12)
        self.item2 = Items.objects.create(item_code='PV-004', item_description='PVC pipe', item_firm='ACME')
        self.branch = Branch.objects.get(name='Main')
        self.department = Department.objects.get(name='Sales - Sanitary')
        self.needed = (timezone.localdate() + timedelta(days=7)).isoformat()

    def post_form(self, url=None, action='submit', rows=None, **extra):
        rows = rows if rows is not None else [('', self.item.pk, '50')]
        data = {'branch': self.branch.pk, 'department': self.department.pk, 'needed_by': self.needed, 'remarks': '=1+1', 'action': action,
                'line_id': [r[0] for r in rows], 'item_id': [r[1] for r in rows], 'quantity': [r[2] for r in rows]}
        data.update(extra)
        return self.client.post(url or reverse('purchaserequest:new'), data)

    def create(self, action='submit', **kwargs):
        self.client.force_login(self.user)
        response = self.post_form(action=action, **kwargs)
        self.assertEqual(response.status_code, 302)
        return PurchaseRequest.objects.latest('id')

    def decide(self, pr, **data):
        pr.refresh_from_db()
        data.setdefault('version', pr.updated_at.isoformat())
        response = self.client.post(reverse('purchaserequest:decide', args=[pr.pk]), data)
        pr.refresh_from_db()
        return response

    def test_login_required(self):
        response = self.client.get(reverse('purchaserequest:list'))
        self.assertEqual(response.status_code, 302)

    def test_pages_render(self):
        pr = self.create()
        for name, args in [('list', []), ('new', []), ('detail', [pr.pk])]:
            self.assertEqual(self.client.get(reverse(f'purchaserequest:{name}', args=args)).status_code, 200, name)
        self.client.force_login(self.admin)
        response = self.client.get(reverse('purchaserequest:detail', args=[pr.pk]))
        self.assertContains(response, 'Approve')
        self.assertContains(self.client.get(reverse('purchaserequest:list')), pr.number)

    def test_branch_and_department(self):
        self.client.force_login(self.user)
        for missing in ('branch', 'department'):
            self.assertContains(self.post_form(**{missing: ''}), 'This field is required')
        retired = Department.objects.create(name='Old', is_active=False)
        self.assertEqual(self.post_form(department=retired.pk).status_code, 200)    # not offered
        self.assertEqual(PurchaseRequest.objects.count(), 0)

        pr = self.create(action='save')
        self.assertEqual((pr.branch, pr.department), (self.branch, self.department))
        # Switched off later: the draft that already uses it can still be saved.
        Department.objects.filter(pk=self.department.pk).update(is_active=False)
        line = pr.lines.get()
        response = self.post_form(reverse('purchaserequest:edit', args=[pr.pk]),
                                  rows=[(str(line.pk), line.item_id, '1')])
        self.assertEqual(response.status_code, 302)

    def test_values_added_in_admin_appear_in_the_dropdowns(self):
        boss = User.objects.create_superuser('root', password='x')
        self.client.force_login(boss)
        for model, name in (('branch', 'Warehouse Branch'), ('department', 'Projects')):
            self.client.post(reverse(f'admin:purchaserequest_{model}_add'), {'name': name, 'is_active': 'on'})
        form = self.client.get(reverse('purchaserequest:new'))
        self.assertContains(form, 'Warehouse Branch')
        self.assertContains(form, 'Projects')

    def test_list_shows_total_required_qty(self):
        self.create(rows=[('', self.item.pk, '50'), ('', self.item2.pk, '4.5')])
        row = self.client.get(reverse('purchaserequest:list'), {'q': 'BM-101'}).context['page'][0]
        self.assertEqual((row.line_count, row.total_qty), (2, 54.5))

    def post_new(self, url=None, line_id='', description='Wall mixer', brand='Grohe', model='X1', action='save'):
        return self.post_form(url, action=action, rows=[('', self.item.pk, '2'), (line_id, '', '10')],
                              is_new=['', '1'], description=['', description], brand=['', brand],
                              model_number=['', model])

    def test_new_item_not_in_the_list(self):
        self.client.force_login(self.user)
        count = Items.objects.count()
        self.assertEqual(self.post_new(description='  ').status_code, 200)
        self.assertEqual(self.post_new(description='x' * 101).status_code, 200)
        self.assertEqual(PurchaseRequest.objects.count(), 0)

        self.assertEqual(self.post_new().status_code, 302)
        pr = PurchaseRequest.objects.get()
        line = pr.lines.get(is_new=True)
        self.assertEqual((line.item_code, line.description, line.brand, line.model_number),
                         ('', 'Wall mixer', 'Grohe', 'X1'))
        self.assertEqual(Items.objects.count(), count)          # the item list is never touched

        url = reverse('purchaserequest:edit', args=[pr.pk])
        self.assertContains(self.client.get(url), 'value="Wall mixer"')
        self.assertEqual(self.post_new(url, line_id=str(line.pk), description='Wall mixer black',
                                       action='submit').status_code, 302)
        line = pr.lines.get(is_new=True)
        self.assertEqual(line.description, 'Wall mixer black')

        self.client.force_login(self.admin)
        detail = self.client.get(reverse('purchaserequest:detail', args=[pr.pk]))
        self.assertContains(detail, 'NEW')
        self.assertContains(detail, 'Brand: Grohe, Model: X1')
        self.decide(pr, action='approve', **{f'quantity_{l.pk}': '3' for l in pr.lines.all()})
        self.assertEqual(pr.status, 'approved')
        excel = self.client.get(reverse('purchaserequest:export_excel', args=[pr.pk]))
        values = [c.value for row in load_workbook(BytesIO(excel.content)).active.iter_rows() for c in row]
        self.assertIn('Wall mixer black - Brand: Grohe, Model: X1', values)
        pdf = self.client.get(reverse('purchaserequest:export_pdf', args=[pr.pk]))
        self.assertTrue(pdf.content.startswith(b'%PDF'))

    def test_item_search(self):
        self.client.force_login(self.user)
        data = self.client.get(reverse('purchaserequest:item_search'), {'q': 'mixer basin'}).json()
        self.assertEqual(data['total'], 1)
        self.assertEqual(data['results'][0]['item_code'], 'BM-101')
        self.assertEqual(data['results'][0]['total_stock'], '12')

    def test_invalid_input_is_not_saved(self):
        self.client.force_login(self.user)
        bad = [
            [], [('', self.item.pk, '0')], [('', self.item.pk, '-1')], [('', self.item.pk, 'NaN')],
            [('', self.item.pk, '1.234')], [('', 999999, '1')], [('', 'abc', '1')],
            [('', self.item.pk, '1'), ('', self.item.pk, '2')],
        ]
        for rows in bad:
            self.assertEqual(self.post_form(rows=rows).status_code, 200, rows)
        self.assertEqual(self.post_form(needed_by='2000-01-01').status_code, 200)
        self.assertEqual(PurchaseRequest.objects.count(), 0)

    def test_draft_edit_and_submit(self):
        pr = self.create(action='save')
        self.assertEqual(pr.status, 'draft')
        line = pr.lines.get()
        url = reverse('purchaserequest:edit', args=[pr.pk])
        self.assertContains(self.client.get(url), 'BM-101')
        self.post_form(url, rows=[(str(line.pk), line.item_id, '3'), ('', self.item2.pk, '4.5')])
        pr.refresh_from_db()
        self.assertEqual(pr.status, 'submitted')
        self.assertEqual([str(l.quantity) for l in pr.lines.all()], ['3.00', '4.50'])
        self.assertEqual(self.client.get(url).status_code, 302)     # locked once submitted

    def test_line_survives_item_removed_from_catalog(self):
        pr = self.create(action='save')
        line = pr.lines.get()
        self.item.delete()
        self.post_form(reverse('purchaserequest:edit', args=[pr.pk]), rows=[(str(line.pk), '', '2')])
        self.assertEqual(pr.lines.get().item_code, 'BM-101')

    def test_others_cannot_see_or_change(self):
        pr = self.create(action='save')
        self.client.force_login(self.other)
        for name in ('detail', 'edit', 'export_pdf'):
            self.assertEqual(self.client.get(reverse(f'purchaserequest:{name}', args=[pr.pk])).status_code, 404, name)
        self.assertEqual(self.client.post(reverse('purchaserequest:delete', args=[pr.pk])).status_code, 404)
        self.assertEqual(list(self.client.get(reverse('purchaserequest:list')).context['page']), [])

    def test_only_admin_decides(self):
        pr = self.create()
        self.assertEqual(self.decide(pr, action='approve').status_code, 403)
        self.assertEqual(self.client.post(reverse('purchaserequest:ordered', args=[pr.pk])).status_code, 403)
        self.assertEqual(pr.status, 'submitted')

    def test_approve_order_and_export(self):
        pr = self.create()
        line = pr.lines.get()
        self.client.force_login(self.admin)
        self.decide(pr, action='approve', **{f'quantity_{line.pk}': '40'})
        self.assertEqual(pr.status, 'approved')
        line.refresh_from_db()
        self.assertEqual((line.quantity, line.requested_quantity), (40, 50))

        self.decide(pr, action='reject', reject_reason='late')      # already decided
        self.assertEqual(pr.status, 'approved')

        pdf = self.client.get(reverse('purchaserequest:export_pdf', args=[pr.pk]))
        self.assertTrue(pdf.content.startswith(b'%PDF'))
        excel = self.client.get(reverse('purchaserequest:export_excel', args=[pr.pk]))
        cells = [c for row in load_workbook(BytesIO(excel.content)).active.iter_rows() for c in row]
        self.assertIn('BM-101', [c.value for c in cells])
        self.assertFalse([c for c in cells if c.data_type == 'f'])

        self.client.post(reverse('purchaserequest:ordered', args=[pr.pk]))
        pr.refresh_from_db()
        self.assertEqual(pr.status, 'ordered')

    def test_reject_and_resubmit(self):
        pr = self.create()
        self.client.force_login(self.admin)
        self.decide(pr, action='reject')
        self.assertEqual(pr.status, 'submitted')                    # reason required
        self.decide(pr, action='reject', reject_reason='Too many')
        self.assertEqual(pr.status, 'rejected')
        self.client.force_login(self.user)
        line = pr.lines.get()
        self.post_form(reverse('purchaserequest:edit', args=[pr.pk]), rows=[(str(line.pk), line.item_id, '5')])
        pr.refresh_from_db()
        self.assertEqual((pr.status, pr.reject_reason, pr.decided_by), ('submitted', '', None))

    def test_stale_page_cannot_approve(self):
        pr = self.create()
        self.client.force_login(self.admin)
        self.decide(pr, action='approve', version='old')
        self.assertEqual(pr.status, 'submitted')

    def test_export_needs_approval_and_only_draft_deletes(self):
        pr = self.create()
        self.assertEqual(self.client.get(reverse('purchaserequest:export_pdf', args=[pr.pk])).status_code, 302)
        self.client.post(reverse('purchaserequest:delete', args=[pr.pk]))
        self.assertTrue(PurchaseRequest.objects.filter(pk=pr.pk).exists())
        draft = self.create(action='save')
        self.client.post(reverse('purchaserequest:delete', args=[draft.pk]))
        self.assertFalse(PurchaseRequest.objects.filter(pk=draft.pk).exists())

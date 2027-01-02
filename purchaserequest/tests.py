from datetime import timedelta
from io import BytesIO, StringIO

from unittest import mock

import fitz
from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.template import RequestContext, Template
from django.template.loader import get_template
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from so.models import Items, Role, SAPPurchaseOrder

from .models import ApprovalLevel, Branch, Department, Purchaser, PurchaseRequest


class PurchaseRequestTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('sales1', password='x', email='sales1@example.com')
        self.other = User.objects.create_user('sales2', password='x')
        self.admin = User.objects.create_user('boss', password='x')
        Role.objects.create(user=self.admin, role='Admin')
        self.director, self.accounts, self.accounts2, self.manager = [
            User.objects.create_user(name, password='x', email=f'{name}@example.com')
            for name in ('director', 'acc1', 'acc2', 'mgr')]
        self.levels = list(ApprovalLevel.objects.all())
        for level, users in zip(self.levels, ([self.director], [self.accounts, self.accounts2], [self.manager])):
            level.approvers.set(users)
        self.rekha, self.nihad = [User.objects.create_user(name, password='x') for name in ('rekha', 'nihad')]
        Purchaser.objects.get(source='local').users.set([self.rekha])
        Purchaser.objects.get(source='import').users.set([self.nihad])
        self.item = Items.objects.create(item_code='BM-101', item_description='Basin mixer <chrome>',
                                         item_upvc='629000', item_firm='ACME', total_available_stock=12)
        self.item2 = Items.objects.create(item_code='PV-004', item_description='PVC pipe', item_firm='ACME')
        self.branch = Branch.objects.get(name='Main')
        self.department = Department.objects.get(name='Sales - Sanitary')
        self.needed = (timezone.localdate() + timedelta(days=7)).isoformat()

    def post_form(self, url=None, action='submit', rows=None, **extra):
        rows = rows if rows is not None else [('', self.item.pk, '50')]
        data = {'branch': self.branch.pk, 'department': self.department.pk, 'needed_by': self.needed, 'remarks': '=1+1', 'action': action,
                'line_id': [r[0] for r in rows], 'item_id': [r[1] for r in rows], 'quantity': [r[2] for r in rows],
                'item_type': ['regular'] * len(rows),
                'sources': ','.join(['local'] * len(rows))}
        data.update(extra)
        return self.client.post(url or reverse('purchaserequest:new'), data)

    def create(self, action='submit', **kwargs):
        self.client.force_login(self.user)
        response = self.post_form(action=action, **kwargs)
        self.assertEqual(response.status_code, 302)
        pr = PurchaseRequest.objects.latest('id')
        if action == 'submit':    # on to the approvals
            self.confirm(pr)
        return pr

    def purchase(self, user, pr, action='done', price='', **data):
        """The purchaser's step, posting what their page shows."""
        previous = self.client.session.get('_auth_user_id')
        self.client.force_login(user)
        lines = list(pr.lines.all())
        fields = {'action': action, 'lines': ','.join(str(l.pk) for l in lines)}
        for line in lines:
            fields.update({f'quantity_{line.pk}': str(line.quantity), f'supplier_{line.pk}': line.supplier,
                           f'price_{line.pk}': price})
        fields.update(data)
        response = self.client.post(reverse('purchaserequest:purchase', args=[pr.pk]), fields)
        if previous:
            self.client.force_login(User.objects.get(pk=previous))
        pr.refresh_from_db()
        return response

    def confirm(self, pr):
        for user, source in ((self.rekha, 'local'), (self.nihad, 'import')):
            if pr.lines.filter(source=source, purchaser_done=False).exists():
                self.purchase(user, pr)

    def waiting(self, user):
        self.client.force_login(user)
        return self.client.get(reverse('purchaserequest:list')).context['waiting']

    def decide(self, pr, **data):
        pr.refresh_from_db()
        data.setdefault('version', pr.updated_at.isoformat())
        response = self.client.post(reverse('purchaserequest:decide', args=[pr.pk]), data)
        pr.refresh_from_db()
        return response

    def approve(self, pr, **data):
        """Approves at all three levels; quantities passed apply from the first."""
        pr.refresh_from_db()
        if pr.status == 'confirming':
            self.confirm(pr)
        for user in (self.director, self.accounts, self.manager):
            self.client.force_login(user)
            pr.refresh_from_db()
            quantities = {f'quantity_{l.pk}': str(l.quantity) for l in pr.lines.all()}
            self.decide(pr, action='approve', **{**quantities, **data})
        self.client.force_login(self.admin)

    def test_login_required(self):
        response = self.client.get(reverse('purchaserequest:list'))
        self.assertEqual(response.status_code, 302)

    def test_pages_render(self):
        pr = self.create()
        for name, args in [('list', []), ('new', []), ('detail', [pr.pk])]:
            self.assertEqual(self.client.get(reverse(f'purchaserequest:{name}', args=args)).status_code, 200, name)
        self.client.force_login(self.director)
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
        self.approve(pr, **{f'quantity_{l.pk}': '3' for l in pr.lines.all()})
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

    def test_payment_terms(self):
        self.client.force_login(self.user)
        # Optional, but a ticked term needs its description.
        self.assertContains(self.post_form(advance='on', advance_note='  '), 'or untick Advance')
        self.assertEqual(PurchaseRequest.objects.count(), 0)
        self.assertEqual(self.create(action='save').payment_terms, [])

        pr = self.create(action='save', advance='on', advance_note='50% with order', pdc_note='hidden text')
        self.assertEqual(pr.payment_terms, [('Advance', '50% with order')])
        self.assertEqual(pr.pdc_note, '')
        url = reverse('purchaserequest:edit', args=[pr.pk])
        self.assertContains(self.client.get(url), 'value="50% with order"')

        line = pr.lines.get()
        self.post_form(url, rows=[(str(line.pk), line.item_id, '5')], advance='on', advance_note='50% with order',
                       pdc='on', pdc_note='=60 days')
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('purchaserequest:detail', args=[pr.pk])), '=60 days')
        self.approve(pr)
        excel = self.client.get(reverse('purchaserequest:export_excel', args=[pr.pk]))
        values = [c.value for row in load_workbook(BytesIO(excel.content)).active.iter_rows() for c in row]
        self.assertIn('Advance: 50% with order\nPDC: =60 days', values)
        pdf = self.client.get(reverse('purchaserequest:export_pdf', args=[pr.pk]))
        self.assertTrue(pdf.content.startswith(b'%PDF'))

    def test_item_type_is_required_and_kept(self):
        self.client.force_login(self.user)
        for value in ('', 'other'):
            self.assertContains(self.post_form(item_type=[value]), 'select Regular or Special')
        self.assertEqual(self.post_form(item_type=[]).status_code, 200)
        self.assertEqual(PurchaseRequest.objects.count(), 0)

        pr = self.create(action='save', rows=[('', self.item.pk, '1'), ('', self.item2.pk, '2')],
                         item_type=['special', 'regular'])
        self.assertEqual([l.item_type for l in pr.lines.all()], ['special', 'regular'])
        url = reverse('purchaserequest:edit', args=[pr.pk])
        self.assertContains(self.client.get(url), 'value="special" selected')

        # A line saved before the field existed still opens and shows "-".
        pr.lines.update(item_type='')
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.get(reverse('purchaserequest:detail', args=[pr.pk])).status_code, 200)

    def test_local_or_import_is_required_and_kept(self):
        self.client.force_login(self.user)
        for value in ('', 'other'):
            self.assertContains(self.post_form(sources=value), 'select Local or Import')
        self.assertContains(self.post_form(sources='local,import'), 'not received correctly')
        self.assertEqual(PurchaseRequest.objects.count(), 0)

        pr = self.create(action='save', rows=[('', self.item.pk, '1'), ('', self.item2.pk, '2')],
                         sources='import,local')
        self.assertEqual([l.source for l in pr.lines.all()], ['import', 'local'])
        url = reverse('purchaserequest:edit', args=[pr.pk])
        self.assertContains(self.client.get(url), 'value="import" form="prNoSubmit" checked')
        self.assertContains(self.client.get(reverse('purchaserequest:detail', args=[pr.pk])), '<td>Import</td>')

        # A line saved before the field existed still opens.
        pr.lines.update(source='')
        self.assertEqual(self.client.get(url).status_code, 200)

        pr = self.create(sources='import')
        self.approve(pr)
        excel = self.client.get(reverse('purchaserequest:export_excel', args=[pr.pk]))
        values = [c.value for row in load_workbook(BytesIO(excel.content)).active.iter_rows() for c in row]
        self.assertIn('Import', values)
        pdf = self.client.get(reverse('purchaserequest:export_pdf', args=[pr.pk]))
        text = ''.join(page.get_text() for page in fitz.open(stream=pdf.content, filetype='pdf'))
        self.assertNotIn('Import', text)

    def test_item_remarks_are_optional_kept_and_not_on_the_pdf(self):
        self.client.force_login(self.user)
        for bad in ('not json', '["a", "b"]', '[1]', '{"a": 1}'):
            self.assertContains(self.post_form(line_remarks=bad), 'not received correctly')
        self.assertContains(self.post_form(line_remarks='["%s"]' % ('x' * 256)), 'up to 255 characters')
        self.assertEqual(PurchaseRequest.objects.count(), 0)
        self.assertEqual(self.create(action='save').lines.get().remarks, '')

        pr = self.create(action='save', rows=[('', self.item.pk, '1'), ('', self.item2.pk, '2')],
                         line_remarks='["  =White,  matt only ", ""]')
        self.assertEqual([l.remarks for l in pr.lines.all()], ['=White, matt only', ''])
        self.assertContains(self.client.get(reverse('purchaserequest:edit', args=[pr.pk])), 'value="=White, matt only"')

        pr = self.create(line_remarks='["=White, matt only"]')
        self.assertContains(self.client.get(reverse('purchaserequest:detail', args=[pr.pk])), '=White, matt only')
        self.approve(pr)
        excel = self.client.get(reverse('purchaserequest:export_excel', args=[pr.pk]))
        cells = [c for row in load_workbook(BytesIO(excel.content)).active.iter_rows() for c in row]
        self.assertIn('=White, matt only', [c.value for c in cells])
        self.assertFalse([c for c in cells if c.data_type == 'f'])
        pdf = self.client.get(reverse('purchaserequest:export_pdf', args=[pr.pk]))
        text = ''.join(page.get_text() for page in fitz.open(stream=pdf.content, filetype='pdf'))
        self.assertNotIn('matt only', text)

    def test_supplier_is_optional_suggested_and_kept(self):
        for number, name in enumerate(('Gulf Pipes LLC', 'gulf  pipes llc', 'Roma Spa')):
            SAPPurchaseOrder.objects.create(po_number=str(number), supplier_name=name)
        self.client.force_login(self.user)
        page = self.client.get(reverse('purchaserequest:new'))
        self.assertEqual([n.lower() for n in page.context['suppliers']], ['gulf pipes llc', 'roma spa'])
        self.assertContains(page, '<option value="Roma Spa">')

        self.assertEqual(self.post_form(supplier=['x' * 256]).status_code, 200)
        self.assertEqual(self.post_form(supplier=['a', 'b']).status_code, 200)
        self.assertEqual(PurchaseRequest.objects.count(), 0)

        pr = self.create(action='save', rows=[('', self.item.pk, '1'), ('', self.item2.pk, '2')],
                         supplier=['  =New   Supplier ', ''])
        self.assertEqual([l.supplier for l in pr.lines.all()], ['=New Supplier', ''])
        self.assertContains(self.client.get(reverse('purchaserequest:edit', args=[pr.pk])), 'value="=New Supplier"')
        self.assertContains(self.client.get(reverse('purchaserequest:detail', args=[pr.pk])), '=New Supplier')

        pr = self.create(supplier=['Roma Spa'])
        self.approve(pr)
        excel = self.client.get(reverse('purchaserequest:export_excel', args=[pr.pk]))
        cells = [c for row in load_workbook(BytesIO(excel.content)).active.iter_rows() for c in row]
        self.assertIn('Roma Spa', [c.value for c in cells])
        self.assertFalse([c for c in cells if c.data_type == 'f'])
        pdf = self.client.get(reverse('purchaserequest:export_pdf', args=[pr.pk]))
        self.assertTrue(pdf.content.startswith(b'%PDF'))

    def test_send_only_after_approval(self):
        pr = self.create()
        url = reverse('purchaserequest:send', args=[pr.pk])
        self.assertContains(self.client.get(reverse('purchaserequest:detail', args=[pr.pk])), 'Send mail (after approval)')
        self.assertEqual(self.client.post(url, {'supplier': '', 'action': 'send'}).status_code, 302)
        self.assertEqual(len(mail.outbox), 0)
        self.approve(pr)
        self.client.force_login(self.other)    # cannot open someone else's request, so cannot send it
        self.assertEqual(self.client.get(url).status_code, 404)

    @override_settings(PURCHASE_EMAIL_HOST='smtp.example.com', PURCHASE_EMAIL_USER='buy@example.com',
                       PURCHASE_EMAIL_PASSWORD='x')
    def test_each_supplier_gets_only_their_items(self):
        pr = self.create(rows=[('', self.item.pk, '5'), ('', self.item2.pk, '7')], supplier=['Roma Spa', ''],
                         advance='on', advance_note='30 percent')
        self.approve(pr)
        self.client.force_login(self.user)
        url = reverse('purchaserequest:send', args=[pr.pk])
        self.assertContains(self.client.get(url), 'Items without a supplier')

        data = {'supplier': 'roma spa', 'count': '0', 'action': 'send', 'to': 'sales@roma.example', 'cc': '',
                'subject': 'Request', 'message': 'Hello'}
        self.assertContains(self.client.post(url, {**data, 'to': 'wrong'}), 'Not a valid email address')
        preview = self.client.post(url, {**data, 'action': 'preview'})
        self.assertEqual(preview['Content-Type'], 'application/pdf')
        self.assertEqual((len(mail.outbox), pr.emails.count()), (0, 0))

        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.client.post(url, data)    # the same page submitted again
        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertEqual((sent.to, sent.from_email), (['sales@roma.example'], 'Junaid World <buy@example.com>'))
        text = ''.join(page.get_text() for page in fitz.open(stream=sent.attachments[0][1], filetype='pdf'))
        for wanted in ('PURCHASE REQUEST', 'Roma Spa', 'BM-101', '30 percent', '=1+1', 'Main', 'Sales - Sanitary',
                       'Regular'):
            self.assertIn(wanted, text)
        for internal in ('PV-004', 'sales1', 'Approved', 'TRN', 'Contact'):
            self.assertNotIn(internal, text)
        self.assertContains(self.client.get(url), 'value="sales@roma.example"')    # remembered

        # The PDF button gives the same pages, one supplier after another.
        export = self.client.get(reverse('purchaserequest:export_pdf', args=[pr.pk]))
        pages = [page.get_text() for page in fitz.open(stream=export.content, filetype='pdf')]
        self.assertEqual((len(pages), pages[0]), (2, text))
        self.assertIn('PV-004', pages[1])
        self.assertNotIn('BM-101', pages[1])

        other = {**data, 'supplier': '', 'name': 'Gulf Pipes', 'to': 'info@gulf.example'}
        with mock.patch('django.core.mail.EmailMessage.send', side_effect=OSError('refused')), \
                self.assertLogs('purchaserequest.supplier_mail', 'ERROR'):
            self.assertContains(self.client.post(url, other), 'The email was not sent')
        self.client.post(url, other)    # a failed send can be tried again
        self.assertEqual([e.status for e in pr.emails.all()], ['sent', 'failed', 'sent'])
        self.assertContains(self.client.get(reverse('purchaserequest:detail', args=[pr.pk])), 'info@gulf.example')

    @override_settings(PURCHASE_EMAIL_USER='', PURCHASE_EMAIL_PASSWORD='')
    def test_send_is_off_until_the_mailbox_is_set_up(self):
        pr = self.create()
        self.approve(pr)
        response = self.client.post(reverse('purchaserequest:send', args=[pr.pk]), {
            'supplier': '', 'count': '0', 'action': 'send', 'name': 'A', 'to': 'a@example.com', 'subject': 's', 'message': 'm'})
        self.assertContains(response, 'Email is not set up yet')
        self.assertEqual((len(mail.outbox), pr.emails.count()), (0, 0))

    def test_browse_by_brand(self):
        Items.objects.create(item_code='KL-1', item_description='Shower', item_firm='Kludi & Co', total_available_stock=3)
        self.client.force_login(self.user)
        brands = self.client.get(reverse('purchaserequest:brands')).json()['results']
        self.assertEqual(brands, [{'name': 'ACME', 'count': 2}, {'name': 'Kludi & Co', 'count': 1}])
        items = self.client.get(reverse('purchaserequest:brand_items'), {'brand': 'Kludi & Co'}).json()['results']
        self.assertEqual([(i['item_code'], i['total_stock']) for i in items], [('KL-1', '3')])
        self.assertEqual(self.client.get(reverse('purchaserequest:brand_items')).json()['results'], [])
        with mock.patch('so.item_status.alabama_brand_limit', return_value=['acme']):    # a brand-limited user
            self.assertEqual([b['name'] for b in self.client.get(reverse('purchaserequest:brands')).json()['results']], ['ACME'])
            self.assertEqual(self.client.get(reverse('purchaserequest:brand_items'), {'brand': 'Kludi & Co'}).json()['results'], [])
        self.assertContains(self.client.get(reverse('purchaserequest:new')), 'Browse by brand')
        self.client.logout()
        self.assertEqual(self.client.get(reverse('purchaserequest:brands')).status_code, 302)

    def test_item_limit(self):
        self.client.force_login(self.user)
        self.assertContains(self.post_form(rows=[('', self.item.pk, '1')] * 101), 'up to 100 items')
        self.assertEqual(PurchaseRequest.objects.count(), 0)

    def test_draft_edit_and_submit(self):
        pr = self.create(action='save')
        self.assertEqual(pr.status, 'draft')
        line = pr.lines.get()
        url = reverse('purchaserequest:edit', args=[pr.pk])
        self.assertContains(self.client.get(url), 'BM-101')
        self.post_form(url, rows=[(str(line.pk), line.item_id, '3'), ('', self.item2.pk, '4.5')])
        pr.refresh_from_db()
        self.assertEqual(pr.status, 'confirming')
        self.assertEqual([str(l.quantity) for l in pr.lines.all()], ['3.00', '4.50'])

        # Still editable until the purchaser has confirmed, and it stays with the purchaser.
        self.assertContains(self.client.get(url), 'Save changes')
        line = pr.lines.first()
        self.post_form(url, action='save', rows=[(str(line.pk), line.item_id, '8')])
        pr.refresh_from_db()
        self.assertEqual((pr.status, str(pr.lines.get().quantity)), ('confirming', '8.00'))
        self.confirm(pr)
        self.assertEqual(self.client.get(url).status_code, 302)     # locked once confirmed

        self.client.force_login(self.admin)
        self.approve(pr)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(url).status_code, 302)     # locked once approved
        self.assertNotContains(self.client.get(reverse('purchaserequest:list')), url)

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

    def test_only_level_approvers_decide(self):
        pr = self.create()
        self.assertEqual(self.decide(pr, action='approve').status_code, 403)
        self.assertEqual(self.client.post(reverse('purchaserequest:ordered', args=[pr.pk])).status_code, 403)
        self.assertEqual(pr.status, 'submitted')

    def test_approve_order_and_export(self):
        pr = self.create()
        line = pr.lines.get()
        self.client.force_login(self.admin)
        self.approve(pr, **{f'quantity_{line.pk}': '40'})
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
        self.client.force_login(self.director)
        self.decide(pr, action='reject')
        self.assertEqual(pr.status, 'submitted')                    # reason required
        self.decide(pr, action='reject', reject_reason='Too many')
        self.assertEqual(pr.status, 'rejected')
        self.client.force_login(self.user)
        line = pr.lines.get()
        self.post_form(reverse('purchaserequest:edit', args=[pr.pk]), rows=[(str(line.pk), line.item_id, '5')])
        pr.refresh_from_db()
        self.assertEqual((pr.status, pr.reject_reason, pr.decided_by), ('confirming', '', None))

    def test_three_levels_in_order(self):
        pr = self.create()
        self.assertEqual(pr.status_label, 'Waiting for Sales Director')
        self.assertEqual([self.waiting(u) for u in (self.director, self.accounts, self.manager)], [1, 0, 0])
        line = pr.lines.get()
        data = {'action': 'approve', f'quantity_{line.pk}': '50'}
        for user in (self.accounts, self.manager, self.admin):    # not their turn, or not an approver
            self.client.force_login(user)
            self.assertEqual(self.decide(pr, **data).status_code, 403)

        self.client.force_login(self.director)
        self.decide(pr, **data)
        self.assertEqual((pr.status, pr.level), ('submitted', self.levels[1]))
        self.assertEqual([self.waiting(u) for u in (self.director, self.accounts, self.accounts2)], [0, 1, 1])
        self.client.force_login(self.director)
        self.assertEqual(self.decide(pr, **data).status_code, 403)    # director cannot approve twice

        self.client.force_login(self.user)    # locked after the first approval
        self.assertEqual(self.client.get(reverse('purchaserequest:edit', args=[pr.pk])).status_code, 302)
        self.client.post(reverse('purchaserequest:delete', args=[pr.pk]))
        self.assertTrue(PurchaseRequest.objects.filter(pk=pr.pk).exists())

        self.client.force_login(self.accounts2)    # either accounts user is enough
        self.assertEqual(list(self.client.get(reverse('purchaserequest:list'), {'status': 'mine'}).context['page']), [pr])
        self.decide(pr, action='approve', **{f'quantity_{line.pk}': '40'})
        self.assertEqual(pr.level, self.levels[2])
        self.client.force_login(self.manager)
        self.decide(pr, action='reject', reject_reason='Too many')
        self.assertEqual((pr.status, pr.level, pr.decided_by), ('rejected', None, self.manager))

        self.client.force_login(self.user)    # starts again at the first level
        self.post_form(reverse('purchaserequest:edit', args=[pr.pk]), rows=[(str(line.pk), line.item_id, '20')])
        pr.refresh_from_db()
        self.confirm(pr)
        self.assertEqual(pr.level, self.levels[0])
        self.approve(pr)
        self.assertEqual(pr.status, 'approved')
        self.assertEqual(len(mail.outbox), 0)    # notices are on screen only
        self.assertEqual(self.waiting(self.user), 1)
        self.client.get(reverse('purchaserequest:detail', args=[pr.pk]))
        self.assertEqual(self.waiting(self.user), 0)    # seen
        self.assertEqual(pr.actions.filter(decision='').count(), 6)
        self.assertContains(self.client.get(reverse('purchaserequest:detail', args=[pr.pk])), 'quantity 50 to 40')
        excel = self.client.get(reverse('purchaserequest:export_excel', args=[pr.pk]))
        values = [c.value for row in load_workbook(BytesIO(excel.content)).active.iter_rows() for c in row]
        for level in self.levels:
            self.assertIn(f'Approved by {level.name}', values)

    def test_nobody_approves_their_own_and_every_level_needs_someone(self):
        self.client.force_login(self.manager)    # the only approver of the last level
        self.assertContains(self.post_form(), 'No approver is set for Manager')
        self.assertContains(self.post_form(action='price_check'), 'No approver is set for Manager')
        self.assertEqual(self.post_form(action='save').status_code, 302)
        self.levels[2].approvers.add(self.admin)
        self.assertEqual(self.post_form().status_code, 302)

    def test_approver_without_role_lands_on_purchase_requests(self):
        response = self.client.post(reverse('login'), {'username': 'director', 'password': 'x'})
        self.assertRedirects(response, reverse('purchaserequest:list'))

    def test_setup_approvers(self):
        for level in self.levels:
            level.approvers.clear()
        for name in ('accounts1', 'accounts2', 'manager'):
            User.objects.create_user(name)
        for purchaser in Purchaser.objects.all():
            purchaser.users.clear()
        call_command('setup_approvers', stdout=StringIO())
        call_command('setup_approvers', stdout=StringIO())
        self.assertEqual([sorted(u.username for u in l.approvers.all()) for l in self.levels],
                         [['salesdirector'], ['accounts1', 'accounts2'], ['manager']])
        self.assertEqual({p.source: [u.username for u in p.users.all()] for p in Purchaser.objects.all()},
                         {'local': ['rekha'], 'import': ['nihad']})

    def test_stale_page_cannot_approve(self):
        pr = self.create()
        self.client.force_login(self.director)
        self.decide(pr, action='approve', version='old')
        self.assertEqual(pr.status, 'submitted')

    def test_export_needs_approval_and_delete_before_approval(self):
        pr = self.create()
        self.assertEqual(self.client.get(reverse('purchaserequest:export_pdf', args=[pr.pk])).status_code, 302)
        for action in ('save', 'submit'):
            own = self.create(action=action)
            url = reverse('purchaserequest:delete', args=[own.pk])
            self.assertContains(self.client.get(reverse('purchaserequest:list')), url)
            self.client.post(url)
            self.assertFalse(PurchaseRequest.objects.filter(pk=own.pk).exists())

        self.client.force_login(self.admin)
        self.approve(pr)
        self.client.force_login(self.user)
        self.client.post(reverse('purchaserequest:delete', args=[pr.pk]))
        self.assertTrue(PurchaseRequest.objects.filter(pk=pr.pk).exists())

    def test_price_check_with_both_purchasers(self):
        pr = self.create(action='price_check', rows=[('', self.item.pk, '5'), ('', self.item2.pk, '2')],
                         sources='local,import')
        url = reverse('purchaserequest:detail', args=[pr.pk])
        self.assertEqual((pr.status, pr.status_label), ('pricing', 'Waiting for price (Local, Import)'))
        self.assertEqual([self.waiting(u) for u in (self.rekha, self.nihad, self.director)], [1, 1, 0])
        local, imported = pr.lines.all()

        self.client.force_login(self.rekha)    # prices only their own item
        page = self.client.get(url)
        self.assertContains(page, f'name="price_{local.pk}"')
        self.assertNotContains(page, f'name="price_{imported.pk}"')
        self.purchase(self.rekha, pr, price='')                       # a price is required in a price check
        self.assertFalse(pr.lines.get(pk=local.pk).purchaser_done)
        self.purchase(self.rekha, pr, price='12.50', **{f'price_{imported.pk}': '999'})
        self.assertEqual([l.unit_price and str(l.unit_price) for l in pr.lines.all()], ['12.50', None])
        self.assertEqual((pr.status, self.waiting(self.rekha), self.waiting(self.user)), ('pricing', 0, 0))
        self.client.force_login(self.user)    # locked once a purchaser has priced
        self.assertEqual(self.client.get(reverse('purchaserequest:edit', args=[pr.pk])).status_code, 302)

        self.purchase(self.nihad, pr, price='100')
        self.assertEqual((pr.status, self.waiting(self.user), self.waiting(self.director)), ('priced', 1, 0))
        self.client.force_login(self.user)
        page = self.client.get(url)
        self.assertContains(page, 'Make purchase request')
        self.assertContains(page, '262.50')    # 5 x 12.50 + 2 x 100
        self.assertEqual(self.waiting(self.user), 1)    # still waiting for an answer

        answer = reverse('purchaserequest:price_answer', args=[pr.pk])
        self.client.force_login(self.rekha)
        self.assertEqual(self.client.post(answer, {'action': 'purchase'}).status_code, 403)
        self.client.force_login(self.user)
        self.client.post(answer, {'action': 'purchase'})
        pr.refresh_from_db()
        self.assertEqual((pr.status, self.waiting(self.rekha), self.waiting(self.nihad)), ('confirming', 1, 1))
        self.confirm(pr)    # the price fields are sent empty by confirm(), which clears them
        self.assertEqual((pr.status, pr.level), ('submitted', self.levels[0]))
        self.approve(pr)
        self.assertEqual(pr.status, 'approved')

    def test_prices_reach_approvers_and_excel_but_not_the_supplier_pdf(self):
        pr = self.create(action='price_check', rows=[('', self.item.pk, '4')])
        self.purchase(self.rekha, pr, price='37.25')
        self.client.force_login(self.user)
        self.client.post(reverse('purchaserequest:price_answer', args=[pr.pk]), {'action': 'purchase'})
        pr.refresh_from_db()
        self.purchase(self.rekha, pr, price='37.25')
        self.client.force_login(self.director)
        self.assertContains(self.client.get(reverse('purchaserequest:detail', args=[pr.pk])), '149.00')
        self.approve(pr)
        excel = self.client.get(reverse('purchaserequest:export_excel', args=[pr.pk]))
        values = [c.value for row in load_workbook(BytesIO(excel.content)).active.iter_rows() for c in row]
        self.assertIn(149, values)
        self.assertNotIn('Approved by Purchaser (Local)', values)
        self.assertContains(self.client.get(reverse('purchaserequest:detail', args=[pr.pk])), 'id="historyDialog"')
        pdf = self.client.get(reverse('purchaserequest:export_pdf', args=[pr.pk]))
        text = ''.join(page.get_text() for page in fitz.open(stream=pdf.content, filetype='pdf'))
        for hidden in ('37.25', '149'):
            self.assertNotIn(hidden, text)

    def test_change_after_prices_keeps_them(self):
        pr = self.create(action='price_check')
        self.purchase(self.rekha, pr, price='10')
        self.client.force_login(self.user)
        self.client.post(reverse('purchaserequest:price_answer', args=[pr.pk]), {'action': 'change'})
        pr.refresh_from_db()
        self.assertEqual(pr.status, 'draft')
        line = pr.lines.get()
        self.post_form(reverse('purchaserequest:edit', args=[pr.pk]), action='save',
                       rows=[(str(line.pk), line.item_id, '7')])
        self.assertEqual(str(pr.lines.get().unit_price), '10.00')

    def test_send_back_and_stale_pages(self):
        pr = self.create(action='price_check')
        self.purchase(self.rekha, pr, price='1', lines='0')    # opened before the requester saved again
        self.assertEqual(pr.status, 'pricing')
        self.purchase(self.rekha, pr, action='return')                  # reason required
        self.assertEqual(pr.status, 'pricing')
        self.purchase(self.rekha, pr, action='return', reason='Which size?')
        self.assertEqual((pr.status, pr.status_label, pr.reject_reason), ('draft', 'Sent back', 'Which size?'))
        self.assertEqual((self.waiting(self.rekha), self.waiting(self.user)), (0, 1))
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse('purchaserequest:detail', args=[pr.pk])), 'Which size?')
        self.assertEqual(self.client.get(reverse('purchaserequest:edit', args=[pr.pk])).status_code, 200)
        self.assertEqual(self.waiting(self.user), 0)

    def test_only_the_right_purchaser(self):
        pr = self.create(action='price_check')    # a local item
        self.assertEqual(self.purchase(self.director, pr, price='1').status_code, 403)
        self.assertEqual(self.purchase(self.nihad, pr, price='1').status_code, 404)
        self.assertEqual(pr.status, 'pricing')
        Purchaser.objects.get(source='local').users.add(self.nihad)    # as a backup
        self.purchase(self.nihad, pr, price='1')
        self.assertEqual(pr.status, 'priced')

    def test_purchaser_needed_and_request_already_in_approval(self):
        Purchaser.objects.get(source='import').users.clear()
        self.client.force_login(self.user)
        self.assertContains(self.post_form(sources='import'), 'No purchaser is set for Import')
        self.assertEqual(self.post_form(sources='import', action='save').status_code, 302)

        # A request that was waiting for approval before there were purchasers can still be edited.
        pr = self.create(action='save')
        PurchaseRequest.objects.filter(pk=pr.pk).update(status='submitted', level=self.levels[0])
        self.assertEqual(self.client.get(reverse('purchaserequest:edit', args=[pr.pk])).status_code, 200)

    def test_so_home_button_goes_to_the_users_own_dashboard(self):
        role = Role.objects.create(user=self.user, role='Salesman')
        link = '<a href="{}" class="app-nav-ghost">'
        for who, company, name in ((self.user, 'Junaid', 'sales_home'),
                                   (self.user, 'Alabama', 'alabama:alabama_sales_home'),
                                   (self.admin, None, 'home')):
            if company:
                Role.objects.filter(pk=role.pk).update(company=company)
            self.client.force_login(User.objects.get(pk=who.pk))
            self.assertContains(self.client.get(reverse('purchaserequest:list')), link.format(reverse(name)))

    def test_bell_lists_what_is_waiting_and_why(self):
        pr = self.create(action='price_check')
        url = reverse('purchaserequest:detail', args=[pr.pk])
        self.client.force_login(self.rekha)
        page = self.client.get(url)
        self.assertContains(page, 'This request: <strong>Enter the price</strong>')
        self.assertContains(page, f'<strong>{pr.number}</strong> &middot; Enter the price')
        self.client.force_login(self.director)
        page = self.client.get(url)
        self.assertContains(page, 'Nothing is waiting for you.')
        self.assertNotContains(page, 'This request:')
        self.purchase(self.rekha, pr, price='3')
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse('purchaserequest:list')), f'<strong>{pr.number}</strong> &middot; Prices are ready')

    def test_red_number_on_the_home_pages_and_login(self):
        self.create(action='price_check')
        response = self.client.post(reverse('logout'))
        response = self.client.post(reverse('login'), {'username': 'rekha', 'password': 'x'})
        self.assertRedirects(response, reverse('purchaserequest:list'))
        self.assertContains(self.client.get(reverse('purchaserequest:list')), 'class="pr-badge">1<')
        for name in ('so/home.html', 'so/sales_home.html'):
            request = RequestFactory().get('/')
            request.user = self.rekha
            html = Template('{% load purchase_notices %}{% pr_waiting_count as n %}{{ n }}').render(RequestContext(request))
            self.assertEqual(html, '1')
            self.assertIn('pr_waiting_count', get_template(name).template.source)

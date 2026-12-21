import io
import os
import tempfile
from decimal import Decimal

import fitz
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image, ImageDraw

from .models import (
    BangladeshCommercialInvoice, BangladeshPI, BangladeshPIItem,
)


def _png(color, size=(300, 120)):
    img = Image.new('RGBA', size, (255, 255, 255, 0))
    ImageDraw.Draw(img).ellipse((5, 5, size[0] - 5, size[1] - 5), outline=color, width=6)
    buf = io.BytesIO()
    img.save(buf, 'PNG')
    return SimpleUploadedFile('x.png', buf.getvalue(), content_type='image/png')


@override_settings(MEDIA_ROOT=tempfile.mkdtemp(), BANGLADESH_PI_PRIVATE_ROOT=tempfile.mkdtemp(),
                   BANGLADESH_PI_SEAL_USERS=['md'])
class CommercialInvoiceTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.md = User.objects.create_user('md', password='x')
        self.staff = User.objects.create_user('staff1', password='x')
        self.client.force_login(self.md)
        self.pi = BangladeshPI.objects.create(
            ref_suffix='07A', country_of_origin='Italy', bank_freight_charges=Decimal('1000'),
            freight_charges=Decimal('1800'), add_signature=True, add_stamp=True)
        BangladeshPIItem.objects.create(
            pi=self.pi, position=0, kind='heading',
            description='ARISTON BRAND ELECTRIC STORAGE WATER HEATERS (HS CODE NO. - 8516.10.90)')
        BangladeshPIItem.objects.create(pi=self.pi, position=1, code='3100635', description='ANDRIS RS 30/3',
                                        qty=540, unit_price=82.15, bank_unit_price=17)
        BangladeshPIItem.objects.create(pi=self.pi, position=2, code='3201438', description='PRO1R 50 H/5',
                                        qty=85, unit_price=91.19, bank_unit_price=23)
        BangladeshPIItem.objects.create(pi=self.pi, position=3, code='FREE1', description='FREE SAMPLE',
                                        qty=2, is_foc=True)
        self.url = reverse('bangladeshpi:ci_edit', args=[self.pi.pk])

    def _text(self, user=None):
        if user:
            self.client.force_login(user)
        r = self.client.get(reverse('bangladeshpi:ci_pdf', args=[self.pi.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.content.startswith(b'%PDF'))
        doc = fitz.open(stream=r.content, filetype='pdf')
        return doc, '\n'.join(p.get_text() for p in doc)

    def test_needs_bank_prices_and_login(self):
        self.pi.items.filter(code='3100635').update(bank_unit_price=None)
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.assertFalse(BangladeshCommercialInvoice.objects.exists())
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_created_from_pi_as_snapshot(self):
        self.assertEqual(self.client.get(self.url).status_code, 200)
        ci = BangladeshCommercialInvoice.objects.get()
        self.assertEqual(ci.invoice_no, 'BD/IMAA/2026/07A')
        self.assertEqual(ci.hs_code, '8516.10.90')
        self.assertEqual(ci.freight_charges, Decimal('1000'))
        codes = [l.code for l in ci.lines.all() if l.kind == 'item']
        self.assertEqual(codes, ['3100635', '3201438'])                     # FOC row left out
        self.assertEqual(ci.cfr_total, Decimal('540') * 17 + Decimal('85') * 23)
        self.assertEqual(ci.fob_total, ci.cfr_total - 1000)
        self.assertTrue(ci.add_signature and ci.add_stamp)                  # defaults from the PI
        # editing the PI afterwards does not change the issued invoice
        self.pi.items.filter(code='3100635').update(qty=1)
        self.client.get(self.url)
        ci.refresh_from_db()
        self.assertEqual(ci.lines.get(code='3100635').qty, 540)

    def test_save_fields_and_pdf_content(self):
        self.client.get(self.url)
        ci = BangladeshCommercialInvoice.objects.get()
        data = {
            'invoice_date': '2026-11-20', 'comm_ref_no': '25', 'to_order_of': 'NATIONAL CREDIT BANK\nAGRABAD BRANCH',
            'packages': '635', 'lc_number': '161124010026', 'lc_date': '2024-01-31',
            'container_no': 'EMCU6234419', 'gross_weight': '7962.50', 'net_weight': '7270.00', 'volume': '66.66',
            'hs_code': '8516.10.90', 'add_signature': 'on', 'add_stamp': 'on',
        }
        for l in ci.lines.filter(kind='item'):
            data.update({f'pack_{l.pk}': '540', f'gross_{l.pk}': '6210.00', f'net_{l.pk}': '5670.00'})
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        ci.refresh_from_db()
        self.assertEqual((ci.comm_ref_no, ci.packages, ci.container_no), ('25', '635', 'EMCU6234419'))
        self.assertEqual(ci.gross_weight, Decimal('7962.50'))

        doc, text = self._text()
        for needle in ('COMMERCIAL INVOICE', 'INVOICE NO', 'BD/IMAA/2026/07A', 'IS100092', '20.11.2024'[:0] + '20.11.2026',
                       'TO THE ORDER OF', 'AGRABAD BRANCH', 'NOTIFY', 'M/S.IMAA CORPORATION',
                       'CFR CHATTOGRAM SEAPORT, BANGLADESH', 'CARDBOARD BOXES', '635',
                       'LETTER OF CREDIT AT SIGHT', '161124010026', '31.01.2024', '1X40 HQ FCL', 'EMCU6234419',
                       '7,962.50', '7,270.00', '66.66', 'ANDRIS RS 30/3', '9,180.00', 'PZ',
                       'FOB CHARGES', 'FREIGHT PREPAID', 'SHIPPING MARK', 'ALSO NOTIFY', 'NASHEER AHAMMAD'):
            self.assertIn(needle, text, needle)
        self.assertEqual(text.count('AGRABAD BRANCH'), 2)       # TO THE ORDER OF and ALSO NOTIFY show the same address
        self.assertNotIn('DOMINION PLAZA', text)
        self.assertIn('000483386-0202', text)                   # default issuing bank BIN
        ci.issuing_bank_bin = '000111222-0303'
        ci.save()
        self.assertIn('000111222-0303', self._text()[1])
        self.assertNotIn('FREE SAMPLE', text)
        self.assertIn('85161090 : ARISTON BRAND ELECTRIC STORAGE WATER HEATERS', text)
        self.assertNotIn('TIN NO.:', text)             # issuing bank TIN left blank
        self.assertIn('260318110056219', text)          # default IRC number
        self.assertIn('000514371-0510', text)           # applicant BIN default
        self.assertNotIn('000514371-0503', text)
        self.assertNotIn('E-BIN', text)                 # plain labels unless ticked
        self.assertNotIn('Page 1/1', text)
        # order: CFR total, freight, FOB
        i1, i2, i3 = (text.index(k) for k in ('CFR CHATTOGRAM, BANGLADESH', 'FREIGHT CHARGES', 'FOB CHARGES'))
        self.assertTrue(i1 < i2 < i3)
        self.assertIn(f'{ci.fob_total:,.2f}', text)
        self.assertEqual(len(doc), 1)

    def test_edited_invoice_number_and_bank_tin(self):
        self.client.get(self.url)
        self.client.post(self.url, {'invoice_date': '2026-11-20', 'invoice_no': 'INV/55',
                                    'issuing_bank_tin': '555666777', 'irc_number': '999000111', 'pi_date': '2026-10-16', 'heading_code': '85161080', 'use_e_labels': 'on'})
        self.client.post(self.url, {'action': 'refresh'})
        ci = BangladeshCommercialInvoice.objects.get()
        self.assertEqual((ci.invoice_no, ci.pi_ref_no), ('INV/55', 'BD/IMAA/2026/07A'))
        _, text = self._text()
        self.assertIn('INV/55', text)
        self.assertIn('TIN NO.: 555666777', text)
        self.assertIn('999000111', text)
        self.assertIn('E-BIN: 000514371-0510', text)
        self.assertIn('E-TIN NO: 792633731293', text)
        self.assertIn('85161080 : ARISTON BRAND', text)    # typed heading code
        self.assertEqual(text.count('16.10.2026'), 2)      # edited PI date: both places, kept after refresh
        self.assertNotIn('260318110056219', text)
        self.client.post(self.url, {'invoice_date': '2026-11-20', 'invoice_no': ''})
        ci.refresh_from_db()
        self.assertEqual(ci.invoice_no, 'INV/55')      # a blank number is ignored

    def test_no_freight_shows_only_cfr_total(self):
        self.pi.bank_freight_charges = 0
        self.pi.save()
        self.client.get(self.url)
        _, text = self._text()
        self.assertIn('CFR CHATTOGRAM, BANGLADESH', text)
        self.assertNotIn('FOB CHARGES', text)

    def test_refresh_keeps_weights(self):
        self.client.get(self.url)
        ci = BangladeshCommercialInvoice.objects.get()
        line = ci.lines.get(code='3100635')
        line.pack, line.gross_kg = 540, Decimal('6210')
        line.save()
        self.pi.items.filter(code='3100635').update(qty=600)
        self.client.post(self.url, {'action': 'refresh'})
        ci.refresh_from_db()
        line = ci.lines.get(code='3100635')
        self.assertEqual(line.qty, 600)
        self.assertEqual((line.pack, line.gross_kg), (540, Decimal('6210')))

    def test_signature_stamp_only_for_authorised_users(self):
        self.client.post(reverse('bangladeshpi:seal_settings'), {'signature': _png('blue'), 'stamp': _png('purple', (200, 200))})
        self.client.get(self.url)
        doc_md, _ = self._text()
        doc_staff, _ = self._text(self.staff)
        self.assertGreater(len(doc_md[-1].get_images()), len(doc_staff[-1].get_images()))
        # a non-authorised user cannot switch the choice off
        self.client.post(self.url, {'invoice_date': '2026-11-20'})
        ci = BangladeshCommercialInvoice.objects.get()
        self.assertTrue(ci.add_signature and ci.add_stamp)

    def test_list_has_button_and_pi_pdf_unaffected(self):
        html = self.client.get(reverse('bangladeshpi:list')).content.decode()
        self.assertIn('Commercial Invoice', html)
        self.assertEqual(self.client.get(reverse('bangladeshpi:pdf', args=[self.pi.pk]), {'copy': 'bank'}).status_code, 200)
        self.assertEqual(self.client.get(reverse('bangladeshpi:pdf', args=[self.pi.pk])).status_code, 200)


class FlashAutoCloseTests(TestCase):
    def test_flash_messages_have_auto_close_script(self):
        user = get_user_model().objects.create_user('someone', password='x')
        self.client.force_login(user)
        html = self.client.post(reverse('bangladeshpi:new'), {'ref_suffix': ''}, follow=True).content.decode()
        self.assertIn("document.querySelectorAll('#flashStack .flash')", html)
        self.assertIn('setTimeout(close', html)


@override_settings(MEDIA_ROOT=tempfile.mkdtemp(), BANGLADESH_PI_PRIVATE_ROOT=tempfile.mkdtemp(),
                   BANGLADESH_PI_SEAL_USERS=['md'])
class PackingListTests(TestCase):
    def setUp(self):
        self.md = get_user_model().objects.create_user('md', password='x')
        self.client.force_login(self.md)
        self.pi = BangladeshPI.objects.create(ref_suffix='07A', country_of_origin='Italy')
        BangladeshPIItem.objects.create(pi=self.pi, position=0, code='3100635', description='ANDRIS RS 30/3',
                                        qty=540, unit_price=82.15, bank_unit_price=17)
        BangladeshPIItem.objects.create(pi=self.pi, position=1, code='FREE1', description='FREE SAMPLE',
                                        qty=2, is_foc=True)
        self.pdf = reverse('bangladeshpi:pl_pdf', args=[self.pi.pk])
        self.edit = reverse('bangladeshpi:ci_edit', args=[self.pi.pk])

    def _text(self):
        r = self.client.get(self.pdf)
        self.assertEqual(r.status_code, 200)
        doc = fitz.open(stream=r.content, filetype='pdf')
        return doc, '\n'.join(p.get_text() for p in doc)

    def test_redirects_until_invoice_exists_then_pdf(self):
        self.assertEqual(self.client.get(self.pdf).status_code, 302)
        self.client.get(self.edit)
        line = BangladeshCommercialInvoice.objects.get().lines.get()
        self.client.post(self.edit, {
            'invoice_date': '2026-11-20', 'our_delivery': '25', 'ref_our_ord_no': '26', 'packages': '635',
            f'pack_{line.pk}': '540', f'gross_{line.pk}': '6210.00', f'net_{line.pk}': '5670.00'})
        doc, text = self._text()
        for needle in ('PACKING LIST', 'BD/IMAA/2026/PL/07A', 'ANDRIS RS 30/3', '6,210.00', '5,670.00',
                       '85161090 : ARISTON BRAND ELECTRIC STORAGE WATER HEATERS', 'OUR DELIVERY', 'BD/IMAA/2026/07A', 'ALSO NOTIFY'):
            self.assertIn(needle, text, needle)
        for banned in ('FREE SAMPLE', '(USD)', 'FOB CHARGES', 'CFR CHATTOGRAM, BANGLADESH', '9,180.00'):
            self.assertNotIn(banned, text, banned)
        self.assertEqual(len(doc), 1)

    def test_typed_number_and_commercial_invoice_unchanged(self):
        self.client.get(self.edit)
        self.client.post(self.edit, {'invoice_date': '2026-11-20', 'pl_no': '01/PL/2026/25'})
        self.assertIn('01/PL/2026/25', self._text()[1])
        r = self.client.get(reverse('bangladeshpi:ci_pdf', args=[self.pi.pk]))
        t2 = '\n'.join(p.get_text() for p in fitz.open(stream=r.content, filetype='pdf'))
        self.assertIn('COMMERCIAL INVOICE', t2)
        self.assertIn('9,180.00', t2)


class EditableWordingTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_user('staff2', password='x'))

    def _invoice(self, suffix):
        pi = BangladeshPI.objects.create(ref_suffix=suffix, country_of_origin='Italy')
        BangladeshPIItem.objects.create(pi=pi, position=0, code='A1', description='HEATER',
                                        qty=1, unit_price=10, bank_unit_price=5)
        url = reverse('bangladeshpi:ci_edit', args=[pi.pk])
        response = self.client.get(url)
        return pi, url, response

    def _text(self, pi, name):
        r = self.client.get(reverse(f'bangladeshpi:{name}', args=[pi.pk]))
        return '\n'.join(p.get_text() for p in fitz.open(stream=r.content, filetype='pdf'))

    def test_defaults_shown_edited_and_carried_forward(self):
        old_pi, old_url, _ = self._invoice('01')
        pi, url, response = self._invoice('02')
        html = response.content.decode()
        for needle in ('M/S.IMAA CORPORATION', 'DESCRIPTION OF GOODS', '{pi_no}', '{applicant_bin}'):
            self.assertIn(needle, html)
        shown = response.context['wording']
        # saving the shown text unchanged stores nothing
        self.client.post(url, {'invoice_date': '2026-12-21', **shown})
        ci = BangladeshCommercialInvoice.objects.get(pi=pi)
        self.assertEqual((ci.notify_text, ci.goods_text, ci.legal_text), ('', '', ''))

        self.client.post(url, {'invoice_date': '2026-12-21', 'notify_text': 'NEW NOTIFY CO\r\nDHAKA',
                               'goods_text': shown['goods_text'] + '\r\nEXTRA <GOODS> {pi_no}',
                               'legal_text': 'CUSTOM **BIN {applicant_bin}** {typo}'})
        for name in ('ci_pdf', 'pl_pdf'):
            text = self._text(pi, name)
            for needle in ('NEW NOTIFY CO', 'EXTRA <GOODS> BD/IMAA/2026/02', 'CUSTOM BIN 000514371-0510 {typo}'):
                self.assertIn(needle, text, (name, needle))
            self.assertNotIn('M/S.IMAA', text)

        new_pi, new_url, _ = self._invoice('03')
        self.assertIn('NEW NOTIFY CO', self._text(new_pi, 'ci_pdf'))        # future invoice
        self.assertIn('EXTRA <GOODS> BD/IMAA/2026/03', self._text(new_pi, 'ci_pdf'))
        self.assertIn('M/S.IMAA', self._text(old_pi, 'ci_pdf'))             # earlier invoice unchanged

        # emptying a box brings the original back, also for later invoices
        self.client.post(new_url, {'invoice_date': '2026-12-21', 'notify_text': ''})
        self.assertIn('M/S.IMAA', self._text(new_pi, 'ci_pdf'))
        last_pi = self._invoice('04')[0]
        self.assertIn('M/S.IMAA', self._text(last_pi, 'ci_pdf'))

"""Sending an approved request to its suppliers: the PDF (in the quotation format) and the email.

The PDF shows what was entered on the form. Each supplier gets only their own items; the requester, approvals,
stock and other suppliers are never on it.
"""
import logging
from io import BytesIO
from xml.sax.saxutils import escape

from django.conf import settings
from django.core.mail import EmailMessage, get_connection
from django.utils import timezone
from PyPDF2 import PdfReader, PdfWriter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import BaseDocTemplate, Frame, PageTemplate, Paragraph, Spacer, Table, TableStyle

from quotation.pdf_utils import clean_pdf
# Only read from the sales quotation PDF (quotations/<id>/details/), so letterhead and styles stay the same as it.
from so import quotation_pdf_new as qtn

log = logging.getLogger(__name__)

FROM_NAME = 'Junaid World'


def supplier_key(name):
    return ' '.join((name or '').split()).lower()


def supplier_groups(pr):
    """The request's lines per supplier. The key '' holds the lines that have no supplier."""
    groups = {}
    for line in pr.lines.all():
        group = groups.setdefault(supplier_key(line.supplier), {'name': line.supplier, 'lines': []})
        group['lines'].append(line)
    return groups


def is_configured():
    return bool(settings.PURCHASE_EMAIL_HOST and settings.PURCHASE_EMAIL_USER and settings.PURCHASE_EMAIL_PASSWORD)


NAVY = colors.HexColor('#1F2A5C')
RULE = colors.HexColor('#C9CDD8')
SHADE = colors.HexColor('#F2F3F7')


def _multiline(value, style):
    return Paragraph(escape(str(value)).replace('\n', '<br/>'), style)


def _details(pr, supplier):
    """What was entered on the form, plus the request number and date to quote it by."""
    cells = [('Request No.', pr.number), ('Date', timezone.localdate().strftime('%d.%m.%Y'))]
    if supplier:
        cells.append(('Supplier', supplier))
    cells.append(('Required Date', pr.needed_by.strftime('%d.%m.%Y')))
    for label, value in (('Branch', pr.branch), ('Department', pr.department)):
        if value:
            cells.append((label, value.name))
    if len(cells) % 2:
        cells.append(('', ''))
    rows = [[Paragraph(cells[i][0], qtn.S_LBL), qtn._val(cells[i][1]),
             Paragraph(cells[i + 1][0], qtn.S_LBL), qtn._val(cells[i + 1][1])] for i in range(0, len(cells), 2)]
    style = [('BOX', (0, 0), (-1, -1), 0.8, NAVY), ('LINEBELOW', (0, 0), (-1, -2), 0.4, RULE),
             ('BACKGROUND', (0, 0), (0, -1), SHADE), ('BACKGROUND', (2, 0), (2, -1), SHADE),
             ('VALIGN', (0, 0), (-1, -1), 'TOP'),
             ('TOPPADDING', (0, 0), (-1, -1), 5), ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
             ('LEFTPADDING', (0, 0), (-1, -1), 7), ('RIGHTPADDING', (0, 0), (-1, -1), 7)]
    if pr.remarks:
        style += [('LINEBELOW', (0, -1), (-1, -1), 0.4, RULE), ('SPAN', (1, len(rows)), (3, len(rows)))]
        rows.append([Paragraph('Remarks', qtn.S_LBL), _multiline(pr.remarks, qtn.S_VAL), '', ''])
        style.append(('BACKGROUND', (0, len(rows) - 1), (0, len(rows) - 1), SHADE))
    table = Table(rows, colWidths=[qtn.CONTENT_W * w for w in (0.15, 0.38, 0.15, 0.32)], splitInRow=1)
    table.setStyle(TableStyle(style))
    return table


def _items(lines):
    head_center = ParagraphStyle('prheadc', parent=qtn.S_HEAD_C, textColor=colors.white, fontSize=7.5, leading=9)
    head_left = ParagraphStyle('prheadl', parent=head_center, alignment=0)
    heads = (('#', head_center), ('ITEM CODE', head_center), ('DESCRIPTION', head_left), ('UPC CODE', head_center),
             ('ITEM TYPE', head_center), ('QTY', head_center))
    rows = [[Paragraph(title, style) for title, style in heads]]
    for number, line in enumerate(lines, start=1):
        description = '<br/>'.join(escape(part) for part in (line.description, line.details) if part)
        rows.append([
            Paragraph(str(number), qtn.S_CELL_C),
            Paragraph('NEW' if line.is_new else escape(line.item_code), qtn.S_CELL_C),
            Paragraph(description, qtn.S_CELL),
            Paragraph(escape(line.upc), qtn.S_CELL_C),
            Paragraph(line.get_item_type_display() or '-', qtn.S_CELL_C),
            Paragraph(f'{line.quantity.normalize():,f}', qtn.S_CELL_C),
        ])
    weights = (22, 66, 250, 80, 62, 45)
    table = Table(rows, colWidths=[qtn.CONTENT_W * w / sum(weights) for w in weights], repeatRows=1)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), NAVY),
        ('GRID', (0, 0), (-1, -1), 0.4, RULE),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 5), ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('LEFTPADDING', (0, 0), (-1, -1), 4), ('RIGHTPADDING', (0, 0), (-1, -1), 4),
    ]))
    return table


def build_supplier_pdf(pr, supplier, lines):
    cfg = qtn.DIVISION_CONFIG['JUNAID']
    story = [Paragraph('<u>PURCHASE REQUEST</u>', qtn.S_TITLE), Spacer(1, 10), _details(pr, supplier),
             Spacer(1, 12), _items(lines)]
    if pr.payment_terms:
        story += [Spacer(1, 14), qtn._section('PAYMENT TERMS', [
            [Paragraph(f'{number}.&nbsp;&nbsp;{escape(label)}: {escape(note)}', qtn.S_POINT)]
            for number, (label, note) in enumerate(pr.payment_terms, start=1)])]

    body = BytesIO()
    doc = BaseDocTemplate(body, pagesize=A4, leftMargin=qtn.MARGIN_X, rightMargin=qtn.MARGIN_X,
                          topMargin=cfg['top'], bottomMargin=cfg['bottom'], title=f'Purchase Request {pr.number}')
    frame = Frame(qtn.MARGIN_X, cfg['bottom'], qtn.CONTENT_W, qtn.PAGE_H - cfg['top'] - cfg['bottom'],
                  leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    doc.addPageTemplates([PageTemplate(id='main', frames=[frame])])
    doc.build(story)
    body.seek(0)

    writer = PdfWriter()
    for page in PdfReader(body).pages:
        base = qtn._letterhead_page(cfg)
        base.merge_page(page)
        writer.add_page(base)
    out = BytesIO()
    writer.write(out)
    return clean_pdf(out.getvalue())


def build_export_pdf(pr):
    """The PDF button: exactly the pages each supplier would get, one supplier after another, in one file."""
    writer = PdfWriter()
    for group in supplier_groups(pr).values():
        for page in PdfReader(BytesIO(build_supplier_pdf(pr, group['name'], group['lines']))).pages:
            writer.add_page(page)
    writer.add_metadata({'/Title': f'Purchase Request {pr.number}'})
    out = BytesIO()
    writer.write(out)
    return clean_pdf(out.getvalue())


def send(*, to, cc, subject, message, pdf, filename):
    """Returns the error text, or '' when the mail was accepted. Never raises."""
    sender = settings.PURCHASE_EMAIL_USER
    try:
        connection = get_connection(
            host=settings.PURCHASE_EMAIL_HOST, port=settings.PURCHASE_EMAIL_PORT, username=sender,
            password=settings.PURCHASE_EMAIL_PASSWORD, use_tls=settings.PURCHASE_EMAIL_USE_TLS, timeout=30)
        email = EmailMessage(subject=subject, body=message, from_email=f'{FROM_NAME} <{sender}>',
                             to=to, cc=cc or None, reply_to=[sender], connection=connection)
        email.attach(filename, pdf, 'application/pdf')
        email.send(fail_silently=False)
    except Exception as e:
        log.exception('Purchase request email failed')
        return f'{type(e).__name__}: {e}'[:500]
    return ''

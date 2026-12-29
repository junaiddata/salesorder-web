"""Excel export for the Monthly Purchase Cost "Import / Local" tab (same numbers as the screen)."""
import calendar
from io import BytesIO

from django.http import HttpResponse
from django.utils import timezone

MONTHS = [calendar.month_abbr[m] for m in range(1, 13)]
NOTE = 'Value without VAT, after invoice discounts. Credit memos are subtracted. Cancelled documents are not counted.'
POPUP_TITLES = ['Supplier', 'Brand', 'Type', 'Value']


def _text(cell, value):
    cell.value = str(value)
    cell.data_type = 's'   # always text: a value starting with = + - @ must never run as a formula


def _attachment(content, content_type, name, extension):
    resp = HttpResponse(content, content_type=content_type)
    stamp = timezone.localtime().strftime('%Y%m%d_%H%M')
    resp['Content-Disposition'] = f'attachment; filename="{name}_{stamp}.{extension}"'
    resp['Cache-Control'] = 'private, no-store'
    return resp


def _popup_cells(row):
    return [row['supplier'], ', '.join(row['brands']), 'Import' if row['kind'] == 'import' else 'Local']


def _popup_filename(title):
    return '_'.join(title.replace('-', ' ').split()) + '_Purchases'


def popup_xlsx_response(rows, title, filter_lines):
    """Excel of one screen popup: supplier, brands, type and value, with a total."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = 'Suppliers'
    ws.append(POPUP_TITLES)
    for c in ws[1]:
        c.font = Font(bold=True, color='FFFFFF')
        c.fill = PatternFill('solid', fgColor='2C5530')
    for row in rows:
        ws.append([None, None, None, float(row['value'])])
        n = ws.max_row
        for i, value in enumerate(_popup_cells(row), 1):
            _text(ws.cell(row=n, column=i), value)
        for c in ws[n]:
            c.alignment = Alignment(vertical='top', wrap_text=c.column <= 2)
        ws.cell(row=n, column=4).number_format = '#,##0.00'
    ws.append(['Total', None, None, float(sum(r['value'] for r in rows))])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    ws.cell(row=ws.max_row, column=4).number_format = '#,##0.00'
    ws.append([])
    for label, value in [('Report', title)] + filter_lines + [('Note', NOTE)]:
        ws.append([label, None])
        _text(ws.cell(row=ws.max_row, column=2), value)
    for col, width in zip('ABCD', (55, 60, 10, 18)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = 'A2'

    out = BytesIO()
    wb.save(out)
    return _attachment(out.getvalue(), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                       _popup_filename(title), 'xlsx')


def popup_pdf_response(rows, title, filter_lines):
    """PDF of one screen popup: supplier, brands, type and value, with a total."""
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    base = getSampleStyleSheet()['Normal']
    cell = ParagraphStyle('ip', parent=base, fontSize=8, leading=10)
    heading = ParagraphStyle('ipt', parent=base, fontName='Helvetica-Bold', fontSize=13, leading=17)

    data = [POPUP_TITLES]
    for row in rows:
        data.append([Paragraph(escape(str(v)), cell) for v in _popup_cells(row)] + [f"{row['value']:,.2f}"])
    data.append(['Total', '', '', f"{sum(r['value'] for r in rows):,.2f}"])
    # splitInRow: a supplier with a very long brand list may be taller than one page
    table = Table(data, colWidths=[68 * mm, 80 * mm, 16 * mm, 30 * mm], repeatRows=1, splitInRow=1)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2C5530')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 8),
        ('ALIGN', (-1, 0), (-1, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#CBD5E1')),
    ]))

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(colors.HexColor('#64748B'))
        canvas.drawRightString(A4[0] - 8 * mm, 5 * mm, f'Page {doc.page}')
        canvas.restoreState()

    sub = '   |   '.join(f'{k}: {v}' for k, v in filter_lines) + \
        '   |   ' + timezone.localtime().strftime('%d %b %Y %H:%M')
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=8 * mm, rightMargin=8 * mm,
                            topMargin=8 * mm, bottomMargin=11 * mm, title=title)
    doc.build([Paragraph(escape(title), heading), Paragraph(escape(sub), cell), Paragraph(NOTE, cell),
               Spacer(1, 4 * mm), table], onFirstPage=footer, onLaterPages=footer)
    return _attachment(buf.getvalue(), 'application/pdf', _popup_filename(title), 'pdf')


def xlsx_response(report, year, filter_lines):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()

    def header(ws, titles):
        ws.append(titles)
        for c in ws[ws.max_row]:
            c.font = Font(bold=True, color='FFFFFF')
            c.fill = PatternFill('solid', fgColor='2C5530')

    def text(cell, value):
        cell.value = str(value)
        cell.data_type = 's'   # always text: a value starting with = + - @ must never run as a formula

    def line(ws, labels, row, bold=False):
        ws.append([None] * len(labels) + [float(v) for v in row['months']] + [float(row['total'])])
        n = ws.max_row
        for i, value in enumerate(labels, 1):
            text(ws.cell(row=n, column=i), value)
        for cell in ws[n]:
            if cell.column > len(labels):
                cell.number_format = '#,##0.00'
            if bold:
                cell.font = Font(bold=True)

    ws = wb.active
    ws.title = 'Summary'
    header(ws, ['Type'] + MONTHS + ['Total'])
    for row in report['summary']:
        line(ws, [row['label']], row, bold=row['key'] == 'all')
    ws.append([])
    for label, value in filter_lines + [('Note', 'Value without VAT, after invoice discounts. Credit memos are subtracted. Cancelled documents are not counted.')]:
        ws.append([label, None])
        text(ws.cell(row=ws.max_row, column=2), value)
    ws.column_dimensions['A'].width = 18
    for col in 'BCDEFGHIJKLMN':
        ws.column_dimensions[col].width = 15

    wd = wb.create_sheet('By Supplier and Brand')
    header(wd, ['Type', 'Supplier Code', 'Supplier', 'Brand'] + MONTHS + ['Total'])
    for row in report['details']:
        line(wd, ['Import' if row['kind'] == 'import' else 'Local',
                  row['supplier_code'], row['supplier'], row['brand']], row)
    for col, width in zip('ABCD', (9, 14, 45, 24)):
        wd.column_dimensions[col].width = width
    for col in 'EFGHIJKLMNOPQ':
        wd.column_dimensions[col].width = 13
    wd.freeze_panes = 'E2'

    out = BytesIO()
    wb.save(out)
    resp = HttpResponse(out.getvalue(),
                        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    stamp = timezone.localtime().strftime('%Y%m%d_%H%M')
    resp['Content-Disposition'] = f'attachment; filename="Import_Local_Purchases_{year}_{stamp}.xlsx"'
    return resp


def pdf_response(report, year, filter_lines):
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A3, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    base = getSampleStyleSheet()['Normal']
    cell = ParagraphStyle('il', parent=base, fontSize=7, leading=8.6)
    title = ParagraphStyle('ilt', parent=base, fontName='Helvetica-Bold', fontSize=14, leading=18)
    head = ParagraphStyle('ilh', parent=base, fontName='Helvetica-Bold', fontSize=11, leading=14)
    page = landscape(A3)
    usable = page[0] - 16 * mm

    def num(v):
        return f'{v:,.2f}'

    def table(titles, labels_of, rows, label_widths, bold_key=None):
        data = [titles]
        for row in rows:
            data.append([Paragraph(escape(str(v)), cell) for v in labels_of(row)]
                        + [num(v) for v in row['months']] + [num(row['total'])])
        month_w = (usable - sum(label_widths)) / 13
        t = Table(data, colWidths=list(label_widths) + [month_w] * 13, repeatRows=1)
        style = [
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2C5530')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, -1), 7),
            ('ALIGN', (len(label_widths), 0), (-1, -1), 'RIGHT'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#CBD5E1')),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F8FAFC')]),
        ]
        for i, row in enumerate(rows, 1):
            if bold_key and row['key'] == bold_key:
                style.append(('FONTNAME', (0, i), (-1, i), 'Helvetica-Bold'))
        t.setStyle(TableStyle(style))
        return t

    summary = table(['Type'] + MONTHS + ['Total'], lambda r: [r['label']],
                    report['summary'], [40 * mm], bold_key='all')
    details = table(['Type', 'Supplier Code', 'Supplier', 'Brand'] + MONTHS + ['Total'],
                    lambda r: ['Import' if r['kind'] == 'import' else 'Local',
                               r['supplier_code'], r['supplier'], r['brand']],
                    report['details'], [16 * mm, 24 * mm, 70 * mm, 45 * mm])

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(colors.HexColor('#64748B'))
        canvas.drawRightString(page[0] - 8 * mm, 5 * mm, f'Page {doc.page}')
        canvas.restoreState()

    sub = '   |   '.join(f'{k}: {v}' for k, v in filter_lines) + \
        '   |   ' + timezone.localtime().strftime('%d %b %Y %H:%M')
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=page, leftMargin=8 * mm, rightMargin=8 * mm,
                            topMargin=8 * mm, bottomMargin=11 * mm, title='Import / Local Purchases')
    doc.build([Paragraph(f'Import / Local Purchases {year}', title),
               Paragraph(escape(sub), cell),
               Paragraph('Value without VAT, after invoice discounts. Credit memos are subtracted. Cancelled documents are not counted.', cell),
               Spacer(1, 3 * mm), Paragraph('Summary', head), Spacer(1, 2 * mm), summary,
               Spacer(1, 6 * mm), Paragraph('By Supplier and Brand', head), Spacer(1, 2 * mm), details],
              onFirstPage=footer, onLaterPages=footer)
    resp = HttpResponse(buf.getvalue(), content_type='application/pdf')
    stamp = timezone.localtime().strftime('%Y%m%d_%H%M')
    resp['Content-Disposition'] = f'attachment; filename="Import_Local_Purchases_{year}_{stamp}.pdf"'
    resp['Cache-Control'] = 'private, no-store'
    return resp

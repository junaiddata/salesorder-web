"""PDF and Excel download of one approved request, for the purchase team."""
from io import BytesIO
from xml.sax.saxutils import escape

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

COLUMNS = ['#', 'Item Code', 'Description', 'UPC', 'Required Qty']


def _header_rows(pr):
    rows = [
        ('Request No', pr.number),
        ('Status', pr.get_status_display()),
        ('Requester', pr.requester_name),
        ('Branch', pr.branch.name if pr.branch else '-'),
        ('Department', pr.department.name if pr.department else '-'),
        ('Request Date', timezone.localtime(pr.created_at).strftime('%d-%b-%Y')),
        ('Required Date', pr.needed_by.strftime('%d-%b-%Y')),
    ]
    if pr.decided_by:
        rows.append(('Approved by', pr.decided_by.get_full_name() or pr.decided_by.username))
    if pr.remarks:
        rows.append(('Remarks', pr.remarks))
    return rows


def build_excel(pr):
    wb = Workbook()
    ws = wb.active
    ws.title = 'Purchase Request'

    def write(row, column, value):
        cell = ws.cell(row=row, column=column, value=value)
        if isinstance(value, str):
            cell.data_type = 's'    # typed text starting with "=" must never run as a formula
        return cell

    row = 1
    for label, value in _header_rows(pr):
        write(row, 1, label).font = Font(bold=True)
        write(row, 2, value).alignment = Alignment(horizontal='left', vertical='top')
        row += 1

    row += 1
    for column, title in enumerate(COLUMNS, start=1):
        cell = write(row, column, title)
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='002A85')

    for number, line in enumerate(pr.lines.all(), start=1):
        row += 1
        write(row, 1, number)
        write(row, 2, 'NEW' if line.is_new else line.item_code)
        write(row, 3, ' - '.join(filter(None, [line.description, line.details])))
        write(row, 4, line.upc)
        write(row, 5, float(line.quantity)).number_format = '#,##0.##'

    for letter, width in zip('ABCDE', (16, 22, 60, 20, 14)):
        ws.column_dimensions[letter].width = width

    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def build_pdf(pr):
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=14 * mm, rightMargin=14 * mm,
                            topMargin=14 * mm, bottomMargin=14 * mm, title=pr.number)
    styles = getSampleStyleSheet()
    normal = styles['BodyText']

    def text(value):
        return Paragraph(escape(str(value)).replace('\n', '<br/>'), normal)

    header = Table([[text(label), text(value)] for label, value in _header_rows(pr)],
                   colWidths=[35 * mm, 147 * mm], hAlign='LEFT')
    header.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP')]))

    data = [COLUMNS] + [
        [str(number), text('NEW' if line.is_new else line.item_code),
         text('\n'.join(filter(None, [line.description, line.details]))), text(line.upc), f'{line.quantity:,.2f}']
        for number, line in enumerate(pr.lines.all(), start=1)
    ]
    lines = Table(data, colWidths=[10 * mm, 34 * mm, 78 * mm, 32 * mm, 28 * mm], repeatRows=1)
    lines.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#002A85')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#CBD5E1')),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (-1, 0), (-1, -1), 'RIGHT'),
    ]))

    doc.build([Paragraph('Purchase Request', styles['Title']), header, Spacer(1, 6 * mm), lines])
    return buffer.getvalue()

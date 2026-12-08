"""Excel export for the Monthly Purchase Cost "Import / Local" tab (same numbers as the screen)."""
import calendar
from io import BytesIO

from django.http import HttpResponse
from django.utils import timezone

MONTHS = [calendar.month_abbr[m] for m in range(1, 13)]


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
    for label, value in filter_lines + [('Note', 'Value without VAT. Cancelled orders are not counted.')]:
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

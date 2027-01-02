"""Excel download of one approved request, for the purchase team. (The PDF is in supplier_mail.py.)"""
from io import BytesIO

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

COLUMNS = ['#', 'Item Code', 'Description', 'UPC', 'Item Type', 'Local / Import', 'Supplier', 'Required Qty',
           'Unit Price (AED)', 'Total (AED)', 'Item Remarks']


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
    # The latest approval of each level (a resubmitted request is approved again).
    approvals = {a.level_name: a for a in pr.actions.filter(approved=True, decision='').select_related('user')}
    for name, action in approvals.items():
        rows.append((f'Approved by {name}', f'{action.user_name}, {timezone.localtime(action.created_at):%d-%b-%Y %H:%M}'))
    if not approvals and pr.decided_by:    # approved before there were levels
        rows.append(('Approved by', pr.decided_by.get_full_name() or pr.decided_by.username))
    if pr.remarks:
        rows.append(('Remarks', pr.remarks))
    if pr.payment_terms:
        rows.append(('Payment Terms', '\n'.join(f'{label}: {note}' for label, note in pr.payment_terms)))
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
        write(row, 2, value).alignment = Alignment(horizontal='left', vertical='top', wrap_text='\n' in str(value))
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
        write(row, 5, line.get_item_type_display() or '-')
        write(row, 6, line.get_source_display() or '-')
        write(row, 7, line.supplier or '-')
        write(row, 8, float(line.quantity)).number_format = '#,##0.##'
        write(row, 11, line.remarks or '-')
        if line.unit_price is not None:
            write(row, 9, float(line.unit_price)).number_format = '#,##0.00'
            write(row, 10, float(line.total)).number_format = '#,##0.00'

    totals = [line.total for line in pr.lines.all() if line.total is not None]
    if totals:
        row += 1
        write(row, 9, 'Total').font = Font(bold=True)
        cell = write(row, 10, float(sum(totals)))
        cell.number_format, cell.font = '#,##0.00', Font(bold=True)

    for letter, width in zip('ABCDEFGHIJK', (16, 22, 60, 20, 14, 16, 36, 14, 18, 16, 45)):
        ws.column_dimensions[letter].width = width

    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()

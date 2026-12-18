"""View for the customer-wise quotation -> sales order conversion report (new page, read-only)."""
from io import BytesIO

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import render

from .customer_quotation_conversion import (
    CONVERTED, NOT_CONVERTED, PROBABLE, build_report, customer_key,
    PROBABLE_WINDOW_DAYS,
)
from .salesman_mapping import get_quotation_salesman_canonical_choices_sorted

STATE_LABELS = {CONVERTED: 'Converted', PROBABLE: 'Probable', NOT_CONVERTED: 'Not converted'}


def _followup_text(fu):
    if not fu:
        return ''
    out = fu.get_outcome_display() if fu.outcome else ''
    note = (fu.note or '').strip().replace('\n', ' ')
    return (out + ': ' + note[:80]).strip(': ') if (out or note) else ''


def _export_excel(summary, detail_rows):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = 'Customer summary'
    ws.append(['Customer Code', 'Customer', 'Quotations', 'Converted', 'Probable', 'Not converted',
               'Conversion %', 'Total sales orders', 'Direct orders', 'SAP quotations', 'App quotations'])
    for a in summary:
        ws.append([a['code'], a['name'], a['quotations'], a['converted'], a['probable'], a['not_converted'],
                   a['rate'] if a['rate'] is not None else '', a['orders'], a['direct'], a['sap'], a['app']])
    ws2 = wb.create_sheet('Quotations')
    ws2.append(['Source', 'Quotation No', 'Date', 'Customer Code', 'Customer', 'Salesman', 'Amount', 'Quote status',
                'Conversion', 'Sales order(s)', 'Probable order', 'Latest follow-up'])
    for r in detail_rows:
        ws2.append([r['source_label'], r['number'], r['date'], r['customer_code'], r['customer_name'], r['salesman'],
                    r['amount'], r['status'], STATE_LABELS[r['state']], ', '.join(r['orders']),
                    r['probable_order'], _followup_text(r['followup'])])
    for sheet in (ws, ws2):
        for c in sheet[1]:
            c.font = Font(bold=True)
        sheet.freeze_panes = 'A2'
    buf = BytesIO()
    wb.save(buf)
    resp = HttpResponse(buf.getvalue(),
                        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    resp['Content-Disposition'] = 'attachment; filename="customer_quotation_conversion.xlsx"'
    return resp


@login_required
def customer_quotation_conversion(request):
    source = (request.GET.get('source') or 'all').strip().lower()
    if source not in ('all', 'sap', 'app'):
        source = 'all'

    rows, summary, totals = build_report(request, source)

    cust = (request.GET.get('cust') or '').strip()
    state = (request.GET.get('state') or '').strip()
    detail_rows = rows
    cust_name = ''
    if cust:
        detail_rows = [r for r in rows if customer_key(r['customer_code'], r['customer_name']) == cust]
        if detail_rows:
            cust_name = detail_rows[0]['customer_name']
    if state in STATE_LABELS:
        detail_rows = [r for r in detail_rows if r['state'] == state]
    detail_rows = sorted(detail_rows, key=lambda r: (r['date'] is None, r['date']), reverse=False)
    detail_rows.sort(key=lambda r: r['date'].toordinal() if r['date'] else 0, reverse=True)

    if request.GET.get('export') == 'excel':
        return _export_excel(summary, detail_rows if (cust or state) else rows)

    for r in detail_rows:
        r['state_label'] = STATE_LABELS[r['state']]
        r['followup_text'] = _followup_text(r['followup'])
        r['no_followup'] = r['state'] != CONVERTED and not r['followup']

    qd = request.GET.copy()
    for k in ('cust', 'state', 'export'):
        qd.pop(k, None)
    base_query = qd.urlencode()

    return render(request, 'salesorders/customer_quotation_conversion.html', {
        'summary': summary, 'totals': totals, 'detail_rows': detail_rows if cust or state else [],
        'show_detail': bool(cust or state), 'cust': cust, 'cust_name': cust_name, 'state': state,
        'state_label': STATE_LABELS.get(state, ''),
        'source': source, 'base_query': base_query,
        'start_date': (request.GET.get('start_date') or '').strip(),
        'end_date': (request.GET.get('end_date') or '').strip(),
        'customer_q': (request.GET.get('customer') or '').strip(),
        'salesman_choices': get_quotation_salesman_canonical_choices_sorted(),
        'salesman_selected': [s for s in request.GET.getlist('salesman_filter') if s],
        'probable_days': PROBABLE_WINDOW_DAYS,
    })

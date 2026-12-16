"""
Item Monthly Sales - "Customer wise" view of the Proposed Qty for 2027 tab (?view=2027).

Read only, and separate from the item-wise tab: nothing is saved here and no other page reads it.

  * Customers: every customer with sold qty (invoices + credit memos, cancelled documents left out, same rules
    as the item-wise tab) in at least one of the Item Average Sales years (2024, 2025, 2026), per item.
  * Proposed Qty 2027 of a customer and item = (qty 2024 + qty 2025 + qty 2026) / 3, the way Avg Qty (3 yrs)
    is worked out, so the customers of an item add up to its Avg Qty (apart from rounding). Where an admin typed
    an Avg Qty for the item (whole-company view only) it is shared between the customers in proportion to
    what they bought.
  * Proposed Budget = Proposed Qty x the item's price of the 2027 tab (Last Month Avg Selling Price, a typed price
    or Purchase Cost + percentage), rounded to cents, blank for an item without a price. Prices are the
    company's, whoever looks.
  * Who: admins see every customer (Store / Salesman filters work). A salesman sees only the customers of their
    own sales. Alabama users and accounts without the 2027 tab cannot open it.
  * Clicking a customer opens a popup with the items (item_monthly_sales_customer_items, JSON); ?customer=<code>
    lists the same items inside the page (no script needed). Excel has every customer and item (or the selected
    customer); PDF has the customer list, or the items of the selected customer.
"""
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from types import SimpleNamespace
from xml.sax.saxutils import escape

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Sum
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from .item_monthly_sales_export import PDF_ROW_LIMIT
from .item_monthly_sales_qty import (BUDGET_YEAR, PLAN_VIEW, _counted_lines, _qty_text, add_selling_prices,
                                     data_request, page_access)
from .models import Items

ZERO = Decimal('0')
CENT = Decimal('0.01')


def _years():
    from .item_average_sales_views import YEARS

    return YEARS


def _request_for(request):
    """The request the customers' sales are read with: the address' filters, the user's own scope. A salesman
    has no salesman filter (they only ever see their own sales)."""
    params = request.GET.copy()
    if page_access(request.user) == 'salesman':
        params.pop('salesman', None)
    return SimpleNamespace(GET=params, user=request.user)


def customer_lines(request):
    """(lines, filters). lines = one dict per customer + item with sales in some year, as
    {customer, name, item_code, description, brand, years: [qty per year], proposed, price, budget}."""
    from .item_average_sales_views import _round, _year_filters, saved_quantities

    years = _years()
    req = _request_for(request)
    q = req.GET.get('q', '').strip().lower()
    brands = {b.strip() for b in req.GET.getlist('brand') if b and b.strip()}
    cq = req.GET.get('cq', '').strip().lower()

    sold = {}           # (customer key, item code) -> [qty per year]
    names = {}          # customer key -> (code, name)
    descs = {}          # item code -> description of a document line
    year_filters = [_year_filters(req, y) for y in years]
    for index, f in enumerate(year_filters):
        for qs, month_key in _counted_lines(f):
            head = 'invoice' if month_key.startswith('invoice') else 'credit_memo'
            lines = (qs.values('item_code', 'item_description', f'{head}__customer_code', f'{head}__customer_name')
                     .annotate(qty=Sum('quantity')).order_by())
            for ln in lines.iterator(chunk_size=5000):
                item = (ln['item_code'] or '').strip()
                code = (ln[f'{head}__customer_code'] or '').strip()
                name = (ln[f'{head}__customer_name'] or '').strip()
                if not item or not (code or name):
                    continue
                key = code or name
                if name or key not in names:
                    names[key] = (code, name or code)
                if ln['item_description']:
                    descs.setdefault(item, ln['item_description'])
                sold.setdefault((key, item), [ZERO] * len(years))[index] += ln['qty'] or ZERO

    master = {}
    for code, desc, firm in Items.objects.values_list('item_code', 'item_description', 'item_firm').iterator():
        code = (code or '').strip()
        if code:
            master[code] = (desc or '', firm or '')

    def info(item):
        desc, firm = master.get(item, ('', ''))
        return desc or descs.get(item, ''), firm

    # keep the items Brand / Search pick (the sales of a picked item stay whole, like on the item-wise tab)
    picked = {}
    for item in {i for _c, i in sold}:
        desc, firm = info(item)
        ok = (not brands or firm in brands) and (
            not q or q in item.lower() or q in desc.lower() or q in descs.get(item, '').lower())
        picked[item] = ok

    # the item totals the typed Avg Qty is shared by, over every customer (before the customer search)
    item_sum = {}
    for (_key, item), qtys in sold.items():
        item_sum[item] = item_sum.get(item, ZERO) + sum(qtys, ZERO)
    typed = saved_quantities(year_filters[0], req.user)

    prices = {}
    rows_for_price = [{'item_code': i} for i in sorted(i for i, ok in picked.items() if ok)]
    if rows_for_price:
        add_selling_prices(data_request(request), rows_for_price, only_these=True)
        prices = {r['item_code']: r['budget_price'] for r in rows_for_price}

    lines = []
    for (key, item), qtys in sold.items():
        if not picked.get(item) or not any(qtys):
            continue
        code, name = names[key]
        if cq and cq not in code.lower() and cq not in name.lower():
            continue
        total = sum(qtys, ZERO)
        if item in typed and item_sum[item]:
            proposed = _round(typed[item] * total / item_sum[item])
        else:
            proposed = _round(total / len(years))
        price = prices.get(item)
        desc, firm = info(item)
        lines.append({
            'customer': key, 'code': code, 'name': name, 'item_code': item, 'description': desc, 'brand': firm,
            'years': qtys, 'proposed': proposed, 'price': price,
            'budget': None if price is None else (proposed * price).quantize(CENT, rounding=ROUND_HALF_UP),
        })
    lines.sort(key=lambda r: (r['name'].lower(), r['customer'], -r['proposed'], r['item_code']))
    return lines, {'salesmen': year_filters[-1]['salesmen'], 'q': req.GET.get('q', '').strip(),
                   'brand_filter': sorted(brands), 'store': year_filters[0]['store'],
                   'salesman_filter': year_filters[0]['salesman_filter'], 'cq': req.GET.get('cq', '').strip()}


def customer_summary(lines):
    """One dict per customer: code, name, items, years, proposed, budget, priced, sorted by budget then qty."""
    size = len(_years())
    found = {}
    for ln in lines:
        c = found.get(ln['customer'])
        if c is None:
            c = found[ln['customer']] = {'customer': ln['customer'], 'code': ln['code'], 'name': ln['name'],
                                         'items': 0, 'years': [ZERO] * size, 'proposed': ZERO, 'budget': ZERO,
                                         'unpriced': 0}
        c['items'] += 1
        for i, v in enumerate(ln['years']):
            c['years'][i] += v
        c['proposed'] += ln['proposed']
        if ln['budget'] is None:
            c['unpriced'] += 1
        else:
            c['budget'] += ln['budget']
    return sorted(found.values(), key=lambda c: (-c['budget'], -c['proposed'], c['name'].lower()))


def _money(v):
    return '' if v is None else f'{v:,.2f}'


def _grand(customers):
    return {'customers': len(customers), 'proposed': sum((c['proposed'] for c in customers), ZERO),
            'budget': sum((c['budget'] for c in customers), ZERO)}


@login_required
def item_monthly_sales_customers(request):
    access = page_access(request.user)
    if access == 'blocked':
        return HttpResponseForbidden('This page is not available for your account.')
    if access not in ('admin', 'salesman'):
        return redirect(f"{reverse('item_monthly_sales')}?view=qty")

    lines, flt = customer_lines(request)
    customers = customer_summary(lines)
    selected = request.GET.get('customer', '').strip()
    chosen = next((c for c in customers if c['customer'] == selected), None)
    export = request.GET.get('export', '').strip().lower()
    years = _years()

    if export in ('xlsx', 'pdf'):
        scope = [ln for ln in lines if chosen is None or ln['customer'] == chosen['customer']]
        info = [('Store', flt['store'] or 'All'), ('Brand', ', '.join(flt['brand_filter']) or 'All'),
                ('Salesman', ', '.join(flt['salesman_filter']) or 'All'), ('Search', flt['q'] or '-'),
                ('Customer', (chosen['name'] if chosen else flt['cq']) or 'All')]
        if export == 'xlsx':
            return _xlsx(scope, customer_summary(scope), years, info)
        if chosen is None and len(customers) > PDF_ROW_LIMIT or chosen and len(scope) > PDF_ROW_LIMIT:
            return HttpResponse('Too many rows for one PDF. Select a customer or filter by brand first, '
                                'or download the Excel file instead.', status=400, content_type='text/plain')
        return _pdf(scope, customer_summary(scope), chosen, years, info)

    params = request.GET.copy()
    for key in ('page', 'export', 'customer'):
        params.pop(key, None)
    try:
        page_size = max(10, min(int(request.GET.get('page_size', 50)), 200))
    except ValueError:
        page_size = 50
    page_obj = Paginator(customers, page_size).get_page(request.GET.get('page'))
    detail = [ln for ln in lines if chosen and ln['customer'] == chosen['customer']]
    detail.sort(key=lambda r: (-(r['budget'] or ZERO), -r['proposed'], r['item_code']))
    plain = params.copy()
    plain.pop('view', None)
    return render(request, 'item_monthly_sales/customers.html', {
        'years': years, 'plan_view': PLAN_VIEW, 'budget_year': BUDGET_YEAR,
        'brands': list(Items.objects.exclude(item_firm__isnull=True).exclude(item_firm='')
                       .values_list('item_firm', flat=True).distinct().order_by('item_firm')),
        'salesmen': [] if access == 'salesman' else flt['salesmen'], 'only_plan': access == 'salesman',
        'filters': dict(flt, page_size=page_size), 'customers': page_obj.object_list, 'page_obj': page_obj,
        'grand': _grand(customers), 'chosen': chosen, 'detail': detail,
        'detail_total': {'proposed': sum((r['proposed'] for r in detail), ZERO),
                         'budget': sum((r['budget'] or ZERO for r in detail), ZERO),
                         'years': [sum((r['years'][i] for r in detail), ZERO) for i in range(len(years))]},
        'querystring': params.urlencode(), 'item_wise_qs': plain.urlencode(),
        'not_found': bool(selected) and chosen is None,
    })


@login_required
def item_monthly_sales_customer_items(request):
    """The items of one customer as JSON, for the popup of the customer list (same filters, same rules, read only)."""
    if page_access(request.user) not in ('admin', 'salesman'):
        return JsonResponse({'error': 'Not available for your account.'}, status=403)
    selected = request.GET.get('customer', '').strip()
    lines, _flt = customer_lines(request)
    detail = [ln for ln in lines if ln['customer'] == selected]
    if not detail:
        return JsonResponse({'error': 'This customer has no sales in the selected filters.'}, status=404)
    detail.sort(key=lambda r: (-(r['budget'] or ZERO), -r['proposed'], r['item_code']))
    size = len(_years())
    year_totals = [sum((r['years'][i] for r in detail), ZERO) for i in range(size)]
    proposed = sum((r['proposed'] for r in detail), ZERO)
    budget = sum((r['budget'] or ZERO for r in detail), ZERO)
    return JsonResponse({
        'name': detail[0]['name'], 'code': detail[0]['code'], 'years': list(_years()), 'year': BUDGET_YEAR,
        'rows': [{'item': r['item_code'], 'desc': r['description'], 'brand': r['brand'],
                  'qty': [_qty_text(v) if v else '' for v in r['years']], 'proposed': _qty_text(r['proposed']),
                  'price': _money(r['price']), 'budget': _money(r['budget'])} for r in detail],
        'total': {'qty': [_qty_text(v) if v else '' for v in year_totals], 'proposed': _qty_text(proposed),
                  'budget': _money(budget)},
        'unpriced': sum(1 for r in detail if r['budget'] is None),
    })


# ---------------------------------------------------------------- Excel / PDF

def _download(buf, content_type, ext):
    resp = HttpResponse(buf.getvalue(), content_type=content_type)
    stamp = timezone.localtime().strftime('%Y%m%d_%H%M')
    resp['Content-Disposition'] = f'attachment; filename="customer_wise_{PLAN_VIEW}_{stamp}.{ext}"'
    resp['Cache-Control'] = 'private, no-store'
    return resp


def _xlsx(lines, customers, years, info):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    head_fill = PatternFill('solid', fgColor='2C5530')
    bold = Font(bold=True)
    wb = Workbook()

    def sheet(ws, heads, rows, widths, note_rows=()):
        ws.append([f'Customer wise Proposed Qty for {BUDGET_YEAR}'])
        ws['A1'].font = Font(bold=True, size=14)
        ws.append(['   |   '.join(f'{k}: {v}' for k, v in info)
                   + f'   |   {timezone.localtime().strftime("%d %b %Y %H:%M")}'])
        ws.append([])
        ws.append(heads)
        for cell in ws[4]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = head_fill
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        for row in rows:
            ws.append(row)
        for row in note_rows:
            ws.append(row)
            for cell in ws[ws.max_row]:
                cell.font = bold
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = 'A5'

    year_heads = [f'Qty {y}' for y in years]
    ws = wb.active
    ws.title = 'Customers'
    sheet(ws, ['Customer Code', 'Customer', 'Items'] + year_heads + [f'Proposed Qty {BUDGET_YEAR}',
                                                                       f'Proposed Budget {BUDGET_YEAR}'],
          [[c['code'], c['name'], c['items']] + [float(v) for v in c['years']]
           + [float(c['proposed']), float(c['budget'])] for c in customers],
          [16, 38, 8] + [12] * len(years) + [16, 18],
          [['Total', '', sum(c['items'] for c in customers)]
           + [float(sum((c['years'][i] for c in customers), ZERO)) for i in range(len(years))]
           + [float(sum((c['proposed'] for c in customers), ZERO)), float(sum((c['budget'] for c in customers), ZERO))]]
          if customers else ())
    sheet(wb.create_sheet('Customer items'),
          ['Customer Code', 'Customer', 'Item Code', 'Description', 'Brand'] + year_heads
          + [f'Proposed Qty {BUDGET_YEAR}', 'Price', f'Proposed Budget {BUDGET_YEAR}'],
          [[r['code'], r['name'], r['item_code'], r['description'], r['brand']] + [float(v) for v in r['years']]
           + [float(r['proposed']), None if r['price'] is None else float(r['price']),
              None if r['budget'] is None else float(r['budget'])] for r in lines],
          [16, 34, 14, 40, 18] + [12] * len(years) + [16, 12, 18])
    for sheet_ in wb.worksheets:      # money / quantity formats
        for row in sheet_.iter_rows(min_row=5):
            for cell in row:
                if isinstance(cell.value, float):
                    cell.number_format = '#,##0.00'
    buf = BytesIO()
    wb.save(buf)
    return _download(buf, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'xlsx')


def _pdf(lines, customers, chosen, years, info):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    base = getSampleStyleSheet()['Normal']
    cell = ParagraphStyle('cw', parent=base, fontSize=7.5, leading=9, wordWrap='CJK')
    num = ParagraphStyle('cwn', parent=cell, alignment=2, wordWrap=None)
    hcell = ParagraphStyle('cwh', parent=cell, fontName='Helvetica-Bold', textColor=colors.white)
    hnum = ParagraphStyle('cwhr', parent=hcell, alignment=2, wordWrap=None)
    boldnum = ParagraphStyle('cwb', parent=num, fontName='Helvetica-Bold')
    boldcell = ParagraphStyle('cwbc', parent=cell, fontName='Helvetica-Bold')
    title = ParagraphStyle('cwt', parent=base, fontName='Helvetica-Bold', fontSize=14, leading=18)

    qty = lambda v: _qty_text(v) if v else '-'     # noqa: E731
    year_heads = [f'Qty {y}' for y in years]
    if chosen:
        heads = ['Item'] + year_heads + [f'Proposed<br/>Qty {BUDGET_YEAR}', 'Price', f'Proposed<br/>Budget {BUDGET_YEAR}']
        data = [[Paragraph(h, hcell if i == 0 else hnum) for i, h in enumerate(heads)]]
        for r in lines:
            data.append([Paragraph(f"<b>{escape(r['item_code'])}</b><br/>{escape(r['description'])}", cell)]
                        + [Paragraph(qty(v), num) for v in r['years']]
                        + [Paragraph(_qty_text(r['proposed']), num), Paragraph(_money(r['price']) or '-', num),
                           Paragraph(_money(r['budget']) or '-', num)])
        total = customers[0] if customers else None
        if total:
            data.append([Paragraph('Total', boldcell)] + [Paragraph(qty(v), boldnum) for v in total['years']]
                        + [Paragraph(_qty_text(total['proposed']), boldnum), '', Paragraph(_money(total['budget']), boldnum)])
        widths = [95 * mm] + [24 * mm] * len(years) + [28 * mm, 24 * mm, 32 * mm]
        heading = f"{chosen['name']} ({chosen['code']})" if chosen['code'] else chosen['name']
        count = f'{len(lines)} items'
    else:
        heads = ['Customer', 'Items'] + year_heads + [f'Proposed<br/>Qty {BUDGET_YEAR}', f'Proposed<br/>Budget {BUDGET_YEAR}']
        data = [[Paragraph(h, hcell if i == 0 else hnum) for i, h in enumerate(heads)]]
        for c in customers:
            data.append([Paragraph(f"<b>{escape(c['name'])}</b>" + (f"<br/>{escape(c['code'])}" if c['code'] else ''), cell),
                         Paragraph(str(c['items']), num)] + [Paragraph(qty(v), num) for v in c['years']]
                        + [Paragraph(_qty_text(c['proposed']), num), Paragraph(_money(c['budget']), num)])
        if customers:
            data.append([Paragraph('Total', boldcell), Paragraph(str(sum(c['items'] for c in customers)), boldnum)]
                        + [Paragraph(qty(sum((c['years'][i] for c in customers), ZERO)), boldnum)
                           for i in range(len(years))]
                        + [Paragraph(_qty_text(sum((c['proposed'] for c in customers), ZERO)), boldnum),
                           Paragraph(_money(sum((c['budget'] for c in customers), ZERO)), boldnum)])
        widths = [95 * mm, 16 * mm] + [24 * mm] * len(years) + [28 * mm, 34 * mm]
        heading = 'All customers'
        count = f'{len(customers)} customers'
    if len(data) == 1:
        data.append([Paragraph('Nothing found for the selected filters.', cell)] + [''] * (len(heads) - 1))
    table = Table(data, colWidths=widths, repeatRows=1)
    style = [('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2C5530')), ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
             ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#CBD5E1')),
             ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F8FAFC')]),
             ('TOPPADDING', (0, 0), (-1, -1), 2.5), ('BOTTOMPADDING', (0, 0), (-1, -1), 2.5)]
    if len(data) > 2:
        style.append(('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#EEF5EE')))
    table.setStyle(TableStyle(style))

    sub = '   |   '.join([f'{k}: {v}' for k, v in info] + [count, timezone.localtime().strftime('%d %b %Y %H:%M')])
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=8 * mm, rightMargin=8 * mm, topMargin=8 * mm,
                            bottomMargin=10 * mm, title='Customer wise Proposed Qty', author='Junaid')
    doc.build([Paragraph(f'Customer wise Proposed Qty for {BUDGET_YEAR}', title), Paragraph(escape(heading), cell),
               Paragraph(escape(sub), cell), Spacer(1, 3 * mm), table])
    return _download(buf, 'application/pdf', 'pdf')

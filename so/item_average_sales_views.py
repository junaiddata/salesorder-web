"""
Item Average Sales: for every item the sold qty and last month price of 2024, 2025 and 2026, then their
averages and Selling Amount = Avg Qty x Avg Selling Price. After those, the current year (2026) average
selling price, which an admin may change, and Budget Amount 2027 = Avg Qty x that price.

The rules are the ones of the Item Monthly Sales page, imported from it so both pages agree:
  * sold qty: build_rows (invoice qty + credit-memo qty, returns are negative)
  * price of a year: the average price of the LAST MONTH of that year having a selling price, weighted by
    quantity - the "Last Month Avg" column of the Average Unit Selling Price tab. Selling prices are the
    lines of _price_lines (invoice lines with qty and price above 0, cancelled documents skipped)
  * user scope, Z.DUTY, store and salesman filters: _filters

Avg Qty is always the three years' qty divided by 3, even for an item not sold in every year.
Avg Selling Price is the simple average of the yearly prices, over the years that have one only.
Selling Amount is worked out from the two rounded figures shown, so it can be checked by hand.

Current Year Avg Selling Price is the saved price if an admin typed one, else all 2026 selling value / all
2026 invoiced qty (same selling price lines). In the code it is budget_price. A saved price is company-wide
(store and salesman filters do not change it) and is kept in ItemAveragePrice, used by this page only.
"""
import calendar
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from types import SimpleNamespace
from xml.sax.saxutils import escape

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .item_monthly_sales_budget import BUDGET_YEAR, _item_exists, can_edit_budget, parse_budget_value
from .item_monthly_sales_export import PDF_ROW_LIMIT
from .item_monthly_sales_qty import _qty_text, build_rows
from .item_monthly_sales_views import _filters, _price_lines
from .models import ItemAveragePrice, Items

YEARS = (2024, 2025, 2026)
ZERO = Decimal('0')
CENT = Decimal('0.01')
TITLE = 'Item Average Sales'


def _round(v):
    return v.quantize(CENT, rounding=ROUND_HALF_UP)


def _year_filters(request, year):
    """The Item Monthly Sales filters for one year. Search and Brand are left out here: they are applied
    after the years are combined, so an item can never lose one year's sales because of them."""
    params = request.GET.copy()
    for key in ('q', 'brand'):
        params.pop(key, None)
    params['year'] = str(year)
    return _filters(SimpleNamespace(GET=params, user=request.user))


def _price_sums(inv_items):
    """{(item_code, month): [selling value, invoiced qty]} of the selling price lines."""
    sums = {}   # (item_code, month) -> [value, invoiced qty]
    # grouped by price in the database; value is multiplied here so it stays an exact decimal
    lines = (_price_lines(inv_items).values('item_code', 'invoice__posting_date__month', 'price')
             .annotate(qty=Sum('quantity')).order_by())
    for ln in lines.iterator(chunk_size=5000):
        key = ((ln['item_code'] or '').strip(), ln['invoice__posting_date__month'])
        acc = sums.setdefault(key, [ZERO, ZERO])
        acc[0] += ln['price'] * ln['qty']
        acc[1] += ln['qty']
    return sums


def _last_month_prices(sums):
    """{item_code: (month, average price)} of the last month that has a selling price."""
    last = {}
    for (code, month), (value, qty) in sorted(sums.items()):   # months in order: the latest one stays
        last[code] = (month, _round(value / qty))
    return last


def _year_prices(sums):
    """{item_code: average price of the whole year, weighted by qty}."""
    totals = {}
    for (code, _month), (value, qty) in sums.items():
        acc = totals.setdefault(code, [ZERO, ZERO])
        acc[0] += value
        acc[1] += qty
    return {code: _round(value / qty) for code, (value, qty) in totals.items()}


def _search_codes(q, year_filters):
    """Item codes whose code, master description or any invoice / credit-memo description matches."""
    match = Q(item_code__icontains=q) | Q(item_description__icontains=q)
    codes = set(Items.objects.filter(match).values_list('item_code', flat=True))
    for f in year_filters:
        for qs in (f['inv_items_all'], f['cm_items_all']):
            codes.update(qs.filter(match).values_list('item_code', flat=True).distinct())
    return {(c or '').strip() for c in codes}


def build_average_rows(year_filters, q, brand_filter):
    """One row per item with sales in at least one of the YEARS, highest selling amount first."""
    items = {}
    current_prices = {}
    for index, f in enumerate(year_filters):
        sums = _price_sums(f['inv_items_all'])
        prices = _last_month_prices(sums)
        if index == len(YEARS) - 1:
            current_prices = _year_prices(sums)
        for r in build_rows(f):
            if not r['sold']:
                continue
            code = r['item_code']
            it = items.get(code)
            if it is None:
                it = items[code] = {'item_code': code, 'description': '', 'brand': '',
                                    'qty': [ZERO] * len(YEARS), 'price': [None] * len(YEARS),
                                    'month': [''] * len(YEARS)}
            # years run oldest first, so the newest description / brand wins
            it['description'] = r['description'] or it['description']
            it['brand'] = r['brand'] or it['brand']
            it['qty'][index] = r['total']
            if code in prices:
                month, it['price'][index] = prices[code]
                it['month'][index] = calendar.month_abbr[month]

    rows = list(items.values())
    if brand_filter:
        brands = set(brand_filter)
        rows = [it for it in rows if it['brand'] in brands]
    if q:
        codes = _search_codes(q, year_filters)
        rows = [it for it in rows if it['item_code'] in codes]
    saved = dict(ItemAveragePrice.objects.filter(year=BUDGET_YEAR).values_list('item_code', 'price'))
    for it in rows:
        it['avg_qty'] = _round(sum(it['qty'], ZERO) / len(YEARS))
        priced = [p for p in it['price'] if p is not None]
        it['avg_price'] = _round(sum(priced, ZERO) / len(priced)) if priced else None
        it['amount'] = None if it['avg_price'] is None else _round(it['avg_qty'] * it['avg_price'])
        it['current_price'] = current_prices.get(it['item_code'])
        it['edited'] = it['item_code'] in saved
        it['budget_price'] = saved[it['item_code']] if it['edited'] else it['current_price']
        it['budget_amount'] = None if it['budget_price'] is None else _round(it['avg_qty'] * it['budget_price'])
    rows.sort(key=lambda it: (it['amount'] is None, -(it['amount'] or ZERO), it['item_code']))
    return rows


def _year_label(year):
    return f'{year} to date' if year == date.today().year else str(year)


def _money(v):
    return '' if v is None else f'{v:,.2f}'


def _cells(it):
    """Screen / PDF texts of one row, in column order."""
    cells = []
    for qty, price, month in zip(it['qty'], it['price'], it['month']):
        cells.append({'text': _qty_text(qty) if qty else '', 'neg': qty < 0, 'cls': 'group'})
        cells.append({'text': _money(price), 'neg': False, 'cls': '', 'month': month})
    amount = it['amount']
    cells.append({'text': _qty_text(it['avg_qty']), 'neg': it['avg_qty'] < 0, 'cls': 'group avg'})
    cells.append({'text': _money(it['avg_price']), 'neg': False, 'cls': 'avg'})
    cells.append({'text': _money(amount), 'neg': amount is not None and amount < 0, 'cls': 'avg amt'})
    budget = it['budget_amount']
    cells.append({'text': _money(it['budget_price']), 'neg': False, 'cls': 'group budget', 'edit': True,
                  'month': 'edited' if it['edited'] else ''})
    cells.append({'text': _money(budget), 'neg': budget is not None and budget < 0, 'cls': 'budget amt budget-amt'})
    return cells


def _headings():
    heads = []
    for year in YEARS:
        heads += [f'Qty {_year_label(year)}', f'Last Month Price {_year_label(year)}']
    return heads + ['Avg Qty (3 yrs)', 'Avg Selling Price (3 yrs)', 'Selling Amount',
                    f'Current Year Avg Selling Price {_year_label(YEARS[-1])}',
                    f'Budget Amount {BUDGET_YEAR}']


@login_required
def item_average_sales(request):
    year_filters = [_year_filters(request, year) for year in YEARS]
    q = request.GET.get('q', '').strip()
    brand_filter = [b.strip() for b in request.GET.getlist('brand') if b and b.strip()]
    salesman_filter = [s.strip() for s in request.GET.getlist('salesman') if s and s.strip()]
    store = year_filters[0]['store']
    try:
        page_size = int(request.GET.get('page_size', 50))
    except ValueError:
        page_size = 50
    page_size = max(10, min(page_size, 200))

    rows = build_average_rows(year_filters, q, brand_filter)

    export = request.GET.get('export', '').strip().lower()
    if export in ('xlsx', 'pdf'):
        filter_lines = [
            ('Store', store or 'All'),
            ('Brand', ', '.join(brand_filter) or 'All'),
            ('Salesman', ', '.join(salesman_filter) or 'All'),
            ('Search', q or '-'),
        ]
        if export == 'xlsx':
            return _xlsx_response(rows, filter_lines)
        if len(rows) > PDF_ROW_LIMIT:
            return HttpResponse(
                f'{len(rows)} items are too many for one PDF (max {PDF_ROW_LIMIT}). '
                'Filter by brand first, or download the Excel file instead.',
                status=400, content_type='text/plain')
        return _pdf_response(rows, filter_lines)

    paginator = Paginator(rows, page_size)
    page_obj = paginator.get_page(request.GET.get('page'))
    page_rows = list(page_obj.object_list)
    for it in page_rows:
        it['cells'] = _cells(it)

    params = request.GET.copy()
    params.pop('page', None)
    params.pop('export', None)

    return render(request, 'item_average_sales/page.html', {
        'year_labels': [_year_label(y) for y in YEARS],
        'current_label': _year_label(YEARS[-1]), 'budget_year': BUDGET_YEAR,
        'can_edit': can_edit_budget(request.user),
        'brands': list(Items.objects.exclude(item_firm__isnull=True).exclude(item_firm='')
                       .values_list('item_firm', flat=True).distinct().order_by('item_firm')),
        'salesmen': sorted({s for f in year_filters for s in f['salesmen']}),
        'rows': page_rows, 'page_obj': page_obj, 'total_count': paginator.count,
        'querystring': params.urlencode(),
        'filters': {'q': q, 'brand_filter': brand_filter, 'salesman_filter': salesman_filter,
                    'store': store, 'page_size': page_size},
    })


@login_required
@require_POST
def save_item_average_price(request):
    """POST item + price. An empty price removes the saved one: the 2026 average applies again."""
    if not can_edit_budget(request.user):
        return JsonResponse({'ok': False, 'error': 'Only an admin can change the price.'}, status=403)
    code = request.POST.get('item', '').strip()
    if not code or len(code) > 100 or 'price' not in request.POST:
        return JsonResponse({'ok': False, 'error': 'Bad request.'}, status=400)
    try:
        price = parse_budget_value('unit_price', request.POST['price'])
    except ValueError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    if price is None:
        ItemAveragePrice.objects.filter(item_code=code, year=BUDGET_YEAR).delete()
    else:
        if not _item_exists(code):
            return JsonResponse({'ok': False, 'error': 'Unknown item.'}, status=400)
        ItemAveragePrice.objects.update_or_create(
            item_code=code, year=BUDGET_YEAR, defaults={'price': price, 'updated_by': request.user})
    return JsonResponse({'ok': True, 'price': None if price is None else str(price)})


# ---------------------------------------------------------------- Excel / PDF

def _xlsx_response(rows, filter_lines):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = TITLE
    head = ['Item Code', 'Description', 'Brand'] + _headings()
    ws.append(head)
    for c in ws[1]:
        c.font = Font(bold=True, color='FFFFFF')
        c.fill = PatternFill('solid', fgColor='2C5530')
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)

    def put_text(cell, value):
        cell.value = str(value)
        cell.data_type = 's'   # always text: a value starting with = + - @ must never run as a formula

    # row numbers are counted here: ws.max_row is slow to ask for on every one of thousands of items
    for n, it in enumerate(rows, start=2):
        put_text(ws.cell(row=n, column=1), it['item_code'])
        put_text(ws.cell(row=n, column=2), it['description'])
        put_text(ws.cell(row=n, column=3), it['brand'])
        values = []
        for qty, price in zip(it['qty'], it['price']):
            values += [qty or None, price]
        values += [it['avg_qty'], it['avg_price'], it['amount'],
                   it['budget_price'], it['budget_amount']]
        for column, value in enumerate(values, start=4):
            if value is not None:
                cell = ws.cell(row=n, column=column, value=float(value))
                cell.number_format = '#,##0.00;[Red]-#,##0.00'
        for index, month in enumerate(it['month']):
            if month:
                ws.cell(row=n, column=5 + 2 * index).number_format = f'#,##0.00 "({month})"'
        if it['edited']:
            ws.cell(row=n, column=len(head) - 1).number_format = '#,##0.00 "(edited)"'
        for column in (len(head) - 2, len(head)):   # the two amounts
            ws.cell(row=n, column=column).font = Font(bold=True)

    for column in range(1, len(head) + 1):
        ws.column_dimensions[get_column_letter(column)].width = 15
    ws.column_dimensions['B'].width = 46
    ws.column_dimensions['C'].width = 22
    ws.row_dimensions[1].height = 36
    ws.freeze_panes = 'D2'
    ws.auto_filter.ref = ws.dimensions

    info = wb.create_sheet('Filter')
    info.append(['Report', TITLE])
    info.append(['Years', ', '.join(_year_label(y) for y in YEARS)])
    info.append(['Exported', timezone.localtime().strftime('%d %b %Y %H:%M')])
    for label, value in filter_lines:
        info.append([label, None])
        put_text(info.cell(row=info.max_row, column=2), value)
    info.append(['Rules', 'Avg Qty = 3 years of sold qty (invoices less returns) / 3. Last month price = average '
                          'price (weighted by qty) of the last month of the year with a sale. Avg Selling Price = '
                          'average of those prices, over the years that have one. Selling Amount = Avg Qty x '
                          f'Avg Selling Price. Current Year Avg Selling Price = the {YEARS[-1]} average price (all '
                          f'year, weighted by qty) unless an admin typed one (marked edited). Budget Amount '
                          f'{BUDGET_YEAR} = Avg Qty x Current Year Avg Selling Price.'])
    info.append(['Items', len(rows)])
    info.column_dimensions['A'].width = 14
    info.column_dimensions['B'].width = 90

    buf = BytesIO()
    wb.save(buf)
    return _download(buf, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'xlsx')


def _pdf_response(rows, filter_lines):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    base = getSampleStyleSheet()['Normal']
    cell = ParagraphStyle('ia', parent=base, fontSize=7, leading=8.6, wordWrap='CJK')
    num = ParagraphStyle('ian', parent=cell, alignment=2, wordWrap=None, fontSize=6.6)
    brand_style = ParagraphStyle('iab', parent=cell, wordWrap=None)
    hcell = ParagraphStyle('iah', parent=cell, fontName='Helvetica-Bold', textColor=colors.white, fontSize=7)
    hcell_r = ParagraphStyle('iahr', parent=hcell, alignment=2, wordWrap=None)
    title = ParagraphStyle('iat', parent=base, fontName='Helvetica-Bold', fontSize=14, leading=18)

    heads = ['Item', 'Brand'] + _headings()
    data = [[Paragraph(h, hcell if i < 2 else hcell_r) for i, h in enumerate(heads)]]
    for it in rows:
        item = f"<b>{escape(it['item_code'])}</b>"
        if it['description']:
            item += f"<br/>{escape(it['description'])}"
        line = [Paragraph(item, cell), Paragraph(escape(it['brand'] or '-'), brand_style)]
        for c in _cells(it):
            text = c['text'] or '-'
            if c.get('month'):
                text += f"<br/>({c['month']})"
            line.append(Paragraph(f'<font color="#b91c1c">{text}</font>' if c['neg'] else text, num))
        data.append(line)
    if not rows:
        data.append([Paragraph('No sales found for the selected filters.', cell)] + [''] * (len(heads) - 1))

    page = landscape(A4)
    usable = page[0] - 16 * mm
    widths = ([20 * mm] + [15 * mm, 15 * mm] * len(YEARS)               # brand, years
              + [16 * mm, 18 * mm, 22 * mm, 20 * mm, 22 * mm])            # 3-year figures, budget figures
    table = Table(data, colWidths=[usable - sum(widths)] + widths, repeatRows=1)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2C5530')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#CBD5E1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F8FAFC')]),
        ('TOPPADDING', (0, 0), (-1, -1), 2.5), ('BOTTOMPADDING', (0, 0), (-1, -1), 2.5),
        ('LEFTPADDING', (0, 0), (-1, -1), 3), ('RIGHTPADDING', (0, 0), (-1, -1), 3),
    ]))

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(colors.HexColor('#64748B'))
        canvas.drawRightString(page[0] - 8 * mm, 5 * mm, f'Page {doc.page}')
        canvas.restoreState()

    sub = '   |   '.join([f'{k}: {v}' for k, v in filter_lines]
                         + [f'{len(rows)} items', timezone.localtime().strftime('%d %b %Y %H:%M')])
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=page, leftMargin=8 * mm, rightMargin=8 * mm, topMargin=8 * mm,
                            bottomMargin=11 * mm, title=TITLE)
    doc.build([Paragraph(TITLE, title),
               Paragraph('Selling Amount = 3-year average sold qty x average of the yearly last month prices. '
                         f'Budget Amount {BUDGET_YEAR} = 3-year average sold qty x Current Year Avg Selling Price.',
                         cell),
               Paragraph(escape(sub), cell), Spacer(1, 3 * mm), table], onFirstPage=footer, onLaterPages=footer)
    return _download(buf, 'application/pdf', 'pdf')


def _download(buf, content_type, ext):
    resp = HttpResponse(buf.getvalue(), content_type=content_type)
    stamp = timezone.localtime().strftime('%Y%m%d_%H%M')
    resp['Content-Disposition'] = f'attachment; filename="item_average_sales_{stamp}.{ext}"'
    resp['Cache-Control'] = 'private, no-store'
    return resp

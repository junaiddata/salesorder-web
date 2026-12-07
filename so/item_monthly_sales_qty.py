"""
Item Monthly Sales - the "Sold Qty" tab and its "Proposed Budget 2027" column.

Kept apart from the Sales Amount / Unit Price code. Budget saving is in item_monthly_sales_budget.py.

  * Sold qty = invoice qty + credit-memo qty (returns are stored negative). Cancelled documents (csYes) and
    their cancellation documents (csCancellation) are not counted. Item Average Sales uses the same figures.
  * Every item of the Items master is listed, with or without sales. Brand / Search pick ITEMS; the sales of a
    picked item are always its full sales for the year (within the salesman / store filters and user scope).
  * The budget is one company-wide whole number per item. Everyone sees it, only Role = Admin may change it.
  * PDF without a brand filter lists only items that have sales or a budget (a PDF cannot hold the whole master).
  * Avg Qty (3 yrs) is the figure of the Item Average Sales page: the sold qty of its three years / 3, whatever
    year is selected here, within the same store / salesman filters and user scope. A quantity typed there
    replaces the average here too, under the same rule (whole-company view only).
  * The 2027 tab (plan=True) is this tab fixed to PLAN_YEAR, with the same column headings, plus
    Variance = Avg Qty (3 yrs) - Total Qty (blank for an item without sales in the average's years).
    Admins also get Current Cost and Purchase Cost 2027 there: the figures and the saved costs of the Item
    Average Sales page, view only here (a cost is changed on that page). Their PDF is A3, A4 cannot hold the
    two extra columns.
  * Excel / PDF of the 2027 tab can be limited to some fields (?col=..., Item Code is always there) and can end
    with a totals row (?totals=1): months and quantities, not unit costs. The totals cover every matching item,
    also those a PDF without a brand filter does not list. Without these parameters every field is exported and
    there is no totals row. The Sold Qty tab always exports everything.
"""
import json
from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape

from django.core.paginator import Paginator
from django.db.models import Sum
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone

from .brandwise_sales_analysis_views import MONTH_NAMES_SHORT
from .item_monthly_sales_budget import BUDGET_YEAR, LABELS, add_budget_cells, budgets_for, can_edit_budget
from .item_monthly_sales_export import MONTHS, PDF_ROW_LIMIT
from .models import Items

BUDGET_LABEL = LABELS['qty']
COST_LABELS = ['Current Cost', f'Purchase Cost {BUDGET_YEAR}']
AVG_LABEL = 'Avg Qty (3 yrs)'
PLAN_VIEW = str(BUDGET_YEAR)     # ?view=2027
PLAN_YEAR = 2025                 # the sales year it shows
ZERO = Decimal('0')


def _qty_text(v):
    """1,250  /  12.5  - decimals only when the quantity has them."""
    s = f'{v:,.2f}'
    return s[:-3] if s.endswith('.00') else s


def _counted_lines(f):
    """((queryset, its month lookup), ...) of the invoice and credit-memo lines that count as sold qty.
    A cancelled document and its cancellation document are both left out. Their quantities do not always
    offset each other: cancellation invoices are stored with a positive quantity, so adding both counted it twice."""
    cancelled = ['csYes', 'csCancellation']
    return ((f['inv_items_all'].exclude(invoice__cancel_status__in=cancelled), 'invoice__posting_date__month'),
            (f['cm_items_all'].exclude(credit_memo__cancel_status__in=cancelled), 'credit_memo__posting_date__month'))


def add_average_qty(request, rows):
    """Set r['avg_qty'] on each row: Avg Qty of the Item Average Sales page, None without a sale in its years."""
    # imported here: item_average_sales_views imports this module
    from .item_average_sales_views import YEARS, _round, _year_filters, saved_quantities

    sold = {}   # item_code -> net qty of all the years
    for year in YEARS:
        for qs, _month in _counted_lines(_year_filters(request, year)):
            for line in qs.values('item_code').annotate(qty=Sum('quantity')).order_by():
                code = (line['item_code'] or '').strip()
                if code:
                    sold[code] = sold.get(code, ZERO) + (line['qty'] or ZERO)
    typed = saved_quantities(_year_filters(request, YEARS[0]), request.user)
    for r in rows:
        total = sold.get(r['item_code'])
        # an item without sales in these years is not on Item Average Sales: no typed qty for it either
        r['avg_edited'] = total is not None and r['item_code'] in typed
        r['avg_qty'] = (None if total is None
                        else typed[r['item_code']] if r['avg_edited'] else _round(total / len(YEARS)))


def add_variance(rows):
    """Set r['variance'] = Avg Qty - Total Qty on rows that went through add_average_qty."""
    for r in rows:
        r['variance'] = None if r['avg_qty'] is None else r['avg_qty'] - r['total']


def _cost_text(v):
    return '' if v is None else f'{v:,.2f}'


def add_cost_columns(rows):
    """Current Cost and Purchase Cost 2027 of the Item Average Sales page."""
    from .item_average_sales_views import add_costs      # imported here: that module imports this one

    add_costs(rows)


def build_rows(f):
    """One row per item matching Brand / Search, items with sales first (highest net qty first)."""
    sold = {}   # item_code -> {'m': [12 qty], 'descs': set, 'brand': str}

    def _add(qs, month_key):
        rows = (qs.values('item_code', 'item_description', 'item__item_firm', month_key)
                .annotate(qty=Sum('quantity')))
        for r in rows:
            code = (r['item_code'] or '').strip()
            month = r[month_key]
            if not code or not month:
                continue
            it = sold.get(code)
            if it is None:
                it = sold[code] = {'m': [ZERO] * 12, 'descs': [], 'brand': ''}
            if r['item_description'] and r['item_description'] not in it['descs']:
                it['descs'].append(r['item_description'])
            if not it['brand'] and r['item__item_firm']:
                it['brand'] = r['item__item_firm']
            it['m'][month - 1] += r['qty'] or ZERO

    for qs, month_key in _counted_lines(f):
        _add(qs, month_key)

    master = {}
    for code, desc, firm in Items.objects.values_list('item_code', 'item_description', 'item_firm').iterator():
        code = (code or '').strip()
        if code:
            master[code] = (desc or '', firm or '')
    budgets = budgets_for('qty')

    brands = set(f['brand_filter'])
    needle = f['q'].lower()
    rows = []
    for code in set(master) | set(sold) | set(budgets):
        sale = sold.get(code)
        master_desc, master_brand = master.get(code, ('', ''))
        brand = master_brand or (sale['brand'] if sale else '')
        if brands and brand not in brands:
            continue
        line_descs = sale['descs'] if sale else []
        if needle and not any(needle in text.lower() for text in [code, master_desc] + line_descs):
            continue
        months = sale['m'] if sale else [ZERO] * 12
        rows.append({
            'item_code': code,
            'description': line_descs[0] if line_descs else master_desc,
            'brand': brand,
            'm': months,
            'total': sum(months, ZERO),
            'sold': sale is not None,
            'budget': budgets.get(code),
        })
    rows.sort(key=lambda it: (not it['sold'], -it['total'], it['item_code']))
    return rows


MONTH_KEYS = tuple(f'm{n}' for n in range(1, 13))
COST_FIELDS = ('current_cost', 'budget_cost')


def _all_fields(plan, show_cost):
    """The fields of the exports after Item Code, in table order."""
    return (('description', 'brand') + MONTH_KEYS + ('total', 'avg_qty') + (('variance',) if plan else ())
            + (COST_FIELDS if show_cost else ()) + ('budget',))


def _export_fields(wanted, plan, show_cost):
    """The chosen fields in table order. Nothing (or nothing known) asked for means all the user may see."""
    allowed = _all_fields(plan, show_cost)
    wanted = set(wanted) & set(allowed)
    return tuple(k for k in allowed if not wanted or k in wanted)


def _labels():
    """{field: heading} of the Excel file and of the popup."""
    labels = dict(zip(MONTH_KEYS, MONTHS))
    labels.update(description='Description', brand='Brand', total='Total Qty', avg_qty=AVG_LABEL,
                  variance='Variance', budget=BUDGET_LABEL)
    labels.update(zip(COST_FIELDS, COST_LABELS))
    return labels


def _field_groups(show_cost):
    """The check boxes of the download popup: (group, [(key, label)], is the months group)."""
    labels = _labels()

    def group(name, keys):
        return name, [(k, labels[k]) for k in keys], keys == MONTH_KEYS

    groups = [group('Item details', ('description', 'brand')), group('Months', MONTH_KEYS),
              group('Quantities', ('total', 'avg_qty', 'variance'))]
    if show_cost:
        groups.append(group('Purchase cost', COST_FIELDS))
    return groups + [group('Budget', ('budget',))]


def total_values(rows):
    """{field: total} of the quantity columns, of rows that went through add_variance. Unit costs are not added up."""
    values = {key: sum((r['m'][i] for r in rows), ZERO) for i, key in enumerate(MONTH_KEYS)}
    values['total'] = sum((r['total'] for r in rows), ZERO)
    for key in ('avg_qty', 'variance', 'budget'):
        found = [r[key] for r in rows if r[key] is not None]
        values[key] = sum(found) if found else None
    return values


def qty_view(request, f, page_size, export, plan=False):
    """The Sold Qty tab of item_monthly_sales, or the 2027 tab when plan (screen, Excel and PDF)."""
    rows = build_rows(f)
    year = f['selected_year']
    show_cost = plan and can_edit_budget(request.user)      # purchase costs are for admins only

    if export:
        filter_lines = [
            ('View', f'{PLAN_VIEW} tab: sold quantity of {year}' if plan else 'Sold quantity'),
            ('Store', f['store'] or 'All'),
            ('Brand', ', '.join(f['brand_filter']) or 'All'),
            ('Salesman', ', '.join(f['salesman_filter']) or 'All'),
            ('Search', f['q'] or '-'),
        ]
        wanted = request.GET.getlist('col') if plan else []     # choosing fields is for the 2027 tab only
        with_totals = plan and request.GET.get('totals') == '1'
        if export == 'xlsx':
            add_average_qty(request, rows)
            add_variance(rows)
            if show_cost:
                add_cost_columns(rows)
            totals = total_values(rows) if with_totals and rows else None
            return xlsx_response(rows, year, filter_lines, plan, show_cost, wanted, totals)
        matching = rows
        if not f['brand_filter']:
            rows = [r for r in rows if r['sold'] or r['budget'] is not None]
            filter_lines.append(('Items listed', 'with sales or a budget (select a brand to list all its items)'))
        if len(rows) > PDF_ROW_LIMIT:
            return HttpResponse(
                f'{len(rows)} items are too many for one PDF (max {PDF_ROW_LIMIT}). '
                'Filter by brand first, or download the Excel file instead.',
                status=400, content_type='text/plain')
        counted = matching if with_totals else rows
        add_average_qty(request, counted)
        add_variance(counted)
        if show_cost:
            add_cost_columns(rows)
        totals = total_values(matching) if with_totals and rows else None
        if totals and len(matching) > len(rows) and any(r['avg_qty'] and not (r['sold'] or r['budget'] is not None)
                                                        for r in matching):
            filter_lines.append(('Totals', 'include items not listed (no sales in this year and no budget)'))
        return pdf_response(rows, year, filter_lines, plan, show_cost, wanted, totals)

    paginator = Paginator(rows, page_size)
    page_obj = paginator.get_page(request.GET.get('page'))
    page_rows = list(page_obj.object_list)
    add_budget_cells(page_rows, 'qty')
    add_average_qty(request, page_rows)
    add_variance(page_rows)
    if show_cost:
        add_cost_columns(page_rows)
    for it in page_rows:
        it['cells'] = [{'text': _qty_text(v) if v else '', 'neg': v < 0} for v in it['m']]
        it['total_text'] = _qty_text(it['total'])
        it['avg_text'] = '' if it['avg_qty'] is None else _qty_text(it['avg_qty'])
        it['variance_text'] = '' if it['variance'] is None else _qty_text(it['variance'])
        if show_cost:
            it['current_cost_text'] = _cost_text(it['current_cost'])
            it['budget_cost_text'] = _cost_text(it['budget_cost'])
        it['chart_json'] = json.dumps({
            'code': it['item_code'], 'desc': it['description'], 'year': year, 'kind': 'qty', 'pmode': 'latest',
            'm': [round(float(v), 2) for v in it['m']],
        })

    params = request.GET.copy()
    for key in ('page', 'col', 'totals'):
        params.pop(key, None)
    params_noview = params.copy()
    params_noview.pop('view', None)
    params_noview.pop('export', None)

    return render(request, 'item_monthly_sales/page.html', {
        'years': f['years'], 'selected_year': year,
        'brands': list(Items.objects.exclude(item_firm__isnull=True).exclude(item_firm='')
                       .values_list('item_firm', flat=True).distinct().order_by('item_firm')),
        'salesmen': f['salesmen'],
        'month_names': MONTH_NAMES_SHORT, 'view': 'qty', 'pmode': 'latest', 'plan': plan, 'show_cost': show_cost,
        'rows': page_rows, 'page_obj': page_obj, 'total_count': paginator.count,
        'querystring': params.urlencode(),
        'qs_noview': params_noview.urlencode(),
        'filters': {'q': f['q'], 'brand_filter': f['brand_filter'], 'salesman_filter': f['salesman_filter'],
                    'store': f['store'], 'page_size': page_size},
        'budget_label': BUDGET_LABEL, 'budget_field': 'qty', 'avg_label': AVG_LABEL,
        'export_groups': _field_groups(show_cost) if plan else [],
        'can_edit_budget': can_edit_budget(request.user),
    })


# ---------------------------------------------------------------- Excel / PDF

def xlsx_response(rows, year, filter_lines, plan=False, show_cost=False, wanted=(), totals=None):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = 'Item Monthly Sales'
    fields = _export_fields(wanted, plan, show_cost)
    keys = ('item_code',) + fields
    column_of = {key: n for n, key in enumerate(keys, start=1)}
    labels = _labels()
    ws.append(['Item Code'] + [labels[k] for k in fields])
    for c in ws[1]:
        c.font = Font(bold=True, color='FFFFFF')
        c.fill = PatternFill('solid', fgColor='2C5530')
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)

    def put_text(cell, value):
        cell.value = str(value)
        cell.data_type = 's'   # always text: a value starting with = + - @ must never run as a formula

    def put_qty(row, key, v):
        """Writes a quantity when the field was chosen; returns the cell, else None."""
        if key not in column_of or v is None:
            return None
        cell = ws.cell(row=row, column=column_of[key])
        whole = v == int(v)
        cell.value = int(v) if whole else float(v)
        cell.number_format = '#,##0;[Red]-#,##0' if whole else '#,##0.00;[Red]-#,##0.00'
        return cell

    # row numbers are counted here: ws.max_row is slow to ask for on every one of thousands of items
    for n, r in enumerate(rows, start=2):
        for key in ('item_code', 'description', 'brand'):
            if key in column_of:
                put_text(ws.cell(row=n, column=column_of[key]), r[key])
        if 'description' in column_of:
            ws.cell(row=n, column=column_of['description']).alignment = Alignment(wrap_text=True, vertical='top')
        for key, v in zip(MONTH_KEYS, r['m']):
            put_qty(n, key, v or None)
        total = put_qty(n, 'total', r['total'] if r['sold'] else None)
        if total:
            total.font = Font(bold=True)
        average = put_qty(n, 'avg_qty', r['avg_qty'])
        if average and r['avg_edited']:
            average.number_format = '#,##0.00 "(edited)"'
        if plan:
            put_qty(n, 'variance', r['variance'])
        for key in COST_FIELDS:
            if key in column_of and r[key] is not None:
                cost = ws.cell(row=n, column=column_of[key], value=float(r[key]))
                cost.number_format = '#,##0.00 "(edited)"' if key == 'budget_cost' and r['cost_edited'] else '#,##0.00'
        put_qty(n, 'budget', r['budget'])

    widths = {'item_code': 14, 'description': 46, 'brand': 22, 'total': 14, 'avg_qty': 17, 'variance': 14,
              'current_cost': 16, 'budget_cost': 19, 'budget': 24}
    for column, key in enumerate(keys, start=1):
        ws.column_dimensions[get_column_letter(column)].width = widths.get(key, 11)      # 11: the months
    ws.row_dimensions[1].height = 24
    ws.freeze_panes = f'{get_column_letter(1 + sum(1 for k in keys if k in ("item_code", "description", "brand")))}2'
    ws.auto_filter.ref = ws.dimensions

    if totals:
        ws.auto_filter.ref = f'A1:{get_column_letter(len(keys))}{len(rows) + 1}'
        n = len(rows) + 3          # one empty row keeps the totals out of sorting and filtering
        put_text(ws.cell(row=n, column=1), 'Total')
        for key, value in totals.items():
            put_qty(n, key, value)
        for column in range(1, len(keys) + 1):
            ws.cell(row=n, column=column).font = Font(bold=True)

    info = wb.create_sheet('Filter')
    info.append(['Report', 'Item Monthly Sales (sold quantity: invoices less returns)'])
    info.append(['Year', year])
    info.append(['Exported', timezone.localtime().strftime('%d %b %Y %H:%M')])
    for label, value in filter_lines:
        info.append([label, value])
    if 'budget' in column_of:
        info.append(['Budget', f'{BUDGET_LABEL} is a quantity for the whole company (salesman / store filters do not change it)'])
    if 'avg_qty' in column_of:
        info.append([AVG_LABEL, 'Sold qty of the three years of Item Average Sales / 3, whatever year is exported, or the '
                                'quantity typed on that page (marked edited)'])
    if 'variance' in column_of:
        info.append(['Variance', f'{AVG_LABEL} - Total Qty'])
    if set(COST_FIELDS) & set(column_of):
        info.append(['Costs', f'Current Cost = the Item Master cost at the time of export. {COST_LABELS[1]} = '
                              'that cost unless an admin typed one (marked edited).'])
    info.append(['Items', len(rows)])
    info.column_dimensions['A'].width = 14
    info.column_dimensions['B'].width = 60

    buf = BytesIO()
    wb.save(buf)
    return _download(buf, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', year, 'xlsx', plan)


def _pdf_layout(fields, plan, show_cost):
    """(page size, column widths) for Item followed by the chosen fields."""
    from reportlab.lib.pagesizes import A3, A4, landscape
    from reportlab.lib.units import mm

    complete = fields == _all_fields(plan, show_cost)
    page = landscape(A3 if complete and show_cost else A4)
    width_of = dict(brand=21, total=16, avg_qty=16, variance=16, current_cost=20, budget_cost=22, budget=20)
    month = 16 if complete and show_cost else 13 if plan else 13.5
    others = [width_of.get(key, month) * mm for key in fields if key != 'description']
    if complete:      # every field: the item takes what is left
        return page, [page[0] - 16 * mm - sum(others)] + others
    # chosen fields: A4 when they fit, else A3; spare room widens every column
    item_min, item_wanted = (34 * mm, 55 * mm) if 'description' in fields else (24 * mm, 30 * mm)
    if item_min + sum(others) > page[0] - 16 * mm:
        page = landscape(A3)
    usable = page[0] - 16 * mm
    widths = [max(item_min, min(item_wanted, usable - sum(others)))] + others
    scale = min(usable / sum(widths), 1.8)
    return page, [w * scale for w in widths]


def pdf_response(rows, year, filter_lines, plan=False, show_cost=False, wanted=(), totals=None):
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    base = getSampleStyleSheet()['Normal']
    cell = ParagraphStyle('mq', parent=base, fontSize=7, leading=8.6, wordWrap='CJK')
    num = ParagraphStyle('mqn', parent=cell, alignment=2, wordWrap=None, fontSize=6.6)
    brand_style = ParagraphStyle('mqb', parent=cell, wordWrap=None)
    hcell = ParagraphStyle('mqh', parent=cell, fontName='Helvetica-Bold', textColor=colors.white, fontSize=7.5)
    hcell_r = ParagraphStyle('mqhr', parent=hcell, alignment=2, wordWrap=None)
    title = ParagraphStyle('mqt', parent=base, fontName='Helvetica-Bold', fontSize=14, leading=18)

    def qty(v):
        if not v:
            return '-'
        return f'<font color="#b91c1c">{_qty_text(v)}</font>' if v < 0 else _qty_text(v)

    fields = _export_fields(wanted, plan, show_cost)
    columns = tuple(k for k in fields if k != 'description')      # the description sits under the item code
    heads = dict(zip(MONTH_KEYS, MONTHS))
    heads.update(brand='Brand', total='Total Qty', avg_qty='Avg Qty<br/>(3 yrs)', variance='Variance',
                 current_cost='Current<br/>Cost', budget_cost=f'Purchase<br/>Cost {BUDGET_YEAR}',
                 budget=f'Proposed<br/>Budget Qty {BUDGET_YEAR}')
    head = ['Item'] + [heads[k] for k in columns]
    data = [[Paragraph(h, hcell if h in ('Item', 'Brand') else hcell_r) for h in head]]

    def value_of(r, key):
        if key == 'brand':
            return Paragraph(escape(r['brand'] or '-'), brand_style)
        if key in MONTH_KEYS:
            text = qty(r['m'][MONTH_KEYS.index(key)])
        elif key == 'total':
            text = f"<b>{_qty_text(r['total']) if r['sold'] else '-'}</b>"
        elif key == 'avg_qty':
            text = '-' if r['avg_qty'] is None else qty(r['avg_qty']) if r['avg_qty'] else '0'
            text += '<br/>(edited)' if r['avg_edited'] else ''
        elif key == 'variance':
            text = '-' if r['variance'] is None else qty(r['variance']) if r['variance'] else '0'
        elif key in COST_FIELDS:
            text = _cost_text(r[key]) or '-'
        else:
            text = '-' if r['budget'] is None else _qty_text(r['budget'])
        return Paragraph(text, num)

    for r in rows:
        item = f"<b>{escape(r['item_code'])}</b>"
        if r['description'] and 'description' in fields:
            item += f"<br/>{escape(r['description'])}"
        data.append([Paragraph(item, cell)] + [value_of(r, key) for key in columns])
    if not rows:
        data.append([Paragraph('No items found for the selected filters.', cell)] + [''] * (len(head) - 1))
    if totals:
        bold = ParagraphStyle('mqtl', parent=cell, fontName='Helvetica-Bold')
        bold_num = ParagraphStyle('mqtn', parent=num, fontName='Helvetica-Bold', fontSize=6)
        line = [Paragraph('Total', bold)]
        for key in columns:
            value = totals.get(key)
            text = '' if value is None else qty(value) if value else '0'
            line.append(Paragraph(text, bold_num))
        data.append(line)

    page, widths = _pdf_layout(fields, plan, show_cost)
    table = Table(data, colWidths=widths, repeatRows=1)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2C5530')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#CBD5E1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F8FAFC')]),
        ('TOPPADDING', (0, 0), (-1, -1), 2.5), ('BOTTOMPADDING', (0, 0), (-1, -1), 2.5),
        ('LEFTPADDING', (0, 0), (-1, -1), 3), ('RIGHTPADDING', (0, 0), (-1, -1), 3),
    ]))
    if totals:
        table.setStyle(TableStyle([('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#EEF5EE'))]))

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(colors.HexColor('#64748B'))
        canvas.drawRightString(page[0] - 8 * mm, 5 * mm, f'Page {doc.page}')
        canvas.restoreState()

    sub = '   |   '.join([f'Year: {year}'] + [f'{k}: {v}' for k, v in filter_lines]
                         + [f'{len(rows)} items', timezone.localtime().strftime('%d %b %Y %H:%M')])
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=page, leftMargin=8 * mm, rightMargin=8 * mm, topMargin=8 * mm, bottomMargin=11 * mm,
                            title='Item Monthly Sales', author='Junaid')
    doc.build([Paragraph('Item Monthly Sales', title),
               Paragraph(f'Sold quantity (invoices less returns). {BUDGET_LABEL} is a company-wide quantity.', cell),
               Paragraph(escape(sub), cell), Spacer(1, 3 * mm), table], onFirstPage=footer, onLaterPages=footer)
    return _download(buf, 'application/pdf', year, 'pdf', plan)


def _download(buf, content_type, year, ext, plan=False):
    resp = HttpResponse(buf.getvalue(), content_type=content_type)
    stamp = timezone.localtime().strftime('%Y%m%d_%H%M')
    name = f'item_monthly_{PLAN_VIEW}_plan_sales_{year}' if plan else f'item_monthly_sold_qty_{year}'
    resp['Content-Disposition'] = f'attachment; filename="{name}_{stamp}.{ext}"'
    resp['Cache-Control'] = 'private, no-store'
    return resp

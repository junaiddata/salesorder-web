"""
Item Average Sales: for every item the sold qty and last month price of 2024, 2025 and 2026, then their
averages and Selling Amount = Avg Qty x Avg Selling Price. After those, Avg Selling Price 2027, which starts
with the 2026 last month price and may be changed by an admin, and Budget Amount 2027 = Avg Qty x it.

The rules are the ones of the Item Monthly Sales page, imported from it so both pages agree:
  * sold qty: build_rows (invoice qty + credit-memo qty, returns are negative)
  * price of a year: the average price of the LAST MONTH of that year having a selling price, weighted by
    quantity - the "Last Month Avg" column of the Average Unit Selling Price tab. Selling prices are the
    lines of _price_lines (invoice lines with qty and price above 0, cancelled documents skipped)
  * user scope, Z.DUTY, store and salesman filters: _filters

Avg Qty is the three years' qty divided by 3, even for an item not sold in every year, unless an admin typed one
(ItemAverageQty). A typed qty is a company-wide figure, so it is used (and can be edited) only when the sales
shown are the whole company's: no store or salesman filter, and a user who sees every salesman. Where it is
used it replaces the average everywhere: both amounts, the totals, the downloads, and Avg Qty / Variance on
Item Monthly Sales.
Avg Selling Price is the simple average of the yearly prices, over the years that have one only.
Selling Amount is worked out from the two rounded figures shown, so it can be checked by hand.

Avg Selling Price 2027 is the saved price if an admin typed one, else the Last Month Price of 2026 (blank
for an item without a 2026 selling price). In the code it is budget_price. A saved price is company-wide
(store and salesman filters do not change it) and is kept in ItemAveragePrice, used by this page only.

The totals above the table add up every item matching the filters (all pages). Prices are not added up.
Items without a 2027 price add nothing to the Budget Amount 2027 total, so their number is shown with it.

Excel and PDF can be limited to some fields (?col=..., Item Code is always there) and can end with a totals
row (?totals=1). Without these every field is exported and there is no totals row.

Purchase cost, for admins only (screen and downloads):
  * Current Cost = the cost in the Item Master (Items.item_cost) today; blank when it is not above 0.
    Store and salesman filters do not change it.
  * Purchase Cost 2027 = the cost an admin typed (ItemAverageCost), else the Current Cost.
  * Total Purchase Cost 2027 = Avg Qty x Purchase Cost 2027, per item (blank without a purchase cost).
  * Total Purchase Amount 2027 = the Total Purchase Cost 2027 column added up.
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
from .models import ItemAverageCost, ItemAveragePrice, ItemAverageQty, Items
from .sap_salesorder_views import salesman_scope_q_salesorder

YEARS = (2024, 2025, 2026)
ZERO = Decimal('0')
CENT = Decimal('0.01')
TITLE = 'Item Average Sales'
# the figure columns of the table / exports, in order
NUMBER_KEYS = tuple(f'{kind}{year}' for year in YEARS for kind in ('qty', 'price')) + (
    'avg_qty', 'avg_price', 'amount', 'current_cost', 'budget_cost', 'purchase_amount', 'budget_price', 'budget_amount')
COST_KEYS = ('current_cost', 'budget_cost', 'purchase_amount')          # admins only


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


def _search_codes(q, year_filters):
    """Item codes whose code, master description or any invoice / credit-memo description matches."""
    match = Q(item_code__icontains=q) | Q(item_description__icontains=q)
    codes = set(Items.objects.filter(match).values_list('item_code', flat=True))
    for f in year_filters:
        for qs in (f['inv_items_all'], f['cm_items_all']):
            codes.update(qs.filter(match).values_list('item_code', flat=True).distinct())
    return {(c or '').strip() for c in codes}


def is_whole_company(f, user):
    """True when the sales of the filters f are the whole company's, so a typed Avg Qty belongs to them."""
    return not f['store'] and not f['salesman_filter'] and salesman_scope_q_salesorder(user) == Q()


def saved_quantities(f, user):
    """{item_code: typed Avg Qty} that applies to the filters f; empty for a filtered or restricted view."""
    if not is_whole_company(f, user):
        return {}
    return dict(ItemAverageQty.objects.filter(year=BUDGET_YEAR).values_list('item_code', 'qty'))


def build_average_rows(year_filters, q, brand_filter, typed_qty=None):
    """One row per item with sales in at least one of the YEARS, highest selling amount first."""
    items = {}
    for index, f in enumerate(year_filters):
        prices = _last_month_prices(_price_sums(f['inv_items_all']))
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
    typed_qty = typed_qty or {}
    for it in rows:
        it['calc_qty'] = _round(sum(it['qty'], ZERO) / len(YEARS))
        it['qty_edited'] = it['item_code'] in typed_qty
        it['avg_qty'] = typed_qty[it['item_code']] if it['qty_edited'] else it['calc_qty']
        priced = [p for p in it['price'] if p is not None]
        it['avg_price'] = _round(sum(priced, ZERO) / len(priced)) if priced else None
        it['amount'] = None if it['avg_price'] is None else _round(it['avg_qty'] * it['avg_price'])
        it['current_price'] = it['price'][-1]      # Last Month Price of the newest year
        it['edited'] = it['item_code'] in saved
        it['budget_price'] = saved[it['item_code']] if it['edited'] else it['current_price']
        it['budget_amount'] = None if it['budget_price'] is None else _round(it['avg_qty'] * it['budget_price'])
    rows.sort(key=lambda it: (it['amount'] is None, -(it['amount'] or ZERO), it['item_code']))
    return rows


def _current_costs():
    """{item_code: Item Master cost} of the items that have one."""
    costs = {}
    for code, cost in Items.objects.filter(item_cost__gt=0).values_list('item_code', 'item_cost').iterator():
        value = _round(Decimal(str(cost)))     # the master keeps it as a float
        if value > 0:
            costs[(code or '').strip()] = value
    return costs


def add_costs(rows):
    """Set Current Cost and the Purchase Cost of the budget year on rows having an item_code.
    Also used by the 2027 tab of Item Monthly Sales."""
    current = _current_costs()
    saved = dict(ItemAverageCost.objects.filter(year=BUDGET_YEAR).values_list('item_code', 'cost'))
    for it in rows:
        it['current_cost'] = current.get(it['item_code'])
        it['cost_edited'] = it['item_code'] in saved
        it['budget_cost'] = saved[it['item_code']] if it['cost_edited'] else it['current_cost']


def add_purchase_amounts(rows):
    """Total Purchase Cost of the budget year = Avg Qty x Purchase Cost, for rows that went through add_costs."""
    for it in rows:
        cost = it['budget_cost']
        it['purchase_amount'] = None if cost is None else _round(it['avg_qty'] * cost)


def _purchase_total(rows):
    """(sum of the Total Purchase Cost column, or None when no item has one; number of items without)."""
    values = [it['purchase_amount'] for it in rows if it['purchase_amount'] is not None]
    return (sum(values, ZERO) if values else None), len(rows) - len(values)


def _totals(rows):
    """Totals of build_average_rows. Amounts are sums of the rounded item figures; None when no item has one."""
    def total(key):
        values = [it[key] for it in rows if it[key] is not None]
        return sum(values, ZERO) if values else None

    return {'items': len(rows),
            'qty': [sum((it['qty'][i] for it in rows), ZERO) for i in range(len(YEARS))],
            'avg_qty': sum((it['avg_qty'] for it in rows), ZERO),
            'amount': total('amount'), 'budget_amount': total('budget_amount'),
            'unpriced': sum(1 for it in rows if it['budget_amount'] is None)}


def _total_cards(totals):
    """The totals as shown above the table: label, text and whether it is negative."""
    def card(label, value, text, box_id=''):
        # box_id / total: the boxes the page keeps up to date while Avg Qty is edited
        return {'label': label, 'text': text if value is not None else '', 'neg': value is not None and value < 0,
                'id': box_id, 'total': _money(value) if box_id else ''}

    cards = [card(f'Qty {_year_label(y)}', qty, _qty_text(qty)) for y, qty in zip(YEARS, totals['qty'])]
    cards.append(card('Avg Qty (3 yrs)', totals['avg_qty'], _qty_text(totals['avg_qty']), 'qty-total'))
    cards.append(card('Selling Amount', totals['amount'], _money(totals['amount']), 'amount-total'))
    return cards


def _year_label(year):
    return f'{year} to date' if year == date.today().year else str(year)


def _money(v):
    return '' if v is None else f'{v:,.2f}'


def _number_keys(show_cost):
    return tuple(k for k in NUMBER_KEYS if show_cost or k not in COST_KEYS)


def _cells(it, show_cost=False):
    """Screen / PDF texts of one row, in the order of _number_keys."""
    cells = []
    for qty, price, month in zip(it['qty'], it['price'], it['month']):
        cells.append({'text': _qty_text(qty) if qty else '', 'neg': qty < 0, 'cls': 'group'})
        cells.append({'text': _money(price), 'neg': False, 'cls': '', 'month': month})
    amount = it['amount']
    cells.append({'text': _qty_text(it['avg_qty']), 'neg': it['avg_qty'] < 0, 'cls': 'group avg', 'edit': 'qty',
                  'month': 'edited' if it['qty_edited'] else ''})
    cells.append({'text': _money(it['avg_price']), 'neg': False, 'cls': 'avg'})
    cells.append({'text': _money(amount), 'neg': amount is not None and amount < 0, 'cls': 'avg amt sell-amt'})
    if show_cost:
        cells.append({'text': _money(it['current_cost']), 'neg': False, 'cls': 'group'})
        cells.append({'text': _money(it['budget_cost']), 'neg': False, 'cls': 'budget', 'edit': 'cost',
                      'month': 'edited' if it['cost_edited'] else ''})
        purchase = it['purchase_amount']
        cells.append({'text': _money(purchase), 'neg': purchase is not None and purchase < 0,
                      'cls': 'budget amt purchase-amt'})
    budget = it['budget_amount']
    cells.append({'text': _money(it['budget_price']), 'neg': False, 'cls': 'group budget', 'edit': 'price',
                  'month': 'edited' if it['edited'] else ''})
    cells.append({'text': _money(budget), 'neg': budget is not None and budget < 0, 'cls': 'budget amt budget-amt'})
    return cells


def _labels():
    """{figure column: heading}"""
    labels = {}
    for year in YEARS:
        labels[f'qty{year}'] = f'Qty {_year_label(year)}'
        labels[f'price{year}'] = f'Last Month Price {_year_label(year)}'
    labels.update(avg_qty='Avg Qty (3 yrs)', avg_price='Avg Selling Price (3 yrs)', amount='Selling Amount',
                  current_cost='Current Cost',
                  budget_cost=f'Purchase Cost {BUDGET_YEAR}', purchase_amount=f'Total Purchase Cost {BUDGET_YEAR}',
                  budget_price=f'Avg Selling Price {BUDGET_YEAR}',
                  budget_amount=f'Budget Amount {BUDGET_YEAR}')
    return labels


def _export_fields(wanted, show_cost):
    """The fields to export, in table order. Nothing (or nothing known) asked for means all the user may see."""
    allowed = ('description', 'brand') + _number_keys(show_cost)
    wanted = set(wanted) & set(allowed)
    return tuple(k for k in allowed if not wanted or k in wanted)


def _field_groups(show_cost):
    """The check boxes of the export popup: (group, [(key, label)])."""
    labels = _labels()
    groups = [('Item details', [('description', 'Description'), ('brand', 'Brand')])]
    for year in YEARS:
        groups.append((_year_label(year), [(k, labels[k]) for k in (f'qty{year}', f'price{year}')]))
    groups.append(('3-year figures', [(k, labels[k]) for k in ('avg_qty', 'avg_price', 'amount')]))
    if show_cost:
        groups.append(('Purchase cost', [(k, labels[k]) for k in COST_KEYS]))
    groups.append((str(BUDGET_YEAR), [(k, labels[k]) for k in ('budget_price', 'budget_amount')]))
    return groups


def _total_values(rows):
    """{field: total} of the fields that can be added up. Prices cannot."""
    totals = _totals(rows)
    values = {f'qty{year}': qty for year, qty in zip(YEARS, totals['qty'])}
    values.update({k: totals[k] for k in ('avg_qty', 'amount', 'budget_amount')})
    if rows and 'purchase_amount' in rows[0]:          # admins only
        values['purchase_amount'] = _purchase_total(rows)[0]
    return values, totals['unpriced']


def _unpriced_note(unpriced):
    return f'Items without a {BUDGET_YEAR} price (nothing in the budget total): {unpriced}'


def _purchase_note(rows):
    total, uncosted = _purchase_total(rows)
    return (f'Total Purchase Amount {BUDGET_YEAR} (sum of Total Purchase Cost {BUDGET_YEAR}): {_money(total) or "-"}. '
            f'Items without a {BUDGET_YEAR} purchase cost: {uncosted}')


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

    typed_qty = saved_quantities(year_filters[0], request.user)
    rows = build_average_rows(year_filters, q, brand_filter, typed_qty)
    show_cost = can_edit_budget(request.user)      # purchase costs are for admins only
    if show_cost:
        add_costs(rows)
        add_purchase_amounts(rows)

    export = request.GET.get('export', '').strip().lower()
    if export in ('xlsx', 'pdf'):
        filter_lines = [
            ('Store', store or 'All'),
            ('Brand', ', '.join(brand_filter) or 'All'),
            ('Salesman', ', '.join(salesman_filter) or 'All'),
            ('Search', q or '-'),
        ]
        fields = _export_fields(request.GET.getlist('col'), show_cost)
        with_totals = request.GET.get('totals') == '1' and bool(rows)
        if export == 'xlsx':
            return _xlsx_response(rows, filter_lines, fields, with_totals)
        if len(rows) > PDF_ROW_LIMIT:
            return HttpResponse(
                f'{len(rows)} items are too many for one PDF (max {PDF_ROW_LIMIT}). '
                'Filter by brand first, or download the Excel file instead.',
                status=400, content_type='text/plain')
        return _pdf_response(rows, filter_lines, fields, with_totals)

    paginator = Paginator(rows, page_size)
    page_obj = paginator.get_page(request.GET.get('page'))
    page_rows = list(page_obj.object_list)
    for it in page_rows:
        it['cells'] = _cells(it, show_cost)

    params = request.GET.copy()
    params.pop('page', None)
    for key in ('export', 'col', 'totals'):
        params.pop(key, None)

    totals = _totals(rows)          # every matching item, not only the ones of this page

    purchase = {}
    if show_cost:
        total, uncosted = _purchase_total(rows)
        purchase = {'purchase_total_text': _money(total), 'purchase_total_neg': total is not None and total < 0,
                    'uncosted': uncosted}

    return render(request, 'item_average_sales/page.html', {
        **purchase, 'show_cost': show_cost,
        'column_count': 2 + len(_number_keys(show_cost)),
        'totals': totals, 'total_cards': _total_cards(totals), 'field_groups': _field_groups(show_cost),
        'budget_total_text': _money(totals['budget_amount']),
        'budget_total_neg': totals['budget_amount'] is not None and totals['budget_amount'] < 0,
        'year_labels': [_year_label(y) for y in YEARS],
        'current_label': _year_label(YEARS[-1]), 'budget_year': BUDGET_YEAR,
        'can_edit': can_edit_budget(request.user),
        'can_edit_qty': can_edit_budget(request.user) and is_whole_company(year_filters[0], request.user),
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
    """POST item + price. An empty price removes the saved one: the 2026 last month price applies again."""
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


@login_required
@require_POST
def save_item_average_cost(request):
    """POST item + cost. An empty cost removes the saved one: the current cost applies again."""
    if not can_edit_budget(request.user):
        return JsonResponse({'ok': False, 'error': 'Only an admin can change the cost.'}, status=403)
    code = request.POST.get('item', '').strip()
    if not code or len(code) > 100 or 'cost' not in request.POST:
        return JsonResponse({'ok': False, 'error': 'Bad request.'}, status=400)
    try:
        cost = parse_budget_value('unit_price', request.POST['cost'])    # same number rules as a price
    except ValueError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    if cost is None:
        ItemAverageCost.objects.filter(item_code=code, year=BUDGET_YEAR).delete()
    else:
        if not _item_exists(code):
            return JsonResponse({'ok': False, 'error': 'Unknown item.'}, status=400)
        ItemAverageCost.objects.update_or_create(
            item_code=code, year=BUDGET_YEAR, defaults={'cost': cost, 'updated_by': request.user})
    return JsonResponse({'ok': True, 'cost': None if cost is None else str(cost)})


@login_required
@require_POST
def save_item_average_qty(request):
    """POST item + qty. An empty qty removes the saved one: the 3-year average applies again."""
    if not can_edit_budget(request.user):
        return JsonResponse({'ok': False, 'error': 'Only an admin can change the quantity.'}, status=403)
    code = request.POST.get('item', '').strip()
    if not code or len(code) > 100 or 'qty' not in request.POST:
        return JsonResponse({'ok': False, 'error': 'Bad request.'}, status=400)
    try:
        qty = parse_budget_value('unit_price', request.POST['qty'])    # 0 or more, up to 2 decimals
    except ValueError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    if qty is None:
        ItemAverageQty.objects.filter(item_code=code, year=BUDGET_YEAR).delete()
    else:
        if not _item_exists(code):
            return JsonResponse({'ok': False, 'error': 'Unknown item.'}, status=400)
        ItemAverageQty.objects.update_or_create(
            item_code=code, year=BUDGET_YEAR, defaults={'qty': qty, 'updated_by': request.user})
    return JsonResponse({'ok': True, 'qty': None if qty is None else str(qty)})


# ---------------------------------------------------------------- Excel / PDF

def _xlsx_response(rows, filter_lines, fields, with_totals):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = TITLE
    labels = dict(_labels(), description='Description', brand='Brand')
    keys = ('item_code',) + fields
    column_of = {key: n for n, key in enumerate(keys, start=1)}
    head = ['Item Code'] + [labels[k] for k in fields]
    ws.append(head)
    for c in ws[1]:
        c.font = Font(bold=True, color='FFFFFF')
        c.fill = PatternFill('solid', fgColor='2C5530')
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)

    def put_text(cell, value):
        cell.value = str(value)
        cell.data_type = 's'   # always text: a value starting with = + - @ must never run as a formula

    def put_number(row, key, value):
        if key in column_of and value is not None:
            cell = ws.cell(row=row, column=column_of[key], value=float(value))
            cell.number_format = '#,##0.00;[Red]-#,##0.00'

    def put_format(row, key, number_format):
        if key in column_of:
            ws.cell(row=row, column=column_of[key]).number_format = number_format

    def put_bold(row, key):
        if key in column_of:
            ws.cell(row=row, column=column_of[key]).font = Font(bold=True)

    # row numbers are counted here: ws.max_row is slow to ask for on every one of thousands of items
    for n, it in enumerate(rows, start=2):
        for key in ('item_code', 'description', 'brand'):
            if key in column_of:
                put_text(ws.cell(row=n, column=column_of[key]), it[key])
        for year, qty, price, month in zip(YEARS, it['qty'], it['price'], it['month']):
            put_number(n, f'qty{year}', qty or None)
            put_number(n, f'price{year}', price)
            if month:
                put_format(n, f'price{year}', f'#,##0.00 "({month})"')
        for key in ('avg_qty', 'avg_price', 'amount', 'budget_price', 'budget_amount'):
            put_number(n, key, it[key])
        put_number(n, 'current_cost', it.get('current_cost'))
        put_number(n, 'purchase_amount', it.get('purchase_amount'))
        if 'budget_cost' in column_of:
            put_number(n, 'budget_cost', it['budget_cost'])
            if it['cost_edited']:
                put_format(n, 'budget_cost', '#,##0.00 "(edited)"')
        if it['edited']:
            put_format(n, 'budget_price', '#,##0.00 "(edited)"')
        if it['qty_edited']:
            put_format(n, 'avg_qty', '#,##0.00 "(edited)"')
        for key in ('amount', 'purchase_amount', 'budget_amount'):
            put_bold(n, key)

    widths = {'description': 46, 'brand': 22}
    for column, key in enumerate(keys, start=1):
        ws.column_dimensions[get_column_letter(column)].width = widths.get(key, 15)
    ws.row_dimensions[1].height = 36
    text_columns = sum(1 for k in keys if k in ('item_code', 'description', 'brand'))
    ws.freeze_panes = f'{get_column_letter(text_columns + 1)}2'
    ws.auto_filter.ref = f'A1:{get_column_letter(len(keys))}{len(rows) + 1}'

    unpriced = 0
    if with_totals:
        values, unpriced = _total_values(rows)
        n = len(rows) + 3          # one empty row keeps the totals out of sorting and filtering
        put_text(ws.cell(row=n, column=1), 'Total')
        for key, value in values.items():
            put_number(n, key, value)
        for key in keys:
            put_bold(n, key)

    info = wb.create_sheet('Filter')
    info.append(['Report', TITLE])
    info.append(['Years', ', '.join(_year_label(y) for y in YEARS)])
    info.append(['Exported', timezone.localtime().strftime('%d %b %Y %H:%M')])
    for label, value in filter_lines:
        info.append([label, None])
        put_text(info.cell(row=info.max_row, column=2), value)
    info.append(['Rules', 'Avg Qty = 3 years of sold qty (invoices less returns) / 3, or the quantity an admin typed '
                          '(marked edited; not used with a Store or Salesman filter). Last month price = average '
                          'price (weighted by qty) of the last month of the year with a sale. Avg Selling Price = '
                          'average of those prices, over the years that have one. Selling Amount = Avg Qty x '
                          f'Avg Selling Price. Avg Selling Price {BUDGET_YEAR} = the {YEARS[-1]} last month price '
                          f'unless an admin typed one (marked edited). Budget Amount '
                          f'{BUDGET_YEAR} = Avg Qty x Avg Selling Price {BUDGET_YEAR}.'])
    info.append(['Items', len(rows)])
    if with_totals and 'budget_amount' in column_of:
        info.append(['Note', _unpriced_note(unpriced)])
    if set(COST_KEYS) & set(fields):
        info.append(['Cost rules', 'Current Cost = the Item Master cost at the time of export. '
                                   f'Purchase Cost {BUDGET_YEAR} = that cost unless an admin typed one '
                                   f'(marked edited). Total Purchase Cost {BUDGET_YEAR} = Avg Qty x Purchase Cost '
                                   f'{BUDGET_YEAR}.'])
    if with_totals and {'budget_cost', 'purchase_amount'} & set(fields):
        info.append(['Note', _purchase_note(rows)])
    info.column_dimensions['A'].width = 14
    info.column_dimensions['B'].width = 90

    buf = BytesIO()
    wb.save(buf)
    return _download(buf, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'xlsx')


def _pdf_response(rows, filter_lines, fields, with_totals):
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

    show_brand = 'brand' in fields
    show_cost = bool(set(COST_KEYS) & set(fields))    # fields never holds a cost for a non-admin
    available = _number_keys(show_cost)
    numbers = [i for i, key in enumerate(available) if key in fields]
    labels = _labels()
    heads = ['Item'] + (['Brand'] if show_brand else []) + [labels[available[i]] for i in numbers]
    text_columns = len(heads) - len(numbers)
    data = [[Paragraph(h, hcell if i < text_columns else hcell_r) for i, h in enumerate(heads)]]
    for it in rows:
        item = f"<b>{escape(it['item_code'])}</b>"
        if it['description'] and 'description' in fields:
            item += f"<br/>{escape(it['description'])}"
        line = [Paragraph(item, cell)] + ([Paragraph(escape(it['brand'] or '-'), brand_style)] if show_brand else [])
        cells = _cells(it, show_cost)
        for c in (cells[i] for i in numbers):
            text = c['text'] or '-'
            if c.get('month'):
                text += f"<br/>({c['month']})"
            line.append(Paragraph(f'<font color="#b91c1c">{text}</font>' if c['neg'] else text, num))
        data.append(line)
    if not rows:
        data.append([Paragraph('No sales found for the selected filters.', cell)] + [''] * (len(heads) - 1))
    unpriced = 0
    if with_totals:
        values, unpriced = _total_values(rows)
        bold = ParagraphStyle('iat_text', parent=cell, fontName='Helvetica-Bold')
        bold_num = ParagraphStyle('iat_num', parent=num, fontName='Helvetica-Bold')
        line = [Paragraph('Total', bold)] + ([''] if show_brand else [])
        for key in (available[i] for i in numbers):
            value = values.get(key)
            text = '' if value is None else _qty_text(value) if 'qty' in key else _money(value)
            line.append(Paragraph(f'<font color="#b91c1c">{text}</font>' if text.startswith('-') else text, bold_num))
        data.append(line)

    page = landscape(A4)
    usable = page[0] - 16 * mm
    width_of = dict(avg_qty=16, avg_price=18, amount=22, current_cost=17, budget_cost=17, purchase_amount=22,
                    budget_price=20, budget_amount=22)                          # mm; the year columns are 15
    number_widths = [width_of.get(key, 15) * mm for key in available]
    # what is left when every field is shown, never so narrow that the item is unreadable (all then shrink a little)
    item_width = max(usable - 20 * mm - sum(number_widths), 34 * mm)
    if 'description' not in fields:
        item_width = 30 * mm
    widths = [item_width] + ([20 * mm] if show_brand else []) + [number_widths[i] for i in numbers]
    scale = min(usable / sum(widths), 1.8)                 # fewer fields: wider columns
    table = Table(data, colWidths=[w * scale for w in widths], repeatRows=1)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2C5530')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#CBD5E1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F8FAFC')]),
        ('TOPPADDING', (0, 0), (-1, -1), 2.5), ('BOTTOMPADDING', (0, 0), (-1, -1), 2.5),
        ('LEFTPADDING', (0, 0), (-1, -1), 3), ('RIGHTPADDING', (0, 0), (-1, -1), 3),
    ]))

    if with_totals:
        table.setStyle(TableStyle([('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#EEF5EE'))]))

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
    notes = [Paragraph(_unpriced_note(unpriced), cell)] if with_totals and 'budget_amount' in fields else []
    if with_totals and {'budget_cost', 'purchase_amount'} & set(fields):
        notes.append(Paragraph(_purchase_note(rows), cell))
    doc.build([Paragraph(TITLE, title),
               Paragraph('Selling Amount = 3-year average sold qty x average of the yearly last month prices. '
                         f'Budget Amount {BUDGET_YEAR} = 3-year average sold qty x Avg Selling Price {BUDGET_YEAR}.',
                         cell),
               Paragraph(escape(sub), cell), *notes, Spacer(1, 3 * mm), table], onFirstPage=footer, onLaterPages=footer)
    return _download(buf, 'application/pdf', 'pdf')


def _download(buf, content_type, ext):
    resp = HttpResponse(buf.getvalue(), content_type=content_type)
    stamp = timezone.localtime().strftime('%Y%m%d_%H%M')
    resp['Content-Disposition'] = f'attachment; filename="item_average_sales_{stamp}.{ext}"'
    resp['Cache-Control'] = 'private, no-store'
    return resp

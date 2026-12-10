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
  * Who can open what (see page_access): an admin (Role = Admin, or a superuser) has every tab. A salesman
    (Role = Salesman) has the 2027 tab only, view only and without costs, with the whole company's figures (not
    limited to their own sales). Anyone else keeps the other tabs, limited as before, without the 2027 tab.
    Alabama users cannot open this page at all.
  * Excel / PDF of the 2027 tab can be limited to some fields (?col=..., Item Code is always there) and can end
    with a totals row (?totals=1): months and quantities, not unit costs. The totals cover every matching item,
    also those a PDF without a brand filter does not list. Without these parameters every field is exported and
    there is no totals row. The Sold Qty tab always exports everything.
  * The 2027 tab also has "Last Month Avg Selling Price": the average price (weighted by qty) of the last month of
    the newest Item Average Sales year having a selling price, within the same store / salesman filters and user
    scope. An admin can type a price instead: it is the "Avg Selling Price 2027" of Item Average Sales
    (ItemAveragePrice, saved through that page's endpoint), so a change on either page shows on both.
  * A percentage an admin applies to the brands selected (ItemPlanPercent) sets the Last Month Avg Selling Price
    of their items to Purchase Cost of the budget year + that percentage (or moves the price shown up or down:
    'from current price'; rows saved before the cost formula add it to the selling price), on this tab only: the column, the proposed sales budgets and the downloads show
    the final price, nothing says a percentage was added, and no other page reads it.
  * Closing Stock 2026 (ItemClosingStock): a company-wide quantity per item that an admin types on the 2027 tab,
    empty until then (an empty box and a typed 0 differ). Only recorded, no calculation uses it. A PDF without a
    brand filter also lists items that have one.
  * Instead of the Proposed Budget Qty column (which stays on the Sold Qty tab, its saved quantities untouched) the
    2027 tab has two Proposed Sales Budget 2027 columns: Total Qty x Last Month Avg Selling Price and
    Avg Qty (3 yrs) x Last Month Avg Selling Price (the Budget Amount 2027 of Item Average Sales), each rounded to
    cents, blank without a price (or without sales / an average). Their totals, over every matching item, are
    shown above the table and can end the downloads.
"""
import calendar
import json
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4
from xml.sax.saxutils import escape

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Sum
from django.http import HttpResponse, JsonResponse, QueryDict
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .brandwise_sales_analysis_views import MONTH_NAMES_SHORT
from .item_monthly_sales_budget import (BUDGET_YEAR, LABELS, _item_exists, add_budget_cells, budgets_for,
                                        can_edit_budget, parse_budget_value)
from .item_monthly_sales_export import MONTHS, PDF_ROW_LIMIT
from .models import ItemAveragePrice, ItemClosingStock, ItemPlanPercent, ItemPlanPercentLog, Items

BUDGET_LABEL = LABELS['qty']
COST_LABELS = ['Current Cost', f'Purchase Cost {BUDGET_YEAR}']
AVG_LABEL = 'Avg Qty (3 yrs)'
PLAN_VIEW = str(BUDGET_YEAR)     # ?view=2027
PLAN_YEAR = 2025                 # the sales year it shows
ZERO = Decimal('0')


# stands in for the user where the 2027 tab reads sales for a salesman: it sees every salesman's, like an admin
COMPANY_VIEWER = SimpleNamespace(is_superuser=True, username='')


def page_access(user):
    """'blocked' (Alabama users), 'admin', 'salesman' (the 2027 tab only) or 'other'."""
    # imported here: only this check needs the catalog module
    from .item_catalog_views import _is_alabama_user
    if _is_alabama_user(user):
        return 'blocked'
    if user.is_superuser or can_edit_budget(user):
        return 'admin'
    role = getattr(user, 'role', None)
    return 'salesman' if role is not None and role.role == 'Salesman' else 'other'


def can_open_plan_tab(user):
    return page_access(user) in ('admin', 'salesman')


def can_edit_plan(user):
    """Prices, percentages, closing stock and budgets of this page: Role = Admin, and not an Alabama account."""
    return can_edit_budget(user) and page_access(user) != 'blocked'


def data_request(request):
    """The request to read the 2027 tab's sales with: for a salesman, as the whole company."""
    if page_access(request.user) != 'salesman':
        return request
    return SimpleNamespace(GET=request.GET, user=COMPANY_VIEWER)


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


def add_selling_prices(request, rows, only_these=False):
    """Set on each row: price_default (Last Month Avg of the newest Item Average Sales year), price_month,
    budget_price (the price an admin typed, else price_default) and price_edited."""
    # imported here: item_average_sales_views imports this module
    from .item_average_sales_views import YEARS, _last_month_prices, _price_sums, _year_filters

    invoices = _year_filters(request, YEARS[-1])['inv_items_all']
    if only_these:      # one page of items: no need to add up the whole year
        invoices = invoices.filter(item_code__in=[r['item_code'] for r in rows])
    last = _last_month_prices(_price_sums(invoices))
    saved = dict(ItemAveragePrice.objects.filter(year=BUDGET_YEAR).values_list('item_code', 'price'))
    percents = {c: (p, b) for c, p, b in ItemPlanPercent.objects.filter(year=BUDGET_YEAR)
                .values_list('item_code', 'percent', 'basis')}
    costs = _purchase_costs([r['item_code'] for r in rows if percents.get(r['item_code'], (0, ''))[1] == 'cost'])

    def added(value, pct):
        return (value * (100 + pct) / 100).quantize(Decimal('0.01'), ROUND_HALF_UP)

    def with_percent(code, price):
        """The selling price with the item's percentage added, for a percentage kept on the selling price."""
        pct, basis = percents.get(code, (None, ''))
        return added(price, pct) if price is not None and pct and basis == 'price' else price

    for r in rows:
        code = r['item_code']
        month, price = last.get(code, (None, None))
        r['price_plain'] = price             # without the percentage: what a typed, then cleared, box returns to
        r['price_original'] = saved.get(code, price)      # the price shown, before any percentage
        r['price_default'] = with_percent(code, price)
        r['price_month'] = calendar.month_abbr[month] if month else ''
        r['price_edited'] = code in saved
        r['budget_price'] = with_percent(code, saved[code]) if r['price_edited'] else r['price_default']
        if code in costs:      # priced from the purchase cost: that replaces the average and a typed price
            r['price_default'] = r['budget_price'] = added(costs[code], percents[code][0])
            r['price_month'], r['price_edited'] = '', False


@login_required
@require_POST
def save_plan_price(request):
    """The price box of the 2027 tab: like the Item Average Sales price save (the same saved price), and it also
    drops the item's percentage, so the price typed here is the price shown here."""
    if not can_edit_plan(request.user):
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
        with transaction.atomic():
            ItemAveragePrice.objects.update_or_create(
                item_code=code, year=BUDGET_YEAR, defaults={'price': price, 'updated_by': request.user})
            ItemPlanPercent.objects.filter(item_code=code, year=BUDGET_YEAR).delete()
            # the typed price is the new original: an earlier Apply must not be undone on top of it
            ItemPlanPercentLog.objects.filter(item_code=code, year=BUDGET_YEAR, undone=False).update(undone=True)
    return JsonResponse({'ok': True, 'price': None if price is None else str(price)})


PERCENT_MIN, PERCENT_MAX = Decimal('-90'), Decimal('500')


def _brand_codes(user, brands):
    """Item codes of every item of these brands, as the 2027 tab lists them (the search box does not matter)."""
    from .item_monthly_sales_views import _filters       # imported here: that module imports this one
    params = QueryDict(mutable=True)
    params.setlist('brand', brands)
    params['year'] = str(PLAN_YEAR)
    return [r['item_code'] for r in build_rows(_filters(SimpleNamespace(GET=params, user=user)))]


def _pct_text(v):
    """4.500000 -> '4.5%', -5 -> '-5%'."""
    return f'{_plain_qty(v.quantize(Decimal("0.01"), ROUND_HALF_UP))}%'


def _last_change(codes):
    """The newest change of these items that can still be undone, or None."""
    return (ItemPlanPercentLog.objects.filter(year=BUDGET_YEAR, item_code__in=codes, undone=False)
            .select_related('updated_by').order_by('-id').first())


def percent_status(codes):
    """What the panel says about the items of the selected brands: the percentage applied now and the last change."""
    saved = {c: (p, b) for c, p, b in ItemPlanPercent.objects.filter(year=BUDGET_YEAR, item_code__in=codes)
             .values_list('item_code', 'percent', 'basis')}
    counted = codes
    if any(b == 'cost' for _p, b in saved.values()):       # an item without a cost cannot be priced from it
        with_cost = _purchase_costs(codes)
        counted = [c for c in codes if c in saved or c in with_cost]
    values = {saved.get(c) for c in counted}
    if len(values) > 1:
        current = 'mixed (items have different percentages)'
    else:
        value = values.pop() if values else None
        if value is None:
            current = 'none'
        elif value[1] == 'cost':
            current = f'Purchase Cost {BUDGET_YEAR} {"-" if value[0] < 0 else "+"} {_pct_text(abs(value[0]))}'
        else:
            current = _pct_text(value[0])
    last = _last_change(codes)
    text = ''
    if last:
        who = last.updated_by.username if last.updated_by else 'unknown'
        text = f'{timezone.localtime(last.created_at):%d %b %H:%M}, {who}, {last.action}'
    return {'current': current, 'last': text, 'any': bool(saved), 'undo': last.action if last else ''}


def _set_percents(percents, user):
    """{item_code: (percent, basis) or None}: save them (None removes the item's percentage)."""
    ItemPlanPercent.objects.filter(year=BUDGET_YEAR, item_code__in=[c for c, p in percents.items() if p is None]).delete()
    ItemPlanPercent.objects.bulk_create(
        [ItemPlanPercent(item_code=c, year=BUDGET_YEAR, percent=p[0], basis=p[1], updated_by=user,
                         updated_at=timezone.now()) for c, p in percents.items() if p is not None],
        batch_size=500, update_conflicts=True, unique_fields=['item_code', 'year'],
        update_fields=['percent', 'basis', 'updated_by', 'updated_at'])


def _error(message, status=400):
    return JsonResponse({'ok': False, 'error': message}, status=status)


@login_required
@require_POST
def save_plan_percent(request):
    """POST brand (one or more) + action:
      apply (default): percent + mode. mode 'cost' (default) makes the price Purchase Cost + percent (items without
                       a cost are left as they are). mode 'current' changes the price shown now by that percentage.
      reset:           every item goes back to its original price.
      undo:            the last apply / reset of these items is taken back.
    Only the 2027 tab uses the percentages. Everything is saved, or nothing."""
    if not can_edit_plan(request.user):
        return _error('Only an admin can change the price.', 403)
    brands = [b.strip() for b in request.POST.getlist('brand') if b.strip()]
    if not brands:
        return _error('Select a brand first.')
    action = request.POST.get('action', 'apply')
    mode = request.POST.get('mode', 'cost')
    if action not in ('apply', 'reset', 'undo') or mode not in ('cost', 'current'):
        return _error('Bad request.')
    pct = ZERO
    if action == 'apply':
        try:
            pct = Decimal(request.POST.get('percent', '').strip().replace(',', ''))
            if not pct.is_finite() or pct != pct.quantize(Decimal('0.01')):
                raise ArithmeticError
        except (ArithmeticError, ValueError):
            return _error('Enter a percentage with up to 2 decimals, e.g. 5 or -2.5.')
        if not PERCENT_MIN <= pct <= PERCENT_MAX:
            return _error(f'The percentage must be between {PERCENT_MIN} and {PERCENT_MAX}.')
    codes = _brand_codes(request.user, brands)
    if not codes:
        return _error('No items found for these brands.')

    with transaction.atomic():
        if action == 'undo':
            last = _last_change(codes)
            if last is None:
                return _error('There is nothing to undo for these brands.')
            rows = ItemPlanPercentLog.objects.filter(batch=last.batch, item_code__in=codes, undone=False)
            _set_percents({r.item_code: None if r.old_percent is None else (r.old_percent, r.old_basis)
                           for r in rows}, request.user)
            count = rows.update(undone=True)
            return JsonResponse({'ok': True, 'items': count})

        old = {c: (p, b) for c, p, b in ItemPlanPercent.objects.select_for_update()
               .filter(year=BUDGET_YEAR, item_code__in=codes).values_list('item_code', 'percent', 'basis')}
        from_cost = action == 'apply' and mode == 'cost'
        costs = _purchase_costs(codes) if from_cost else {}
        if from_cost and not costs:
            return _error('None of these items has a purchase cost. Nothing was changed.')
        changed = {}     # item_code -> the new (percentage, basis) or None, items whose price changes only
        skipped = 0      # items without a purchase cost
        for code in codes:
            if from_cost:
                if code not in costs:
                    skipped += 1
                    continue
                new = (pct, 'cost')        # also with 0%: the price is then the cost
            elif action == 'apply':        # from the price shown now
                percent, basis = old.get(code, (ZERO, 'price'))
                percent = (((100 + percent) * (100 + pct) / 100) - 100).quantize(Decimal('0.000001'), ROUND_HALF_UP)
                if not PERCENT_MIN <= percent <= PERCENT_MAX:
                    return _error(f'This would take item {code} beyond {PERCENT_MIN}% to {PERCENT_MAX}% of its '
                                  f'{"purchase cost" if basis == "cost" else "original price"}. Nothing was changed.')
                new = (percent, basis) if percent or basis == 'cost' else None
            else:
                new = None                 # reset
            if new != old.get(code):
                changed[code] = new
        if changed:
            if action == 'reset':
                label = 'Reset to original'
            else:
                label = (f'{"+" if pct > 0 else ""}{_pct_text(pct)} '
                         f'from {"purchase cost" if from_cost else "current price"}')
            batch = uuid4().hex
            ItemPlanPercentLog.objects.bulk_create(
                [ItemPlanPercentLog(batch=batch, item_code=c, year=BUDGET_YEAR, action=label, updated_by=request.user,
                                    old_percent=old[c][0] if c in old else None, new_percent=p[0] if p else None,
                                    old_basis=old[c][1] if c in old else 'price', new_basis=p[1] if p else 'price')
                 for c, p in changed.items()],
                batch_size=500)
            _set_percents(changed, request.user)
    return JsonResponse({'ok': True, 'items': len(codes) - skipped, 'skipped': skipped, 'percent': str(pct)})


def _purchase_costs(codes):
    """{item_code: Purchase Cost of the budget year} of the items that have one above zero."""
    if not codes:
        return {}
    rows = [{'item_code': c} for c in codes]
    add_cost_columns(rows)
    return {r['item_code']: r['budget_cost'] for r in rows if r['budget_cost'] and r['budget_cost'] > 0}


def add_closing_stock(rows):
    """Set r['closing_stock'] (the quantity an admin typed, else None) on each row."""
    saved = dict(ItemClosingStock.objects.filter(year=CLOSING_YEAR).values_list('item_code', 'qty'))
    for r in rows:
        r['closing_stock'] = saved.get(r['item_code'])


def _plain_qty(v):
    """150.00 -> '150', 12.50 -> '12.5': what the box shows."""
    s = f'{v:f}'
    return s.rstrip('0').rstrip('.') if '.' in s else s


@login_required
@require_POST
def save_closing_stock(request):
    """POST item + stock. An empty stock removes the saved one (nothing entered)."""
    if not can_edit_plan(request.user):
        return JsonResponse({'ok': False, 'error': 'Only an admin can change the closing stock.'}, status=403)
    code = request.POST.get('item', '').strip()
    if not code or len(code) > 100 or 'stock' not in request.POST:
        return JsonResponse({'ok': False, 'error': 'Bad request.'}, status=400)
    try:
        qty = parse_budget_value('unit_price', request.POST['stock'])    # 0 or more, up to 2 decimals
    except ValueError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    if qty is None:
        ItemClosingStock.objects.filter(item_code=code, year=CLOSING_YEAR).delete()
    else:
        if not _item_exists(code):
            return JsonResponse({'ok': False, 'error': 'Unknown item.'}, status=400)
        ItemClosingStock.objects.update_or_create(
            item_code=code, year=CLOSING_YEAR, defaults={'qty': qty, 'updated_by': request.user})
    return JsonResponse({'ok': True, 'stock': None if qty is None else str(qty)})


def add_sales_budgets(rows):
    """Set r['sales_total'] = Total Qty x price and r['sales_avg'] = Avg Qty x price, on rows that went through
    add_average_qty and add_selling_prices. None without a price (sales_total: or without sales, sales_avg: or without an average)."""
    cent = Decimal('0.01')
    for r in rows:
        price = r['budget_price']
        r['sales_total'] = (None if price is None or not r['sold']
                            else (r['total'] * price).quantize(cent, rounding=ROUND_HALF_UP))
        r['sales_avg'] = (None if price is None or r['avg_qty'] is None
                          else (r['avg_qty'] * price).quantize(cent, rounding=ROUND_HALF_UP))


def _sales_boxes(values):
    """The two totals above the table: id, label, exact value for the script, text, negative?"""
    boxes = []
    for key, box_id in zip(SALES_KEYS, ('sales-total-box', 'sales-avg-box')):
        v = values[key]
        boxes.append({'id': box_id, 'label': f'Total {SALES_LABELS[key]}', 'data': f'{v or ZERO:.2f}',
                      'text': '' if v is None else f'{v:,.2f}', 'neg': v is not None and v < 0})
    return boxes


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
PRICE_LABEL = 'Last Month Avg Selling Price'
CLOSING_YEAR = 2026
CLOSING_LABEL = f'Closing Stock {CLOSING_YEAR}'
SALES_KEYS = ('sales_total', 'sales_avg')
SALES_LABELS = {'sales_total': f'Proposed Sales Budget {BUDGET_YEAR} (Total Qty x Price)',
                'sales_avg': f'Proposed Sales Budget {BUDGET_YEAR} (Avg Qty x Price)'}


def _all_fields(plan, show_cost):
    """The fields of the exports after Item Code, in table order."""
    return (('description', 'brand') + MONTH_KEYS + ('total', 'avg_qty') + (('variance', 'budget_price') if plan else ())
            + (COST_FIELDS if show_cost else ()) + ((SALES_KEYS + ('closing_stock',)) if plan else ('budget',)))


def _export_fields(wanted, plan, show_cost):
    """The chosen fields in table order. Nothing (or nothing known) asked for means all the user may see."""
    allowed = _all_fields(plan, show_cost)
    wanted = set(wanted) & set(allowed)
    return tuple(k for k in allowed if not wanted or k in wanted)


def _labels():
    """{field: heading} of the Excel file and of the popup."""
    labels = dict(zip(MONTH_KEYS, MONTHS))
    labels.update(description='Description', brand='Brand', total='Total Qty', avg_qty=AVG_LABEL,
                  variance='Variance', budget_price=PRICE_LABEL, closing_stock=CLOSING_LABEL, budget=BUDGET_LABEL,
                  **SALES_LABELS)
    labels.update(zip(COST_FIELDS, COST_LABELS))
    return labels


def _field_groups(show_cost):
    """The check boxes of the download popup: (group, [(key, label)], is the months group)."""
    labels = _labels()

    def group(name, keys):
        return name, [(k, labels[k]) for k in keys], keys == MONTH_KEYS

    groups = [group('Item details', ('description', 'brand')), group('Months', MONTH_KEYS),
              group('Quantities', ('total', 'avg_qty', 'variance')),
              group('Selling price', ('budget_price',))]
    if show_cost:
        groups.append(group('Purchase cost', COST_FIELDS))
    return groups + [group('Sales budget', SALES_KEYS), group('Closing stock', ('closing_stock',))]


def total_values(rows):
    """{field: total} of the quantity columns, of rows that went through add_variance. Unit costs are not added up."""
    values = {key: sum((r['m'][i] for r in rows), ZERO) for i, key in enumerate(MONTH_KEYS)}
    values['total'] = sum((r['total'] for r in rows), ZERO)
    for key in ('avg_qty', 'variance', 'budget'):
        found = [r[key] for r in rows if r[key] is not None]
        values[key] = sum(found) if found else None
    if rows and 'sales_total' in rows[0]:          # the 2027 tab
        for key in SALES_KEYS + ('closing_stock',):
            found = [r[key] for r in rows if r[key] is not None]
            values[key] = sum(found) if found else None
    return values


def qty_view(request, f, page_size, export, plan=False):
    """The Sold Qty tab of item_monthly_sales, or the 2027 tab when plan (screen, Excel and PDF)."""
    rows = build_rows(f)
    year = f['selected_year']
    reader = data_request(request) if plan else request      # whose sales the figures are worked out from
    only_plan = page_access(request.user) == 'salesman'
    pct_status = None
    if plan and not export and f['brand_filter'] and can_edit_plan(request.user):
        pct_status = percent_status(_brand_codes(request.user, f['brand_filter']))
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
            add_average_qty(reader, rows)
            add_variance(rows)
            if show_cost:
                add_cost_columns(rows)
            if plan:
                add_selling_prices(reader, rows)
                add_sales_budgets(rows)
                add_closing_stock(rows)
            totals = total_values(rows) if with_totals and rows else None
            return xlsx_response(rows, year, filter_lines, plan, show_cost, wanted, totals)
        matching = rows
        if plan:
            add_closing_stock(matching)
        if not f['brand_filter']:
            rows = [r for r in rows if r['sold'] or r['budget'] is not None or r.get('closing_stock') is not None]
            filter_lines.append(('Items listed', 'with sales, a budget or a closing stock '
                                                 '(select a brand to list all its items)'))
        if len(rows) > PDF_ROW_LIMIT:
            return HttpResponse(
                f'{len(rows)} items are too many for one PDF (max {PDF_ROW_LIMIT}). '
                'Filter by brand first, or download the Excel file instead.',
                status=400, content_type='text/plain')
        counted = matching if with_totals else rows
        add_average_qty(reader, counted)
        add_variance(counted)
        if show_cost:
            add_cost_columns(rows)
        if plan:
            add_selling_prices(reader, counted)
            add_sales_budgets(counted)
        totals = total_values(matching) if with_totals and rows else None
        if totals and len(matching) > len(rows) and any(
                r['avg_qty'] and not (r['sold'] or r['budget'] is not None or r.get('closing_stock') is not None)
                for r in matching):
            filter_lines.append(('Totals', 'include items not listed (no sales this year, no budget, no closing stock)'))
        return pdf_response(rows, year, filter_lines, plan, show_cost, wanted, totals)

    paginator = Paginator(rows, page_size)
    page_obj = paginator.get_page(request.GET.get('page'))
    page_rows = list(page_obj.object_list)
    add_budget_cells(page_rows, 'qty')
    sales_boxes = []
    if plan:      # the totals above the table cover every matching item, so every row is worked out
        add_average_qty(reader, rows)
        add_variance(rows)
        add_selling_prices(reader, rows)
        add_sales_budgets(rows)
        add_closing_stock(rows)
        sales_boxes = _sales_boxes(total_values(rows))
    else:
        add_average_qty(request, page_rows)
        add_variance(page_rows)
    if show_cost:
        add_cost_columns(page_rows)
    for it in page_rows:
        it['cells'] = [{'text': _qty_text(v) if v else '', 'neg': v < 0} for v in it['m']]
        it['total_text'] = _qty_text(it['total'])
        it['avg_text'] = '' if it['avg_qty'] is None else _qty_text(it['avg_qty'])
        it['variance_text'] = '' if it['variance'] is None else _qty_text(it['variance'])
        if plan:
            it['price_text'] = _cost_text(it['budget_price'])
            # exact quantities for the script that works the two amounts out while a price is typed
            it['total_attr'] = f"{it['total']:f}" if it['sold'] else ''
            it['avg_attr'] = '' if it['avg_qty'] is None else f"{it['avg_qty']:f}"
            it['closing_input'] = '' if it['closing_stock'] is None else _plain_qty(it['closing_stock'])
            it['closing_text'] = '' if it['closing_stock'] is None else _qty_text(it['closing_stock'])
            for key in SALES_KEYS:
                it[key + '_text'] = '' if it[key] is None else f'{it[key]:,.2f}'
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
        'salesmen': [] if only_plan else f['salesmen'], 'only_plan': only_plan, 'pct_status': pct_status,
        'month_names': MONTH_NAMES_SHORT, 'view': 'qty', 'pmode': 'latest', 'plan': plan, 'show_cost': show_cost,
        'rows': page_rows, 'page_obj': page_obj, 'total_count': paginator.count,
        'querystring': params.urlencode(),
        'qs_noview': params_noview.urlencode(),
        'filters': {'q': f['q'], 'brand_filter': f['brand_filter'], 'salesman_filter': f['salesman_filter'],
                    'store': f['store'], 'page_size': page_size},
        'budget_label': BUDGET_LABEL, 'budget_field': 'qty', 'avg_label': AVG_LABEL,
        'export_groups': _field_groups(show_cost) if plan else [], 'price_year': YEAR_OF_PRICE(),
        'budget_year': BUDGET_YEAR, 'closing_year': CLOSING_YEAR, 'sales_boxes': sales_boxes, 'can_open_plan': can_open_plan_tab(request.user),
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
        if key in SALES_KEYS:          # amounts: always two decimals
            cell.value, cell.number_format = float(v), '#,##0.00;[Red]-#,##0.00'
            return cell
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
            put_qty(n, 'closing_stock', r['closing_stock'])
        if plan and 'budget_price' in column_of and r['budget_price'] is not None:
            price = ws.cell(row=n, column=column_of['budget_price'], value=float(r['budget_price']))
            note = 'edited' if r['price_edited'] else r['price_month']
            price.number_format = f'#,##0.00 "({note})"' if note else '#,##0.00'
        for key in COST_FIELDS:
            if key in column_of and r[key] is not None:
                cost = ws.cell(row=n, column=column_of[key], value=float(r[key]))
                cost.number_format = '#,##0.00 "(edited)"' if key == 'budget_cost' and r['cost_edited'] else '#,##0.00'
        put_qty(n, 'budget', r['budget'])
        for key in SALES_KEYS:
            put_qty(n, key, r.get(key))

    widths = {'item_code': 14, 'description': 46, 'brand': 22, 'total': 14, 'avg_qty': 17, 'variance': 14,
              'budget_price': 17, 'closing_stock': 16, 'current_cost': 16, 'budget_cost': 19, 'budget': 24,
              'sales_total': 28, 'sales_avg': 28}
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
    if 'closing_stock' in column_of:
        info.append([CLOSING_LABEL, 'Quantity typed by an admin on the 2027 tab (empty = nothing entered)'])
    for key, rule in (('sales_total', 'Total Qty x Last Month Avg Selling Price'),
                      ('sales_avg', f'{AVG_LABEL} x Last Month Avg Selling Price')):
        if key in column_of:
            info.append([SALES_LABELS[key], rule])
    if 'budget_price' in column_of:
        info.append([PRICE_LABEL, 'Average selling price (weighted by qty) of the last month with a sale in '
                                  f'{YEAR_OF_PRICE()}, or the price an admin typed (marked edited), the same figure as '
                                  f'Avg Selling Price {BUDGET_YEAR} on Item Average Sales'])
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
    page = landscape(A4)
    width_of = dict(brand=21, total=16, avg_qty=16, variance=16, closing_stock=16, budget_price=16, current_cost=20, budget_cost=22,
                    budget=20, sales_total=24, sales_avg=24)

    def others_for(month, **narrower):
        widths = dict(width_of, **narrower)
        return [widths.get(key, month) * mm for key in fields if key != 'description']

    month = 13 if plan else 13.5
    others = others_for(month)
    if complete:      # every field: the item takes what is left, on A3 when even narrow columns leave it too little
        if plan:
            others = others_for(12, brand=20, budget_price=15)
            if page[0] - 16 * mm - sum(others) < 34 * mm:
                page = landscape(A3)
                others = others_for(14)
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

    def money(v):
        return f'<font color="#b91c1c">{v:,.2f}</font>' if v < 0 else f'{v:,.2f}'

    fields = _export_fields(wanted, plan, show_cost)
    columns = tuple(k for k in fields if k != 'description')      # the description sits under the item code
    heads = dict(zip(MONTH_KEYS, MONTHS))
    heads.update(brand='Brand', total='Total Qty', avg_qty='Avg Qty<br/>(3 yrs)', variance='Variance',
                 budget_price='Last Month Avg<br/>Selling Price', closing_stock=f'Closing<br/>Stock {CLOSING_YEAR}',
                 current_cost='Current<br/>Cost', budget_cost=f'Purchase<br/>Cost {BUDGET_YEAR}',
                 budget=f'Proposed<br/>Budget Qty {BUDGET_YEAR}',
                 sales_total=f'Proposed Sales<br/>Budget {BUDGET_YEAR}<br/>(Total Qty x Price)',
                 sales_avg=f'Proposed Sales<br/>Budget {BUDGET_YEAR}<br/>(Avg Qty x Price)')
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
        elif key == 'budget_price':
            text = _cost_text(r['budget_price']) or '-'
            if r['budget_price'] is not None and (r['price_edited'] or r['price_month']):
                text += f"<br/>({'edited' if r['price_edited'] else r['price_month']})"
        elif key in COST_FIELDS:
            text = _cost_text(r[key]) or '-'
        elif key in SALES_KEYS:
            text = '-' if r[key] is None else money(r[key])
        elif key == 'closing_stock':
            text = '-' if r['closing_stock'] is None else _qty_text(r['closing_stock'])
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
            text = ('' if value is None else money(value) if key in SALES_KEYS else qty(value) if value else '0')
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


def YEAR_OF_PRICE():
    """The year of the default Last Month Avg Selling Price, for the notes."""
    from .item_average_sales_views import YEARS

    return YEARS[-1]


def _download(buf, content_type, year, ext, plan=False):
    resp = HttpResponse(buf.getvalue(), content_type=content_type)
    stamp = timezone.localtime().strftime('%Y%m%d_%H%M')
    name = f'item_monthly_{PLAN_VIEW}_plan_sales_{year}' if plan else f'item_monthly_sold_qty_{year}'
    resp['Content-Disposition'] = f'attachment; filename="{name}_{stamp}.{ext}"'
    resp['Cache-Control'] = 'private, no-store'
    return resp

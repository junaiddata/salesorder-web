"""
Detailed Purchase Analysis: open + closed A/P invoices (item level) with warehouse.
Independent from sap_purchaseorder_views.py.
"""
import calendar
import json
import logging
from datetime import date, datetime
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from collections import defaultdict

from django.db.models import Q, Sum, Max, Count, Value, DecimalField, ExpressionWrapper, F, OuterRef, Subquery
from django.db.models import CharField
from django.db.models.functions import Coalesce, NullIf
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render, get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .models import DetailedPurchaseCancelledInvoice, DetailedPurchaseInvoice, DetailedPurchaseInvoiceItem, Items
from .detailed_purchase_analysis_pdf import build_brand_pdf, build_lines_pdf
from .detailed_purchase_analysis_services import CREDIT_PREFIX, save_detailed_purchaseorders
from .sap_purchaseorder_views import _user_can_see_price

logger = logging.getLogger(__name__)

_ZERO = Value(0, output_field=DecimalField())

# Year filter default when the page is opened without ?year=
DEFAULT_YEAR = 2026
# Earliest year always offered in the Year dropdown
FIRST_YEAR = 2024
# Earliest year in the Year dropdown of the list, Monthly Cost and Import / Local pages
LIST_FIRST_YEAR = 2022
# Most PO lines one PDF export may hold (larger ones are slow and can time out)
PDF_MAX_LINES = 3000


# Pseudo-brand for PO lines whose item is missing from the Item Master (or has no firm)
NO_BRAND = '__none__'
NO_BRAND_LABEL = 'No Brand (not in Item Master)'


def _cancelled_numbers():
    return DetailedPurchaseCancelledInvoice.objects.values('po_number')


def live_orders():
    """Open and closed POs. Cancelled ones (SAP reports them as Closed) are never shown."""
    return DetailedPurchaseInvoice.objects.exclude(po_number__in=_cancelled_numbers())


def _after_invoice_discount(field):
    """
    A line figure minus its share of the discount given on the whole invoice. SAP keeps that discount on the
    document (TotalDiscount) and not in the line, so it is shared over the lines in proportion to their value.
    """
    share = F(field) * F('purchaseorder__total_discount') / NullIf(F('purchaseorder__row_total_sum'), _ZERO)
    return ExpressionWrapper(F(field) - Coalesce(share, _ZERO),
                             output_field=DecimalField(max_digits=20, decimal_places=6))


def live_lines():
    """
    PO lines of the orders in live_orders(). Use net_total / net_price (after invoice discount) for every
    value shown; row_total / price are the line figures exactly as SAP sends them.
    """
    # lines without an item code are service charges (rent, customs duty, freight...), not item purchases
    return (DetailedPurchaseInvoiceItem.objects.exclude(purchaseorder__po_number__in=_cancelled_numbers())
            .exclude(item_no='')
            .annotate(net_total=_after_invoice_discount('row_total'), net_price=_after_invoice_discount('price')))


# condition matching invoice lines only, for "number of invoices" figures
INVOICES_ONLY = ~Q(purchaseorder__po_number__startswith=CREDIT_PREFIX)


def _with_brand(qs):
    """Annotate each PO line with its brand (Items.item_firm, matched on item code); '' if unknown."""
    return qs.annotate(
        brand=Coalesce(
            Subquery(Items.objects.filter(item_code=OuterRef('item_no')).values('item_firm')[:1]),
            Value(''),
            output_field=CharField(),
        )
    )


def _parse_date(s):
    if not s:
        return None
    try:
        return datetime.strptime(s, '%Y-%m-%d').date()
    except ValueError:
        return None


@csrf_exempt
@require_POST
def detailed_purchase_analysis_receive(request):
    """Receive mapped open+closed A/P invoices pushed by the PC sync script."""
    try:
        data = json.loads(request.body)
        expected_key = getattr(settings, 'VPS_API_KEY', 'your-secret-api-key')
        if not data.get('api_key') or data.get('api_key') != expected_key:
            return JsonResponse({'success': False, 'error': 'Invalid API key'}, status=401)

        purchase_orders = data.get('purchase_orders', [])
        if not purchase_orders:
            return JsonResponse({'success': False, 'error': 'No purchase orders provided'})

        stats = save_detailed_purchaseorders(purchase_orders)
        return JsonResponse({'success': True, 'stats': stats})
    except Exception as e:
        logger.exception('Error in detailed_purchase_analysis_receive')
        return JsonResponse({'success': False, 'error': str(e), 'error_type': type(e).__name__}, status=500)


def _brand_comparison(qs, brand_filter, show_price):
    """
    Brand-wise comparison (same layout idea as Supplier/Brandwise Item Analysis):
      - summary: a Total column for the selected brands, then one column per selected brand
      - ranked: each brand's items ranked side by side (by value, or qty if prices hidden)
    """
    pct = lambda a, b: (a / b * 100) if b else Decimal('0')

    figures = {
        'po_count': Count('purchaseorder_id', filter=INVOICES_ONLY, distinct=True),
        'open_po': Count('purchaseorder_id', filter=INVOICES_ONLY & Q(purchaseorder__status='O'), distinct=True),
        'closed_po': Count('purchaseorder_id', filter=INVOICES_ONLY & Q(purchaseorder__status='C'), distinct=True),
        'item_count': Count('item_no', distinct=True),
        'qty': Coalesce(Sum('quantity'), _ZERO),
        'value': Coalesce(Sum('net_total'), _ZERO),
    }
    summary_rows = {r['brand']: r for r in qs.values('brand').annotate(**figures)}
    # qs is already limited to the selected brands. Totalled in the database rather than by adding the
    # brand columns, so an invoice with lines from several brands is counted once.
    total = qs.aggregate(**figures)
    total.update(
        brand='Total', is_total=True,
        avg_rate=(total['value'] / total['qty']) if total['qty'] else Decimal('0'),
        share=pct(total['value'], total['value']),
    )

    # brand -> item_no -> aggregates (grouped by PO number in SQL, merged here)
    data = defaultdict(dict)
    grouped = qs.values('brand', 'item_no', 'purchaseorder__po_number').annotate(
        qty=Coalesce(Sum('quantity'), _ZERO),
        value=Coalesce(Sum('net_total'), _ZERO),
        description=Max('description'),
        po_date=Max('purchaseorder__posting_date'),
    )
    for r in grouped:
        d = data[r['brand']].setdefault(r['item_no'], {
            'item_code': r['item_no'], 'description': r['description'] or '', 'docs': {},
            'qty': Decimal('0'), 'value': Decimal('0'),
        })
        d['qty'] += r['qty']
        d['value'] += r['value']
        d['docs'][r['purchaseorder__po_number']] = r['po_date']
        if not d['description'] and r['description']:
            d['description'] = r['description']

    # Current cost from Item Master (Items.item_cost); only needed when prices are visible.
    cost_map = {}
    if show_price:
        codes = [code for items_by_code in data.values() for code in items_by_code if code]
        for start in range(0, len(codes), 500):
            cost_map.update(
                Items.objects.filter(item_code__in=codes[start:start + 500]).values_list('item_code', 'item_cost')
            )
        for items_by_code in data.values():
            for code, d in items_by_code.items():
                d['current_cost'] = cost_map.get(code)

    sort_key = (lambda i: i['value']) if show_price else (lambda i: i['qty'])
    ranked = {}
    key_of = lambda b: '' if b == NO_BRAND else b
    label_of = lambda b: NO_BRAND_LABEL if b == NO_BRAND else b
    for brand in brand_filter:
        items = sorted(data.get(key_of(brand), {}).values(), key=sort_key, reverse=True)
        for it in items:
            # most recent documents first (by posting date); template shows the first few
            docs = sorted(it['docs'], key=lambda n: (it['docs'][n] or date.min, n), reverse=True)
            it['doc_list'] = docs[:3]
            it['doc_more'] = max(0, len(docs) - 3)
            it['doc_all'] = ', '.join(docs)
        ranked[brand] = items

    grand_value = sum((summary_rows.get(key_of(b), {}).get('value', Decimal('0')) for b in brand_filter), Decimal('0'))
    brand_summaries = []
    for brand in brand_filter:
        r = summary_rows.get(key_of(brand), {})
        qty = r.get('qty', Decimal('0'))
        value = r.get('value', Decimal('0'))
        brand_summaries.append({
            'brand': label_of(brand),
            'po_count': r.get('po_count', 0), 'open_po': r.get('open_po', 0), 'closed_po': r.get('closed_po', 0),
            'item_count': r.get('item_count', 0),
            'qty': qty,
            'value': value,
            'avg_rate': (value / qty) if qty else Decimal('0'),
            'share': pct(value, grand_value),
        })

    rank_rows = []
    for i in range(max((len(v) for v in ranked.values()), default=0)):
        rank_rows.append({
            'rank': i + 1,
            'cells': [ranked[b][i] if i < len(ranked[b]) else None for b in brand_filter],
        })
    return [total] + brand_summaries, brand_summaries, rank_rows


def _filtered_items(request):
    """PO lines matching the request's filters; shared by the list page and the PDF export."""
    qs = _with_brand(live_lines().select_related('purchaseorder'))
    # Year filter: ?year=2026 (default DEFAULT_YEAR) or ?year=all
    year_param = request.GET.get('year', '').strip().lower()
    if year_param == 'all':
        selected_year = None
    elif year_param.isdigit():
        selected_year = int(year_param)
    else:
        selected_year = DEFAULT_YEAR
    if selected_year:
        qs = qs.filter(purchaseorder__posting_date__year=selected_year)

    # Month filter (multi-select): ?month=1&month=3 ... (default: all months). Invalid values are ignored.
    selected_months = sorted({
        int(m) for m in request.GET.getlist('month')
        if m.strip().isdigit() and 1 <= int(m) <= 12
    })
    if selected_months:
        qs = qs.filter(purchaseorder__posting_date__month__in=selected_months)

    q =request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip().upper()  # O / C / '' (all)
    warehouse = request.GET.get('warehouse', '').strip()
    purchaser_filter = [p.strip() for p in request.GET.getlist('purchaser') if p and p.strip()]
    brand_filter = [b.strip() for b in request.GET.getlist('brand') if b and b.strip()]
    start = _parse_date(request.GET.get('start', '').strip())
    end = _parse_date(request.GET.get('end', '').strip())

    if status in ('O', 'C'):
        qs = qs.filter(purchaseorder__status=status)
    if warehouse:
        qs = qs.filter(warehouse_code=warehouse)
    if purchaser_filter:
        qs = qs.filter(purchaseorder__salesman_name__in=purchaser_filter)
    if brand_filter:
        brand_q = Q(brand__in=[b for b in brand_filter if b != NO_BRAND])
        if NO_BRAND in brand_filter:
            brand_q |= Q(brand='')
        qs = qs.filter(brand_q)
    if start:
        qs = qs.filter(purchaseorder__posting_date__gte=start)
    if end:
        qs = qs.filter(purchaseorder__posting_date__lte=end)
    if q:
        qs = qs.filter(
            Q(purchaseorder__po_number__icontains=q) |
            Q(purchaseorder__supplier_name__icontains=q) |
            Q(purchaseorder__supplier_code__icontains=q) |
            Q(purchaseorder__bp_reference_no__icontains=q) |
            Q(item_no__icontains=q) |
            Q(description__icontains=q)
        )

    applied = {
        'selected_year': selected_year, 'selected_months': selected_months,
        'q': q, 'status': status, 'warehouse': warehouse, 'purchaser_filter': purchaser_filter,
        'brand_filter': brand_filter, 'start': start, 'end': end,
    }
    return qs, applied


def _order_lines(qs):
    return qs.order_by('-purchaseorder__posting_date', '-purchaseorder__po_number', 'line_no')


@login_required
def detailed_purchase_analysis_list(request):
    """Item-level list of open and closed A/P invoices with filters."""
    qs, applied = _filtered_items(request)
    selected_year, selected_months = applied['selected_year'], applied['selected_months']
    q, status, warehouse = applied['q'], applied['status'], applied['warehouse']
    purchaser_filter, brand_filter = applied['purchaser_filter'], applied['brand_filter']

    totals = qs.aggregate(row_total=Coalesce(Sum('net_total'), _ZERO))
    po_count = qs.filter(INVOICES_ONLY).values('purchaseorder_id').distinct().count()
    line_count = qs.count()

    show_price = _user_can_see_price(request)
    view_mode = 'lines' if request.GET.get('view') == 'lines' else 'brand'

    try:
        page_size = int(request.GET.get('page_size', 100))
    except ValueError:
        page_size = 100
    page_size = max(10, min(page_size, 200))

    summary_columns, brand_summaries, rank_rows = [], [], []
    if view_mode == 'brand' and brand_filter:
        summary_columns, brand_summaries, rank_rows = _brand_comparison(qs, brand_filter, show_price)
        paginator = Paginator(rank_rows, page_size)
        page_obj = paginator.get_page(request.GET.get('page'))
        rank_rows = list(page_obj.object_list)
        total_count = paginator.count
    else:
        qs = _order_lines(qs)
        paginator = Paginator(qs, page_size)
        page_obj = paginator.get_page(request.GET.get('page'))
        total_count = paginator.count

    warehouses = [
        w for w in live_lines().values_list('warehouse_code', flat=True).distinct().order_by('warehouse_code') if w
    ]
    brands = list(
        Items.objects.exclude(item_firm__isnull=True).exclude(item_firm='')
        .values_list('item_firm', flat=True).distinct().order_by('item_firm')
    )
    # Year dropdown: LIST_FIRST_YEAR up to the current year (newest first); each new year appears by itself.
    years = list(range(max(date.today().year, DEFAULT_YEAR), LIST_FIRST_YEAR - 1, -1))
    purchaser_scope = {}
    if selected_year:
        purchaser_scope['posting_date__year'] = selected_year
    if selected_months:
        purchaser_scope['posting_date__month__in'] = selected_months
    purchasers = [
        p for p in live_orders().filter(**purchaser_scope).values_list('salesman_name', flat=True).distinct().order_by('salesman_name') if p
    ]
    months = [(i, calendar.month_name[i]) for i in range(1, 13)]

    # Keep filters when paging
    params = request.GET.copy()
    params.pop('page', None)
    params_noview = params.copy()
    params_noview.pop('view', None)

    return render(request, 'detailed_purchase_analysis/list.html', {
        'page_obj': page_obj,
        'total_count': total_count,
        'pdf_max_lines': PDF_MAX_LINES,
        'line_count': line_count,
        'view_mode': view_mode,
        'summary_columns': summary_columns,
        'brand_summaries': brand_summaries,
        'rank_rows': rank_rows,
        'po_count': po_count,
        'totals': totals,
        'warehouses': warehouses,
        'purchasers': purchasers,
        'brands': brands,
        'no_brand': NO_BRAND,
        'no_brand_label': NO_BRAND_LABEL,
        'show_price': show_price,
        'years': years,
        'selected_year': selected_year,
        'months': months,
        'selected_months': selected_months,
        'selected_month_label': ', '.join(calendar.month_abbr[m] for m in selected_months),
        'querystring': params.urlencode(),
        'querystring_noview': params_noview.urlencode(),
        'filters': {
            'q': q, 'status': status, 'warehouse': warehouse, 'purchaser_filter': purchaser_filter, 'brand_filter': brand_filter,
            'start': request.GET.get('start', ''), 'end': request.GET.get('end', ''),
            'page_size': page_size,
        },
    })


def _filter_notes(applied):
    """Lines describing the applied filters, printed at the top of the PDF."""
    months = ', '.join(calendar.month_abbr[m] for m in applied['selected_months'])
    parts = [f"Year: {applied['selected_year'] or 'All'}", f"Months: {months or 'All'}"]
    if applied['status'] in ('O', 'C'):
        parts.append(f"Status: {'Open' if applied['status'] == 'O' else 'Closed'}")
    if applied['warehouse']:
        parts.append(f"Warehouse: {applied['warehouse']}")
    if applied['purchaser_filter']:
        parts.append(f"Purchaser: {', '.join(applied['purchaser_filter'])}")
    if applied['brand_filter']:
        brands = [NO_BRAND_LABEL if b == NO_BRAND else b for b in applied['brand_filter']]
        parts.append(f"Brand: {', '.join(brands)}")
    if applied['start']:
        parts.append(f"From: {applied['start']:%d.%m.%Y}")
    if applied['end']:
        parts.append(f"To: {applied['end']:%d.%m.%Y}")
    if applied['q']:
        parts.append(f"Search: {applied['q']}")
    return [' | '.join(parts), f"Generated: {datetime.now():%d.%m.%Y %H:%M}"]


@login_required
def detailed_purchase_analysis_export_pdf(request):
    """PDF of the current view with the same filters, covering all pages."""
    qs, applied = _filtered_items(request)
    lines_view = request.GET.get('view') == 'lines'
    brand_filter = applied['brand_filter']
    if not lines_view and not brand_filter:
        return HttpResponse('Select at least one brand to export the brand comparison.',
                            status=400, content_type='text/plain')
    line_count = qs.count()
    if line_count > PDF_MAX_LINES:
        return HttpResponse(
            f'{line_count} lines match, which is more than the PDF limit of {PDF_MAX_LINES}. '
            'Please narrow the filters (year, month, brand...) and try again.',
            status=400, content_type='text/plain')

    show_price = _user_can_see_price(request)
    totals = qs.aggregate(row_total=Coalesce(Sum('net_total'), _ZERO))
    summary = f"Invoices: {qs.filter(INVOICES_ONLY).values('purchaseorder_id').distinct().count()} | Items: {line_count}"
    if show_price:
        summary += f" | Row Total: {totals['row_total']:,.2f} (without VAT, after invoice discounts)"
    notes = _filter_notes(applied) + [summary]

    response = HttpResponse(content_type='application/pdf')
    name = 'purchase_lines' if lines_view else 'purchase_brand_comparison'
    response['Content-Disposition'] = f'attachment; filename="{name}_{date.today():%Y%m%d}.pdf"'
    if lines_view:
        build_lines_pdf(response, notes, _order_lines(qs), show_price)
    else:
        summary_columns, brand_summaries, rank_rows = _brand_comparison(qs, brand_filter, show_price)
        build_brand_pdf(response, notes, summary_columns, brand_summaries, rank_rows, show_price)
    return response


@login_required
def detailed_purchase_analysis_detail(request, po_number):
    po = get_object_or_404(live_orders(), po_number=po_number)
    items = _with_brand(po.items.all()).order_by('line_no', 'id')
    return render(request, 'detailed_purchase_analysis/detail.html', {
        'po': po,
        'items': items,
        'status_label': 'Open' if po.status == 'O' else 'Closed',
        'is_credit': po.po_number.startswith(CREDIT_PREFIX),
        'show_price': _user_can_see_price(request),
    })

"""
Monthly Purchase Cost - "Import / Local" tab and its settings page.

Import = a purchase line whose brand + supplier pair is saved on the settings page; every other line is
Local. Value = the invoice line total from SAP minus its share of any whole-invoice discount (without VAT).
Open and closed orders are both counted, cancelled orders are not.
"""
import calendar
from datetime import date
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Max, Sum
from django.db.models.functions import ExtractMonth
from django.http import HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import urlencode

from .detailed_purchase_analysis_views import (
    DEFAULT_YEAR, INVOICES_ONLY, LIST_FIRST_YEAR, NO_BRAND_LABEL, _with_brand, live_lines, live_orders,
)
from .models import ImportBrandSupplier, Items
from .purchase_import_local_export import pdf_response, popup_pdf_response, popup_xlsx_response, xlsx_response
from .sap_purchaseorder_views import _user_can_see_price

ZERO = Decimal('0')
POPUP_LABELS = {'import': 'Import', 'local': 'Local', 'all': 'All Purchases'}


def _new_row(**extra):
    return dict(months=[ZERO] * 12, total=ZERO, **extra)


def _add(row, month, value):
    row['months'][month - 1] += value
    row['total'] += value


def build_report(lines):
    """Month totals for Import / Local / All, plus the supplier + brand rows behind them."""
    pairs = set(ImportBrandSupplier.objects.values_list('brand', 'supplier_code'))
    grouped = (
        _with_brand(lines)
        .annotate(month=ExtractMonth('purchaseorder__posting_date'))
        .values('month', 'brand', 'purchaseorder__supplier_code')
        .annotate(value=Sum('net_total'), supplier_name=Max('purchaseorder__supplier_name'))
        .order_by()
    )
    summary = {key: _new_row(key=key, label=label) for key, label in
               (('import', 'Import'), ('local', 'Local'), ('all', 'All Purchases'))}
    no_brand = _new_row()
    details = {}
    for g in grouped:
        month, value = g['month'], g['value'] or ZERO
        if not month:
            continue
        brand, code = g['brand'] or '', g['purchaseorder__supplier_code'] or ''
        kind = 'import' if (brand, code) in pairs else 'local'
        _add(summary[kind], month, value)
        _add(summary['all'], month, value)
        if not brand:
            _add(no_brand, month, value)
        row = details.get((kind, code, brand))
        if row is None:
            row = details[(kind, code, brand)] = _new_row(
                kind=kind, supplier_code=code, supplier=g['supplier_name'] or code,
                brand=brand or NO_BRAND_LABEL)
        _add(row, month, value)
    return {
        'summary': list(summary.values()),
        'no_brand': no_brand,
        'details': sorted(details.values(), key=lambda r: (r['kind'], -r['total'], r['supplier'], r['brand'])),
        'has_pairs': bool(pairs),
    }


def popup_rows(details, kind, month):
    """The rows of the screen popup (same as show() in the template): one per supplier and type, all brands added up.

    month is 0-11, or None for the year total.
    """
    merged = {}
    for d in details:
        value = d['total'] if month is None else d['months'][month]
        if not value or (kind != 'all' and d['kind'] != kind):
            continue
        row = merged.setdefault((d['kind'], d['supplier_code'] or d['supplier']),
                                {'kind': d['kind'], 'supplier': d['supplier'], 'brands': [], 'value': ZERO})
        row['value'] += value
        if d['brand'] not in row['brands']:
            row['brands'].append(d['brand'])
    return sorted(merged.values(), key=lambda r: -r['value'])


@login_required
def import_local_report(request):
    show_price = _user_can_see_price(request)
    year_param = request.GET.get('year', '').strip()
    selected_year = int(year_param) if year_param.isdigit() else DEFAULT_YEAR
    status = request.GET.get('status', '').strip().upper()
    warehouse = request.GET.get('warehouse', '').strip()
    purchasers_sel = [p.strip() for p in request.GET.getlist('purchaser') if p.strip()]

    context = {
        'show_price': show_price, 'selected_year': selected_year,
        'month_names': [calendar.month_abbr[m] for m in range(1, 13)],
        'filters': {'status': status, 'warehouse': warehouse, 'purchaser': purchasers_sel},
    }
    if not show_price:
        return render(request, 'detailed_purchase_analysis/import_local.html', context)

    lines = live_lines().filter(purchaseorder__posting_date__year=selected_year)
    if status in ('O', 'C'):
        lines = lines.filter(purchaseorder__status=status)
    if warehouse:
        lines = lines.filter(warehouse_code=warehouse)
    if purchasers_sel:
        lines = lines.filter(purchaseorder__salesman_name__in=purchasers_sel)
    report = build_report(lines)

    if request.GET.get('export') in ('xlsx', 'pdf'):
        filter_lines = [
            ('Year', selected_year),
            ('Status', {'O': 'Open', 'C': 'Closed'}.get(status, 'All')),
            ('Warehouse', warehouse or 'All'),
            ('Purchaser', ', '.join(purchasers_sel) or 'All'),
        ]
        if 'popup' in request.GET:
            kind = request.GET['popup']
            month_param = request.GET.get('month', '')
            months = {str(i): i for i in range(12)}
            if kind not in POPUP_LABELS or (month_param != 'total' and month_param not in months):
                return HttpResponseBadRequest('Unknown popup selection.')
            month = months.get(month_param)
            period = 'Year total' if month is None else calendar.month_abbr[month + 1]
            respond = popup_pdf_response if request.GET['export'] == 'pdf' else popup_xlsx_response
            return respond(popup_rows(report['details'], kind, month),
                           f'{POPUP_LABELS[kind]} - {period} {selected_year}', filter_lines)
        if request.GET.get('export') == 'pdf':
            return pdf_response(report, selected_year, filter_lines)
        return xlsx_response(report, selected_year, filter_lines)

    params = request.GET.copy()
    params.pop('export', None)
    context.update(report)
    context.update({
        'querystring': params.urlencode(),
        # LIST_FIRST_YEAR up to the current year (newest first); each new year appears by itself.
        'years': list(range(max(date.today().year, DEFAULT_YEAR), LIST_FIRST_YEAR - 1, -1)),
        'warehouses': [w for w in live_lines().values_list(
            'warehouse_code', flat=True).distinct().order_by('warehouse_code') if w],
        'purchasers': [p for p in live_orders().filter(posting_date__year=selected_year)
                       .values_list('salesman_name', flat=True).distinct().order_by('salesman_name') if p],
    })
    return render(request, 'detailed_purchase_analysis/import_local.html', context)


def _suppliers_of_brand(brand):
    """Suppliers this brand was bought from, plus any already saved for it."""
    codes = Items.objects.filter(item_firm=brand).values('item_code')
    bought = (
        live_lines().filter(item_no__in=codes)
        .values('purchaseorder__supplier_code')
        .annotate(name=Max('purchaseorder__supplier_name'),
                  orders=Count('purchaseorder_id', filter=INVOICES_ONLY, distinct=True))
        .order_by()
    )
    saved = dict(ImportBrandSupplier.objects.filter(brand=brand).values_list('supplier_code', 'supplier_name'))
    suppliers = {
        r['purchaseorder__supplier_code']: {
            'code': r['purchaseorder__supplier_code'], 'name': r['name'] or '', 'orders': r['orders'],
        }
        for r in bought if r['purchaseorder__supplier_code']
    }
    for code, name in saved.items():
        suppliers.setdefault(code, {'code': code, 'name': name, 'orders': 0})
    for code, s in suppliers.items():
        s['checked'] = code in saved
    return sorted(suppliers.values(), key=lambda s: (s['name'].lower(), s['code']))


@login_required
def import_settings(request):
    if not _user_can_see_price(request):
        raise PermissionDenied

    if request.method == 'POST':
        brand = request.POST.get('brand', '')
        if request.POST.get('action') == 'remove':
            ImportBrandSupplier.objects.filter(brand=brand).delete()
            messages.success(request, f'{brand} removed from the import list.')
            # stay on the same page of the saved list (an out-of-range page falls back to the last one)
            keep = {k: request.POST[k] for k in ('page', 'page_size') if request.POST.get(k, '').isdigit()}
            return redirect(f"{reverse('purchase_import_settings')}?{urlencode(keep)}" if keep
                            else reverse('purchase_import_settings'))
        # only suppliers offered on the page for this brand can be saved
        offered = {s['code']: s['name'] for s in _suppliers_of_brand(brand)} if brand else {}
        picked = [c for c in dict.fromkeys(request.POST.getlist('supplier')) if c in offered]
        if offered:
            with transaction.atomic():
                ImportBrandSupplier.objects.filter(brand=brand).delete()
                ImportBrandSupplier.objects.bulk_create(
                    ImportBrandSupplier(brand=brand, supplier_code=c, supplier_name=offered[c]) for c in picked)
            messages.success(request, f'Saved: {brand} - {len(picked)} import supplier(s).')
        return redirect(f"{reverse('purchase_import_settings')}?{urlencode({'brand': brand})}")

    selected = request.GET.get('brand', '')
    saved = {}
    for pair in ImportBrandSupplier.objects.all():
        saved.setdefault(pair.brand, []).append(pair.supplier_name or pair.supplier_code)
    purchased = live_lines().values('item_no')
    brands = set(Items.objects.filter(item_code__in=purchased).values_list('item_firm', flat=True))

    try:
        page_size = int(request.GET.get('page_size', 10))
    except ValueError:
        page_size = 10
    page_size = max(5, min(page_size, 100))
    saved_rows = sorted(saved.items(), key=lambda kv: kv[0].lower())
    paginator = Paginator(saved_rows, page_size)
    page_obj = paginator.get_page(request.GET.get('page'))
    params = request.GET.copy()
    params.pop('page', None)

    return render(request, 'detailed_purchase_analysis/import_settings.html', {
        'brands': sorted({b for b in brands if b} | set(saved), key=str.lower),
        'selected_brand': selected,
        'suppliers': _suppliers_of_brand(selected) if selected else [],
        'page_obj': page_obj,
        'saved_count': paginator.count,
        'page_size': page_size,
        'querystring': params.urlencode(),
    })

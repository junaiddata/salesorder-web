"""Customer-wise "Quotation -> Sales Order" conversion report (count based).

Read-only: this module never writes to the database and changes no existing model or page.

Sources (filter ``source`` = all | sap | app, same names as the combined quotation list):
  * SAP  - SAPQuotation   -> converted when a SAPSalesorder references its number
                             (text in ``nf_ref`` or ``sap_remarks``, e.g. "Based On Sales Quotations 126001023.").
  * App  - Quotation      -> converted when ``converted_to_sales_order`` is set (exact link).

States of a quotation:
  CONVERTED  - a sales order is linked to it.
  PROBABLE   - SAP only, no explicit link, but the same customer placed an unlinked order within
               PROBABLE_WINDOW_DAYS after the quotation and at least PROBABLE_MIN_OVERLAP of the quoted items
               are on it. Shown separately; never counted as converted.
  NOT_CONVERTED - none of the above.

Conversion % = CONVERTED / quotations. Direct orders (sales orders with no quotation) are counted in their own
column and are never part of the denominator, so they cannot distort the rate.

Cancelled quotations: SAP quotations are synced as OPEN/CLOSED only (cancelled is not stored) and the app has no
cancelled status, so none can be excluded yet. CLOSED quotations are included.
"""
import re
from collections import defaultdict
from datetime import timedelta

from django.db.models import Q
from django.urls import reverse

from .models import (
    Quotation, QuotationFollowUp, SalesOrder,
    SAPQuotation, SAPQuotationFollowUp, SAPQuotationItem,
    SAPSalesorder, SAPSalesorderItem,
)

PROBABLE_WINDOW_DAYS = 60
PROBABLE_MIN_OVERLAP = 0.5
_CHUNK = 500

CONVERTED = 'converted'
PROBABLE = 'probable'
NOT_CONVERTED = 'not_converted'

_QUOT_REF_RE = re.compile(
    r'Quotations?\s*(?:No\.?|Nos\.?|#|:)?\s*((?:\d{6,}(?:\s*(?:,|&|/|and)\s*)?)+)', re.I)


def _chunks(seq, size=_CHUNK):
    seq = list(seq)
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def extract_quotation_numbers(*texts):
    """All quotation numbers mentioned in the given free-text fields (nf_ref / sap_remarks)."""
    out = []
    for t in texts:
        if not t:
            continue
        t = str(t)
        for m in _QUOT_REF_RE.finditer(t):
            out.extend(re.findall(r'\d{6,}', m.group(1)))
        if t.strip().isdigit() and len(t.strip()) >= 6:      # nf_ref holding just the bare number
            out.append(t.strip())
    return out


def customer_key(code, name):
    """Group key: customer code when there is one (shared across App and SAP), else the name."""
    code = (code or '').strip().upper()
    if code:
        return code
    return (name or '').strip().upper() or '(UNKNOWN)'


def _sap_link_map(quote_numbers):
    """quotation number -> sorted list of linked SAP sales order numbers, plus set of all linked SO numbers.

    Looks at every SAP sales order that mentions a quotation (not date-limited: an order can come long after)."""
    wanted = set(quote_numbers)
    links = defaultdict(set)
    linked_sos = set()
    qs = SAPSalesorder.objects.filter(
        Q(nf_ref__isnull=False) & ~Q(nf_ref='') | Q(sap_remarks__icontains='quotation')
    ).values_list('so_number', 'nf_ref', 'sap_remarks')
    for so_number, nf_ref, sap_remarks in qs.iterator(chunk_size=2000):
        for n in extract_quotation_numbers(nf_ref, sap_remarks):
            if n in wanted:
                links[n].add(so_number)
                linked_sos.add(so_number)
    return links, linked_sos


def _all_linked_sap_sos():
    """SO numbers that reference *any* quotation (used so direct orders exclude them)."""
    linked = set()
    qs = SAPSalesorder.objects.filter(
        Q(nf_ref__isnull=False) & ~Q(nf_ref='') | Q(sap_remarks__icontains='quotation')
    ).values_list('so_number', 'nf_ref', 'sap_remarks')
    for so_number, nf_ref, sap_remarks in qs.iterator(chunk_size=2000):
        if extract_quotation_numbers(nf_ref, sap_remarks):
            linked.add(so_number)
    return linked


def _latest_followups(model, ids):
    """quotation id -> latest follow-up row (outcome, note, date)."""
    latest = {}
    for chunk in _chunks(ids):
        for fu in model.objects.filter(quotation_id__in=chunk).order_by('-created_at', '-id'):
            latest.setdefault(fu.quotation_id, fu)
    return latest


def _sap_rows(request):
    from .views_quotation import sap_quotations_filtered_qs_combined
    quotations = list(sap_quotations_filtered_qs_combined(request).order_by('-posting_date', '-id'))
    if not quotations:
        return []

    links, _ = _sap_link_map(q.q_number for q in quotations)
    followups = _latest_followups(SAPQuotationFollowUp, [q.id for q in quotations])

    rows = []
    unlinked = []
    for q in quotations:
        sos = sorted(links.get(q.q_number, ()))
        row = {
            'source': 'SAP', 'source_label': 'SAP', 'id': q.id, 'number': q.q_number,
            'date': q.posting_date, 'customer_code': q.customer_code or '', 'customer_name': q.customer_name or '',
            'salesman': q.salesman_name or '', 'amount': float(q.document_total or 0), 'status': q.status or '',
            'state': CONVERTED if sos else NOT_CONVERTED, 'orders': sos,
            'detail_url': reverse('quotation_detail', args=[q.q_number]),
            'followup': followups.get(q.id), 'probable_order': '',
        }
        rows.append(row)
        if not sos:
            unlinked.append(row)

    _mark_probable(unlinked)
    return rows


def _mark_probable(unlinked_rows):
    """Flag unlinked SAP quotations that very likely became an (un-referenced) order. Mutates rows."""
    rows = [r for r in unlinked_rows if r['customer_code'] and r['date']]
    if not rows:
        return
    codes = {r['customer_code'] for r in rows}
    d_min = min(r['date'] for r in rows)
    d_max = max(r['date'] for r in rows) + timedelta(days=PROBABLE_WINDOW_DAYS)

    linked = _all_linked_sap_sos()
    orders_by_cust = defaultdict(list)
    for code_chunk in _chunks(codes):
        for so in SAPSalesorder.objects.filter(
                customer_code__in=code_chunk, posting_date__gte=d_min, posting_date__lte=d_max
        ).values('id', 'so_number', 'customer_code', 'posting_date'):
            if so['so_number'] not in linked:
                orders_by_cust[so['customer_code']].append(so)
    if not orders_by_cust:
        return

    so_items = defaultdict(set)
    ids = [so['id'] for lst in orders_by_cust.values() for so in lst]
    for chunk in _chunks(ids):
        for sid, item_no in SAPSalesorderItem.objects.filter(salesorder_id__in=chunk).values_list('salesorder_id', 'item_no'):
            if item_no:
                so_items[sid].add(item_no)

    q_items = defaultdict(set)
    for chunk in _chunks([r['id'] for r in rows]):
        for qid, item_no in SAPQuotationItem.objects.filter(quotation_id__in=chunk).values_list('quotation_id', 'item_no'):
            if item_no:
                q_items[qid].add(item_no)

    for r in rows:
        wanted = q_items.get(r['id'])
        if not wanted:
            continue
        horizon = r['date'] + timedelta(days=PROBABLE_WINDOW_DAYS)
        for so in orders_by_cust.get(r['customer_code'], ()):
            if so['posting_date'] is None or not (r['date'] <= so['posting_date'] <= horizon):
                continue
            overlap = len(wanted & so_items.get(so['id'], set())) / len(wanted)
            if overlap >= PROBABLE_MIN_OVERLAP:
                r['state'] = PROBABLE
                r['probable_order'] = so['so_number']
                break


def _app_rows(request):
    from .views_quotation import inapp_quotations_filtered_qs
    quotations = list(
        inapp_quotations_filtered_qs(request).filter(division='JUNAID')
        .select_related('converted_to_sales_order').order_by('-quotation_date', '-id'))
    if not quotations:
        return []
    followups = _latest_followups(QuotationFollowUp, [q.id for q in quotations])
    rows = []
    for q in quotations:
        cust = q.customer
        so = q.converted_to_sales_order
        rows.append({
            'source': 'APP', 'source_label': 'App', 'id': q.id, 'number': q.quotation_number or '',
            'date': q.quotation_date, 'customer_code': cust.customer_code if cust else '',
            'customer_name': q.customer_display_name or (cust.customer_name if cust else ''),
            'salesman': q.salesman.salesman_name if q.salesman_id else '',
            'amount': float(q.grand_total or 0), 'status': q.status or '',
            'state': CONVERTED if so else NOT_CONVERTED, 'orders': [so.order_number] if so else [],
            'detail_url': reverse('view_quotation_details', args=[q.id]),
            'followup': followups.get(q.id), 'probable_order': '',
        })
    return rows


def _order_counts(request, source):
    """Sales order counts per customer key, with the same date/salesman/customer filters as the quotations.

    Returns (direct, total, names_by_key): ``total`` = every sales order, ``direct`` = those that came from no
    quotation."""
    from .salesman_mapping import expand_quotation_salesman_picks
    from .views_quotation import _quotation_salesman_pick_list
    from .sap_salesorder_views import salesman_scope_q_salesorder

    start = (request.GET.get('start_date') or '').strip()
    end = (request.GET.get('end_date') or '').strip()
    cust_filter = (request.GET.get('customer') or '').strip()
    picks = _quotation_salesman_pick_list(request)
    names = expand_quotation_salesman_picks(picks) if picks else ()
    direct = defaultdict(int)
    total = defaultdict(int)
    names_by_key = {}

    if source in ('all', 'sap'):
        qs = SAPSalesorder.objects.filter(salesman_scope_q_salesorder(request.user))
        if start:
            qs = qs.filter(posting_date__gte=start)
        if end:
            qs = qs.filter(posting_date__lte=end)
        if names:
            sm = Q()
            for n in names:
                sm |= Q(salesman_name__iexact=n)
            qs = qs.filter(sm)
        if cust_filter:
            qs = qs.filter(Q(customer_name__icontains=cust_filter) | Q(customer_code__icontains=cust_filter))
        linked = _all_linked_sap_sos()
        for so_number, code, name in qs.values_list('so_number', 'customer_code', 'customer_name').iterator(chunk_size=2000):
            k = customer_key(code, name)
            total[k] += 1
            names_by_key.setdefault(k, (code or '', name or ''))
            if so_number not in linked:
                direct[k] += 1

    if source in ('all', 'app'):
        qs = SalesOrder.objects.filter(division='JUNAID').select_related('customer')
        app_converted_ids = set(Quotation.objects.filter(converted_to_sales_order__isnull=False)
                                .values_list('converted_to_sales_order_id', flat=True))
        if hasattr(request.user, 'role') and request.user.role.role == 'Salesman':
            from .views import SALES_USER_MAP
            allowed = SALES_USER_MAP.get((request.user.username or '').strip().lower())
            qs = qs.filter(salesman__salesman_name__in=allowed) if allowed else qs.none()
        elif names:
            sm = Q()
            for n in names:
                sm |= Q(salesman__salesman_name__iexact=n)
            qs = qs.filter(sm)
        if start:
            qs = qs.filter(order_date__gte=start)
        if end:
            qs = qs.filter(order_date__lte=end)
        if cust_filter:
            qs = qs.filter(Q(customer__customer_name__icontains=cust_filter) | Q(customer__customer_code__icontains=cust_filter))
        for so in qs:
            code, name = so.customer.customer_code, so.customer.customer_name
            k = customer_key(code, name)
            total[k] += 1
            names_by_key.setdefault(k, (code or '', name or ''))
            if so.id not in app_converted_ids:
                direct[k] += 1
    return direct, total, names_by_key


def build_report(request, source):
    """Returns (quotation_rows, summary_rows, totals)."""
    rows = []
    if source in ('all', 'sap'):
        rows += _sap_rows(request)
    if source in ('all', 'app'):
        rows += _app_rows(request)

    direct, total_orders, direct_names = _order_counts(request, source)

    agg = {}
    for r in rows:
        k = customer_key(r['customer_code'], r['customer_name'])
        a = agg.setdefault(k, {
            'key': k, 'code': r['customer_code'], 'name': r['customer_name'],
            'quotations': 0, 'converted': 0, 'probable': 0, 'not_converted': 0,
            'sap': 0, 'app': 0, 'direct': 0, 'orders': 0,
        })
        a['quotations'] += 1
        a[r['state']] += 1
        a['sap' if r['source'] == 'SAP' else 'app'] += 1
        if not a['name'] and r['customer_name']:
            a['name'] = r['customer_name']
    for k, n in total_orders.items():
        a = agg.setdefault(k, {
            'key': k, 'code': direct_names[k][0], 'name': direct_names[k][1],
            'quotations': 0, 'converted': 0, 'probable': 0, 'not_converted': 0,
            'sap': 0, 'app': 0, 'direct': 0, 'orders': 0,
        })
        a['orders'] = n
        a['direct'] = direct.get(k, 0)

    summary = list(agg.values())
    for a in summary:
        a['rate'] = round(a['converted'] * 100.0 / a['quotations'], 1) if a['quotations'] else None
    summary.sort(key=lambda a: (-a['quotations'], (a['name'] or '').lower()))

    t = {k: sum(a[k] for a in summary) for k in ('quotations', 'converted', 'probable', 'not_converted', 'direct', 'orders')}
    t['rate'] = round(t['converted'] * 100.0 / t['quotations'], 1) if t['quotations'] else None
    t['customers'] = len([a for a in summary if a['quotations']])
    return rows, summary, t

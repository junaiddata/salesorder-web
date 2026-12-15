from django.shortcuts import render, redirect
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db.models import Sum, Count, Q
from django.core.paginator import Paginator
from django.utils import timezone
from django.http import Http404
from datetime import date, datetime
from decimal import Decimal

from .models import AlabamaSalesLine, AlabamaPurchaseLine, AlabamaSAPQuotation, AlabamaSAPQuotationItem, AlabamaSalesmanMapping
from .item_sync import resolve_for_upload
from .permissions import is_alabama_admin

# Cache for salesman mappings; cleared when mappings are added/edited/deleted
_salesman_mapping_cache = None


def _get_salesman_mapping_dict():
    """Load salesman mappings from DB (cached until mappings change)."""
    global _salesman_mapping_cache
    if _salesman_mapping_cache is not None:
        return _salesman_mapping_cache
    try:
        rows = AlabamaSalesmanMapping.objects.all().values_list('raw_name', 'normalized_name')
        _salesman_mapping_cache = {r[0].lower(): r[1] for r in rows}
        return _salesman_mapping_cache
    except Exception:
        return {}


def _clear_salesman_mapping_cache():
    """Clear cache when mappings are modified."""
    global _salesman_mapping_cache
    _salesman_mapping_cache = None


def normalize_alabama_salesman(name):
    """Merge salesman name variants to canonical names using Settings mappings (e.g. A.KADER -> KADER)."""
    if not name or not str(name).strip():
        return name
    key = str(name).strip().lower()
    mapping = _get_salesman_mapping_dict()
    return mapping.get(key, name.strip())


def _expand_alabama_salesman_names_for_scope(canonical_names):
    """
    Expand names from SALES_USER_MAP with all raw/normalized variants from AlabamaSalesmanMapping
    (Settings). So e.g. canonical 'KADER' also matches Excel 'A.KADER', 'A. KADER', etc.
    """
    if not canonical_names:
        return set()
    result = set()
    for n in canonical_names:
        if n and str(n).strip():
            result.add(str(n).strip())
    canon_lower = {x.lower() for x in result}
    try:
        for raw, norm in AlabamaSalesmanMapping.objects.values_list('raw_name', 'normalized_name'):
            nl = (norm or '').strip().lower()
            if nl and nl in canon_lower:
                r = (raw or '').strip()
                v = (norm or '').strip()
                if r:
                    result.add(r)
                if v:
                    result.add(v)
    except Exception:
        pass
    return result


def alabama_salesman_scope_q(user, field='sales_employee'):
    """
    Return Q filter for Alabama models by salesman (sales_employee or salesman_name).
    Reuses SALES_USER_MAP from so.views, expanded with AlabamaSalesmanMapping variants.
    Admin/superuser/manager sees all.
    """
    try:
        if user.is_superuser or (user.username or '').strip().lower() == 'manager':
            return Q()
        if hasattr(user, 'role') and user.role.role == 'Admin':
            return Q()
    except (AttributeError, TypeError):
        pass
    try:
        from so.models import Role
        role = Role.objects.get(user=user)
        if role.role == 'Admin':
            return Q()
    except (Role.DoesNotExist, AttributeError):
        pass

    from so.views import SALES_USER_MAP
    uname = (user.username or '').strip().lower()
    names = SALES_USER_MAP.get(uname)
    if names:
        expanded = _expand_alabama_salesman_names_for_scope(names)
        q = Q()
        for n in expanded:
            q |= Q(**{f'{field}__iexact': n})
        return q

    token = uname.replace('.', ' ').strip()
    if token:
        return Q(**{f'{field}__icontains': token})
    return Q(pk__in=[])


def _doc_type_label(invoices, credit_memos):
    """Dashboard text that says which kind of documents were counted, e.g. '3 invoices, 1 credit memo'."""
    parts = []
    if invoices or not credit_memos:
        parts.append(f"{invoices:,} invoice{'' if invoices == 1 else 's'}")
    if credit_memos:
        parts.append(f"{credit_memos:,} credit memo{'' if credit_memos == 1 else 's'}")
    return ', '.join(parts)


@login_required
def home(request):
    """Alabama homepage with stats and a full calendar widget (year + multi-month selectors,
    weekly totals, month summary, and AJAX reload) mirroring the main sales home page."""
    import calendar as _cal
    from datetime import timedelta
    from django.template.loader import render_to_string
    from django.http import HttpResponse

    today = date.today()
    current_year = today.year
    current_month = today.month

    qs = AlabamaSalesLine.objects.exclude(sales_employee__iexact='Z.DUTY')

    def _gp_pct(gp, sales):
        s = float(sales or 0)
        return round((float(gp or 0) / s * 100), 1) if s else 0

    def _doc_count(day_qs):
        return day_qs.values('document_type', 'document_number').distinct().count()

    is_admin = request.user.is_superuser or request.user.is_staff or (
        request.user.username or ''
    ).strip().lower() == 'manager' or (
        hasattr(request.user, 'role') and request.user.role and request.user.role.role == 'Admin'
    )

    # Calendar year selector (Alabama data available from 2024 onward)
    cal_year_raw = request.GET.get('cal_year', '').strip()
    calendar_year_min = 2024
    calendar_year_max = current_year + 1
    calendar_years = list(range(calendar_year_min, calendar_year_max + 1))
    try:
        cal_year = int(cal_year_raw) if cal_year_raw else current_year
    except (ValueError, TypeError):
        cal_year = current_year
    if cal_year not in calendar_years:
        cal_year = current_year

    # Calendar month selector: one or more months via repeated cal_month= (combined totals & grid)
    cal_months = []
    for raw in request.GET.getlist('cal_month'):
        try:
            m = int(str(raw).strip())
            if 1 <= m <= 12:
                cal_months.append(m)
        except (ValueError, TypeError):
            continue
    cal_months = sorted(set(cal_months))
    if not cal_months:
        cal_months = [current_month]
    cal_month = cal_months[0]
    month_names_short = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
    calendar_months = [(i, month_names_short[i - 1]) for i in range(1, 13)]
    calendar_display = date(cal_year, cal_months[0], 1)
    if len(cal_months) == 1:
        calendar_period_label = calendar_display.strftime('%B %Y')
    else:
        calendar_period_label = ', '.join(_cal.month_name[m] for m in cal_months) + ' ' + str(cal_year)

    # Today
    today_qs = qs.filter(posting_date=today)
    today_sales = today_qs.aggregate(s=Sum('net_sales'))['s'] or 0
    today_gp = today_qs.aggregate(s=Sum('gross_profit'))['s'] or 0
    today_docs = _doc_count(today_qs)

    # This Week (Monday to today)
    today_weekday = today.weekday()  # Monday=0, Sunday=6
    week_start = today if today_weekday == 0 else today - timedelta(days=today_weekday)
    week_qs = qs.filter(posting_date__gte=week_start, posting_date__lte=today)
    week_sales = week_qs.aggregate(s=Sum('net_sales'))['s'] or 0
    week_gp = week_qs.aggregate(s=Sum('gross_profit'))['s'] or 0

    # Month
    month_qs = qs.filter(posting_date__year=current_year, posting_date__month=current_month)
    month_sales = month_qs.aggregate(s=Sum('net_sales'))['s'] or 0
    month_gp = month_qs.aggregate(s=Sum('gross_profit'))['s'] or 0

    # Year
    year_qs = qs.filter(posting_date__year=current_year)
    year_sales = year_qs.aggregate(s=Sum('net_sales'))['s'] or 0
    year_gp = year_qs.aggregate(s=Sum('gross_profit'))['s'] or 0

    # Calendar days: for each selected month (current month → 1..today only), plus weekly totals
    month_days = []
    weekly_totals = []
    for grid_month in cal_months:
        _, last_day_in_month = _cal.monthrange(cal_year, grid_month)
        is_grid_current_month = cal_year == current_year and grid_month == current_month
        last_calendar_day = min(today.day, last_day_in_month) if is_grid_current_month else last_day_in_month
        week_acc = None

        # Leading empty cells so the first day lines up under its weekday (Mon-start).
        for _ in range(date(cal_year, grid_month, 1).weekday()):
            month_days.append({'is_empty_cell': True})

        for day_num in range(1, last_calendar_day + 1):
            day_date = date(cal_year, grid_month, day_num)
            day_qs = qs.filter(posting_date=day_date)
            day_sales = day_qs.aggregate(s=Sum('net_sales'))['s'] or Decimal('0')
            day_gp = day_qs.aggregate(s=Sum('gross_profit'))['s'] or Decimal('0')
            day_doc_count = _doc_count(day_qs)
            day_credit_count = _doc_count(day_qs.filter(document_type='Credit Memo'))
            day_invoice_count = day_doc_count - day_credit_count

            # Weekly totals (Mon-Sat), mirroring the main home calendar. Sundays never start or extend a week.
            if day_date.weekday() <= 5:
                if day_date.weekday() == 0 or week_acc is None:
                    week_acc = {
                        'start': day_date,
                        'end': day_date,
                        'sales': Decimal('0'),
                        'gp': Decimal('0'),
                        'invoice_count': 0,
                        'credit_count': 0,
                    }
                    weekly_totals.append(week_acc)
                week_acc['end'] = day_date
                week_acc['sales'] += day_sales
                week_acc['gp'] += day_gp
                week_acc['invoice_count'] += day_invoice_count
                week_acc['credit_count'] += day_credit_count

            month_days.append({
                'day': day_num,
                'date': day_date,
                'formatted_date': f"{month_names_short[grid_month - 1]} {day_num}",
                'sales': day_sales,
                'gp': day_gp,
                'doc_count': day_doc_count,
                'invoice_count': day_invoice_count,
                'credit_count': day_credit_count,
                'doc_label': _doc_type_label(day_invoice_count, day_credit_count),
                'gp_pct': _gp_pct(day_gp, day_sales),
                'has_sales': bool(day_sales and day_sales > 0),
            })

        # Trailing empty cells so each month ends on a complete week row.
        trailing_empty_cells = (7 - (len(month_days) % 7)) % 7
        for _ in range(trailing_empty_cells):
            month_days.append({'is_empty_cell': True})

    # Keep month summary exactly aligned with what is shown in day cards.
    day_cells = [d for d in month_days if not d.get('is_empty_cell')]
    calendar_grid_month_sales = sum((d['sales'] for d in day_cells), Decimal('0'))
    calendar_grid_month_gp = sum((d['gp'] for d in day_cells), Decimal('0'))
    calendar_grid_month_doc_label = _doc_type_label(
        sum(d['invoice_count'] for d in day_cells), sum(d['credit_count'] for d in day_cells))
    _cms = float(calendar_grid_month_sales)
    calendar_grid_month_gp_pct = round(float(calendar_grid_month_gp) / _cms * 100, 1) if _cms else 0

    for week in weekly_totals:
        week['gp_pct'] = _gp_pct(week['gp'], week['sales'])
        week['doc_label'] = _doc_type_label(week['invoice_count'], week['credit_count'])
        week['label'] = week['start'].strftime('%d %b')
        if week['end'] != week['start']:
            week['label'] += f" – {week['end'].strftime('%d %b')}"

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.GET.get('ajax') == 'calendar':
        calendar_html = render_to_string(
            'alabama/_home_calendar_grid.html',
            {
                'month_days': month_days,
                'today': today,
                'is_admin': is_admin,
                'cal_months': cal_months,
                'weekly_totals': weekly_totals,
                'calendar_grid_month_sales': calendar_grid_month_sales,
                'calendar_grid_month_gp': calendar_grid_month_gp,
                'calendar_grid_month_gp_pct': calendar_grid_month_gp_pct,
                'calendar_grid_month_doc_label': calendar_grid_month_doc_label,
            },
            request=request,
        )
        return HttpResponse(calendar_html, content_type='text/html')

    context = {
        'today_sales': today_sales,
        'today_gp': today_gp,
        'today_gp_pct': _gp_pct(today_gp, today_sales),
        'today_docs': today_docs,
        'week_sales': week_sales,
        'week_gp': week_gp,
        'week_gp_pct': _gp_pct(week_gp, week_sales),
        'month_sales': month_sales,
        'month_gp': month_gp,
        'month_gp_pct': _gp_pct(month_gp, month_sales),
        'year_sales': year_sales,
        'year_gp': year_gp,
        'year_gp_pct': _gp_pct(year_gp, year_sales),
        'month_days': month_days,
        'weekly_totals': weekly_totals,
        'is_admin': is_admin,
        'today': today,
        'active_page': 'dashboard',
        'current_month': current_month,
        'current_year': current_year,
        'cal_year': cal_year,
        'cal_month': cal_month,
        'cal_months': cal_months,
        'calendar_years': calendar_years,
        'calendar_months': calendar_months,
        'calendar_display': calendar_display,
        'calendar_period_label': calendar_period_label,
        'calendar_grid_month_sales': calendar_grid_month_sales,
        'calendar_grid_month_gp': calendar_grid_month_gp,
        'calendar_grid_month_gp_pct': calendar_grid_month_gp_pct,
        'calendar_grid_month_doc_label': calendar_grid_month_doc_label,
    }
    return render(request, 'alabama/home.html', context)


@login_required
def alabama_sales_home(request):
    """Alabama salesman dashboard - stats filtered by salesman scope."""
    today = date.today()
    current_year = today.year
    current_month = today.month

    scope_q = alabama_salesman_scope_q(request.user, field='sales_employee')
    qs = AlabamaSalesLine.objects.filter(scope_q).exclude(sales_employee__iexact='Z.DUTY')

    today_qs = qs.filter(posting_date=today)
    today_sales = today_qs.aggregate(s=Sum('net_sales'))['s'] or 0
    today_gp = today_qs.aggregate(s=Sum('gross_profit'))['s'] or 0

    month_qs = qs.filter(posting_date__year=current_year, posting_date__month=current_month)
    month_sales = month_qs.aggregate(s=Sum('net_sales'))['s'] or 0
    month_gp = month_qs.aggregate(s=Sum('gross_profit'))['s'] or 0

    year_qs = qs.filter(posting_date__year=current_year)
    year_sales = year_qs.aggregate(s=Sum('net_sales'))['s'] or 0
    year_gp = year_qs.aggregate(s=Sum('gross_profit'))['s'] or 0

    is_admin = request.user.is_superuser or request.user.is_staff or (
        request.user.username or ''
    ).strip().lower() == 'manager' or (
        hasattr(request.user, 'role') and request.user.role and request.user.role.role == 'Admin'
    )

    context = {
        'today_sales': today_sales,
        'today_gp': today_gp,
        'month_sales': month_sales,
        'month_gp': month_gp,
        'year_sales': year_sales,
        'year_gp': year_gp,
        'is_admin': is_admin,
        'active_page': 'dashboard',
    }
    return render(request, 'alabama/sales_home.html', context)


def _sales_summary_list_impl(request, forced_doc_type=None, active_page='sales_summary',
                              page_title='Sales Summary (Combined Report)',
                              page_subtitle='Invoices and Credit Memos (Excel upload)'):
    """Shared implementation behind Sales Summary, AR Invoices, and Credit
    Memos -- the latter two are just this same AlabamaSalesLine data (there's
    no separate SAP-synced AR model for Alabama, unlike Junaid) pinned to one
    document_type via forced_doc_type, presented as their own nav pages."""
    from django.db.models import Sum, Value, DecimalField
    from django.db.models.functions import Coalesce

    today = date.today()
    current_year = today.year
    current_month = today.month

    # Filters
    q = request.GET.get('q', '').strip()
    salesmen_filter = request.GET.getlist('salesman')
    document_type_filter = forced_doc_type or request.GET.get('document_type', '').strip()
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    total_range = request.GET.get('total', '').strip()
    page_size = int(request.GET.get('page_size', 25)) or 25
    page_size = max(5, min(100, page_size))

    # Build aggregate: group by (document_type, document_number)
    # We need document-level totals from the line items
    lines_qs = AlabamaSalesLine.objects.all()

    # Apply salesman scope for Salesman + Alabama
    if hasattr(request.user, 'role') and request.user.role and request.user.role.role == 'Salesman' and getattr(request.user.role, 'company', 'Junaid') == 'Alabama':
        scope_q = alabama_salesman_scope_q(request.user, field='sales_employee')
        lines_qs = lines_qs.filter(scope_q)

    # Apply filters
    if document_type_filter and document_type_filter != 'All':
        lines_qs = lines_qs.filter(document_type=document_type_filter)

    if salesmen_filter:
        clean_salesmen = [s for s in salesmen_filter if s.strip()]
        if clean_salesmen:
            lines_qs = lines_qs.filter(sales_employee__in=clean_salesmen)

    def parse_date(s):
        if not s:
            return None
        try:
            if len(s) == 7:
                return datetime.strptime(s + '-01', '%Y-%m-%d').date()
            return datetime.strptime(s, '%Y-%m-%d').date()
        except ValueError:
            return None

    start_date = parse_date(start)
    end_date = parse_date(end)
    if start_date:
        lines_qs = lines_qs.filter(posting_date__gte=start_date)
    if end_date:
        lines_qs = lines_qs.filter(posting_date__lte=end_date)

    if total_range:
        # Filter by net_sales per document - need subquery
        from django.db.models import Subquery, OuterRef
        doc_totals = AlabamaSalesLine.objects.filter(
            document_type=OuterRef('document_type'),
            document_number=OuterRef('document_number'),
        ).values('document_type', 'document_number').annotate(
            total=Sum('net_sales')
        ).values('total')
        # Simpler: filter after aggregation - we'll do it in Python or use a different approach
        # For now, use a subquery to get doc_ids that match
        pass  # Skip total_range for now - complex to implement

    if q:
        lines_qs = lines_qs.filter(
            Q(document_number__icontains=q) |
            Q(customer__customer_name__icontains=q) |
            Q(customer__customer_code__icontains=q) |
            Q(sales_employee__icontains=q)
        )

    # Aggregate to document level
    from django.db.models import F
    docs_qs = (
        lines_qs.values('document_type', 'document_number', 'posting_date')
        .annotate(
            net_sales=Sum('net_sales'),
            gross_profit=Sum('gross_profit'),
            customer_name=F('customer__customer_name'),
            sales_employee=F('sales_employee'),
        )
        .order_by('-posting_date', '-document_number')
    )

    # Deduplicate - values can have multiple rows per doc (one per line with different customer_name - use first)
    # Actually values + annotate with customer_name gives one row per line. We need one row per document.
    # Use a different approach: group by document_type, document_number, get first customer for display
    from django.db.models import Min, Max
    docs_qs = (
        lines_qs.values('document_type', 'document_number', 'posting_date')
        .annotate(
            net_sales=Sum('net_sales'),
            gross_profit=Sum('gross_profit'),
        )
        .order_by('-posting_date', '-document_number')
    )

    # Get customer names - we need a separate query or subquery
    # For simplicity: customer is same for all lines in a doc typically. Use Min for consistency.
    doc_list = list(docs_qs)
    doc_keys = [(d['document_type'], d['document_number']) for d in doc_list]
    # Get customer for first line of each doc
    customer_map = {}
    for dt, dn in doc_keys:
        first = AlabamaSalesLine.objects.filter(
            document_type=dt, document_number=dn
        ).select_related('customer').first()
        if first:
            customer_map[(dt, dn)] = first.customer.customer_name

    for d in doc_list:
        d['customer_name'] = customer_map.get((d['document_type'], d['document_number']), '—')
        d['sales_employee'] = AlabamaSalesLine.objects.filter(
            document_type=d['document_type'], document_number=d['document_number']
        ).values_list('sales_employee', flat=True).first() or '—'

    # Paginate
    paginator = Paginator(doc_list, page_size)
    page_num = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_num)

    # Salesmen for filter (use same base as lines_qs for scope)
    salesmen_base = AlabamaSalesLine.objects.all()
    if hasattr(request.user, 'role') and request.user.role and request.user.role.role == 'Salesman' and getattr(request.user.role, 'company', 'Junaid') == 'Alabama':
        salesmen_base = salesmen_base.filter(alabama_salesman_scope_q(request.user, field='sales_employee'))
    salesmen = list(
        salesmen_base.exclude(sales_employee__isnull=True)
        .exclude(sales_employee='')
        .values_list('sales_employee', flat=True)
        .distinct()
        .order_by('sales_employee')
    )

    # Stats for filtered view
    today_lines = AlabamaSalesLine.objects.filter(posting_date=today)
    if hasattr(request.user, 'role') and request.user.role and request.user.role.role == 'Salesman' and getattr(request.user.role, 'company', 'Junaid') == 'Alabama':
        today_lines = today_lines.filter(alabama_salesman_scope_q(request.user, field='sales_employee'))
    if document_type_filter and document_type_filter != 'All':
        today_lines = today_lines.filter(document_type=document_type_filter)
    if salesmen_filter:
        clean = [s for s in salesmen_filter if s.strip()]
        if clean:
            today_lines = today_lines.filter(sales_employee__in=clean)
    if start_date:
        today_lines = today_lines.filter(posting_date__gte=start_date)
    if end_date:
        today_lines = today_lines.filter(posting_date__lte=end_date)

    today_sales = today_lines.aggregate(s=Sum('net_sales'))['s'] or 0
    today_gp = today_lines.aggregate(s=Sum('gross_profit'))['s'] or 0
    month_lines = AlabamaSalesLine.objects.filter(
        posting_date__year=current_year, posting_date__month=current_month
    )
    if hasattr(request.user, 'role') and request.user.role and request.user.role.role == 'Salesman' and getattr(request.user.role, 'company', 'Junaid') == 'Alabama':
        month_lines = month_lines.filter(alabama_salesman_scope_q(request.user, field='sales_employee'))
    if document_type_filter and document_type_filter != 'All':
        month_lines = month_lines.filter(document_type=document_type_filter)
    if salesmen_filter:
        clean = [s for s in salesmen_filter if s.strip()]
        if clean:
            month_lines = month_lines.filter(sales_employee__in=clean)
    if start_date:
        month_lines = month_lines.filter(posting_date__gte=start_date)
    if end_date:
        month_lines = month_lines.filter(posting_date__lte=end_date)
    month_sales = month_lines.aggregate(s=Sum('net_sales'))['s'] or 0
    month_gp = month_lines.aggregate(s=Sum('gross_profit'))['s'] or 0
    year_lines = AlabamaSalesLine.objects.filter(posting_date__year=current_year)
    if hasattr(request.user, 'role') and request.user.role and request.user.role.role == 'Salesman' and getattr(request.user.role, 'company', 'Junaid') == 'Alabama':
        year_lines = year_lines.filter(alabama_salesman_scope_q(request.user, field='sales_employee'))
    if document_type_filter and document_type_filter != 'All':
        year_lines = year_lines.filter(document_type=document_type_filter)
    if salesmen_filter:
        clean = [s for s in salesmen_filter if s.strip()]
        if clean:
            year_lines = year_lines.filter(sales_employee__in=clean)
    if start_date:
        year_lines = year_lines.filter(posting_date__gte=start_date)
    if end_date:
        year_lines = year_lines.filter(posting_date__lte=end_date)
    year_sales = year_lines.aggregate(s=Sum('net_sales'))['s'] or 0
    year_gp = year_lines.aggregate(s=Sum('gross_profit'))['s'] or 0

    # Totals for filtered page
    total_net_sales = sum(d['net_sales'] or 0 for d in doc_list)
    total_gp = sum(d['gross_profit'] or 0 for d in doc_list)

    # Build query string for pagination (exclude page)
    from urllib.parse import urlencode
    qd = request.GET.copy()
    if 'page' in qd:
        del qd['page']
    query_string = qd.urlencode()

    context = {
        'page_obj': page_obj,
        'total_count': paginator.count,
        'query_string': query_string,
        'filters': {
            'q': q,
            'salesmen_filter': salesmen_filter,
            'document_type': document_type_filter or 'All',
            'start': start,
            'end': end,
            'total': total_range,
            'page_size': page_size,
        },
        'salesmen': salesmen,
        'today_sales': today_sales,
        'today_gp': today_gp,
        'month_sales': month_sales,
        'month_gp': month_gp,
        'year_sales': year_sales,
        'year_gp': year_gp,
        'total_without_vat_value': total_net_sales,
        'total_gross_profit_value': total_gp,
        'is_admin': request.user.is_superuser or request.user.is_staff or (
            request.user.username or ''
        ).strip().lower() == 'manager' or is_alabama_admin(request.user),
        'active_page': active_page,
        'lock_document_type': bool(forced_doc_type),
        'page_title': page_title,
        'page_subtitle': page_subtitle,
    }
    return render(request, 'alabama/sales_summary_list.html', context)


@login_required
def sales_summary_list(request):
    """Combined Sales Summary list (like combined_sales_invoices_list)."""
    return _sales_summary_list_impl(request)


@login_required
def arinvoice_list(request):
    """AR Invoices -- Alabama Sales Summary filtered to Invoice documents only."""
    return _sales_summary_list_impl(
        request, forced_doc_type='Invoice', active_page='arinvoice_list',
        page_title='AR Invoices', page_subtitle='Invoice documents from Alabama Sales Summary',
    )


@login_required
def arinvoice_export(request, fmt):
    """Export the AR Invoices list (all filtered documents, not just the current page)
    as Excel (fmt='excel') or PDF (fmt='pdf'). Uses the same filters as arinvoice_list."""
    from io import BytesIO
    from django.db.models import Min
    from django.http import HttpResponse

    if fmt not in ('excel', 'pdf'):
        raise Http404("Unknown export format")

    lines_qs = AlabamaSalesLine.objects.filter(document_type='Invoice')
    role = getattr(request.user, 'role', None)
    if role and role.role == 'Salesman' and getattr(role, 'company', 'Junaid') == 'Alabama':
        lines_qs = lines_qs.filter(alabama_salesman_scope_q(request.user, field='sales_employee'))

    q = request.GET.get('q', '').strip()
    clean_salesmen = [s for s in request.GET.getlist('salesman') if s.strip()]
    if clean_salesmen:
        lines_qs = lines_qs.filter(sales_employee__in=clean_salesmen)

    def parse_date(s):
        try:
            return datetime.strptime(s, '%Y-%m-%d').date() if s else None
        except ValueError:
            return None

    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    if parse_date(start):
        lines_qs = lines_qs.filter(posting_date__gte=parse_date(start))
    if parse_date(end):
        lines_qs = lines_qs.filter(posting_date__lte=parse_date(end))
    if q:
        lines_qs = lines_qs.filter(
            Q(document_number__icontains=q) |
            Q(customer__customer_name__icontains=q) |
            Q(customer__customer_code__icontains=q) |
            Q(sales_employee__icontains=q)
        )

    is_admin = request.user.is_superuser or request.user.is_staff or (
        request.user.username or ''
    ).strip().lower() == 'manager' or is_alabama_admin(request.user)

    docs = list(
        lines_qs.values('document_number', 'posting_date')
        .annotate(
            net_sales=Sum('net_sales'),
            gross_profit=Sum('gross_profit'),
            customer_name=Min('customer__customer_name'),
            salesman=Min('sales_employee'),
        )
        .order_by('-posting_date', '-document_number')
    )

    headers = ['Date', 'Document Number', 'Customer', 'Salesman', 'Net Sales']
    if is_admin:
        headers.append('Gross Profit')
    rows = []
    for d in docs:
        row = [
            d['posting_date'].strftime('%d-%m-%Y') if d['posting_date'] else '',
            d['document_number'],
            d['customer_name'] or '',
            d['salesman'] or '',
            d['net_sales'] or Decimal('0'),
        ]
        if is_admin:
            row.append(d['gross_profit'] or Decimal('0'))
        rows.append(row)
    total_net = sum((d['net_sales'] or Decimal('0')) for d in docs)
    total_gp = sum((d['gross_profit'] or Decimal('0')) for d in docs)
    stamp = date.today().strftime('%Y%m%d')

    if fmt == 'excel':
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment

        wb = Workbook()
        ws = wb.active
        ws.title = 'AR Invoices'
        ws.append(headers)
        for cell in ws[1]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='1E40AF')
            cell.alignment = Alignment(horizontal='center')
        for row in rows:
            ws.append([float(v) if isinstance(v, Decimal) else v for v in row])
        total_row = ['', '', '', 'Total', float(total_net)] + ([float(total_gp)] if is_admin else [])
        ws.append(total_row)
        for cell in ws[ws.max_row]:
            cell.font = Font(bold=True)
        for col in range(5, len(headers) + 1):
            for r in range(2, ws.max_row + 1):
                ws.cell(row=r, column=col).number_format = '#,##0.00'
        for col, width in zip('ABCDEF', (14, 20, 40, 22, 16, 16)):
            ws.column_dimensions[col].width = width
        ws.freeze_panes = 'A2'
        buf = BytesIO()
        wb.save(buf)
        response = HttpResponse(
            buf.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = f'attachment; filename="alabama_ar_invoices_{stamp}.xlsx"'
        return response

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()
    cell_style = styles['BodyText']
    cell_style.fontSize = 7
    cell_style.leading = 9
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=0.4 * inch, rightMargin=0.4 * inch,
                            topMargin=0.4 * inch, bottomMargin=0.4 * inch)
    filter_bits = []
    if q:
        filter_bits.append(f'Search: {q}')
    if clean_salesmen:
        filter_bits.append('Salesmen: ' + ', '.join(clean_salesmen))
    if start or end:
        filter_bits.append(f'Dates: {start or "…"} to {end or "…"}')
    elements = [Paragraph('Alabama - AR Invoices', styles['Title'])]
    if filter_bits:
        elements.append(Paragraph(' | '.join(filter_bits), styles['Normal']))
    elements.append(Spacer(1, 8))

    def fmt_num(v):
        return f'{v:,.2f}'

    data = [headers]
    for r in rows:
        data.append([
            r[0], r[1], Paragraph(r[2], cell_style), Paragraph(r[3], cell_style),
            fmt_num(r[4]), *([fmt_num(r[5])] if is_admin else []),
        ])
    data.append(['', '', '', 'Total', fmt_num(total_net), *([fmt_num(total_gp)] if is_admin else [])])
    col_widths = [0.9 * inch, 1.4 * inch, 3.3 * inch, 1.8 * inch, 1.2 * inch] + ([1.2 * inch] if is_admin else [])
    table = Table(data, colWidths=col_widths, repeatRows=1)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1e40af')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 7),
        ('ALIGN', (4, 0), (-1, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('GRID', (0, 0), (-1, -1), 0.25, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -2), [colors.white, colors.HexColor('#f8fafc')]),
    ]))
    elements.append(table)
    doc.build(elements)
    response = HttpResponse(buf.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="alabama_ar_invoices_{stamp}.pdf"'
    return response


@login_required
def arcreditmemo_list(request):
    """Credit Memos -- Alabama Sales Summary filtered to Credit Memo documents only."""
    return _sales_summary_list_impl(
        request, forced_doc_type='Credit Memo', active_page='arcreditmemo_list',
        page_title='Credit Memos', page_subtitle='Credit memo documents from Alabama Sales Summary',
    )


@login_required
def sales_summary_detail(request, doc_type_slug, document_number):
    """
    Detail view for a single Alabama document (Invoice or Credit Memo),
    similar to AR invoice detail in the Junaid app.
    """
    type_map = {
        'invoice': 'Invoice',
        'credit-memo': 'Credit Memo',
        'credit_memo': 'Credit Memo',
    }
    doc_type = type_map.get(doc_type_slug.lower())
    if not doc_type:
        raise Http404("Invalid document type")

    lines = (
        AlabamaSalesLine.objects
        .filter(document_type=doc_type, document_number=document_number)
        .select_related('customer', 'item', 'alabama_item')
        .order_by('id')
    )
    if not lines.exists():
        raise Http404("Document not found")

    header = lines.first()
    totals = lines.aggregate(
        total_quantity=Sum('quantity'),
        total_net_sales=Sum('net_sales'),
        total_gross_profit=Sum('gross_profit'),
    )

    is_admin = request.user.is_superuser or request.user.is_staff or (
        request.user.username or ''
    ).strip().lower() == 'manager' or (
        hasattr(request.user, 'role') and request.user.role and request.user.role.role == 'Admin'
    )

    context = {
        'doc_type': doc_type,
        'doc_type_slug': doc_type_slug,
        'document_number': document_number,
        'header': header,
        'lines': lines,
        'totals': totals,
        'is_admin': is_admin,
        'active_page': 'sales_summary_detail',
    }
    return render(request, 'alabama/sales_summary_detail.html', context)


@login_required
def sales_summary_upload(request):
    """Upload Excel file for Alabama Sales Summary."""
    import pandas as pd
    from so.models import Items
    from .customer_sync import get_or_create_alabama_customer
    from django.db import transaction
    customer_cache = {}

    def _col_map(df):
        """Map column names to expected keys."""
        col_map = {}
        # canonical_key -> [aliases] (all lowercase)
        aliases = {
            'document_type': ['document type', 'documenttype', 'doc type'],
            'document_number': ['document number', 'documentnumber', 'doc no'],
            'postingdate': ['postingdate', 'posting date'],
            'customer_code': [
                'customer/supplier no.', 'customer/supplier no', 'customer/supplier number',
                'customer/vendor code', 'customer vendor code',
                'customer code', 'customercode', 'customer no', 'customer no.',
            ],
            'customer_name': [
                'customer/supplier name', 'customer/supplier name.',
                'customer/vendor name', 'customer vendor name',
                'customer name', 'customername',
            ],
            'sales_employee': ['sales employee', 'salesemployee', 'salesman'],
            'itemcode': ['itemcode', 'item code'],
            'item_description': ['item description', 'itemdescription'],
            'item_manufacturer': ['item manufacturer', 'itemmanufacturer', 'manufacturer'],
            'quantity': ['quantity', 'qty'],
            'net_sales': ['net sales', 'netsales'],
            'gross_profit': ['gross profit', 'grossprofit', 'gp'],
        }
        for col in df.columns:
            c = str(col).strip().lower().replace('\ufeff', '').replace('\xa0', ' ')
            for canonical, alis in aliases.items():
                if c == canonical or c in alis:
                    col_map[col] = canonical
                    break
        return col_map

    def parse_date(val):
        if pd.isna(val):
            return None
        if hasattr(val, 'date'):
            return val.date()
        # Excel serial date (float)
        if isinstance(val, (int, float)):
            try:
                return pd.Timestamp(val).date()
            except Exception:
                pass
        s = str(val).strip()
        # DD.MM.YY (e.g. 12.01.26 = 12 Jan 2026), DD.MM.YYYY, YYYY-MM-DD, etc.
        for fmt in ['%d.%m.%y', '%d.%m.%Y', '%Y-%m-%d', '%d/%m/%Y', '%m/%d/%Y', '%d-%m-%Y', '%d-%m-%y', '%Y%m%d']:
            try:
                return datetime.strptime(s, fmt).date()
            except ValueError:
                continue
        return None

    def to_decimal(x):
        if pd.isna(x):
            return Decimal('0')
        try:
            return Decimal(str(x).replace(',', '').strip())
        except Exception:
            return Decimal('0')

    def to_str(x):
        if pd.isna(x):
            return ''
        s = str(x).strip()
        # Strip trailing .0 for integers (Excel converts numbers to float)
        if s.endswith('.0') and s.replace('.', '').isdigit():
            s = s[:-2]
        return s

    if request.method == 'POST':
        excel_file = request.FILES.get('excel_file')
        if not excel_file:
            messages.error(request, 'Please upload an Excel file.')
            return render(request, 'alabama/sales_summary_upload.html', {'active_page': 'sales_summary_upload'})

        try:
            df = pd.read_excel(excel_file)
            # Normalize column names: strip, remove BOM/non-breaking spaces
            df.columns = [str(c).strip().replace('\ufeff', '').replace('\xa0', ' ') for c in df.columns]
            col_map = _col_map(df)
            required = ['document_type', 'document_number', 'postingdate', 'customer_code', 'customer_name',
                        'sales_employee', 'itemcode', 'item_description', 'item_manufacturer',
                        'quantity', 'net_sales', 'gross_profit']
            missing = [r for r in required if r not in col_map.values()]
            if missing:
                return render(request, 'alabama/sales_summary_upload.html', {
                    'error': f'Missing columns: {", ".join(missing)}. Expected: Document Type, Document Number, PostingDate, Customer Code, Customer Name, Sales Employee, ItemCode, Item Description, Item Manufacturer, Quantity, Net Sales, Gross Profit',
                    'active_page': 'sales_summary_upload',
                })

            rev_map = {v: k for k, v in col_map.items() if v in required}
            rev_map = {k: rev_map[k] for k in required if k in rev_map}

            def get_val(row, key):
                col = rev_map.get(key)
                if col is None:
                    return ''
                return row.get(col, '')

            docs_to_replace = set()
            rows_to_insert = []

            for idx, row in df.iterrows():
                doc_type_raw = to_str(get_val(row, 'document_type'))
                if not doc_type_raw:
                    continue
                doc_type = 'Credit Memo' if 'credit' in doc_type_raw.lower() else 'Invoice'
                doc_no = to_str(get_val(row, 'document_number'))
                if not doc_no:
                    continue
                posting_d = parse_date(get_val(row, 'postingdate'))
                if not posting_d:
                    continue
                cust_code = to_str(get_val(row, 'customer_code'))
                cust_name = to_str(get_val(row, 'customer_name'))
                if not cust_code or not cust_name:
                    continue
                sales_emp = normalize_alabama_salesman(to_str(get_val(row, 'sales_employee')))
                item_code = to_str(get_val(row, 'itemcode'))
                item_desc = to_str(get_val(row, 'item_description'))
                item_manu = to_str(get_val(row, 'item_manufacturer'))

                if not item_code:
                    continue

                qty = to_decimal(get_val(row, 'quantity'))
                net_sales = to_decimal(get_val(row, 'net_sales'))
                gp = to_decimal(get_val(row, 'gross_profit'))

                docs_to_replace.add((doc_type, doc_no))

                # Alabama's own customer table; the name in the Alabama file is the truth for the name
                customer = get_or_create_alabama_customer(cust_code, cust_name, cache=customer_cache)
                alabama_item, item = resolve_for_upload(item_code, item_desc, item_manu)

                rows_to_insert.append({
                    'document_type': doc_type,
                    'document_number': doc_no,
                    'posting_date': posting_d,
                    'customer': customer,
                    'sales_employee': sales_emp or None,
                    'item': item,
                    'alabama_item': alabama_item,
                    'quantity': qty,
                    'net_sales': net_sales,
                    'gross_profit': gp,
                })

            if not rows_to_insert:
                return render(request, 'alabama/sales_summary_upload.html', {
                    'error': f'No valid rows found. Check: (1) Dates must be valid (Excel date or YYYY-MM-DD), (2) Document Number, Customer Code, Customer Name, Item Code must not be empty. Found {len(df)} rows in file. Detected columns: {list(col_map.keys())}',
                    'active_page': 'sales_summary_upload',
                })

            with transaction.atomic():
                for doc_type, doc_no in docs_to_replace:
                    AlabamaSalesLine.objects.filter(
                        document_type=doc_type, document_number=doc_no
                    ).delete()
                AlabamaSalesLine.objects.bulk_create([
                    AlabamaSalesLine(**r) for r in rows_to_insert
                ])

            messages.success(
                request,
                f'Successfully uploaded {len(rows_to_insert)} line items from {len(docs_to_replace)} documents.'
            )
            return redirect('alabama:settings')

        except Exception as e:
            messages.error(request, f'Upload failed: {str(e)}')
            return render(request, 'alabama/sales_summary_upload.html', {'error': str(e), 'active_page': 'sales_summary_upload'})

    return render(request, 'alabama/sales_summary_upload.html', {'active_page': 'sales_summary_upload'})


# =====================
# Purchase Summary
# =====================

@login_required
def purchase_summary_list(request):
    """Purchase Summary list - similar to Sales Summary."""
    today = date.today()
    current_year = today.year
    current_month = today.month

    q = request.GET.get('q', '').strip()
    salesmen_filter = request.GET.getlist('salesman')
    document_type_filter = request.GET.get('document_type', '').strip()
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    page_size = int(request.GET.get('page_size', 25)) or 25
    page_size = max(5, min(100, page_size))

    lines_qs = AlabamaPurchaseLine.objects.all()

    if hasattr(request.user, 'role') and request.user.role and request.user.role.role == 'Salesman' and getattr(request.user.role, 'company', 'Junaid') == 'Alabama':
        scope_q = alabama_salesman_scope_q(request.user, field='sales_employee')
        lines_qs = lines_qs.filter(scope_q)

    if document_type_filter and document_type_filter != 'All':
        lines_qs = lines_qs.filter(document_type__icontains=document_type_filter)

    if salesmen_filter:
        clean_salesmen = [s for s in salesmen_filter if s.strip()]
        if clean_salesmen:
            lines_qs = lines_qs.filter(sales_employee__in=clean_salesmen)

    def parse_date(s):
        if not s:
            return None
        try:
            if len(s) == 7:
                return datetime.strptime(s + '-01', '%Y-%m-%d').date()
            return datetime.strptime(s, '%Y-%m-%d').date()
        except ValueError:
            return None

    start_date = parse_date(start)
    end_date = parse_date(end)
    if start_date:
        lines_qs = lines_qs.filter(posting_date__gte=start_date)
    if end_date:
        lines_qs = lines_qs.filter(posting_date__lte=end_date)

    if q:
        lines_qs = lines_qs.filter(
            Q(document_number__icontains=q) |
            Q(vendor_name__icontains=q) |
            Q(vendor_code__icontains=q) |
            Q(sales_employee__icontains=q)
        )

    docs_qs = (
        lines_qs.values('document_type', 'document_number', 'posting_date')
        .annotate(
            net_purchase=Sum('net_purchase'),
        )
        .order_by('-posting_date', '-document_number')
    )

    doc_list = list(docs_qs)
    doc_keys = [(d['document_type'], d['document_number']) for d in doc_list]
    vendor_map = {}
    sales_emp_map = {}
    for dt, dn in doc_keys:
        first = AlabamaPurchaseLine.objects.filter(
            document_type=dt, document_number=dn
        ).first()
        if first:
            vendor_map[(dt, dn)] = first.vendor_name
            sales_emp_map[(dt, dn)] = first.sales_employee or '—'

    for d in doc_list:
        d['vendor_name'] = vendor_map.get((d['document_type'], d['document_number']), '—')
        d['sales_employee'] = sales_emp_map.get((d['document_type'], d['document_number']), '—')

    paginator = Paginator(doc_list, page_size)
    page_num = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_num)

    salesmen_base = AlabamaPurchaseLine.objects.all()
    if hasattr(request.user, 'role') and request.user.role and request.user.role.role == 'Salesman' and getattr(request.user.role, 'company', 'Junaid') == 'Alabama':
        salesmen_base = salesmen_base.filter(alabama_salesman_scope_q(request.user, field='sales_employee'))
    salesmen = list(
        salesmen_base.exclude(sales_employee__isnull=True)
        .exclude(sales_employee='')
        .values_list('sales_employee', flat=True)
        .distinct()
        .order_by('sales_employee')
    )

    today_lines = AlabamaPurchaseLine.objects.filter(posting_date=today)
    if hasattr(request.user, 'role') and request.user.role and request.user.role.role == 'Salesman' and getattr(request.user.role, 'company', 'Junaid') == 'Alabama':
        today_lines = today_lines.filter(alabama_salesman_scope_q(request.user, field='sales_employee'))
    if document_type_filter and document_type_filter != 'All':
        today_lines = today_lines.filter(document_type__icontains=document_type_filter)
    if salesmen_filter:
        clean = [s for s in salesmen_filter if s.strip()]
        if clean:
            today_lines = today_lines.filter(sales_employee__in=clean)
    if start_date:
        today_lines = today_lines.filter(posting_date__gte=start_date)
    if end_date:
        today_lines = today_lines.filter(posting_date__lte=end_date)
    today_purchase = today_lines.aggregate(s=Sum('net_purchase'))['s'] or 0

    month_lines = AlabamaPurchaseLine.objects.filter(
        posting_date__year=current_year, posting_date__month=current_month
    )
    if hasattr(request.user, 'role') and request.user.role and request.user.role.role == 'Salesman' and getattr(request.user.role, 'company', 'Junaid') == 'Alabama':
        month_lines = month_lines.filter(alabama_salesman_scope_q(request.user, field='sales_employee'))
    if document_type_filter and document_type_filter != 'All':
        month_lines = month_lines.filter(document_type__icontains=document_type_filter)
    if salesmen_filter:
        clean = [s for s in salesmen_filter if s.strip()]
        if clean:
            month_lines = month_lines.filter(sales_employee__in=clean)
    if start_date:
        month_lines = month_lines.filter(posting_date__gte=start_date)
    if end_date:
        month_lines = month_lines.filter(posting_date__lte=end_date)
    month_purchase = month_lines.aggregate(s=Sum('net_purchase'))['s'] or 0

    year_lines = AlabamaPurchaseLine.objects.filter(posting_date__year=current_year)
    if hasattr(request.user, 'role') and request.user.role and request.user.role.role == 'Salesman' and getattr(request.user.role, 'company', 'Junaid') == 'Alabama':
        year_lines = year_lines.filter(alabama_salesman_scope_q(request.user, field='sales_employee'))
    if document_type_filter and document_type_filter != 'All':
        year_lines = year_lines.filter(document_type__icontains=document_type_filter)
    if salesmen_filter:
        clean = [s for s in salesmen_filter if s.strip()]
        if clean:
            year_lines = year_lines.filter(sales_employee__in=clean)
    if start_date:
        year_lines = year_lines.filter(posting_date__gte=start_date)
    if end_date:
        year_lines = year_lines.filter(posting_date__lte=end_date)
    year_purchase = year_lines.aggregate(s=Sum('net_purchase'))['s'] or 0

    total_net_purchase = sum(d['net_purchase'] or 0 for d in doc_list)

    from urllib.parse import urlencode
    qd = request.GET.copy()
    if 'page' in qd:
        del qd['page']
    query_string = qd.urlencode()

    # Document types for filter (distinct from data)
    doc_types = list(
        AlabamaPurchaseLine.objects.values_list('document_type', flat=True).distinct().order_by('document_type')
    )

    context = {
        'page_obj': page_obj,
        'total_count': paginator.count,
        'query_string': query_string,
        'filters': {
            'q': q,
            'salesmen_filter': salesmen_filter,
            'document_type': document_type_filter or 'All',
            'start': start,
            'end': end,
            'page_size': page_size,
        },
        'salesmen': salesmen,
        'doc_types': doc_types,
        'today_purchase': today_purchase,
        'month_purchase': month_purchase,
        'year_purchase': year_purchase,
        'total_net_purchase': total_net_purchase,
        'is_admin': request.user.is_superuser or request.user.is_staff or (
            request.user.username or ''
        ).strip().lower() == 'manager',
        'active_page': 'purchase_summary',
    }
    return render(request, 'alabama/purchase_summary_list.html', context)


@login_required
def purchase_summary_detail(request, document_number):
    """Detail view for a single Purchase document."""
    lines = (
        AlabamaPurchaseLine.objects
        .filter(document_number=document_number)
        .select_related('item', 'alabama_item')
        .order_by('id')
    )
    if not lines.exists():
        raise Http404("Document not found")

    header = lines.first()
    totals = lines.aggregate(
        total_quantity=Sum('quantity'),
        total_net_purchase=Sum('net_purchase'),
    )

    context = {
        'document_number': document_number,
        'header': header,
        'lines': lines,
        'totals': totals,
        'active_page': 'purchase_summary_detail',
    }
    return render(request, 'alabama/purchase_summary_detail.html', context)


@login_required
def purchase_summary_upload(request):
    """Upload Excel file for Alabama Purchase Summary."""
    import pandas as pd
    from so.models import Items
    from django.db import transaction

    def _col_map(df):
        col_map = {}
        aliases = {
            'document_type': ['document type', 'documenttype', 'doc type'],
            'document_number': ['document number', 'documentnumber', 'doc no'],
            'document_date': ['document date', 'documentdate', 'posting date', 'postingdate'],
            'vendor_code': ['vendor code', 'vendorcode'],
            'vendor_name': ['vendor name', 'vendorname'],
            'sales_employee': ['sales employee', 'salesemployee', 'salesman'],
            'itemcode': ['itemcode', 'item code'],
            'item_description': ['item description', 'itemdescription'],
            'quantity': ['quantity', 'qty'],
            'unit_price': ['unitprice', 'unit price', 'price'],
            'item_manufacturer': ['item manufacturer', 'itemmanufacturer', 'manufacturer'],
            'net_purchase': ['net purchase', 'netpurchase'],
        }
        for col in df.columns:
            c = str(col).strip().lower().replace('\ufeff', '').replace('\xa0', ' ')
            for canonical, alis in aliases.items():
                if c == canonical or c in alis:
                    col_map[col] = canonical
                    break
        return col_map

    def parse_date(val):
        if pd.isna(val):
            return None
        if hasattr(val, 'date'):
            return val.date()
        if isinstance(val, (int, float)):
            try:
                return pd.Timestamp(val).date()
            except Exception:
                pass
        s = str(val).strip()
        for fmt in ['%d.%m.%y', '%d.%m.%Y', '%Y-%m-%d', '%d/%m/%Y', '%m/%d/%Y', '%d-%m-%Y', '%d-%m-%y', '%Y%m%d']:
            try:
                return datetime.strptime(s, fmt).date()
            except ValueError:
                continue
        return None

    def to_decimal(x):
        if pd.isna(x):
            return Decimal('0')
        try:
            return Decimal(str(x).replace(',', '').strip())
        except Exception:
            return Decimal('0')

    def to_str(x):
        if pd.isna(x):
            return ''
        s = str(x).strip()
        if s.endswith('.0') and s.replace('.', '').isdigit():
            s = s[:-2]
        return s

    if request.method == 'POST':
        excel_file = request.FILES.get('excel_file')
        if not excel_file:
            messages.error(request, 'Please upload an Excel file.')
            return render(request, 'alabama/purchase_summary_upload.html', {'active_page': 'purchase_summary_upload'})

        try:
            df = pd.read_excel(excel_file)
            df.columns = [str(c).strip().replace('\ufeff', '').replace('\xa0', ' ') for c in df.columns]
            col_map = _col_map(df)
            required = ['document_type', 'document_number', 'document_date', 'vendor_code', 'vendor_name',
                       'sales_employee', 'itemcode', 'item_description', 'quantity', 'unit_price',
                       'item_manufacturer', 'net_purchase']
            missing = [r for r in required if r not in col_map.values()]
            if missing:
                return render(request, 'alabama/purchase_summary_upload.html', {
                    'error': f'Missing columns: {", ".join(missing)}. Expected: Document Type, Document Number, Document Date, Vendor Code, Vendor Name, Sales Employee, ItemCode, Item Description, Quantity, UnitPrice, Item Manufacturer, Net Purchase',
                    'active_page': 'purchase_summary_upload',
                })

            rev_map = {v: k for k, v in col_map.items() if v in required}
            rev_map = {k: rev_map[k] for k in required if k in rev_map}

            def get_val(row, key):
                col = rev_map.get(key)
                if col is None:
                    return ''
                return row.get(col, '')

            docs_to_replace = set()
            rows_to_insert = []

            for idx, row in df.iterrows():
                doc_type_raw = to_str(get_val(row, 'document_type'))
                if not doc_type_raw:
                    continue
                doc_no = to_str(get_val(row, 'document_number'))
                if not doc_no:
                    continue
                posting_d = parse_date(get_val(row, 'document_date'))
                if not posting_d:
                    continue
                vendor_code = to_str(get_val(row, 'vendor_code'))
                vendor_name = to_str(get_val(row, 'vendor_name'))
                if not vendor_code or not vendor_name:
                    continue
                sales_emp = normalize_alabama_salesman(to_str(get_val(row, 'sales_employee')))
                item_code = to_str(get_val(row, 'itemcode'))
                item_desc = to_str(get_val(row, 'item_description'))
                item_manu = to_str(get_val(row, 'item_manufacturer'))

                if not item_code:
                    continue

                qty = to_decimal(get_val(row, 'quantity'))
                unit_price = to_decimal(get_val(row, 'unit_price'))
                net_purchase = to_decimal(get_val(row, 'net_purchase'))

                docs_to_replace.add((doc_type_raw, doc_no))

                alabama_item, item = resolve_for_upload(item_code, item_desc, item_manu)

                rows_to_insert.append({
                    'document_type': doc_type_raw,
                    'document_number': doc_no,
                    'posting_date': posting_d,
                    'vendor_code': vendor_code,
                    'vendor_name': vendor_name,
                    'sales_employee': sales_emp or None,
                    'item': item,
                    'alabama_item': alabama_item,
                    'item_description': item_desc or None,
                    'item_manufacturer': item_manu or None,
                    'quantity': qty,
                    'unit_price': unit_price,
                    'net_purchase': net_purchase,
                })

            if not rows_to_insert:
                return render(request, 'alabama/purchase_summary_upload.html', {
                    'error': f'No valid rows found. Check: (1) Dates must be valid, (2) Document Number, Vendor Code, Vendor Name, Item Code must not be empty. Found {len(df)} rows. Detected columns: {list(col_map.keys())}',
                    'active_page': 'purchase_summary_upload',
                })

            with transaction.atomic():
                for doc_type, doc_no in docs_to_replace:
                    AlabamaPurchaseLine.objects.filter(
                        document_type=doc_type, document_number=doc_no
                    ).delete()
                AlabamaPurchaseLine.objects.bulk_create([
                    AlabamaPurchaseLine(**r) for r in rows_to_insert
                ])

            messages.success(
                request,
                f'Successfully uploaded {len(rows_to_insert)} line items from {len(docs_to_replace)} purchase documents.'
            )
            return redirect('alabama:settings')

        except Exception as e:
            messages.error(request, f'Upload failed: {str(e)}')
            return render(request, 'alabama/purchase_summary_upload.html', {'error': str(e), 'active_page': 'purchase_summary_upload'})

    return render(request, 'alabama/purchase_summary_upload.html', {'active_page': 'purchase_summary_upload'})


@login_required
def settings_page(request):
    """Alabama settings page with upload buttons and salesman name mappings."""
    can_manage_mappings = (request.user.username or '').strip().lower() == 'manager' or is_alabama_admin(request.user)
    if request.method == 'POST':
        action = request.POST.get('action', '')
        if action in ('add_mapping', 'delete_mapping') and not can_manage_mappings:
            messages.error(request, 'Only manager or Alabama admin can modify salesman mappings.')
            return redirect('alabama:settings')
        if action == 'add_mapping':
            raw = (request.POST.get('raw_name') or '').strip()
            norm = (request.POST.get('normalized_name') or '').strip()
            if raw and norm:
                existing = AlabamaSalesmanMapping.objects.filter(raw_name__iexact=raw).first()
                if existing:
                    existing.normalized_name = norm
                    existing.raw_name = raw
                    existing.save()
                else:
                    AlabamaSalesmanMapping.objects.create(raw_name=raw, normalized_name=norm)
                _clear_salesman_mapping_cache()
                messages.success(request, f'Added mapping: {raw} → {norm}')
            else:
                messages.error(request, 'Both "Variant" and "Maps to" are required.')
        elif action == 'delete_mapping':
            mid = request.POST.get('mapping_id')
            if mid:
                try:
                    m = AlabamaSalesmanMapping.objects.get(pk=mid)
                    m.delete()
                    _clear_salesman_mapping_cache()
                    messages.success(request, 'Mapping removed.')
                except AlabamaSalesmanMapping.DoesNotExist:
                    pass
        return redirect('alabama:settings')

    mappings = list(AlabamaSalesmanMapping.objects.all().order_by('raw_name'))
    return render(request, 'alabama/settings.html', {
        'active_page': 'settings',
        'salesman_mappings': mappings,
        'can_manage_mappings': can_manage_mappings,
    })


# =====================
# Quotations
# =====================

@login_required
def quotation_list(request):
    """List Alabama SAP Quotations (Excel upload)."""
    from django.db.models.functions import Coalesce
    from django.db.models import Value, DecimalField

    qs = AlabamaSAPQuotation.objects.all()

    # Apply salesman scope for Salesman + Alabama
    if hasattr(request.user, 'role') and request.user.role and request.user.role.role == 'Salesman' and getattr(request.user.role, 'company', 'Junaid') == 'Alabama':
        scope_q = alabama_salesman_scope_q(request.user, field='salesman_name')
        qs = qs.filter(scope_q)

    q = request.GET.get('q', '').strip()
    salesmen_filter = request.GET.getlist('salesman')
    start = request.GET.get('start', '').strip()
    end = request.GET.get('end', '').strip()
    status_filter = request.GET.get('status', '').strip()
    page_size = int(request.GET.get('page_size', 25)) or 25
    page_size = max(5, min(100, page_size))

    if salesmen_filter:
        clean = [s for s in salesmen_filter if s.strip()]
        if clean:
            qs = qs.filter(salesman_name__in=clean)

    if status_filter:
        sn = status_filter.upper()
        if sn in ['O', 'OPEN']:
            qs = qs.filter(status__in=['O', 'OPEN', 'Open', 'open'])
        elif sn in ['C', 'CLOSED']:
            qs = qs.filter(status__in=['C', 'CLOSED', 'Closed', 'closed'])
        else:
            qs = qs.filter(status__iexact=status_filter)

    def parse_date(s):
        if not s:
            return None
        try:
            if len(s) == 7:
                return datetime.strptime(s + '-01', '%Y-%m-%d').date()
            return datetime.strptime(s, '%Y-%m-%d').date()
        except ValueError:
            return None

    start_date = parse_date(start)
    end_date = parse_date(end)
    if start_date:
        qs = qs.filter(posting_date__gte=start_date)
    if end_date:
        qs = qs.filter(posting_date__lte=end_date)

    if q:
        if q.isdigit():
            qs = qs.filter(q_number__istartswith=q)
        elif len(q) < 3:
            qs = qs.filter(
                Q(customer_name__istartswith=q) |
                Q(salesman_name__istartswith=q)
            )
        else:
            qs = qs.filter(
                Q(q_number__icontains=q) |
                Q(customer_name__icontains=q) |
                Q(salesman_name__icontains=q)
            )

    total_value = qs.aggregate(
        total=Coalesce(Sum('document_total'), Value(0, output_field=DecimalField()))
    )['total'] or 0

    qs = qs.order_by('-posting_date', '-created_at')
    paginator = Paginator(qs, page_size)
    page_num = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_num)

    salesmen = list(
        AlabamaSAPQuotation.objects
        .exclude(salesman_name__isnull=True)
        .exclude(salesman_name='')
        .values_list('salesman_name', flat=True)
        .distinct()
        .order_by('salesman_name')
    )

    from urllib.parse import urlencode
    qd = request.GET.copy()
    if 'page' in qd:
        del qd['page']
    query_string = qd.urlencode()

    context = {
        'page_obj': page_obj,
        'total_count': paginator.count,
        'query_string': query_string,
        'total_value': total_value,
        'filters': {
            'q': q,
            'salesmen_filter': salesmen_filter,
            'status': status_filter,
            'start': start,
            'end': end,
            'page_size': page_size,
        },
        'salesmen': salesmen,
        'active_page': 'quotations',
    }
    return render(request, 'alabama/quotation_list.html', context)


@login_required
def quotation_detail(request, q_number):
    """Detail view for a single Alabama quotation."""
    quotation = AlabamaSAPQuotation.objects.filter(q_number=q_number).first()
    if not quotation:
        raise Http404("Quotation not found")

    items = list(quotation.items.all().order_by('id'))
    is_admin = request.user.is_superuser or request.user.is_staff or (
        request.user.username or ''
    ).strip().lower() == 'manager' or is_alabama_admin(request.user)

    total_estimated_cost = 0.0
    if is_admin and items:
        from .item_sync import item_model
        Items = item_model()
        item_codes = [str(i.item_no).strip() for i in items if i.item_no]
        if item_codes:
            cost_map = dict(
                Items.objects.filter(item_code__in=item_codes).values_list('item_code', 'item_cost')
            )
            for item in items:
                item.unit_cost = cost_map.get(str(item.item_no).strip() if item.item_no else '', 0.0)
                total_estimated_cost += float(item.unit_cost or 0) * float(item.quantity)
        else:
            for item in items:
                item.unit_cost = 0.0
    else:
        for item in items:
            item.unit_cost = None

    doc_total = float(quotation.document_total or 0)
    total_profit = doc_total - total_estimated_cost
    margin_percent = (total_profit / doc_total * 100) if doc_total else 0.0

    from django.utils.http import url_has_allowed_host_and_scheme
    back_url = request.GET.get('back', '')
    if not url_has_allowed_host_and_scheme(back_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        back_url = ''

    context = {
        'quotation': quotation,
        'items': items,
        'total_cost': total_estimated_cost,
        'total_profit': total_profit,
        'margin_percent': margin_percent,
        'is_admin': is_admin,
        'active_page': 'quotation_detail',
        'back_url': back_url,
    }
    return render(request, 'alabama/quotation_detail.html', context)


@login_required
def quotation_upload(request):
    """Upload Excel file for Alabama SAP Quotations."""
    import pandas as pd
    from so.models import Customer, Items
    from django.db import transaction

    def _col_map(df):
        aliases = {
            'document_number': ['document number', 'documentnumber', 'doc no', 'q number'],
            'posting_date': ['posting date', 'postingdate'],
            'customer_code': [
                'customer/supplier no.', 'customer/supplier no', 'customer code', 'customercode', 'customer no',
                'customer/vendor code', 'customer vendor code',
            ],
            'customer_name': [
                'customer/supplier name', 'customer/supplier name.', 'customer name', 'customername',
                'customer/vendor name', 'customer vendor name',
            ],
            'salesman_name': ['sales employee name', 'sales employee name.', 'salesman', 'salesman name'],
            'manufacturer_name': ['manufacturer name', 'manufacturer name.', 'manufacturer', 'brand'],
            'bp_reference_no': ['bp reference no.', 'bp reference no', 'bp reference'],
            'item_no': ['item no.', 'item no', 'item code', 'itemcode'],
            'item_description': ['item/service description', 'item/service description.', 'item description', 'description'],
            'quantity': ['quantity', 'qty'],
            'price': ['price'],
            'row_total': ['row total'],
            'document_total': ['document total'],
            'status': ['status'],
            'bill_to': ['bill to'],
        }
        col_map = {}
        for col in df.columns:
            c = str(col).strip().lower().replace('\ufeff', '').replace('\xa0', ' ')
            for canonical, alis in aliases.items():
                if c == canonical or c in alis:
                    col_map[col] = canonical
                    break
        return col_map

    def parse_date(val):
        if pd.isna(val):
            return None
        if hasattr(val, 'date'):
            return val.date()
        if isinstance(val, (int, float)):
            try:
                return pd.Timestamp(val).date()
            except Exception:
                pass
        s = str(val).strip()
        for fmt in ['%d.%m.%y', '%d.%m.%Y', '%Y-%m-%d', '%d/%m/%Y', '%m/%d/%Y', '%d-%m-%Y', '%d-%m-%y', '%Y%m%d']:
            try:
                return datetime.strptime(s, fmt).date()
            except ValueError:
                continue
        return None

    def to_decimal(x):
        if pd.isna(x):
            return Decimal('0')
        try:
            return Decimal(str(x).replace(',', '').strip())
        except Exception:
            return Decimal('0')

    def to_str(x):
        if pd.isna(x):
            return ''
        s = str(x).strip()
        if s.endswith('.0') and s.replace('.', '').isdigit():
            s = s[:-2]
        return s

    if request.method == 'POST':
        excel_file = request.FILES.get('excel_file')
        if not excel_file:
            messages.error(request, 'Please upload an Excel file.')
            return render(request, 'alabama/quotation_upload.html', {'active_page': 'quotation_upload'})

        try:
            df = pd.read_excel(excel_file)
            df.columns = [str(c).strip().replace('\ufeff', '').replace('\xa0', ' ') for c in df.columns]
            col_map = _col_map(df)
            # Core required - need at least item_no or item_description for line items
            required = [
                'document_number', 'posting_date', 'customer_name',
                'quantity', 'price', 'row_total',
            ]
            has_item = 'item_no' in col_map.values() or 'item_description' in col_map.values()
            if not has_item:
                missing = list(required) + ['item_no or item_description']
            else:
                missing = [r for r in required if r not in col_map.values()]
            if missing:
                return render(request, 'alabama/quotation_upload.html', {
                    'error': f'Missing columns: {", ".join(str(m) for m in missing)}. Expected: Document Number, Posting Date, Customer/Supplier or Customer/Vendor Code & Name, Sales Employee Name, Manufacturer Name, BP Reference No., Item No., Item/Service Description, Quantity, Price, Row Total, Document Total, Status, Bill To',
                    'active_page': 'quotation_upload',
                })

            all_keys = [
                'document_number', 'posting_date', 'customer_code', 'customer_name',
                'salesman_name', 'manufacturer_name', 'bp_reference_no',
                'item_no', 'item_description', 'quantity', 'price', 'row_total',
                'document_total', 'status', 'bill_to',
            ]
            rev_map = {v: k for k, v in col_map.items()}
            rev_map = {k: rev_map[k] for k in all_keys if k in rev_map}

            def get_val(row, key):
                col = rev_map.get(key)
                return row.get(col, '') if col else ''

            # Group rows by document_number to build header + items
            doc_rows = {}
            for idx, row in df.iterrows():
                doc_no = to_str(get_val(row, 'document_number'))
                if not doc_no:
                    continue
                posting_d = parse_date(get_val(row, 'posting_date'))
                if not posting_d:
                    continue
                item_no = to_str(get_val(row, 'item_no'))
                item_desc = to_str(get_val(row, 'item_description'))
                if not item_desc:
                    item_desc = item_no or '—'
                if not item_desc and not item_no:
                    continue  # Skip rows with no item info
                qty = to_decimal(get_val(row, 'quantity'))
                price = to_decimal(get_val(row, 'price'))
                row_total = to_decimal(get_val(row, 'row_total'))

                if doc_no not in doc_rows:
                    doc_rows[doc_no] = {
                        'posting_date': posting_d,
                        'customer_code': to_str(get_val(row, 'customer_code')),
                        'customer_name': to_str(get_val(row, 'customer_name')),
                        'salesman_name': normalize_alabama_salesman(to_str(get_val(row, 'salesman_name'))) or None,
                        'manufacturer_name': to_str(get_val(row, 'manufacturer_name')) or None,
                        'bp_reference_no': to_str(get_val(row, 'bp_reference_no')) or None,
                        'document_total': to_decimal(get_val(row, 'document_total')),
                        'status': to_str(get_val(row, 'status')) or None,
                        'bill_to': to_str(get_val(row, 'bill_to')) or None,
                        'items': [],
                    }
                doc_rows[doc_no]['items'].append({
                    'item_no': item_no or None,
                    'description': item_desc,
                    'quantity': qty,
                    'price': price,
                    'row_total': row_total,
                })

            if not doc_rows:
                return render(request, 'alabama/quotation_upload.html', {
                    'error': f'No valid rows found. Check dates and required fields. Found {len(df)} rows.',
                    'active_page': 'quotation_upload',
                })

            with transaction.atomic():
                for doc_no in doc_rows:
                    AlabamaSAPQuotation.objects.filter(q_number=doc_no).delete()
                for doc_no, data in doc_rows.items():
                    quot = AlabamaSAPQuotation.objects.create(
                        q_number=doc_no,
                        posting_date=data['posting_date'],
                        customer_code=data['customer_code'] or None,
                        customer_name=data['customer_name'] or '—',
                        salesman_name=data['salesman_name'],
                        brand=data['manufacturer_name'],
                        bp_reference_no=data['bp_reference_no'],
                        document_total=data['document_total'],
                        status=data['status'],
                        bill_to=data['bill_to'],
                    )
                    AlabamaSAPQuotationItem.objects.bulk_create([
                        AlabamaSAPQuotationItem(
                            quotation=quot,
                            item_no=it['item_no'],
                            description=it['description'],
                            quantity=it['quantity'],
                            price=it['price'],
                            row_total=it['row_total'],
                        )
                        for it in data['items']
                    ])
                # keep Alabama's customer table (names + empty salesmen) in step with the file; never fails the upload
                from .customer_sync import sync_customers_from_rows
                sync_customers_from_rows(
                    (d['customer_code'], d['customer_name'], d['salesman_name']) for d in doc_rows.values())

            messages.success(
                request,
                f'Successfully uploaded {len(doc_rows)} quotations.'
            )
            return redirect('alabama:settings')

        except Exception as e:
            messages.error(request, f'Upload failed: {str(e)}')
            return render(request, 'alabama/quotation_upload.html', {'error': str(e), 'active_page': 'quotation_upload'})

    return render(request, 'alabama/quotation_upload.html', {'active_page': 'quotation_upload'})


@login_required
def customer_master_upload(request):
    """Upload Alabama's customer list (Excel): sets the correct Alabama name / details for each customer code.

    Only touches alabama.AlabamaCustomer (never Junaid's so.Customer). A code that is not in the table yet is created;
    a code that exists gets the name from the file and is marked 'name verified'. Only the manager / Alabama admins."""
    import pandas as pd
    from .customer_sync import clean_name, norm_name
    from .models import AlabamaCustomer
    from django.db import transaction

    allowed = (request.user.username or '').strip().lower() in ('manager', 'so') or is_alabama_admin(request.user)
    ctx = {'active_page': 'customer_master_upload'}
    if not allowed:
        messages.error(request, 'Only so, manager or Alabama admin can upload the customer list.')
        return redirect('alabama:settings')
    if request.method != 'POST':
        return render(request, 'alabama/customer_master_upload.html', ctx)

    excel_file = request.FILES.get('excel_file')
    if not excel_file:
        ctx['error'] = 'Please choose an Excel file.'
        return render(request, 'alabama/customer_master_upload.html', ctx)
    try:
        df = pd.read_excel(excel_file, dtype=str).fillna('')
        df.columns = [str(c).strip().replace('\ufeff', '').replace('\xa0', ' ').lower() for c in df.columns]
        aliases = {
            'code': ['customer code', 'customercode', 'code', 'customer no', 'customer no.', 'bp code',
                     'customer/supplier no.', 'customer/vendor code'],
            'name': ['customer name', 'customername', 'name', 'bp name', 'customer/supplier name', 'customer/vendor name'],
            'phone': ['phone', 'phone number', 'mobile', 'tel', 'telephone'],
            'address': ['address', 'bill to'],
            'vat': ['vat', 'vat number', 'trn', 'tax id'],
        }
        col = {}
        for key, names in aliases.items():
            col[key] = next((c for c in df.columns if c in names), None)
        if not col['code'] or not col['name']:
            ctx['error'] = 'Missing columns. Required: Customer Code, Customer Name. Optional: Phone, Address, VAT.'
            return render(request, 'alabama/customer_master_upload.html', ctx)

        created = renamed = verified = 0
        with transaction.atomic():
            for _, row in df.iterrows():
                code = str(row[col['code']]).strip()
                name = clean_name(row[col['name']])
                if not code or not name or len(code) > 50:
                    continue
                extra = {}
                if col['phone'] and str(row[col['phone']]).strip():
                    extra['phone_number'] = str(row[col['phone']]).strip()[:50]
                if col['address'] and str(row[col['address']]).strip():
                    extra['address'] = str(row[col['address']]).strip()
                if col['vat'] and str(row[col['vat']]).strip():
                    extra['vat_number'] = str(row[col['vat']]).strip()[:100]
                cust, was_created = AlabamaCustomer.objects.get_or_create(
                    customer_code=code, defaults={'customer_name': name, 'name_verified': True, **extra})
                if was_created:
                    created += 1
                    continue
                changed = []
                if norm_name(cust.customer_name) != norm_name(name):
                    cust.customer_name = name
                    changed.append('customer_name')
                    renamed += 1
                elif not cust.name_verified:
                    verified += 1
                if not cust.name_verified:
                    cust.name_verified = True
                    changed.append('name_verified')
                for field, value in extra.items():
                    if getattr(cust, field) != value:
                        setattr(cust, field, value)
                        changed.append(field)
                if changed:
                    cust.save(update_fields=changed + ['updated_at'])
        messages.success(request, f'Customer list uploaded: {created} new, {renamed} renamed, '
                                  f'{verified} confirmed as correct. Junaid customers were not touched.')
        return redirect('alabama:customer_master_upload')
    except Exception as e:  # noqa: BLE001 - show the problem to the user, nothing was saved (atomic)
        ctx['error'] = f'Could not read the file: {e}'
        return render(request, 'alabama/customer_master_upload.html', ctx)

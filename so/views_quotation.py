from django.views.decorators.csrf import csrf_exempt
from django.db import transaction
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from alabama.permissions import is_alabama_admin
from .models import Quotation, QuotationItem, Customer, Salesman, Items, CustomerPrice
from .models import Quotation, QuotationItem, CustomerPrice, Customer, Items, Salesman, QuotationLog
from .utils import get_client_ip, label_network
from .item_status import active_items, firms_with_existing, limit_to_user_brands
from .catalog_ref import line_kwargs, own_catalog_enabled, resolve_items, use_alabama_catalog
from django.db.models import Q
from .utils import parse_device_info
from urllib.parse import quote
from .salesman_mapping import (
    expand_quotation_salesman_picks,
    get_quotation_salesman_canonical_choices_sorted,
    normalize_quotation_salesman_picks_to_canonicals,
)


def _is_manager_account(user):
    return bool(
        user
        and user.is_authenticated
        and (getattr(user, "username", None) or "").strip().lower() == "manager"
    )


# Optional header details for the quotation PDF (see the Quotation model). Each is a form input of the same name.
QUOTATION_HEADER_FIELDS = (
    'customer_contact_person', 'customer_contact_number', 'customer_address', 'customer_trn', 'customer_email',
    'customer_ref', 'project_reference', 'validity', 'delivery_availability', 'payment_terms_details',
)


# Payment terms the quotation forms offer as tick boxes; the ticked ones are saved comma-separated in this order.
PAYMENT_TERMS_CHOICES = ('LC', 'PDC', 'ADVANCE')


def _can_decide_discount(user, quotation):
    """Manager for any quotation; an Alabama admin for Alabama-division quotations only."""
    return _is_manager_account(user) or (quotation.division == 'ALABAMA' and is_alabama_admin(user))


def _quotation_header_values(post):
    """{field: stripped text or None} for the optional PDF header inputs actually present in the submitted form."""
    values = {f: ((post.get(f) or '').strip()[:1000 if f in ('customer_address', 'payment_terms_details') else 255] or None)
              for f in QUOTATION_HEADER_FIELDS if f in post}
    if 'payment_terms_form' in post:   # the tick boxes were on the form (nothing ticked = none chosen)
        ticked = set(post.getlist('payment_terms'))
        values['payment_terms'] = ', '.join(c for c in PAYMENT_TERMS_CHOICES if c in ticked) or None
    return values


from django.contrib.auth.decorators import login_required as _login_required


@_login_required
def quotation_customer_details(request):
    """JSON of what the PDF would print for a customer (quote-builder list, then SAP data) -- shown as placeholders
    in the quotation form's optional detail inputs."""
    from django.http import JsonResponse
    from .quotation_customer_details import customer_details, is_walkin_customer
    customer = Customer.objects.filter(pk=request.GET.get('customer_id') or 0).first()
    if not customer:
        return JsonResponse({})
    # 'is_walkin' tells the create form that a display name is mandatory for this customer
    return JsonResponse({**customer_details(customer), 'is_walkin': is_walkin_customer(customer)})


def _is_company_chooser(user):
    """so / manager admins work for both companies and pick the company on the create-quotation form."""
    role = getattr(user, 'role', None)
    return bool(
        user and user.is_authenticated and role is not None
        and getattr(role, 'role', None) == 'Admin'
        and (user.username or '').strip().lower() in ('so', 'manager')
    )


def _quotation_creation_division(request, requested=None):
    """
    Division ('ALABAMA' | 'JUNAID') a new quotation is created under.
      * username containing 'alabama'            -> ALABAMA (unchanged rule, takes priority)
      * so / manager admins                       -> the company they picked ('requested'), default JUNAID
      * other Admin whose role company is Alabama -> ALABAMA
      * everyone else                             -> JUNAID (unchanged)
    'requested' is only trusted for so / manager; for anyone else it is ignored.
    """
    user = request.user
    if not user.is_authenticated:
        return 'JUNAID'
    if 'alabama' in (user.username or '').lower():
        return 'ALABAMA'
    if _is_company_chooser(user):
        picked = (requested or '').strip().upper()
        return picked if picked in ('ALABAMA', 'JUNAID') else 'JUNAID'
    role = getattr(user, 'role', None)
    if role is not None and getattr(role, 'role', None) == 'Admin' and getattr(role, 'company', 'Junaid') == 'Alabama':
        return 'ALABAMA'
    return 'JUNAID'


def _alabama_quotable_brands():
    """Brand names offered on a new Alabama quotation: the brands (from the Alabama brand list) of the active items."""
    from alabama.item_sync import quotable_items
    return list(quotable_items().exclude(item_firm='').values_list('item_firm', flat=True).distinct().order_by('item_firm'))


def _alabama_list_mode(request):
    """True when the quotations list should speak Alabama's brands: the own-catalog switch is on and the list is the
    Alabama one (locked to ALABAMA, or an Alabama user with no explicit lock). Junaid / so / manager lists: False."""
    if not own_catalog_enabled():
        return False
    lock = _inapp_quotation_division_lock(request)
    if lock is not None:
        return lock == 'ALABAMA'
    return _quotation_creation_division(request) == 'ALABAMA'


def _alabama_list_firm_choices():
    """Firm dropdown for the Alabama quotations list (read-only): the brands offered on new Alabama quotations, plus
    the brands already on existing Alabama quotations. An old line (Junaid item) is shown under its Alabama brand when
    the item code is in the Alabama catalog, else under its own name. Duplicates are merged by normalized name."""
    from alabama.item_sync import norm_brand
    from alabama.models import AlabamaItem
    shown = {}

    def add(name):
        name = (name or '').strip()
        key = norm_brand(name)
        if key and key not in shown:
            shown[key] = name

    for b in _alabama_quotable_brands():
        add(b)
    lines = QuotationItem.objects.filter(quotation__division='ALABAMA')
    for b in lines.exclude(alabama_item__isnull=True).values_list('alabama_item__item_firm', flat=True).distinct():
        add(b)
    old = list(lines.filter(alabama_item__isnull=True, item__isnull=False)
               .values_list('item__item_code', 'item__item_firm').distinct())
    code_brand = dict(AlabamaItem.objects.filter(item_code__in=[c for c, _ in old]).values_list('item_code', 'item_firm'))
    for code, firm in old:
        add(code_brand.get(code) or firm)
    return sorted(shown.values(), key=str.lower)


def _alabama_firm_extra_q(brand):
    """Extra OR-condition for picking `brand` on the Alabama list, so old quotations are still found: lines whose Junaid
    item has the same brand under a different spelling (VERA INDIA / VERA-INDIA), or whose item code belongs to that
    brand in the Alabama catalog (ATLAS - HP FITTINGS / ATLAS-MPI)."""
    from alabama.item_sync import norm_brand
    from alabama.models import AlabamaItem
    key = norm_brand(brand)
    if not key:
        return Q(pk__in=[])
    ala_firms = [f for f in AlabamaItem.objects.values_list('item_firm', flat=True).distinct() if norm_brand(f) == key]
    legacy_firms = [f for f in Items.objects.values_list('item_firm', flat=True).distinct() if f and norm_brand(f) == key]
    q = Q(items__alabama_item__item_firm__in=ala_firms) | Q(items__item__item_firm__in=legacy_firms)
    if ala_firms:
        codes = list(AlabamaItem.objects.filter(item_firm__in=ala_firms).values_list('item_code', flat=True))
        q |= Q(items__item__item_code__in=codes)
    return q


@csrf_exempt
@transaction.atomic
def create_quotation(request):
    if request.method == 'POST':
        try:
            # -------------------------
            # 0. Division & Remarks Setup
            # -------------------------
            division = _quotation_creation_division(request, request.POST.get('division'))

            remarks = request.POST.get('remarks', '').strip()
            license_name = request.POST.get('license_name', 'JUNAID_MAIN').strip()

            # -------------------------
            # 0b. Discount (percentage OR fixed amount — mutually exclusive)
            # -------------------------
            discount_type = (request.POST.get('discount_type') or '').strip().upper()
            discount_value_raw = (request.POST.get('discount_value') or '').strip()

            if discount_type not in ('PERCENT', 'AMOUNT'):
                discount_type = None
                discount_value = 0.0
            else:
                try:
                    discount_value = float(discount_value_raw) if discount_value_raw else 0.0
                except ValueError:
                    messages.error(request, 'Invalid discount value.')
                    return redirect('create_quotation')

                if discount_value < 0:
                    messages.error(request, 'Discount value cannot be negative.')
                    return redirect('create_quotation')
                if discount_type == 'PERCENT' and discount_value > 100:
                    messages.error(request, 'Discount percentage cannot exceed 100%.')
                    return redirect('create_quotation')
                if discount_value == 0:
                    # Nothing actually applied — treat as no discount.
                    discount_type = None

            # -------------------------
            # 1. Customer handling
            # -------------------------
            customer_id = request.POST.get('customer')
            customer_display_name = request.POST.get('new_customer_name', '').strip()  # Used as display name for CASH customers

            if not customer_id:
                messages.error(request, 'Please select a customer.')
                return redirect('create_quotation')

            # Get salesman FIRST (required)
            salesman_id = request.POST.get('salesman')
            if not salesman_id:
                messages.error(request, 'Salesman is required.')
                return redirect('create_quotation')
                
            # Customer contact number and email are mandatory on every NEW quotation. The form's `required`
            # attributes stop the submit in the browser (nothing typed is lost); this is only the backstop.
            # A generic walk-in/CASH customer also needs the display name (who the buyer really is).
            from .quotation_customer_details import is_walkin_customer
            if is_walkin_customer(Customer.objects.filter(pk=customer_id).first()) and not customer_display_name:
                messages.error(request, 'Customer display name is required for a CASH / walk-in customer.')
                return redirect('create_quotation')
            if not (request.POST.get('customer_contact_number') or '').strip():
                messages.error(request, 'Customer contact number is required.')
                return redirect('create_quotation')
            # ...unless the user ticked "Email not available now, I'll enter it later" (then it can be left empty).
            if not (request.POST.get('customer_email') or '').strip() and request.POST.get('customer_email_later') != 'on':
                messages.error(request, "Customer email is required. If you don't have it yet, turn on \"Email not available now, I'll enter it later\".")
                return redirect('create_quotation')
            # What was typed must also look real (no names or random text in the phone box, no placeholder emails / names).
            from .quotation_input_checks import validate_contact_number, validate_customer_email, validate_display_name
            input_error = (validate_contact_number(request.POST.get('customer_contact_number'))
                           or validate_customer_email(request.POST.get('customer_email'))
                           or (validate_display_name(customer_display_name) if is_walkin_customer(Customer.objects.filter(pk=customer_id).first()) else ''))
            if input_error:
                messages.error(request, input_error)
                return redirect('create_quotation')

            salesman = get_object_or_404(Salesman, id=salesman_id)
            customer = get_object_or_404(Customer, id=customer_id)

            # Alabama only: print the name Alabama uses for this customer code when the shared customer row still
            # carries Junaid's name (stored as the quotation's display name, like a walk-in name). Junaid is untouched.
            if division == 'ALABAMA' and not customer_display_name and not is_walkin_customer(customer):
                try:
                    from alabama.customer_sync import alabama_print_name
                    customer_display_name = alabama_print_name(customer) or customer_display_name
                except Exception:   # never block creating a quotation over a name lookup
                    pass

            # -------------------------
            # 2. Items validation
            # -------------------------
            item_ids = request.POST.getlist('item')
            quantities = request.POST.getlist('quantity')
            prices = request.POST.getlist('price')
            units = request.POST.getlist('unit')

            # Check if we have items
            if not item_ids:
                messages.error(request, 'Please add at least one item.')
                return redirect('create_quotation')

            if len(item_ids) != len(quantities) or len(item_ids) != len(prices) or len(item_ids) != len(units):
                messages.error(request, 'Invalid form data. Please try again.')
                return redirect('create_quotation')

            # -------------------------
            # 3. Create Quotation Object
            # -------------------------
            quotation = Quotation.objects.create(
                customer=customer,
                salesman=salesman,
                division=division,
                remarks=remarks,
                license_name=license_name,
                customer_display_name=customer_display_name if customer_display_name else None,
                **_quotation_header_values(request.POST),
                discount_type=discount_type,
                discount_value=discount_value,
                discount_approval_status='PENDING' if discount_type else 'NOT_REQUIRED',
            )

            # If this quotation was confirmed from an email-tracking agent
            # draft, link it back so the draft shows as confirmed there too.
            source_draft_id = request.POST.get('source_email_draft_id', '').strip()
            if source_draft_id:
                from emailagent.models import QuotationDraft
                QuotationDraft.objects.filter(id=source_draft_id).update(
                    status=QuotationDraft.STATUS_CONFIRMED, quotation=quotation,
                )

            # -------------------------
            # 4. Logging Logic
            # -------------------------
            ip = get_client_ip(request)
            network_label = label_network(ip)
            ua_string = request.META.get('HTTP_USER_AGENT', '')[:500]
            device_type, device_os, device_browser = parse_device_info(ua_string)

            try:
                lat = request.POST.get("location_lat")
                lng = request.POST.get("location_lng")
                lat_val = float(lat) if lat not in (None, "",) else None
                lng_val = float(lng) if lng not in (None, "",) else None
            except ValueError:
                lat_val = None
                lng_val = None

            QuotationLog.objects.create(
                quotation=quotation,
                user=request.user if request.user.is_authenticated else None,
                ip_address=ip,
                user_agent=ua_string,
                device_type=device_type,
                device_os=device_os,
                device_browser=device_browser,
                location_lat=lat_val,
                location_lng=lng_val,
                network_label=network_label,
                device=getattr(request, 'device_obj', None), 
                action="created",
            )

            # -------------------------
            # 5. Process Items
            # -------------------------
            # Batch-fetch all items to avoid N+1 queries. A bare id is a Junaid item (as always); 'a:<id>' is an
            # Alabama item -- accepted only for an Alabama quotation while the Alabama catalog is switched on.
            items_map = resolve_items(item_ids)
            alabama_allowed = division == 'ALABAMA'

            quotation_items = []
            customer_price_updates = []
            total_amount = 0

            for i, (item_id, qty, price_input, unit) in enumerate(zip(item_ids, quantities, prices, units)):
                try:
                    entry = items_map.get(item_id)
                    if entry is None:
                        raise Items.DoesNotExist(f"Item {item_id} not found")
                    kind, item = entry
                    if kind == 'alabama' and not alabama_allowed:
                        raise Items.DoesNotExist(f"Item {item_id} is not available for this quotation")
                    quantity_val = int(qty)
                    unit_val = unit if unit in ['pcs', 'ctn','roll'] else 'pcs'

                    # The submitted price if the user typed/kept one, else the
                    # catalog price. A CustomerPrice override is deliberately
                    # NOT used as a fallback here: the price box is prefilled
                    # with default_price (= item_price) by create_quotation.html
                    # and the customer's previous price is only shown beside it
                    # as a reference, so falling back to the override when the
                    # box arrived empty (failed price lookup, or cleared by
                    # hand) silently quoted a different number than the screen
                    # had shown. Storing CustomerPrice is unchanged -- see the
                    # update_or_create below.
                    price_val = float(price_input) if price_input else float(item.item_price)

                    if quantity_val <= 0:
                        messages.error(request, f'Quantity must be positive for item {i+1}.')
                        return redirect('create_quotation')
                    if price_val < 0:
                        messages.error(request, f'Price cannot be negative for item {i+1}.')
                        return redirect('create_quotation')

                    line_total = quantity_val * price_val
                    total_amount += line_total

                    quotation_items.append(QuotationItem(
                        quotation=quotation,
                        **line_kwargs(kind, item),
                        quantity=quantity_val,
                        price=price_val,
                        unit=unit_val,
                        line_total=line_total
                    ))

                    # CustomerPrice update if new price entered
                    if price_input:
                        customer_price_updates.append((customer, kind, item, price_val))

                except (ValueError, Items.DoesNotExist) as e:
                    messages.error(request, f'Invalid data for item {i+1}: {str(e)}')
                    return redirect('create_quotation')

            # Resolve discount against the subtotal (percentage OR fixed amount)
            if discount_type == 'PERCENT':
                discount_amount = total_amount * (discount_value / 100)
            elif discount_type == 'AMOUNT':
                if discount_value > total_amount:
                    messages.error(request, 'Discount amount cannot exceed the quotation subtotal.')
                    return redirect('create_quotation')
                discount_amount = discount_value
            else:
                discount_amount = 0.0

            # Bulk insert quotation items
            QuotationItem.objects.bulk_create(quotation_items)

            # Update CustomerPrice
            for c, kind, it, pr in customer_price_updates:
                CustomerPrice.objects.update_or_create(
                    customer=c,
                    **line_kwargs(kind, it),
                    defaults={'custom_price': pr}
                )

            # Save totals
            quotation.total_amount = total_amount
            quotation.discount_amount = discount_amount
            quotation.grand_total = total_amount - discount_amount # Add Tax logic here if needed
            quotation.save()

            if discount_type:
                messages.success(request, f'Quotation {quotation.quotation_number} created successfully! Discount applied — awaiting manager approval.')
            else:
                messages.success(request, f'Quotation {quotation.quotation_number} created successfully!')
            return redirect('view_quotations')

        except Exception as e:
            messages.error(request, f'An error occurred: {str(e)}')
            return redirect('create_quotation')

    else:
       # GET request → render empty form
        customers = Customer.objects.all().order_by('customer_name')
        
        # ---------------------------------------------------------------------
        # START: Salesman Filtering Logic
        # ---------------------------------------------------------------------
        salesmen = Salesman.objects.all()

        # Salesman-role users only see their own mapped salesman name(s) (SALES_USER_MAP).
        if (
            request.user.is_authenticated
            and hasattr(request.user, 'role')
            and request.user.role.role == 'Salesman'
        ):
            from .views import SALES_USER_MAP
            current_username = (request.user.username or '').strip().lower()
            allowed_names = SALES_USER_MAP.get(current_username)
            if allowed_names:
                salesmen = salesmen.filter(salesman_name__in=allowed_names)
            else:
                salesmen = salesmen.none()
        # ---------------------------------------------------------------------
        # END: Salesman Filtering Logic
        # ---------------------------------------------------------------------
        # inactive items (no longer listed by the stock app) are not offered for a new quotation
        show_company_select = _is_company_chooser(request.user)
        default_division = _quotation_creation_division(request, request.GET.get('division'))
        # New Alabama quotations use the Alabama item master (only while the Alabama catalog is switched on).
        catalog_division = 'ALABAMA' if (own_catalog_enabled() and default_division == 'ALABAMA') else ''
        if catalog_division:
            firms = _alabama_quotable_brands()
        else:
            firms = limit_to_user_brands(active_items(Items.objects.all()), request.user).values_list('item_firm', flat=True).distinct().order_by('item_firm')
        # so/manager see the company dropdown (and the license block, toggled by JS); everyone else is fixed.
        is_alabama_user = (default_division == 'ALABAMA') and not show_company_select
        return render(request, 'so/quotations/create_quotation.html', {
            'customers': customers,
            'salesmen': salesmen,
            'firms': firms,
            'is_alabama_user': is_alabama_user,
            'show_company_select': show_company_select,
            'default_division': default_division,
            'catalog_division': catalog_division,
            'customer_division': 'ALABAMA' if default_division == 'ALABAMA' else '',
            'own_catalog_enabled': own_catalog_enabled(),
        })

from django.shortcuts import render
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from .models import Quotation, Salesman
from django.db.models import Q
from django.template.loader import render_to_string
from django.http import JsonResponse
from django.views.decorators.http import require_GET
from django.contrib.auth.decorators import login_required


def _inapp_quotation_scope_for_calendar(request):
    """Same visibility as the quotations list, without search/date/status/division filters."""
    qs = Quotation.objects.all()
    if hasattr(request.user, 'role') and request.user.role.role == 'Admin':
        if request.user.username.lower() in ['so', 'manager']:
            pass
        elif getattr(request.user.role, 'company', 'Junaid') == 'Alabama':
            qs = qs.filter(division='ALABAMA')
        else:
            qs = qs.filter(division='JUNAID')
    elif request.user.is_authenticated and hasattr(request.user, 'role') and request.user.role.role == 'Salesman':
        from .views import SALES_USER_MAP
        current_username = (request.user.username or "").strip().lower()
        allowed_names = SALES_USER_MAP.get(current_username)
        if allowed_names:
            qs = qs.filter(salesman__salesman_name__in=allowed_names)
        else:
            qs = qs.none()
    return qs


def _combined_quotation_sap_effective_division(request):
    """
    Same rules as in-app admin company + division dropdown: returns
    ('ALABAMA'|'JUNAID'|None, impossible: bool). None = no extra SAP division filter.
    """
    admin_div = None
    if hasattr(request.user, 'role') and request.user.role.role == 'Admin':
        uname = (request.user.username or '').strip().lower()
        if uname in ('so', 'manager'):
            admin_div = None
        elif getattr(request.user.role, 'company', 'Junaid') == 'Alabama':
            admin_div = 'ALABAMA'
        else:
            admin_div = 'JUNAID'

    sel = (request.GET.get('division') or 'All').strip()
    if sel in ('', 'All'):
        chosen = None
    else:
        chosen = sel.upper()
        if chosen not in ('ALABAMA', 'JUNAID'):
            chosen = None

    if admin_div:
        if chosen:
            if chosen != admin_div:
                return None, True
            return chosen, False
        return admin_div, False
    if chosen:
        return chosen, False
    return None, False


def _sap_quotation_alabama_hints_q():
    """Heuristic match for SAP rows tied to Alabama (no division field on SAP header)."""
    return (
        Q(salesman_name__icontains='ALABAMA')
        | Q(customer_name__icontains='Alabama')
        | Q(bill_to__icontains='Alabama')
    )


def _quotation_salesman_pick_list(request):
    """Names from multiselect GET (repeated salesman_filter). Empty list = no salesman filter."""
    out = []
    for s in request.GET.getlist('salesman_filter'):
        t = (s or '').strip()
        if t and t != 'All':
            out.append(t)
    return out


def inapp_quotations_filtered_qs(request):
    """
    Quotations queryset matching view_quotations / view_quotations_ajax filters (GET params).
    Ordered by -created_at. Uses select_related for list/export efficiency.
    """
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    salesmen_pick = _quotation_salesman_pick_list(request)
    status = request.GET.get('status', 'All')
    division = request.GET.get('division', 'All')
    q = (request.GET.get('q') or '').strip()

    quotations = Quotation.objects.all().select_related('customer', 'alabama_customer', 'salesman', 'quotation_draft', 'additional_quotation_draft')

    if status and status != 'All':
        quotations = quotations.filter(status=status)

    if hasattr(request.user, 'role') and request.user.role.role == 'Admin':
        if request.user.username.lower() in ['so', 'manager']:
            pass
        elif getattr(request.user.role, 'company', 'Junaid') == 'Alabama':
            quotations = quotations.filter(division='ALABAMA')
        else:
            quotations = quotations.filter(division='JUNAID')

    if request.user.is_authenticated and hasattr(request.user, 'role') and request.user.role.role == 'Salesman':
        from .views import SALES_USER_MAP
        current_username = (request.user.username or "").strip().lower()
        allowed_names = SALES_USER_MAP.get(current_username)
        if allowed_names:
            quotations = quotations.filter(salesman__salesman_name__in=allowed_names)
        else:
            quotations = quotations.none()
    elif salesmen_pick:
        sm_q = Q()
        for name in expand_quotation_salesman_picks(salesmen_pick):
            sm_q |= Q(salesman__salesman_name__iexact=name)
        quotations = quotations.filter(sm_q)

    if start_date:
        quotations = quotations.filter(quotation_date__gte=start_date)
    if end_date:
        quotations = quotations.filter(quotation_date__lte=end_date)

    if division and division != 'All':
        div = (division or '').strip().upper()
        if div in ('ALABAMA', 'JUNAID'):
            quotations = quotations.filter(division=div)

    if q:
        quotations = quotations.filter(
            Q(quotation_number__icontains=q)
            | Q(customer__customer_name__icontains=q)
            | Q(customer__customer_code__icontains=q)
            | Q(salesman__salesman_name__icontains=q)
            | Q(remarks__icontains=q)
            | Q(customer_display_name__icontains=q)
        )

    customer_filter = (request.GET.get('customer') or '').strip()
    if customer_filter:
        quotations = quotations.filter(
            Q(customer__customer_name__icontains=customer_filter)
            | Q(customer__customer_code__icontains=customer_filter)
            | Q(customer_display_name__icontains=customer_filter)
        )

    source = (request.GET.get('source') or 'All').strip()
    if source == 'agent':
        # quotation_draft is the reverse OneToOne from emailagent.QuotationDraft
        # -- only ever set on a Quotation the email agent itself created (see
        # QuotationDraft.quotation in emailagent/models.py); a manually-built
        # quotation never has one. Same signal the "Agent" badge already uses
        # in _quotations_results.html. additional_quotation_draft is the same
        # idea for a sibling quotation from a multi-attachment enquiry (see
        # AdditionalQuotationDraft) -- also agent-made, just not the email's
        # single "primary" draft.
        quotations = quotations.filter(Q(quotation_draft__isnull=False) | Q(additional_quotation_draft__isnull=False)).distinct()
    elif source == 'manual':
        quotations = quotations.filter(quotation_draft__isnull=True, additional_quotation_draft__isnull=True)

    firm_filter_list = [f.strip() for f in request.GET.getlist('firm') if f.strip()]
    if firm_filter_list:
        alabama_mode = _alabama_list_mode(request)
        q_firm = Q()
        for f in firm_filter_list:
            q_firm |= (
                Q(items__item__item_firm__icontains=f)
                | Q(items__item__item_description__icontains=f)
                | Q(items__alabama_item__item_firm__icontains=f)
                | Q(items__alabama_item__item_description__icontains=f)
            )
            if alabama_mode:
                q_firm |= _alabama_firm_extra_q(f)
        quotations = quotations.filter(q_firm).distinct()

    from django.db.models import Count
    return quotations.annotate(items_count=Count('items', distinct=True)).order_by('-created_at')


# Total Amount bands for the combined list (same choices as /sapquotations/). value -> (min inclusive, max exclusive)
COMBINED_TOTAL_BANDS = {
    '0-5000': (0, 5001),
    '5001-10000': (5001, 10001),
    '10001-25000': (10001, 25001),
    '25001-50000': (25001, 50001),
    '50001-100000': (50001, 100001),
    '100000+': (100001, None),
}


def _apply_combined_total_filter(qs, request, field):
    """Narrow a queryset to the selected Total Amount band (GET ``total``). Unknown/blank = no filter."""
    band = COMBINED_TOTAL_BANDS.get((request.GET.get('total') or '').strip())
    if not band:
        return qs
    low, high = band
    qs = qs.filter(**{field + '__gte': low})
    if high is not None:
        qs = qs.filter(**{field + '__lt': high})
    return qs


def sap_quotations_filtered_qs_combined(request):
    """
    SAP quotations with salesman_scope_q and GET filters aligned with the combined list:
    dates, search, salesman (iexact), division/admin company (heuristic), app-style status.
    """
    from .models import SAPQuotation
    from .views import salesman_scope_q

    eff_div, div_impossible = _combined_quotation_sap_effective_division(request)
    if div_impossible:
        return SAPQuotation.objects.none()

    qs = SAPQuotation.objects.filter(salesman_scope_q(request.user))
    start_date = request.GET.get('start_date', '').strip()
    end_date = request.GET.get('end_date', '').strip()
    salesmen_pick = _quotation_salesman_pick_list(request)
    status = (request.GET.get('status') or 'All').strip()
    q = (request.GET.get('q') or '').strip()

    if eff_div == 'ALABAMA':
        qs = qs.filter(_sap_quotation_alabama_hints_q())
    elif eff_div == 'JUNAID':
        qs = qs.exclude(_sap_quotation_alabama_hints_q())

    if request.user.is_authenticated and hasattr(request.user, 'role') and request.user.role.role == 'Salesman':
        pass
    elif salesmen_pick:
        sm_q = Q()
        for name in expand_quotation_salesman_picks(salesmen_pick):
            sm_q |= Q(salesman_name__iexact=name)
        qs = qs.filter(sm_q)

    if status and status != 'All':
        if status == 'Open':
            qs = qs.filter(status__in=['O', 'OPEN', 'Open', 'open'])
        elif status == 'Closed':
            qs = qs.filter(status__in=['C', 'CLOSED', 'Closed', 'closed'])
        else:
            # App-only workflow statuses (Approved / Pending / On Hold) have no SAP equivalent.
            qs = qs.none()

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
                Q(customer_code__icontains=q) |
                Q(customer_name__icontains=q) |
                Q(salesman_name__icontains=q)
            )
    customer_filter = (request.GET.get('customer') or '').strip()
    if customer_filter:
        qs = qs.filter(
            Q(customer_name__icontains=customer_filter)
            | Q(customer_code__icontains=customer_filter)
        )
    return _apply_combined_total_filter(qs, request, 'document_total')


def _style_inapp_quotation_excel_worksheet(worksheet):
    """Header styling, autosized columns (with sensible mins/maxes), freeze header row."""
    from openpyxl.styles import Font, PatternFill, Alignment

    header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    body_align_wrap = Alignment(vertical="center", wrap_text=True)
    for cell in worksheet[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    for column in worksheet.columns:
        col_letter = column[0].column_letter
        header_title = str(column[0].value or "")
        max_length = len(header_title)
        for cell in column:
            if cell.row == 1:
                continue
            try:
                if cell.value is not None:
                    max_length = max(max_length, len(str(cell.value)))
            except Exception:
                pass
            if header_title in ('Price', 'Total Value', 'Quantity'):
                cell.alignment = Alignment(vertical="center", horizontal="right")
            else:
                cell.alignment = body_align_wrap
        if header_title == 'Source':
            adjusted_width = max(max_length + 2, 11)
        elif header_title in ('Customer Name', 'Item Name'):
            adjusted_width = min(max(max_length + 4, 28), 55)
        elif header_title in ('Price', 'Total Value'):
            adjusted_width = min(max(max_length + 4, 16), 22)
        elif header_title == 'Quantity':
            adjusted_width = min(max(max_length + 3, 14), 18)
        elif header_title == 'Date':
            adjusted_width = max(max_length + 2, 14)
        else:
            adjusted_width = min(max(max_length + 3, 16), 48)
        worksheet.column_dimensions[col_letter].width = adjusted_width

    worksheet.row_dimensions[1].height = 24
    worksheet.freeze_panes = "A2"


def _inapp_quotation_division_lock(request):
    """
    Which single division (if any) the in-app quotations list/calendar should be locked to.
    An explicit ?division=ALABAMA|JUNAID GET param (used by links from the Alabama/Junaid
    sections) takes priority; otherwise falls back to a non-so/manager admin's own company.
    Returns 'ALABAMA', 'JUNAID', or None (both divisions visible — the so/manager default).
    """
    sel = (request.GET.get('division') or '').strip().upper()
    if sel in ('ALABAMA', 'JUNAID'):
        return sel
    if hasattr(request.user, 'role') and request.user.role.role == 'Admin':
        uname = (request.user.username or '').strip().lower()
        if uname in ('so', 'manager'):
            return None
        return 'ALABAMA' if getattr(request.user.role, 'company', 'Junaid') == 'Alabama' else 'JUNAID'
    return None


def view_quotations(request):
    import calendar
    from datetime import date as date_cls
    from django.db.models import Sum, Count, FloatField, Value
    from django.db.models.functions import Coalesce
    from django.http import HttpResponse, HttpResponseForbidden

    show_inapp_calendar = (
        request.user.is_authenticated
        and hasattr(request.user, 'role')
        and getattr(request.user.role, 'role', None) == 'Admin'
    )
    division_lock = _inapp_quotation_division_lock(request)

    if request.GET.get('ajax') == 'inapp_quotation_calendar' and request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        if not show_inapp_calendar:
            return HttpResponseForbidden('Forbidden')

    if show_inapp_calendar:
        today = date_cls.today()
        current_year = today.year
        current_month = today.month
        qcal_year_raw = request.GET.get('qcal_year', '').strip()
        calendar_year_min = 2020
        calendar_year_max = current_year + 1
        calendar_years = list(range(calendar_year_min, calendar_year_max + 1))
        try:
            qcal_year = int(qcal_year_raw) if qcal_year_raw else current_year
        except (ValueError, TypeError):
            qcal_year = current_year
        if qcal_year not in calendar_years:
            qcal_year = current_year

        qcal_months = []
        for raw in request.GET.getlist('qcal_month'):
            try:
                m = int(str(raw).strip())
                if 1 <= m <= 12:
                    qcal_months.append(m)
            except (ValueError, TypeError):
                continue
        qcal_months = sorted(set(qcal_months))
        if not qcal_months:
            qcal_months = [current_month]
        qcal_month = qcal_months[0]

        month_names_short = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
        calendar_months = [(i, month_names_short[i - 1]) for i in range(1, 13)]
        calendar_display = date_cls(qcal_year, qcal_months[0], 1)
        if len(qcal_months) == 1:
            calendar_period_label = calendar_display.strftime('%B %Y')
        else:
            calendar_period_label = ', '.join(calendar.month_name[m] for m in qcal_months) + ' ' + str(qcal_year)

        scope_qs = _inapp_quotation_scope_for_calendar(request)

        def _agg_division(qs, div):
            r = qs.filter(division=div).aggregate(
                total=Coalesce(Sum('grand_total'), Value(0.0, output_field=FloatField())),
                cnt=Count('id'),
            )
            return float(r['total'] or 0), r['cnt'] or 0

        inapp_month_days = []
        for grid_month in qcal_months:
            _, last_day_in_month = calendar.monthrange(qcal_year, grid_month)
            is_calendar_current_month = qcal_year == current_year and grid_month == current_month
            last_calendar_day = min(today.day, last_day_in_month) if is_calendar_current_month else last_day_in_month

            for day_num in range(1, last_calendar_day + 1):
                day_date = date_cls(qcal_year, grid_month, day_num)
                day_qs = scope_qs.filter(quotation_date=day_date)
                if division_lock == 'ALABAMA':
                    j_total, j_cnt = 0.0, 0
                    a_total, a_cnt = _agg_division(day_qs, 'ALABAMA')
                elif division_lock == 'JUNAID':
                    j_total, j_cnt = _agg_division(day_qs, 'JUNAID')
                    a_total, a_cnt = 0.0, 0
                else:
                    j_total, j_cnt = _agg_division(day_qs, 'JUNAID')
                    a_total, a_cnt = _agg_division(day_qs, 'ALABAMA')
                inapp_month_days.append({
                    'date': day_date,
                    'formatted_date': f"{month_names_short[grid_month - 1]} {day_num}",
                    'junaid_total': j_total,
                    'junaid_count': j_cnt,
                    'alabama_total': a_total,
                    'alabama_count': a_cnt,
                    'has_quotations': (j_cnt + a_cnt) > 0,
                })

        junaid_month_total = sum(d['junaid_total'] for d in inapp_month_days)
        junaid_month_count = sum(d['junaid_count'] for d in inapp_month_days)
        alabama_month_total = sum(d['alabama_total'] for d in inapp_month_days)
        alabama_month_count = sum(d['alabama_count'] for d in inapp_month_days)

        if request.GET.get('ajax') == 'inapp_quotation_calendar' and request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            html = render_to_string(
                'so/quotations/_inapp_quotation_calendar_body.html',
                {
                    'month_days': inapp_month_days,
                    'today': today,
                    'qcal_months': qcal_months,
                    'division_lock': division_lock,
                    'junaid_month_total': junaid_month_total,
                    'junaid_month_count': junaid_month_count,
                    'alabama_month_total': alabama_month_total,
                    'alabama_month_count': alabama_month_count,
                },
                request=request,
            )
            return HttpResponse(html, content_type='text/html')

    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    page = request.GET.get('page', 1)
    status = request.GET.get('status', 'All')  # Default to 'All'
    division = request.GET.get('division', 'All')
    source = request.GET.get('source', 'All')
    q = (request.GET.get('q') or '').strip()

    quotations = inapp_quotations_filtered_qs(request)

    # Get all unique salesmen for the filter dropdown
    all_salesmen = Salesman.objects.all().order_by('salesman_name')

    # Pagination - 12 items per page (3x4 grid)
    paginator = Paginator(quotations, 12)

    try:
        quotations_page = paginator.page(page)
    except PageNotAnInteger:
        quotations_page = paginator.page(1)
    except EmptyPage:
        quotations_page = paginator.page(paginator.num_pages)

    from .quotation_creator import attach_creator_names
    quotations_page.object_list = attach_creator_names(quotations_page.object_list)   # sets .creator_name (display only)

    # Build query string for pagination links
    query_params = []
    if status and status != 'All':
        query_params.append(f"status={status}")
    if start_date:
        query_params.append(f"start_date={start_date}")
    if end_date:
        query_params.append(f"end_date={end_date}")
    for sm in _quotation_salesman_pick_list(request):
        query_params.append('salesman_filter=' + quote(sm))
    if division and division != 'All':
        query_params.append(f"division={division}")
    if source and source != 'All':
        query_params.append(f"source={source}")
    if q:
        query_params.append(f"q={q}")
    for f in request.GET.getlist('firm'):
        if (f or '').strip():
            query_params.append('firm=' + quote(f.strip()))
    if (request.GET.get('customer') or '').strip():
        query_params.append('customer=' + quote(request.GET.get('customer').strip()))
    query_string = "&".join(query_params)

    if _alabama_list_mode(request):
        firm_choices = _alabama_list_firm_choices()
    else:
        firm_raw = (
            Items.objects.exclude(item_firm__isnull=True)
            .exclude(item_firm='')
            .values_list('item_firm', flat=True)
            .distinct()
        )
        firm_choices = sorted(
            {str(x).strip() for x in firm_raw if x and str(x).strip()},
            key=str.lower,
        )
    firm_selected = [f.strip() for f in request.GET.getlist('firm') if f.strip()]

    # Customer dropdown suggestions: customers on quotations visible to this user
    # (same role/division/salesman scoping, but ignoring the current list filters).
    customer_choices = []
    try:
        import copy
        from django.http import QueryDict
        scope_request = copy.copy(request)
        scope_request.GET = QueryDict('')
        names = set()
        for n, dn in inapp_quotations_filtered_qs(scope_request).order_by().values_list(
            'customer__customer_name', 'customer_display_name'
        ):
            n = (n or dn or '').strip()
            if n:
                names.add(n)
        customer_choices = sorted(names, key=str.lower)
    except Exception:
        customer_choices = []
    customer_selected = (request.GET.get('customer') or '').strip()

    context = {
        'customer_choices': customer_choices,
        'customer_selected': customer_selected,
        'quotations': quotations_page,
        'all_salesmen': all_salesmen,
        'selected_salesman': request.GET.get('salesman_filter'),
        'current_status': status,
        'start_date': start_date,
        'end_date': end_date,
        'selected_division': division_lock or (division or 'All'),
        'division_lock': division_lock,
        'current_source': source or 'All',
        'search_query': q,
        'query_string': query_string,
        'show_inapp_calendar': show_inapp_calendar,
        'firm_choices': firm_choices,
        'firm_selected': firm_selected,
    }
    if show_inapp_calendar:
        context.update({
            'qcal_year': qcal_year,
            'qcal_month': qcal_month,
            'qcal_months': qcal_months,
            'calendar_years': calendar_years,
            'calendar_months': calendar_months,
            'calendar_display': calendar_display,
            'calendar_period_label': calendar_period_label,
            'inapp_month_days': inapp_month_days,
            'junaid_month_total': junaid_month_total,
            'junaid_month_count': junaid_month_count,
            'alabama_month_total': alabama_month_total,
            'alabama_month_count': alabama_month_count,
            'today': today,
        })
    return render(request, 'so/quotations/view_quotations.html', context)


@login_required
@require_GET
def view_quotations_ajax(request):
    """
    AJAX endpoint for backend filtering/search/pagination on quotations dashboard.
    Supports:
    - q (search)
    - status
    - start_date / end_date
    - salesman_filter
    - division: All | ALABAMA | JUNAID
    - source: All | agent | manual
    - page
    """
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    page = request.GET.get('page', 1)
    status = request.GET.get('status', 'All')
    division = request.GET.get('division', 'All')
    source = request.GET.get('source', 'All')
    q = (request.GET.get('q') or '').strip()

    quotations = inapp_quotations_filtered_qs(request)

    paginator = Paginator(quotations, 12)
    try:
        quotations_page = paginator.page(page)
    except PageNotAnInteger:
        quotations_page = paginator.page(1)
    except EmptyPage:
        quotations_page = paginator.page(paginator.num_pages)

    from .quotation_creator import attach_creator_names
    quotations_page.object_list = attach_creator_names(quotations_page.object_list)   # sets .creator_name (display only)

    query_params = []
    if status and status != 'All':
        query_params.append(f"status={status}")
    if start_date:
        query_params.append(f"start_date={start_date}")
    if end_date:
        query_params.append(f"end_date={end_date}")
    for sm in _quotation_salesman_pick_list(request):
        query_params.append('salesman_filter=' + quote(sm))
    if division and division != 'All':
        query_params.append(f"division={division}")
    if source and source != 'All':
        query_params.append(f"source={source}")
    if q:
        query_params.append(f"q={q}")
    for f in request.GET.getlist('firm'):
        if (f or '').strip():
            query_params.append('firm=' + quote(f.strip()))
    if (request.GET.get('customer') or '').strip():
        query_params.append('customer=' + quote(request.GET.get('customer').strip()))
    query_string = "&".join(query_params)

    html = render_to_string(
        'so/quotations/_quotations_results.html',
        {
            'quotations': quotations_page,
            'current_status': status or 'All',
            'selected_salesman': request.GET.get('salesman_filter'),
            'selected_division': division or 'All',
            'current_source': source or 'All',
            'start_date': start_date,
            'end_date': end_date,
            'query_string': query_string,
        },
        request=request
    )

    return JsonResponse({'html': html, 'count': paginator.count})


@login_required
@require_GET
def export_inapp_quotations_consolidated_excel(request):
    """Excel: one row per quotation — number, customer code, name, grand total. Respects list filters."""
    import pandas as pd
    from io import BytesIO
    from django.http import HttpResponse
    from django.utils import timezone

    qs = inapp_quotations_filtered_qs(request)
    rows = []
    for quot in qs.iterator(chunk_size=500):
        cust = quot.customer
        name = quot.customer_print_name if cust else (quot.customer_display_name or '')
        d = quot.quotation_date
        date_str = d.strftime('%Y-%m-%d') if d else ''
        rows.append({
            'Quotation Number': quot.quotation_number or '',
            'Date': date_str,
            'Customer Code': cust.customer_code if cust else '',
            'Customer Name': name,
            'Total Value': float(quot.grand_total or 0),
        })
    cols = ['Quotation Number', 'Date', 'Customer Code', 'Customer Name', 'Total Value']
    df = pd.DataFrame(rows, columns=cols)
    if df.empty:
        df = pd.DataFrame(columns=cols)
    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='Quotations', index=False)
        _style_inapp_quotation_excel_worksheet(writer.sheets['Quotations'])
    output.seek(0)
    filename = 'inapp_quotations_%s.xlsx' % timezone.now().strftime('%Y%m%d_%H%M')
    response = HttpResponse(
        output.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="%s"' % filename
    return response


@login_required
@require_GET
def export_inapp_quotations_items_excel(request):
    """Excel: one row per line item — quotation, customer, item no/name, unit price, line total. Respects list filters."""
    import pandas as pd
    from io import BytesIO
    from django.http import HttpResponse
    from django.utils import timezone

    base_qs = inapp_quotations_filtered_qs(request)
    item_qs = (
        QuotationItem.objects.filter(quotation__in=base_qs)
        .select_related('quotation', 'quotation__customer', 'quotation__alabama_customer', 'item', 'alabama_item')
        .order_by('quotation_id', 'id')
    )
    rows = []
    for li in item_qs.iterator(chunk_size=1000):
        q = li.quotation
        cust = q.customer
        name = q.customer_print_name if cust else (q.customer_display_name or '')
        ci = li.catalog_item
        item_no = ci.item_code if ci else ''
        item_name = ci.item_description if ci else ''
        price = float(li.price or 0)
        line_total = float(li.line_total or ((li.quantity or 0) * price))
        d = q.quotation_date
        date_str = d.strftime('%Y-%m-%d') if d else ''
        rows.append({
            'Quotation Number': q.quotation_number or '',
            'Date': date_str,
            'Customer Code': cust.customer_code if cust else '',
            'Customer Name': name,
            'Item No': item_no,
            'Item Name': item_name,
            'Price': price,
            'Total Value': line_total,
        })
    cols = [
        'Quotation Number', 'Date', 'Customer Code', 'Customer Name',
        'Item No', 'Item Name', 'Price', 'Total Value',
    ]
    df = pd.DataFrame(rows, columns=cols)
    if df.empty:
        df = pd.DataFrame(columns=cols)
    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='Quotation Lines', index=False)
        _style_inapp_quotation_excel_worksheet(writer.sheets['Quotation Lines'])
    output.seek(0)
    filename = 'inapp_quotation_lines_%s.xlsx' % timezone.now().strftime('%Y%m%d_%H%M')
    response = HttpResponse(
        output.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="%s"' % filename
    return response


def _combined_list_export_source(request):
    source = (request.GET.get('source') or 'all').strip().lower()
    if source not in ('all', 'sap', 'app'):
        source = 'all'
    return source


def _combined_sort_date(s):
    from datetime import date as date_cls
    from datetime import datetime as dt_cls
    if not s:
        return date_cls(1900, 1, 1)
    try:
        return dt_cls.strptime(s, '%Y-%m-%d').date()
    except ValueError:
        return date_cls(1900, 1, 1)


def _combined_export_summary_rows(request):
    """One dict per quotation (SAP + app) for the current filters and user; used by Excel and PDF."""
    source = _combined_list_export_source(request)
    rows = []
    if source in ('all', 'sap'):
        sap_qs = sap_quotations_filtered_qs_combined(request).order_by('-posting_date', '-id')
        for s in sap_qs.iterator(chunk_size=500):
            d = s.posting_date
            date_str = d.strftime('%Y-%m-%d') if d else ''
            rows.append({
                'Source': 'SAP',
                'Quotation Number': s.q_number,
                'Date': date_str,
                'Customer Code': s.customer_code or '',
                'Customer Name': s.customer_name or '',
                'Total Value': float(s.document_total or 0),
                'Status': (s.status or ''),
                'Salesman': s.salesman_name or '',
            })
    if source in ('all', 'app'):
        # Only Junaid in-app quotations are merged into the combined list.
        app_qs = _apply_combined_total_filter(inapp_quotations_filtered_qs(request).filter(division='JUNAID'), request, 'grand_total').order_by('-quotation_date', '-id')
        for a in app_qs.iterator(chunk_size=500):
            cust = a.customer
            d = a.quotation_date
            date_str = d.strftime('%Y-%m-%d') if d else ''
            name = a.customer_display_name or (cust.customer_name if cust else '')
            rows.append({
                'Source': 'App',
                'Quotation Number': a.quotation_number or '',
                'Date': date_str,
                'Customer Code': cust.customer_code if cust else '',
                'Customer Name': name,
                'Total Value': float(a.grand_total or 0),
                'Status': (a.status or ''),
                'Salesman': a.salesman.salesman_name if a.salesman_id else '',
            })
    rows.sort(
        key=lambda r: (
            _combined_sort_date(r['Date']),
            r.get('Quotation Number') or '',
            r.get('Source') or '',
        ),
        reverse=True,
    )
    return rows


@login_required
@require_GET
def export_combined_quotations_consolidated_excel(request):
    """Combined SAP + in-app quotations, one row per quote; same filters as combined list."""
    import pandas as pd
    from io import BytesIO
    from django.http import HttpResponse
    from django.utils import timezone

    rows = _combined_export_summary_rows(request)
    cols = [
        'Source', 'Quotation Number', 'Date', 'Customer Code', 'Customer Name',
        'Total Value', 'Status', 'Salesman',
    ]
    df = pd.DataFrame(rows, columns=cols)
    if df.empty:
        df = pd.DataFrame(columns=cols)
    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='Combined Quotations', index=False)
        _style_inapp_quotation_excel_worksheet(writer.sheets['Combined Quotations'])
    output.seek(0)
    filename = 'combined_quotations_%s.xlsx' % timezone.now().strftime('%Y%m%d_%H%M')
    response = HttpResponse(
        output.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="%s"' % filename
    return response


def _combined_export_item_rows(request):
    """One dict per quotation line (SAP + app) for the current filters and user; used by Excel and PDF."""
    from .models import SAPQuotationItem

    source = _combined_list_export_source(request)
    rows = []
    if source in ('all', 'sap'):
        sap_base = sap_quotations_filtered_qs_combined(request)
        sap_items = (
            SAPQuotationItem.objects.filter(quotation__in=sap_base)
            .select_related('quotation')
            .order_by('quotation_id', 'id')
        )
        for li in sap_items.iterator(chunk_size=1000):
            q = li.quotation
            d = q.posting_date
            date_str = d.strftime('%Y-%m-%d') if d else ''
            price = float(li.price or 0)
            qty = float(li.quantity or 0)
            line_total = float(li.row_total) if li.row_total is not None else qty * price
            rows.append({
                'Source': 'SAP',
                'Quotation Number': q.q_number,
                'Date': date_str,
                'Customer Code': q.customer_code or '',
                'Customer Name': q.customer_name or '',
                'Salesman': q.salesman_name or '',
                'Item No': li.item_no or '',
                'Item Name': li.description or '',
                'Quantity': qty,
                'Price': price,
                'Total Value': line_total,
            })
    if source in ('all', 'app'):
        # Only Junaid in-app quotations are merged into the combined list.
        app_base = _apply_combined_total_filter(inapp_quotations_filtered_qs(request).filter(division='JUNAID'), request, 'grand_total')
        app_items = (
            QuotationItem.objects.filter(quotation__in=app_base)
            .select_related('quotation', 'quotation__customer', 'quotation__alabama_customer', 'quotation__salesman', 'item', 'alabama_item')
            .order_by('quotation_id', 'id')
        )
        for li in app_items.iterator(chunk_size=1000):
            qo = li.quotation
            cust = qo.customer
            d = qo.quotation_date
            date_str = d.strftime('%Y-%m-%d') if d else ''
            name = qo.customer_display_name or (cust.customer_name if cust else '')
            ci = li.catalog_item
            item_no = ci.item_code if ci else ''
            item_name = ci.item_description if ci else ''
            price = float(li.price or 0)
            qty = float(li.quantity or 0)
            line_total = float(li.line_total or (qty * price))
            rows.append({
                'Source': 'App',
                'Quotation Number': qo.quotation_number or '',
                'Date': date_str,
                'Customer Code': cust.customer_code if cust else '',
                'Customer Name': name,
                'Salesman': qo.salesman.salesman_name if qo.salesman_id else '',
                'Item No': item_no,
                'Item Name': item_name,
                'Quantity': qty,
                'Price': price,
                'Total Value': line_total,
            })
    rows.sort(
        key=lambda r: (
            _combined_sort_date(r['Date']),
            r.get('Quotation Number') or '',
            r.get('Source') or '',
            r.get('Item No') or '',
        ),
        reverse=True,
    )
    return rows


@login_required
@require_GET
def export_combined_quotations_items_excel(request):
    """Combined SAP + in-app line items; respects combined filters."""
    import pandas as pd
    from io import BytesIO
    from django.http import HttpResponse
    from django.utils import timezone

    rows = _combined_export_item_rows(request)
    cols = [
        'Source', 'Quotation Number', 'Date', 'Customer Code', 'Customer Name',
        'Salesman', 'Item No', 'Item Name', 'Quantity', 'Price', 'Total Value',
    ]
    df = pd.DataFrame(rows, columns=cols)
    if df.empty:
        df = pd.DataFrame(columns=cols)
    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='Combined Lines', index=False)
        _style_inapp_quotation_excel_worksheet(writer.sheets['Combined Lines'])
    output.seek(0)
    filename = 'combined_quotation_lines_%s.xlsx' % timezone.now().strftime('%Y%m%d_%H%M')
    response = HttpResponse(
        output.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="%s"' % filename
    return response


@login_required
@require_GET
def export_combined_quotations_consolidated_pdf(request):
    """PDF, one row per quotation: same rows as the Excel export."""
    from .combined_quotations_pdf import filter_lines, pdf_response

    return pdf_response(
        'summary', _combined_export_summary_rows(request), 'Combined quotations',
        filter_lines(request, ['q', 'start_date', 'end_date', 'source', 'customer', 'salesman_filter', 'division', 'status', 'total']), 'combined_quotations', '#366092',
    )


@login_required
@require_GET
def export_combined_quotations_items_pdf(request):
    """PDF, one row per line item: same rows as the Excel export."""
    from .combined_quotations_pdf import filter_lines, pdf_response

    return pdf_response(
        'items', _combined_export_item_rows(request), 'Combined quotations',
        filter_lines(request, ['q', 'start_date', 'end_date', 'source', 'customer', 'salesman_filter', 'division', 'status', 'total']), 'combined_quotations', '#366092',
    )


def _combined_quotation_calendar_context(request):
    """
    Build the month-calendar data for the combined quotations page.

    Merges SAP (posting_date) and Junaid in-app (quotation_date) quotations, aggregated per day
    into total value / GP / count. Respects the combined list filters (source, salesman, division,
    status, search) but ignores the list start/end date range so the calendar is driven purely by
    its own year + month(s) picker (same behaviour as /sapquotations/).
    """
    import calendar as _calendar
    import copy
    from datetime import date as date_cls
    from decimal import Decimal

    today = date_cls.today()
    current_year = today.year
    current_month = today.month

    calendar_year_min = 2024
    calendar_year_max = current_year + 1
    calendar_years = list(range(calendar_year_min, calendar_year_max + 1))
    try:
        qcal_year = int((request.GET.get('qcal_year') or '').strip())
    except (ValueError, TypeError):
        qcal_year = current_year
    if qcal_year not in calendar_years:
        qcal_year = current_year

    qcal_months = []
    for raw in request.GET.getlist('qcal_month'):
        try:
            m = int(str(raw).strip())
            if 1 <= m <= 12:
                qcal_months.append(m)
        except (ValueError, TypeError):
            continue
    qcal_months = sorted(set(qcal_months))
    if not qcal_months:
        qcal_months = [current_month]

    month_names_short = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
    calendar_months = [(i, month_names_short[i - 1]) for i in range(1, 13)]
    if len(qcal_months) == 1:
        calendar_period_label = date_cls(qcal_year, qcal_months[0], 1).strftime('%B %Y')
    else:
        calendar_period_label = ', '.join(_calendar.month_name[m] for m in qcal_months) + ' ' + str(qcal_year)

    source = (request.GET.get('source') or 'all').strip().lower()
    if source not in ('all', 'sap', 'app'):
        source = 'all'

    # Reuse the combined filters, but drop the list date range for the calendar.
    cal_request = copy.copy(request)
    qd = request.GET.copy()
    qd.pop('start_date', None)
    qd.pop('end_date', None)
    cal_request.GET = qd

    # Per-day accumulator: date -> {'total_value', 'gp', 'count'}
    day_data = {}

    def _bump(d, value, gp):
        if not d:
            return
        cell = day_data.get(d)
        if cell is None:
            cell = {'total_value': Decimal('0'), 'gp': Decimal('0'), 'count': 0}
            day_data[d] = cell
        cell['total_value'] += value
        cell['gp'] += gp
        cell['count'] += 1

    # --- SAP quotations (posting_date) ---
    if source in ('all', 'sap'):
        sap_list = list(
            sap_quotations_filtered_qs_combined(cal_request)
            .filter(posting_date__year=qcal_year, posting_date__month__in=qcal_months)
            .prefetch_related('items')
        )
        sap_codes = {
            str(it.item_no).strip()
            for q in sap_list for it in q.items.all()
            if it.item_no and str(it.item_no).strip()
        }
        cost_map = dict(
            Items.objects.filter(item_code__in=sap_codes).values_list('item_code', 'item_cost')
        )
        for q in sap_list:
            total = Decimal(str(q.document_total or 0))
            cost = Decimal('0')
            for it in q.items.all():
                code = str(it.item_no).strip() if it.item_no else ''
                cost += Decimal(str(cost_map.get(code) or 0)) * Decimal(str(it.quantity or 0))
            _bump(q.posting_date, total, total - cost)

    # --- Junaid in-app quotations (quotation_date) ---
    if source in ('all', 'app'):
        app_list = list(
            _apply_combined_total_filter(inapp_quotations_filtered_qs(cal_request), cal_request, 'grand_total')
            .filter(division='JUNAID')
            .filter(quotation_date__year=qcal_year, quotation_date__month__in=qcal_months)
            .prefetch_related('items__item')
        )
        for q in app_list:
            total = Decimal(str(q.grand_total or 0))
            cost = Decimal('0')
            for it in q.items.all():
                if it.item_id and it.item.item_cost is not None:
                    cost += Decimal(str(it.item.item_cost)) * Decimal(str(it.quantity or 0))
            _bump(q.quotation_date, total, total - cost)

    # --- Build the day grid for the selected months, plus Mon-Sat weekly totals ---
    month_days = []
    weekly_totals = []
    for grid_month in qcal_months:
        _, last_day_in_month = _calendar.monthrange(qcal_year, grid_month)
        is_current_month = (qcal_year == current_year and grid_month == current_month)
        last_day = min(today.day, last_day_in_month) if is_current_month else last_day_in_month
        week_acc = None
        for day_num in range(1, last_day + 1):
            day_date = date_cls(qcal_year, grid_month, day_num)
            cell = day_data.get(day_date)
            day_total = cell['total_value'] if cell else Decimal('0')
            day_gp = cell['gp'] if cell else Decimal('0')
            day_count = cell['count'] if cell else 0

            if day_date.weekday() == 0 or week_acc is None:
                week_acc = {
                    'label': f"Week of {day_date.strftime('%d %b')}",
                    'total_value': Decimal('0'),
                    'gp': Decimal('0'),
                    'quotation_count': 0,
                }
                weekly_totals.append(week_acc)
            if day_date.weekday() <= 5:
                week_acc['total_value'] += day_total
                week_acc['gp'] += day_gp
                week_acc['quotation_count'] += day_count

            month_days.append({
                'date': day_date,
                'formatted_date': f"{month_names_short[grid_month - 1]} {day_num}",
                'total_value': day_total,
                'gp': day_gp,
                'quotation_count': day_count,
                'has_quotations': bool(cell and cell['count'] > 0),
            })

    for week in weekly_totals:
        _wv = float(week['total_value'])
        week['gp_pct'] = round(float(week['gp']) / _wv * 100, 1) if _wv else 0

    _month_value = sum((d['total_value'] for d in month_days), Decimal('0'))
    _month_gp = sum((d['gp'] for d in month_days), Decimal('0'))
    month_gp_pct = round(float(_month_gp) / float(_month_value) * 100, 1) if _month_value else 0

    return {
        'combined_month_gp_pct': month_gp_pct,
        'today': today,
        'qcal_year': qcal_year,
        'qcal_months': qcal_months,
        'calendar_years': calendar_years,
        'calendar_months': calendar_months,
        'calendar_period_label': calendar_period_label,
        'combined_month_days': month_days,
        'combined_weekly_totals': weekly_totals,
        'combined_month_total_value': sum((d['total_value'] for d in month_days), Decimal('0')),
        'combined_month_total_gp': sum((d['gp'] for d in month_days), Decimal('0')),
        'combined_month_quotation_count': sum(d['quotation_count'] for d in month_days),
    }


@login_required
def combined_quotations_list(request):
    """
    Single list merging SAP quotations (posting_date) and in-app quotations (quotation_date),
    sorted by date descending. Reuses in-app filter GET params; source=all|sap|app.
    """
    from datetime import date as date_cls
    from django.urls import reverse

    # AJAX: month-calendar refresh (multi-month picker), same pattern as /sapquotations/.
    if request.GET.get('ajax') == 'combined_calendar' and request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        cal_ctx = _combined_quotation_calendar_context(request)
        calendar_html = render_to_string(
            'so/quotations/_combined_calendar_body.html',
            {
                'month_days': cal_ctx['combined_month_days'],
                'weekly_totals': cal_ctx['combined_weekly_totals'],
                'today': cal_ctx['today'],
                'qcal_months': cal_ctx['qcal_months'],
                'combined_month_total_value': cal_ctx['combined_month_total_value'],
                'combined_month_total_gp': cal_ctx['combined_month_total_gp'],
                'combined_month_gp_pct': cal_ctx['combined_month_gp_pct'],
                'combined_month_quotation_count': cal_ctx['combined_month_quotation_count'],
            },
            request=request,
        )
        return HttpResponse(calendar_html, content_type='text/html')

    source = (request.GET.get('source') or 'all').strip().lower()
    if source not in ('all', 'sap', 'app'):
        source = 'all'

    back_param = '?from=combined&back=' + quote(request.get_full_path())

    rows = []
    if source in ('all', 'sap'):
        sap_qs = sap_quotations_filtered_qs_combined(request).order_by('-posting_date', '-id')
        for s in sap_qs.iterator(chunk_size=500):
            d = s.posting_date
            rows.append({
                'display_date': d,
                'source': 'SAP',
                'source_label': 'SAP',
                'number': s.q_number,
                'customer_code': s.customer_code or '',
                'customer_name': s.customer_name or '',
                'total': float(s.document_total or 0),
                'status': (s.status or '')[:80],
                'salesman': s.salesman_name or '',
                'detail_url': reverse('quotation_detail', args=[s.q_number]) + back_param,
            })
    if source in ('all', 'app'):
        # Only Junaid in-app quotations are merged into the combined list.
        app_qs = _apply_combined_total_filter(inapp_quotations_filtered_qs(request).filter(division='JUNAID'), request, 'grand_total').order_by('-quotation_date', '-id')
        for a in app_qs.iterator(chunk_size=500):
            cust = a.customer
            d = a.quotation_date
            name = a.customer_display_name or (cust.customer_name if cust else '')
            rows.append({
                'display_date': d,
                'source': 'APP',
                'source_label': 'App',
                'number': a.quotation_number or '',
                'customer_code': cust.customer_code if cust else '',
                'customer_name': name,
                'total': float(a.grand_total or 0),
                'status': (a.status or '')[:80],
                'salesman': a.salesman.salesman_name if a.salesman_id else '',
                'detail_url': reverse('view_quotation_details', args=[a.id]) + ('?back=' + quote(request.get_full_path())),
            })

    _min_date = date_cls(1900, 1, 1)
    rows.sort(
        key=lambda r: ((r['display_date'] or _min_date), r.get('number') or ''),
        reverse=True,
    )

    page = request.GET.get('page', 1)
    try:
        page_size = int(request.GET.get('page_size', 50))
    except ValueError:
        page_size = 50
    page_size = max(10, min(page_size, 200))

    paginator = Paginator(rows, page_size)
    try:
        page_obj = paginator.page(page)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    qd = request.GET.copy()
    qd.pop('page', None)
    query_string = qd.urlencode()

    salesman_canonical_choices = get_quotation_salesman_canonical_choices_sorted()

    calendar_ctx = _combined_quotation_calendar_context(request)

    # Customer dropdown suggestions (SAP + in-app), scoped to what this user may see,
    # ignoring the current list filters. Failure just leaves the list empty.
    customer_choices = []
    try:
        import copy
        from django.http import QueryDict
        scope_request = copy.copy(request)
        scope_request.GET = QueryDict('')
        names = set()
        for n in sap_quotations_filtered_qs_combined(scope_request).order_by().values_list(
            'customer_name', flat=True
        ).distinct():
            if n and n.strip():
                names.add(n.strip())
        for n, dn in inapp_quotations_filtered_qs(scope_request).filter(division='JUNAID').order_by().values_list(
            'customer__customer_name', 'customer_display_name'
        ):
            n = (n or dn or '').strip()
            if n:
                names.add(n)
        customer_choices = sorted(names, key=str.lower)
    except Exception:
        customer_choices = []

    return render(request, 'so/quotations/combined_quotations.html', {
        'customer_choices': customer_choices,
        'customer_selected': (request.GET.get('customer') or '').strip(),
        'page_obj': page_obj,
        'total_count': paginator.count,
        'query_string': query_string,
        'salesman_canonical_choices': salesman_canonical_choices,
        **calendar_ctx,
        'selected_salesmen': normalize_quotation_salesman_picks_to_canonicals(
            _quotation_salesman_pick_list(request)
        ),
        'start_date': request.GET.get('start_date', ''),
        'end_date': request.GET.get('end_date', ''),
        'search_query': request.GET.get('q', ''),
        'selected_division': request.GET.get('division', 'All'),
        'current_status': request.GET.get('status', 'All'),
        'source': source,
        'page_size': page_size,
        'selected_total': (request.GET.get('total') or '').strip(),
    })


from django.shortcuts import render, get_object_or_404, redirect
from django.http import JsonResponse
from django.contrib import messages
from .models import Quotation, QuotationItem


def _agent_draft_for_quotation(quotation):
    """The emailagent draft that produced this quotation, whichever kind --
    QuotationDraft (the email's normal, single PRIMARY draft) or
    AdditionalQuotationDraft (a sibling quotation for one of several
    distinct attachment scopes in the same enquiry, see that model's
    docstring). None for a manually-built quotation. Both expose the same
    tracked_email/reasoning/error attributes the callers below need, so
    they don't have to care which kind it is."""
    return getattr(quotation, 'quotation_draft', None) or getattr(quotation, 'additional_quotation_draft', None)


def _source_files(quotation, source_email):
    """The enquiry files (images / PDFs / Excel) the quotation was drafted from, for the details page.
    Read-only; returns [] for a hand-made quotation or on any problem. When one enquiry produced several
    quotations, the file this quotation came from is listed first."""
    if not source_email:
        return []
    import logging
    try:
        extra = getattr(quotation, 'additional_quotation_draft', None)
        wanted = ((getattr(extra, 'source_attachment', '') or '').strip().lower()) if extra else ''
        files = []
        for att in source_email.attachments.all():
            if not att.file:
                continue
            name = att.filename or f'attachment-{att.pk}'
            files.append({
                'pk': att.pk,
                'name': name,
                'size': att.size_bytes,
                'kind': 'image' if att.is_image() else 'pdf' if att.is_pdf() else 'excel' if att.is_excel() else 'other',
                'primary': bool(wanted) and name.lower() == wanted,
            })
        files.sort(key=lambda f: not f['primary'])   # stable: primary first, original order otherwise
        return files
    except Exception:
        logging.getLogger(__name__).exception('Could not list source files for quotation %s', quotation.pk)
        return []


def _substitute_reason(suggestion):
    """The agent's reason for one substitute, with any leading repeat of the
    item's own description stripped off.

    Agents commonly write the reason as "<the item> -- <what differs>", which
    on screen sits directly under a line that already shows the item, so the
    row reads as the same text twice and the part that actually matters --
    what differs -- gets lost at the end. Only the distinguishing half is
    worth showing, since that is what the reviewer is choosing on. Handles a
    truncated repeat too (the description cut short mid-way), which a plain
    startswith check would miss."""
    reason = (suggestion.reason or '').strip()
    description = (suggestion.item.item_description or '').strip()
    if not reason or not description:
        return reason
    if reason.lower().startswith(description.lower()):
        return reason[len(description):].lstrip(' -\u2013\u2014:\u00b7').strip() or reason
    head, separator, tail = reason.partition(' -- ')
    if separator and head and description.lower().startswith(head.strip().lower()):
        return tail.strip() or reason
    return reason


def _suggested_substitutes(quotation):
    """The near-miss substitutes the email agent recorded for requirement
    lines it left OFF this quotation (EnquiryItemSuggestion) -- one group per
    unquoted line, each holding the candidate substitutes for it. [] for a
    manually-built quotation, or when the agent found nothing close enough to
    be worth offering.

    Grouped rather than flat because the candidates within a line are
    ALTERNATIVES TO EACH OTHER -- a 125mm clamp we don't stock is offered as
    the 4" or the 6", and the reviewer picks one -- so the screen has to
    present them as a choice, not as a list of things to add one after
    another.

    Each candidate carries exactly what pressing its button would add: the
    catalog item, its live stock, the quantity, and the resulting line total
    -- a reviewer choosing between substitutes has to be able to see what they
    are choosing between. The quantity in particular is NOT the requirement's
    raw number: swapping a 5.8m pipe for a 4m one changes how many pieces
    cover the requested length, so it is recomputed per candidate through the
    same conversion the agent uses (and again on submit, which is what
    actually counts)."""
    draft = _agent_draft_for_quotation(quotation)
    if not draft:
        return []
    from emailagent.quotation_agent import _resolve_quantity

    groups = []
    for enquiry_item in draft.unmatched_item_suggestions():
        # Resolved exactly as _add_suggested_item resolves it on submit, so
        # the rows show the unit the line will actually be created with.
        unit = enquiry_item.matched_unit if enquiry_item.matched_unit in ('pcs', 'ctn', 'roll') else 'pcs'
        candidates = []
        for suggestion in enquiry_item.suggestions.select_related('item'):
            suggested = suggestion.item
            # Same across-warehouse figure, with the same fallback, that the
            # quoted lines above use -- see view_quotation_details.
            stock = suggested.total_available_stock
            if stock is None:
                stock = suggested.item_stock
            quantity, quantity_note = _resolve_quantity(
                enquiry_item.quantity, enquiry_item.unit, suggested,
            )
            price = suggested.item_price or 0.0
            candidates.append({
                'suggestion_id': suggestion.id,
                'item': suggested,
                'reason': _substitute_reason(suggestion),
                'unit': unit,
                'stock': stock,
                'is_out_of_stock': not stock or stock <= 0,
                # Stock that exists but won't cover the line is the failure a
                # reviewer is most likely to miss -- "stock 1" reads fine
                # until you notice the line needs 15.
                'is_short_stock': bool(stock and 0 < stock < quantity),
                'quantity': quantity,
                'quantity_note': quantity_note,
                'price': price,
                'line_total': quantity * price,
            })
        if not candidates:
            continue

        # What separates the options, worked out here so the template can
        # simply mark it. Choosing a substitute is a commercial decision, so
        # the two things that decide it are what it costs relative to the
        # cheapest option, and whether the piece count changes (it does
        # whenever the substitute comes in a different length -- the surprise
        # that a straight description-vs-description comparison hides).
        cheapest = min(c['line_total'] for c in candidates)
        quantities = {c['quantity'] for c in candidates}
        quantity_varies = len(quantities) > 1
        for position, candidate in enumerate(candidates):
            candidate['extra_cost'] = candidate['line_total'] - cheapest
            candidate['is_cheapest'] = candidate['line_total'] <= cheapest
            candidate['quantity_varies'] = quantity_varies
            # The agent ranked these best-first; saying so gives the reviewer
            # a default to accept or overrule instead of a flat list.
            candidate['is_best'] = position == 0

        groups.append({
            'enquiry_item_id': enquiry_item.id,
            'requirement': enquiry_item.description,
            'requested_quantity': enquiry_item.quantity,
            'requested_unit': enquiry_item.unit,
            'candidates': candidates,
            'is_choice': len(candidates) > 1,
            'quantity_varies': quantity_varies,
        })
    return groups


def _add_suggested_item(request, quotation):
    """Puts ONE of the agent's near-miss substitutes for an unquoted
    requirement line onto `quotation`, and only ever on a reviewer's explicit
    click -- the agent records suggestions (EnquiryItemSuggestion) but never
    quotes them. Where a line offered several, this accepts exactly the one
    whose button was pressed and the line is then closed: the alternatives
    were alternatives TO each other, so choosing one settles the line. A
    reviewer who wants something else as well adds it on the Edit screen.

    Everything is re-derived and re-checked here rather than trusted from the
    form: the posted suggestion must belong to this quotation's own enquiry
    (and, for a multi-scope enquiry, to this quotation's scope), its line must
    still be unquoted, and the suggestion must still exist. The quantity is
    recomputed against the chosen substitute for the reason in
    _suggested_substitutes above."""
    from emailagent.models import EnquiryItemSuggestion
    from emailagent.quotation_agent import (
        SUBSTITUTE_ACCEPTED_NOTE_PREFIX, _resolve_quantity, build_match_notes,
    )

    draft = _agent_draft_for_quotation(quotation)
    source_email = getattr(draft, 'tracked_email', None)
    if not source_email:
        messages.error(request, 'This quotation was not auto-drafted from an RFQ email, so there is nothing to add.')
        return

    try:
        suggestion_id = int(request.POST.get('suggestion_id') or 0)
    except (TypeError, ValueError):
        suggestion_id = 0

    # Scoped to THIS quotation's enquiry: the id arrives from a form post, so
    # it must never be able to reach another email's requirement items.
    suggestion = EnquiryItemSuggestion.objects.filter(
        id=suggestion_id, enquiry_item__tracked_email=source_email,
    ).select_related('item', 'enquiry_item').first()
    if not suggestion:
        messages.error(request, 'That suggested item does not belong to this quotation.')
        return
    enquiry_item = suggestion.enquiry_item

    # A multi-scope enquiry drafts one quotation per attachment scope (see
    # AdditionalQuotationDraft), so a line from a sibling scope belongs on the
    # sibling quotation, not this one. QuotationDraft has no source_attachment
    # at all -- it covers the whole email -- so the check is skipped for it.
    scope = getattr(draft, 'source_attachment', None)
    if scope is not None and (enquiry_item.source_attachment or '') != (scope or ''):
        messages.error(request, 'That requirement line belongs to a different quotation for this enquiry.')
        return

    if enquiry_item.matched_item_id:
        # Already settled -- a double-click, the browser's back button, or a
        # second option pressed on a line whose choice was already made.
        messages.info(
            request,
            f'"{enquiry_item.description[:60]}" is already quoted as '
            f'{enquiry_item.matched_item.item_code} -- use Edit to change it.',
        )
        return

    suggested = suggestion.item

    quantity, quantity_note = _resolve_quantity(
        enquiry_item.quantity, enquiry_item.unit, suggested,
    )
    price = suggested.item_price or 0.0
    unit = enquiry_item.matched_unit if enquiry_item.matched_unit in ('pcs', 'ctn', 'roll') else 'pcs'

    with transaction.atomic():
        QuotationItem.objects.create(
            quotation=quotation,
            item=suggested,
            quantity=quantity,
            unit=unit,
            price=price,
            line_total=quantity * price,
        )

        # The requirement line now counts as quoted, so it drops out of the
        # "needs attention" card and cannot be added a second time. The fixed
        # marker is what lets the Send Quotation step disclose the substitution
        # to the client -- see _accepted_substitute_items.
        enquiry_item.matched_item = suggested
        enquiry_item.matched_price = price
        enquiry_item.matched_quantity = quantity
        enquiry_item.matched_unit = unit
        enquiry_item.match_notes = build_match_notes(
            enquiry_item.match_notes,
            f"{SUBSTITUTE_ACCEPTED_NOTE_PREFIX}: {suggested.item_code}"
            + (f" ({suggestion.reason})" if suggestion.reason else ''),
            quantity_note,
        )
        enquiry_item.save(update_fields=[
            'matched_item', 'matched_price', 'matched_quantity', 'matched_unit', 'match_notes',
        ])

        # Recomputed from the live item list -- the same figure the page
        # displays -- so the stored totals never drift from the lines.
        total = sum(qi.quantity * qi.price for qi in quotation.items.all())
        quotation.total_amount = total
        quotation.grand_total = total - (quotation.discount_amount or 0.0)
        update_fields = ['total_amount', 'grand_total']

        # Adding a line changes what was approved, so a previously-approved
        # quotation drops back to Pending and is re-judged by the auto-approval
        # block on the next render -- which re-approves it immediately if the
        # new line is above cost, and leaves it Pending for a human if it
        # isn't. 'On Hold' is left alone: that is a deliberate
        # human decision, not an automatic state.
        if quotation.status == 'Approved':
            quotation.status = 'Pending'
            update_fields.append('status')
        quotation.save(update_fields=update_fields)

        QuotationLog.objects.create(
            quotation=quotation,
            user=request.user if request.user.is_authenticated else None,
            action='updated',
        )

    messages.success(
        request,
        f'Added {suggested.item_code} -- {suggested.item_description} '
        f'({quantity} {unit} @ {price:.2f}) as the substitute for "{enquiry_item.description[:60]}".'
        + (f' {quantity_note}' if quantity_note else ''),
    )


def _add_chosen_item(request, quotation):
    """Puts an item the reviewer picked themselves (via "Choose another item")
    onto `quotation` as the answer to an unquoted requirement line, when none of
    the agent's suggested substitutes was wanted.

    Same guarantees as _add_suggested_item, which this deliberately mirrors
    without touching: the posted enquiry line must belong to this quotation's
    own enquiry (and scope) and still be unquoted, the item must exist, and the
    quantity is recomputed against the chosen item. The note carries the same
    SUBSTITUTE_ACCEPTED_NOTE_PREFIX marker so Send Quotation discloses the
    substitution to the client exactly as it does for an accepted suggestion."""
    from emailagent.models import EnquiryItem
    from emailagent.quotation_agent import (
        SUBSTITUTE_ACCEPTED_NOTE_PREFIX, _resolve_quantity, build_match_notes,
    )

    draft = _agent_draft_for_quotation(quotation)
    source_email = getattr(draft, 'tracked_email', None)
    if not source_email:
        messages.error(request, 'This quotation was not auto-drafted from an RFQ email, so there is nothing to add.')
        return

    try:
        enquiry_item_id = int(request.POST.get('enquiry_item_id') or 0)
        item_id = int(request.POST.get('item_id') or 0)
    except (TypeError, ValueError):
        enquiry_item_id = item_id = 0

    enquiry_item = EnquiryItem.objects.filter(
        id=enquiry_item_id, tracked_email=source_email,
    ).select_related('matched_item').first()
    if not enquiry_item:
        messages.error(request, 'That requirement line does not belong to this quotation.')
        return

    scope = getattr(draft, 'source_attachment', None)
    if scope is not None and (enquiry_item.source_attachment or '') != (scope or ''):
        messages.error(request, 'That requirement line belongs to a different quotation for this enquiry.')
        return

    if enquiry_item.matched_item_id:
        messages.info(
            request,
            f'"{enquiry_item.description[:60]}" is already quoted as '
            f'{enquiry_item.matched_item.item_code} -- use Edit to change it.',
        )
        return

    chosen = Items.objects.filter(pk=item_id).first()
    if not chosen:
        messages.error(request, 'The item you chose could not be found.')
        return

    quantity, quantity_note = _resolve_quantity(
        enquiry_item.quantity, enquiry_item.unit, chosen,
    )
    price = chosen.item_price or 0.0
    unit = enquiry_item.matched_unit if enquiry_item.matched_unit in ('pcs', 'ctn', 'roll') else 'pcs'

    with transaction.atomic():
        QuotationItem.objects.create(
            quotation=quotation,
            item=chosen,
            quantity=quantity,
            unit=unit,
            price=price,
            line_total=quantity * price,
        )

        enquiry_item.matched_item = chosen
        enquiry_item.matched_price = price
        enquiry_item.matched_quantity = quantity
        enquiry_item.matched_unit = unit
        enquiry_item.match_notes = build_match_notes(
            enquiry_item.match_notes,
            f"{SUBSTITUTE_ACCEPTED_NOTE_PREFIX}: {chosen.item_code} (chosen by reviewer instead of the suggestions)",
            quantity_note,
        )
        enquiry_item.save(update_fields=[
            'matched_item', 'matched_price', 'matched_quantity', 'matched_unit', 'match_notes',
        ])

        total = sum(qi.quantity * qi.price for qi in quotation.items.all())
        quotation.total_amount = total
        quotation.grand_total = total - (quotation.discount_amount or 0.0)
        update_fields = ['total_amount', 'grand_total']

        if quotation.status == 'Approved':
            quotation.status = 'Pending'
            update_fields.append('status')
        quotation.save(update_fields=update_fields)

        QuotationLog.objects.create(
            quotation=quotation,
            user=request.user if request.user.is_authenticated else None,
            action='updated',
        )

    messages.success(
        request,
        f'Added {chosen.item_code} -- {chosen.item_description} '
        f'({quantity} {unit} @ {price:.2f}) for "{enquiry_item.description[:60]}".'
        + (f' {quantity_note}' if quantity_note else ''),
    )


def _attach_previous_prices(quotation, quotation_items):
    """Set item.previous_price / previous_price_source / previous_price_date on
    each line: the unit price on this customer's most recent SAP AR invoice
    for that item, falling back to the imported CustomerPrice when the item
    was never invoiced to them. None when neither exists."""
    from .models import SAPARInvoiceItem

    item_codes = {qi.catalog_item.item_code for qi in quotation_items if qi.catalog_item}
    customer_code = (quotation.customer.customer_code or '').strip()

    invoice_prices = {}
    if item_codes and customer_code:
        rows = (SAPARInvoiceItem.objects
                .filter(invoice__customer_code=customer_code, item_code__in=item_codes)
                .order_by('-invoice__posting_date', '-invoice__id', '-line_no')
                .values_list('item_code', 'price', 'invoice__invoice_number', 'invoice__posting_date'))
        for code, price, inv_no, inv_date in rows:
            invoice_prices.setdefault(code, (price, inv_no, inv_date))

    custom_prices = {}
    if item_codes:
        custom_prices = dict(
            CustomerPrice.objects
            .filter(customer=quotation.customer, item__item_code__in=item_codes)
            .values_list('item__item_code', 'custom_price')
        )
        # prices saved against an Alabama item (new Alabama quotations); a Junaid price for the same code wins nothing here
        for acode, aprice in (CustomerPrice.objects
                              .filter(customer=quotation.customer, alabama_item__item_code__in=item_codes)
                              .values_list('alabama_item__item_code', 'custom_price')):
            custom_prices.setdefault(acode, aprice)

    for qi in quotation_items:
        qi.previous_price = qi.previous_price_source = qi.previous_price_date = None
        code = qi.catalog_item.item_code if qi.catalog_item else None
        if code in invoice_prices:
            price, inv_no, inv_date = invoice_prices[code]
            qi.previous_price = float(price)
            qi.previous_price_source = f'Inv {inv_no}'
            qi.previous_price_date = inv_date
        elif custom_prices.get(code):
            qi.previous_price = float(custom_prices[code])
            qi.previous_price_source = 'Customer price list'


def view_quotation_details(request, quotation_id):
    quotation = get_object_or_404(Quotation, id=quotation_id)
    quotation_items = list(quotation.items.select_related('item', 'alabama_item'))
    _attach_previous_prices(quotation, quotation_items)

    from django.utils.http import url_has_allowed_host_and_scheme
    back_param = request.GET.get('back', '')
    session_key = f'quotation_detail_back_url_{quotation_id}'
    if back_param and url_has_allowed_host_and_scheme(
        back_param, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        request.session[session_key] = back_param
        back_url = back_param
    else:
        back_url = request.session.get(session_key, '')

    # ✅ Compute totals & undercost logic
    grand_total = 0
    has_undercost_items = False
    is_admin = hasattr(request.user, 'role') and request.user.role.role == 'Admin'
    total_cost = 0.0
    total_margin = 0.0
    margin_percent = 0.0
    has_zero_cost_items = False
    has_zero_stock_items = False

    for item in quotation_items:
        item.line_total = item.quantity * item.price
        grand_total += item.line_total

        # Check undercost
        line_item = item.catalog_item
        if line_item:
            undercost_limit = line_item.item_cost
            item.is_undercost = item.price < undercost_limit
            if item.is_undercost:
                has_undercost_items = True

            # Stock check -- a line quoted at 0 available stock (e.g. the
            # email-tracking agent quoting a specifically-requested brand
            # that's currently out of stock, see emailagent/quotation_agent.py)
            # is flagged on the page for the reviewer. Display only: it does
            # not block the auto-approval below.
            live_stock = line_item.total_available_stock
            if live_stock is None:
                live_stock = line_item.item_stock
            item.is_out_of_stock = not live_stock or live_stock <= 0
            if item.is_out_of_stock:
                has_zero_stock_items = True

            # Margin per item (Admin only) - skip if cost is zero
            cost_val = float(line_item.item_cost or 0)
            if cost_val == 0:
                has_zero_cost_items = True
                item.line_cost = None
                item.line_margin = None
                item.margin_pct = None
            else:
                item.line_cost = cost_val * item.quantity
                item.line_margin = item.line_total - item.line_cost
                item.margin_pct = (item.line_margin / item.line_total * 100) if item.line_total else None
        else:
            item.is_undercost = False
            item.is_out_of_stock = False
            item.line_cost = None
            item.line_margin = None
            item.margin_pct = None

    # Overall margin (Admin only, and only if no zero-cost items)
    if is_admin and not has_zero_cost_items:
        for item in quotation_items:
            if getattr(item, 'line_cost') is not None:
                total_cost += item.line_cost
        total_margin = grand_total - total_cost
        margin_percent = (total_margin / grand_total * 100) if grand_total else 0.0

    # Discount (percentage OR fixed amount), resolved live against the current item subtotal.
    # Independent of the undercost-based `status` below — tracked via discount_approval_status.
    if quotation.discount_type == 'PERCENT':
        discount_amount = grand_total * (quotation.discount_value / 100)
    elif quotation.discount_type == 'AMOUNT':
        discount_amount = min(quotation.discount_value, grand_total)
    else:
        discount_amount = 0.0

    if quotation.discount_amount != discount_amount:
        quotation.discount_amount = discount_amount
        quotation.save(update_fields=['discount_amount'])

    net_after_discount = grand_total - discount_amount

    # Grand total with 5% VAT (applied after discount)
    vat_rate = 0.05
    vat_amount = round(net_after_discount * vat_rate, 2)
    grand_total_with_vat = round(net_after_discount + vat_amount, 2)

    discount_pending = quotation.discount_approval_status == 'PENDING'

    # An auto-drafted quotation the agent couldn't actually match any catalog
    # items for (0 line items) -- only Edit/Back should be actionable until a
    # person fixes it up, regardless of status (it may have auto-approved
    # itself since an empty item list trivially has no undercost items).
    is_incomplete_agent_quotation = bool(
        _agent_draft_for_quotation(quotation) and not quotation_items
    )

    # A discount that hasn't been cleared by a manager pauses the automatic undercost approval below.
    # Once a discount is approved (or there was never one), auto-approval behaves exactly as before.
    discount_unresolved = bool(quotation.discount_type) and quotation.discount_approval_status in ('PENDING', 'REJECTED')

    # 🔹 Automatic approval if no undercost items (suppressed while a discount is unresolved).
    # 0-stock lines do NOT block approval -- they're only flagged on the page
    # (has_zero_stock_items / item.is_out_of_stock above).
    # Requires at least one item -- an empty quotation trivially has "no
    # undercost items" but that's nothing to approve, not a clean pass; it
    # must stay Pending for a human to complete and review.
    if (not discount_unresolved and not has_undercost_items
            and quotation_items and quotation.status != 'Approved'):
        quotation.status = 'Approved'
        quotation.save()
        messages.success(request, "Quotation auto-approved as all prices are above minimum selling price.")

    # Computed AFTER the auto-approval block above (not before it) so that on
    # the very first view of a quotation that qualifies for auto-approval,
    # this reflects the status as it actually ends up in THIS request --
    # not the pre-auto-approval value, which would wrongly hide Send
    # Quotation until the next page load re-fetched the now-saved status.
    can_proceed = (quotation.status == 'Approved') and quotation.discount_approval_status in ('NOT_REQUIRED', 'APPROVED')

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'update_remarks':
            quotation.remarks = request.POST.get('remarks', '')
            quotation.save()
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({
                    'success': True,
                    'remarks': quotation.remarks
                })
            else:
                messages.success(request, 'Remarks updated successfully!')
                return redirect('view_quotation_details', quotation_id=quotation_id)

        elif action == 'add_followup':
            # Internal follow-up history: separate table, never read by the PDF or the email.
            from .models import QuotationFollowUp
            from datetime import datetime as _dt
            is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
            note = (request.POST.get('note') or '').strip()
            outcome = (request.POST.get('outcome') or '').strip()
            next_raw = (request.POST.get('next_followup_date') or '').strip()
            from .followup_reminders import parse_remind_at, remind_at_display
            remind_at, remind_error = parse_remind_at(request.POST.get('remind_at'))
            error = ''
            next_date = None
            if remind_error:
                error = remind_error
            elif not note:
                error = 'Please enter a follow-up note.'
            elif outcome and outcome not in dict(QuotationFollowUp.OUTCOME_CHOICES):
                error = 'Invalid outcome.'
            elif next_raw:
                try:
                    next_date = _dt.strptime(next_raw, '%Y-%m-%d').date()
                except ValueError:
                    error = 'Invalid next follow-up date.'
            if error:
                if is_ajax:
                    return JsonResponse({'success': False, 'error': error}, status=400)
                messages.error(request, error)
                return redirect('view_quotation_details', quotation_id=quotation_id)
            fu = QuotationFollowUp.objects.create(
                quotation=quotation, note=note, outcome=outcome, next_followup_date=next_date,
                created_by=request.user if request.user.is_authenticated else None,
                remind_at=remind_at if request.user.is_authenticated else None,   # reminders need an author to notify
            )
            if is_ajax:
                from django.utils import timezone as _tz
                return JsonResponse({
                    'success': True,
                    'followup': {
                        'id': fu.id,
                        'can_delete': fu.can_be_deleted_by(request.user),
                        'note': fu.note,
                        'outcome': fu.get_outcome_display(),
                        'next_followup_date': fu.next_followup_date.strftime('%d %b %Y') if fu.next_followup_date else '',
                        'remind_at': remind_at_display(fu.remind_at),
                        'created_by': (fu.created_by.get_full_name() or fu.created_by.get_username()) if fu.created_by else '',
                        'created_at': _tz.localtime(fu.created_at).strftime('%d %b %Y, %I:%M %p'),
                    },
                })
            messages.success(request, 'Follow-up added.')
            return redirect('view_quotation_details', quotation_id=quotation_id)

        elif action == 'delete_followup':
            # Only the author or staff may remove a follow-up; it must belong to this quotation.
            is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
            fu = None
            try:
                fu = quotation.followups.select_related('created_by').filter(pk=int(request.POST.get('followup_id') or 0)).first()
            except (TypeError, ValueError):
                fu = None
            if fu is None:
                if is_ajax:
                    return JsonResponse({'success': False, 'error': 'Follow-up not found.'}, status=404)
                messages.error(request, 'Follow-up not found.')
            elif not fu.can_be_deleted_by(request.user):
                if is_ajax:
                    return JsonResponse({'success': False, 'error': 'You are not allowed to delete this follow-up.'}, status=403)
                messages.error(request, 'You are not allowed to delete this follow-up.')
            else:
                fu.delete()
                if is_ajax:
                    return JsonResponse({'success': True})
                messages.success(request, 'Follow-up deleted.')
            return redirect('view_quotation_details', quotation_id=quotation_id)

        elif action == 'approve':
            quotation.status = 'Approved'
            quotation.save()
            messages.success(request, 'Quotation approved successfully!')
            return redirect('view_quotation_details', quotation_id=quotation_id)

        elif action == 'hold':
            quotation.status = 'On Hold'
            quotation.save()
            messages.warning(request, 'Quotation put on hold.')
            return redirect('view_quotation_details', quotation_id=quotation_id)

        elif action == 'add_suggested_item':
            # Reviewer accepted the agent's near-miss substitute for a line it
            # left unquoted -- the only way one of those ever reaches a
            # quotation.
            _add_suggested_item(request, quotation)
            return redirect('view_quotation_details', quotation_id=quotation_id)

        elif action == 'add_chosen_item':
            # Reviewer rejected the agent's suggestions and picked their own item.
            _add_chosen_item(request, quotation)
            return redirect('view_quotation_details', quotation_id=quotation_id)

        elif action == 'update_license_name':
            valid_keys = {k for k, _ in Quotation.LICENSE_CHOICES}
            new_license = (request.POST.get('license_name') or '').strip()
            if new_license not in valid_keys:
                messages.error(request, 'Invalid license selection.')
            else:
                quotation.license_name = new_license
                quotation.save(update_fields=['license_name'])
                messages.success(request, 'License name updated. The new name will appear on the next PDF export.')
            return redirect('view_quotation_details', quotation_id=quotation_id)

        elif action == 'approve_discount' and _can_decide_discount(request.user, quotation):
            quotation.discount_approval_status = 'APPROVED'
            update_fields = ['discount_approval_status']

            # Cascade: approving the discount is the only thing that was pausing auto-approval —
            # if pricing is otherwise clean, auto-apply full approval in this same click.
            if not has_undercost_items:
                quotation.status = 'Approved'
                update_fields.append('status')
                messages.success(request, 'Discount approved — quotation auto-approved since all prices are above minimum selling price.')
            else:
                messages.success(request, 'Discount approved. Note: one or more items are still priced below cost, so the quotation itself still needs separate approval.')

            quotation.save(update_fields=update_fields)
            QuotationLog.objects.create(
                quotation=quotation,
                user=request.user if request.user.is_authenticated else None,
                action="discount_approved",
            )
            return redirect('view_quotation_details', quotation_id=quotation_id)

        elif action == 'reject_discount' and _can_decide_discount(request.user, quotation):
            quotation.discount_approval_status = 'REJECTED'
            quotation.save(update_fields=['discount_approval_status'])
            QuotationLog.objects.create(
                quotation=quotation,
                user=request.user if request.user.is_authenticated else None,
                action="discount_rejected",
            )
            messages.warning(request, 'Discount rejected. Edit the quotation to adjust or remove the discount.')
            return redirect('view_quotation_details', quotation_id=quotation_id)

        elif action == 'manager_change_division' and _is_manager_account(request.user):
            new_div = (request.POST.get('division') or '').strip().upper()
            if new_div not in ('JUNAID', 'ALABAMA'):
                messages.error(request, 'Invalid division.')
            elif quotation.division == new_div:
                messages.info(request, 'Division is already set to that value.')
            else:
                quotation.division = new_div
                quotation.save(update_fields=['division'])
                messages.success(
                    request,
                    f'Division updated to {quotation.get_division_display()}. '
                    f'PDF exports will use that letterhead. Quotation number {quotation.quotation_number} is unchanged.',
                )
            return redirect('view_quotation_details', quotation_id=quotation_id)

    source_email = getattr(_agent_draft_for_quotation(quotation), 'tracked_email', None)

    # Prefill the send-quotation modal from the RFQ email this quotation was
    # drafted from (if any): client's address as To, anyone else the client
    # cc'd/bcc'd as Cc -- so a salesman doesn't have to retype/hunt for them.
    default_to_email = ''
    default_cc_email = ''
    if source_email:
        default_to_email = (source_email.sender or '').strip()
        our_address = (settings.EMAIL_HOST_USER or '').strip().lower()
        seen = {default_to_email.lower(), our_address} if our_address else {default_to_email.lower()}
        cc_addrs = []
        for addr in list(source_email.cc_recipients or []) + list(source_email.bcc_recipients or []):
            email_addr = (addr.get('email') or '').strip()
            if email_addr and email_addr.lower() not in seen:
                seen.add(email_addr.lower())
                cc_addrs.append(email_addr)
        default_cc_email = ', '.join(cc_addrs)

    default_send_message = _build_default_send_message(quotation, source_email)
    suggested_datasheets = _suggested_datasheets(quotation_items)

    # If a submittal was already generated from this quotation, the button
    # should take the user straight to it (View Submittal) instead of
    # offering to generate a duplicate.
    existing_submittal = quotation.generated_submittals.order_by('-created_at').first()

    followups = list(quotation.followups.select_related('created_by'))
    for _fu in followups:
        _fu.can_delete = _fu.can_be_deleted_by(request.user)

    from .quotation_creator import attach_creator_names
    creator_name = attach_creator_names([quotation])[0].creator_name   # display only

    return render(request, "so/quotations/view_quotation_details.html", {
        "creator_name": creator_name,
        "quotation": quotation,
        "quotation_items": quotation_items,
        "followups": followups,
        "followup_outcomes": __import__('so.models', fromlist=['QuotationFollowUp']).QuotationFollowUp.OUTCOME_CHOICES,
        "grand_total": grand_total,
        "discount_amount": discount_amount,
        "net_after_discount": net_after_discount,
        "discount_pending": discount_pending,
        "can_proceed": can_proceed,
        "is_incomplete_agent_quotation": is_incomplete_agent_quotation,
        "vat_amount": vat_amount,
        "grand_total_with_vat": grand_total_with_vat,
        "has_undercost_items": has_undercost_items,
        "has_zero_stock_items": has_zero_stock_items,
        "is_admin": is_admin,
        "has_zero_cost_items": has_zero_cost_items,
        "total_cost": total_cost,
        "total_margin": total_margin,
        "margin_percent": margin_percent,
        "is_manager": _is_manager_account(request.user),
        "can_decide_discount": _can_decide_discount(request.user, quotation),
        "back_url": back_url,
        "source_email": source_email,
        "source_files": _source_files(quotation, source_email),
        "agent_draft": _agent_draft_for_quotation(quotation),
        "default_to_email": default_to_email,
        "default_cc_email": default_cc_email,
        "default_send_message": default_send_message,
        "suggested_datasheets": suggested_datasheets,
        "suggested_substitutes": _suggested_substitutes(quotation),
        # Only the unquoted lines that have NO substitute block of their own
        # below -- see QuotationDraft.unmatched_item_issues(exclude_suggested).
        "agent_issue_notes": (
            _agent_draft_for_quotation(quotation).unmatched_item_issues(exclude_suggested=True)
            if _agent_draft_for_quotation(quotation) else []
        ),
        "existing_submittal": existing_submittal,
    })


@login_required
@transaction.atomic
def convert_quotation_to_sales_order(request, quotation_id):
    """
    Convert a quotation to a sales order.
    Copies all quotation data (customer, salesman, items, prices) to create a new sales order.

    Thin wrapper around so.quotation_conversion_service -- the actual
    conversion logic lives there (shared with the LPO agent's auto-create
    path, see emailagent/lpo_agent.py), so both callers behave identically.
    """
    from . import quotation_conversion_service

    quotation = get_object_or_404(Quotation, id=quotation_id)

    if quotation.converted_to_sales_order:
        messages.warning(
            request,
            f'This quotation has already been converted to Sales Order {quotation.converted_to_sales_order.order_number}.'
        )
        return redirect('view_sales_order_details', order_id=quotation.converted_to_sales_order.id)

    eligible, reason = quotation_conversion_service.check_conversion_eligibility(quotation)
    if not eligible:
        messages.error(request, reason)
        return redirect('view_quotation_details', quotation_id=quotation_id)

    try:
        username = request.user.username if request.user.is_authenticated else None
        sales_order = quotation_conversion_service.convert_quotation_to_sales_order(quotation, username=username)
        messages.success(
            request,
            f'Quotation {quotation.quotation_number} successfully converted to Sales Order {sales_order.order_number}!'
        )
        return redirect('view_sales_order_details', order_id=sales_order.id)
    except ValueError as e:
        messages.error(request, str(e))
        return redirect('view_quotation_details', quotation_id=quotation_id)
    except Exception as e:
        messages.error(request, f'An error occurred while converting quotation: {str(e)}')
        return redirect('view_quotation_details', quotation_id=quotation_id)


from django.shortcuts import render, get_object_or_404, redirect
from django.views.decorators.csrf import csrf_exempt
from django.db import transaction
from .models import Quotation, QuotationItem, Customer, Salesman, Items

@csrf_exempt
@transaction.atomic
def edit_quotation(request, quotation_id):
    quotation = get_object_or_404(Quotation, id=quotation_id)

    if request.method == 'POST':
        customer = get_object_or_404(Customer, id=request.POST.get('customer'))
        salesman = get_object_or_404(Salesman, id=request.POST.get('salesman')) if request.POST.get('salesman') else None
        customer_display_name = request.POST.get('customer_display_name', '').strip()

        # Update main quotation fields
        quotation.customer = customer
        quotation.salesman = salesman
        quotation.customer_display_name = customer_display_name if customer_display_name else None
        quotation.remarks = request.POST.get('remarks', '').strip() or None
        for field, value in _quotation_header_values(request.POST).items():
            setattr(quotation, field, value)

        # Discount (percentage OR fixed amount — mutually exclusive)
        discount_type = (request.POST.get('discount_type') or '').strip().upper()
        discount_value_raw = (request.POST.get('discount_value') or '').strip()

        if discount_type not in ('PERCENT', 'AMOUNT'):
            discount_type = None
            discount_value = 0.0
        else:
            try:
                discount_value = float(discount_value_raw) if discount_value_raw else 0.0
            except ValueError:
                messages.error(request, 'Invalid discount value.')
                return redirect('edit_quotation', quotation_id=quotation.id)

            if discount_value < 0:
                messages.error(request, 'Discount value cannot be negative.')
                return redirect('edit_quotation', quotation_id=quotation.id)
            if discount_type == 'PERCENT' and discount_value > 100:
                messages.error(request, 'Discount percentage cannot exceed 100%.')
                return redirect('edit_quotation', quotation_id=quotation.id)
            if discount_value == 0:
                discount_type = None

        discount_changed = (
            discount_type != quotation.discount_type
            or discount_value != quotation.discount_value
        )

        # Get new items from POST
        item_ids = request.POST.getlist('item')  # dropdown selection
        quantities = request.POST.getlist('quantity')
        prices = request.POST.getlist('price')
        units = request.POST.getlist('unit')

        # Validate we have the same number of items, quantities, prices, and units
        if len(item_ids) != len(quantities) or len(item_ids) != len(prices) or len(item_ids) != len(units):
            messages.error(request, 'Invalid form data: mismatched item fields')
            return redirect('edit_quotation', quotation_id=quotation.id)

        # Batch-fetch all items to avoid N+1 queries inside the loop. A bare id is a Junaid item (this is what every
        # existing line posts back, so old lines are re-saved exactly as they were); 'a:<id>' is an Alabama item and
        # only an Alabama quotation may hold one.
        valid_item_ids = [iid for iid in item_ids if iid]
        items_map = resolve_items(valid_item_ids)
        if quotation.division != 'ALABAMA' and any(k == 'alabama' for k, _ in items_map.values()):
            messages.error(request, 'Alabama items can only be used on an Alabama quotation.')
            return redirect('edit_quotation', quotation_id=quotation.id)

        quotation_items = []
        has_undercost_items = False
        
        for i, (item_id, qty, price, unit) in enumerate(zip(item_ids, quantities, prices, units)):
            if not item_id:  # Skip empty items
                continue
                
            try:
                quantity = int(qty) if qty else 0
                price_val = float(price) if price else 0.0
                unit_val = unit if unit in ['pcs', 'ctn', 'roll'] else 'pcs'
                
                if quantity <= 0 or price_val < 0:
                    continue  # Skip invalid items
                    
                entry = items_map.get(item_id)
                if not entry:
                    continue
                kind, item = entry
                
                # Check if item is undercost
                undercost_limit = item.item_cost  # 10% above cost
                if price_val < undercost_limit:
                    has_undercost_items = True
                
                quotation_items.append(QuotationItem(
                    quotation=quotation,
                    **line_kwargs(kind, item),  # Link to Items (Junaid) or AlabamaItem (Alabama)
                    quantity=quantity,
                    price=price_val,
                    unit=unit_val,
                    line_total=quantity * price_val
                ))
            except (ValueError, Items.DoesNotExist):
                # Skip invalid items but continue processing others
                continue

        # Only proceed if we have valid items
        if quotation_items:
            # Recalculate totals
            total = sum(qi.line_total for qi in quotation_items)

            # Resolve discount against the subtotal (before any destructive writes)
            if discount_type == 'PERCENT':
                discount_amount = total * (discount_value / 100)
            elif discount_type == 'AMOUNT':
                if discount_value > total:
                    messages.error(request, 'Discount amount cannot exceed the quotation subtotal.')
                    return redirect('edit_quotation', quotation_id=quotation.id)
                discount_amount = discount_value
            else:
                discount_amount = 0.0

            # Remove old items
            quotation.items.all().delete()

            # Bulk create new items
            QuotationItem.objects.bulk_create(quotation_items)

            quotation.total_amount = total
            quotation.discount_type = discount_type
            quotation.discount_value = discount_value
            quotation.discount_amount = discount_amount
            quotation.grand_total = total - discount_amount

            # Any change to the discount re-opens it for manager review (leaves a previously
            # approved, unchanged discount alone).
            if discount_changed:
                quotation.discount_approval_status = 'PENDING' if discount_type else 'NOT_REQUIRED'

            # A discount that hasn't been cleared by a manager pauses auto-approval below,
            # regardless of undercost. Once approved (or there's no discount), the normal
            # undercost-only logic decides `status` exactly as it always has.
            discount_unresolved = bool(discount_type) and quotation.discount_approval_status in ('PENDING', 'REJECTED')

            # 🔥 Update status based on undercost items (suppressed while discount is unresolved)
            if discount_unresolved:
                quotation.status = 'Pending'
                if has_undercost_items:
                    status_message = 'Quotation updated! Discount awaiting manager approval, and one or more items are undercost.'
                else:
                    status_message = 'Quotation updated! Discount awaiting manager approval — quotation will auto-approve once the discount is approved.'
            elif has_undercost_items:
                quotation.status = 'Pending'
                status_message = 'Quotation updated! Status changed to Pending due to undercost items.'
            else:
                quotation.status = 'Approved'
                status_message = 'Quotation updated and auto-approved! All prices are above minimum selling price.'
            
            quotation.save()
            
            messages.success(request, status_message)
        else:
            messages.error(request, 'No valid items found in the quotation')

        return redirect('view_quotation_details', quotation_id=quotation.id)

    # GET request → render form
    salesmen = Salesman.objects.all()

    # Filter Logic: Only apply if user is logged in AND is NOT a superuser/admin
    if request.user.is_authenticated and not request.user.is_superuser:
        current_username = request.user.username.lower()

        # Define Mapping: 'username' -> List of ['Name1', 'Name2']
        user_salesman_map = {
            'alabamakadhar': ['KADER'],
            'alabamamusharaf': ['MUSHARAF'],   # Multiple allowed
            'alabamaadmin': ['KADER','MUSHARAF','AIJAZ','CASH'],
            'alabamaaijaz': ['AIJAZ'],               # Single allowed
            
        }


        if current_username in user_salesman_map:
            target_names = user_salesman_map[current_username]
            
            # Build a complex query: (name contains A) OR (name contains B)
            query = Q()
            for name in target_names:
                query |= Q(salesman_name__icontains=name)
            
            salesmen = salesmen.filter(query)
    # -------------------------------------------------------------------------
    # END: Salesman Filtering Logic
    # active brands, plus the brands of the lines already on this quotation (so an old line's brand still shows)
    existing_items = [qi.catalog_item for qi in quotation.items.select_related('item', 'alabama_item') if qi.catalog_item]
    catalog_division = 'ALABAMA' if (own_catalog_enabled() and quotation.division == 'ALABAMA') else ''
    if catalog_division:
        # new lines come from the Alabama catalog; the brands of the lines already on the quotation stay selectable too
        firms = _alabama_quotable_brands()
        for it in existing_items:
            if it.item_firm is not None and it.item_firm not in firms:
                firms.append(it.item_firm)
    else:
        firms = firms_with_existing(existing_items, request.user)

    return render(request, 'so/quotations/edit_quotation.html', {
        'quotation': quotation,
        'salesmen': salesmen,
        'firms': firms,
        'catalog_division': catalog_division,
        'customer_division': 'ALABAMA' if quotation.division == 'ALABAMA' else '',
        'quotation_items': quotation.items.all(),
        'source_email': getattr(_agent_draft_for_quotation(quotation), 'tracked_email', None),
    })

import os
import requests
from io import BytesIO
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.conf import settings

from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Image, Table, TableStyle,
    PageBreak, Frame, BaseDocTemplate, PageTemplate, KeepTogether
)
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.lib.colors import HexColor, black, white
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
# Adjust import based on your actual app name
from .models import Quotation 

# --- PDF Styles (Shared) ---
styles = getSampleStyleSheet()

if 'MainTitle' not in styles:
    styles.add(ParagraphStyle(
        name='MainTitle', 
        fontSize=18, 
        leading=22, 
        alignment=TA_CENTER, 
        spaceAfter=12, 
        fontName='Helvetica-Bold'
    ))

if 'SectionHeader' not in styles:
    styles.add(ParagraphStyle(
        name='SectionHeader', 
        fontSize=12, 
        leading=14, 
        alignment=TA_LEFT, 
        spaceAfter=6, 
        fontName='Helvetica-Bold', 
        textColor=HexColor("#FFFFFF")
    ))

if 'ItemDescription' not in styles:
    styles.add(ParagraphStyle(
        name='ItemDescription', 
        fontSize=10, 
        leading=12, 
        alignment=TA_LEFT
    ))

if 'ItemCode' not in styles:
    styles.add(ParagraphStyle(
        name='ItemCode',
        parent=styles['Normal'],
        fontSize=9,
        leading=10,
        alignment=TA_CENTER,
        wordWrap='CJK'
    ))

if 'h3' not in styles:
    styles.add(ParagraphStyle(
        name='h3',
        parent=styles['Heading3'],
        fontSize=14,
        leading=16,
        spaceAfter=12,
        fontName='Helvetica-Bold'
    ))

# --- Dynamic Template Class ---
class QuotationPDFTemplate(BaseDocTemplate):
    """
    Dynamic template that accepts company details and theme colors.
    """
    def __init__(self, filename, company_config, theme_config, **kwargs):
        self.company_name = company_config.get('name', "JUNAID SANITARY & ELECTRICAL REQUISITES TRADING LLC")
        self.company_address = company_config.get('address', "Dubai Investment Parks 2, Dubai, UAE")
        self.company_contact = company_config.get('contact', "Email: sales@junaid.ae | Phone: +97142367723")
        self.logo_url = company_config.get('logo_url')
        self.local_logo_path = company_config.get('local_logo_path')
        
        self.theme_color = theme_config.get('primary', HexColor('#2C5530'))
        
        self.page_count = 1 
        self.logo_image = None
        
        kwargs.setdefault('bottomMargin', 1.0 * inch)
        super().__init__(filename, **kwargs)
        
        self.logo_image = self._get_logo()

        top_margin = 1.75 * inch
        bottom_margin = 1.0 * inch
        
        frame = Frame(
            self.leftMargin,
            self.bottomMargin,
            self.width,
            self.height - top_margin - bottom_margin,
            leftPadding=0,
            rightPadding=0,
            bottomPadding=0,
            topPadding=0,
            id='normal'
        )
        
        template = PageTemplate(id='QuotationPage', frames=[frame], onPage=self.on_page)
        self.addPageTemplates([template])

    def _get_logo(self):
        # Try URL first
        if self.logo_url:
            try:
                response_img = requests.get(self.logo_url, timeout=5)
                if response_img.status_code == 200:
                    return Image(BytesIO(response_img.content), width=1.5*inch, height=0.5*inch)
            except Exception:
                pass
        
        # Try Local fallback
        if self.local_logo_path:
            try:
                if os.path.exists(self.local_logo_path):
                    return Image(self.local_logo_path, width=1.5*inch, height=0.5*inch)
            except Exception:
                pass
        return None

    def on_page(self, canvas, doc):
        self._header(canvas, doc)
        self._footer(canvas, doc)

    def _header(self, canvas, doc):
        canvas.saveState()
        
        header_content = []
        company_text = f'{self.company_name}\n{self.company_address}\n{self.company_contact}'
        
        if self.logo_image:
            header_content.append([self.logo_image, company_text])
        else:
            header_content.append(['', company_text])

        header_table = Table(header_content, colWidths=[1.7*inch, 5.8*inch])
        header_table.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
            ('FONTNAME', (1, 0), (1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (1, 0), (1, 0), 9),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 12),
        ]))
        
        w, h = header_table.wrap(doc.width, doc.topMargin)
        header_table.drawOn(canvas, doc.leftMargin, doc.height + doc.topMargin - h)

        # Line color based on theme
        canvas.setStrokeColor(self.theme_color)
        canvas.setLineWidth(2)
        canvas.line(doc.leftMargin, doc.height + doc.topMargin - h - 5, 
                   doc.leftMargin + doc.width, doc.height + doc.topMargin - h - 5)
        
        canvas.restoreState()

    def _footer(self, canvas, doc):
        canvas.saveState()
        
        footer_text = Paragraph(f"Thank you for your business! | {self.company_name}", styles['Normal'])
        page_num_text = Paragraph(f"Page {canvas.getPageNumber()} of {self.page_count}", styles['Normal'])
        
        footer_table = Table([[footer_text, page_num_text]], colWidths=[doc.width/2, doc.width/2])
        footer_table.setStyle(TableStyle([
            ('ALIGN', (0, 0), (0, 0), 'LEFT'),
            ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('FONTSIZE', (0, 0), (-1, -1), 8),
        ]))
        
        w, h = footer_table.wrap(doc.width, doc.bottomMargin)
        footer_table.drawOn(canvas, doc.leftMargin, h + 0.2*inch)
        
        canvas.restoreState()
    
    def afterFlowable(self, flowable):
        self.page_count = self.page

# ==========================================
# 1. MAIN DISPATCHER VIEW
# ==========================================
def export_quotation_to_pdf(request, quotation_id):
    quotation = get_object_or_404(Quotation, id=quotation_id)

    if quotation.discount_approval_status not in ('NOT_REQUIRED', 'APPROVED'):
        messages.error(request, 'This quotation has a discount pending manager approval and cannot be exported yet.')
        return redirect('view_quotation_details', quotation_id=quotation_id)

    # Setup Response
    response = HttpResponse(content_type='application/pdf')
    filename = f"Quotation_{quotation.quotation_number}_{quotation.quotation_date.strftime('%Y%m%d')}.pdf"
    # ?inline=1 opens the PDF in the browser (View PDF); without it the PDF downloads exactly as before.
    disposition = 'inline' if request.GET.get('inline') == '1' else 'attachment'
    response['Content-Disposition'] = f'{disposition}; filename="{filename}"'

    response.write(_render_quotation_pdf(quotation))
    return response


def _render_quotation_pdf(quotation):
    """PDF bytes for a quotation: the new letterhead design, falling back to the old per-division generators if the
    new one fails for any reason (so an export or email never breaks because of the redesign)."""
    import logging
    try:
        from .quotation_pdf_new import build_so_quotation_pdf
        return build_so_quotation_pdf(quotation)
    except Exception:
        logging.getLogger(__name__).exception(
            'New quotation PDF failed for %s; using the old layout', quotation.quotation_number)
    buffer = BytesIO()
    if quotation.division == 'ALABAMA':
        generate_alabama_quotation(buffer, quotation)
    else:
        generate_junaid_quotation(buffer, quotation)
    pdf_content = buffer.getvalue()
    buffer.close()
    return pdf_content


_DATASHEET_SUGGESTIONS_PER_ITEM = 3  # cap noise -- see docstring below


def _suggested_datasheets(quotation_items):
    """Best-effort datasheet suggestions from the Submittal module's material
    library (submittal.models.SubmittalMaterial) for a quotation's items.

    There is no shared key between so.Items and SubmittalMaterial -- catalog
    item_code is our own internal SKU numbering, model_no is the
    manufacturer's own model number, and SubmittalMaterial only covers 47
    Pegler items as of writing -- so this is only ever a rough suggestion
    (brand match + shared description keywords), capped to the top
    _DATASHEET_SUGGESTIONS_PER_ITEM candidates per quotation item so one
    generic item (e.g. "Gate Valve") doesn't flood the list with every
    same-named model in the library. The caller must present these as
    unchecked checkboxes for a human to confirm -- never auto-attach --
    since a shared keyword (e.g. "pressure") can match an unrelated product
    (a pressure gauge suggested for a pressure-reducing valve).
    Returns a list of dicts sorted by (matched_item, -score)."""
    import re
    from submittal.models import SubmittalMaterial

    materials = list(SubmittalMaterial.objects.exclude(technical_pdf='').select_related('brand'))
    if not materials:
        return []

    stopwords = {'with', 'type', 'size', 'inch', 'inches'}

    def keywords(text):
        return {
            w for w in re.findall(r'[a-zA-Z]+', (text or '').lower())
            if len(w) >= 4 and w not in stopwords
        }

    suggestions = []
    for qi in quotation_items:
        item = getattr(qi, 'catalog_item', None)
        if not item:
            continue
        item_brand = (item.item_firm or '').upper()
        item_kw = keywords(item.item_description)
        item_candidates = []
        for material in materials:
            brand_name = material.brand.name if material.brand_id else ''
            brand_word = brand_name.upper().split()[0] if brand_name else ''
            if not brand_word or brand_word not in item_brand:
                continue
            description = material.get('item_description', '')
            overlap = item_kw & keywords(description)
            if not overlap:
                continue
            item_candidates.append({
                'material': material,
                'description': description,
                'matched_item': item.item_description,
                'score': len(overlap),
            })
        item_candidates.sort(key=lambda s: -s['score'])
        suggestions.extend(item_candidates[:_DATASHEET_SUGGESTIONS_PER_ITEM])
    return suggestions


def _default_brand_notice_items(source_email):
    """Requirement items from the RFQ email a quotation was drafted from
    (`source_email`) where the customer did NOT state a brand and the
    quotation-drafting agent quoted our own standard/default brand for that
    item's category instead (see DEFAULT_BRAND_NOTE_PREFIX in
    emailagent/quotation_agent.py). Returns [(description, brand), ...] --
    used to tell the client this happened when the quotation is emailed to
    them, so nothing is silently substituted without their knowledge."""
    if not source_email:
        return []
    from emailagent.quotation_agent import DEFAULT_BRAND_NOTE_PREFIX
    return [
        (item.description, item.matched_item.item_firm)
        for item in source_email.items.select_related('matched_item').all()
        if item.matched_item_id and DEFAULT_BRAND_NOTE_PREFIX in (item.match_notes or '')
    ]


def _unmatched_no_brand_items(source_email):
    """Requirement items from the RFQ email a quotation was drafted from
    (`source_email`) where the customer did NOT state a brand and the
    quotation-drafting agent could not find any confident catalog match at
    all (unlike _default_brand_notice_items above, there's no standard/default
    brand for this item's category to fall back on) -- these items are left
    off the quotation entirely (see the "Could not auto-match" note added to
    quotation.remarks in emailagent/quotation_agent.py's draft_quotation).
    Returns [description, ...] -- used to ask the client for a brand on these
    when the quotation is emailed to them, so a silently-dropped line doesn't
    go unnoticed."""
    if not source_email:
        return []
    return [
        item.description
        for item in source_email.items.all()
        if not item.matched_item_id and not (item.brand or '').strip()
    ]


def _accepted_substitute_items(source_email):
    """Requirement items where a reviewer accepted the agent's near-miss
    SUBSTITUTE on the quotation screen (see _add_suggested_item and
    SUBSTITUTE_ACCEPTED_NOTE_PREFIX) -- the customer asked for one thing and
    the quotation offers something slightly different. Returns
    [(description, substitute_description), ...], used to say so when the
    quotation is emailed, on the same principle as _default_brand_notice_items
    above: nothing is substituted without the client's knowledge."""
    if not source_email:
        return []
    from emailagent.quotation_agent import SUBSTITUTE_ACCEPTED_NOTE_PREFIX
    return [
        (item.description, item.matched_item.item_description)
        for item in source_email.items.select_related('matched_item').all()
        if item.matched_item_id and SUBSTITUTE_ACCEPTED_NOTE_PREFIX in (item.match_notes or '')
    ]


def _build_default_send_message(quotation, source_email):
    """The default text pre-filled into the "Send Quotation" email body --
    shared between the modal prefill (view_quotation_details) and the
    fallback used if a user submits the send form with the message left
    blank (send_quotation_email), so both stay in sync. Automatically calls
    out any item(s) quoted under our own default brand because the customer
    didn't specify one (see _default_brand_notice_items above), any item(s)
    quoted as a reviewer-accepted substitute for something we don't stock (see
    _accepted_substitute_items above), and any item(s) that couldn't be quoted
    at all for the same reason (see _unmatched_no_brand_items above)."""
    company = 'Alabama' if quotation.division == 'ALABAMA' else 'Junaid World'
    display_name = quotation.customer_print_name if quotation.customer_id else (quotation.customer_display_name or '')
    date_str = quotation.quotation_date.strftime('%d-%m-%Y') if quotation.quotation_date else ''

    lines = [f"Dear {display_name},", ""]
    if source_email:
        lines.append(f"Please find attached our quotation {quotation.quotation_number} in response to your enquiry.")
    else:
        lines.append(f"Please find attached our quotation {quotation.quotation_number}" + (f" dated {date_str}." if date_str else "."))

    brand_items = _default_brand_notice_items(source_email)
    if brand_items:
        lines.append("")
        lines.append(
            "We would like to highlight that the brand was not specified in your enquiry for the following "
            "item(s). As no specific brand was mentioned, we have provided the quotation based on our "
            "currently available brand:"
        )
        lines.append("")
        for description, brand in brand_items:
            lines.append(f"{description}: {brand}")
        lines.append("")
        lines.append(
            "Kindly review the quoted brand and let us know if you require any specific brand. If you would "
            "like to change the brand, we can revise the quotation accordingly."
        )

    substitute_items = _accepted_substitute_items(source_email)
    if substitute_items:
        lines.append("")
        lines.append(
            "Please also note that for the following item(s) the exact product requested was not "
            "available, and we have quoted the closest alternative we currently stock:"
        )
        lines.append("")
        for description, substitute in substitute_items:
            lines.append(f"{description}: quoted as {substitute}")
        lines.append("")
        lines.append(
            "Kindly confirm that this alternative is acceptable, and we will be happy to revise the "
            "quotation if you require the original specification."
        )

    unmatched_items = _unmatched_no_brand_items(source_email)
    if unmatched_items:
        lines.append("")
        lines.append(
            "We would also like to highlight that no brand/manufacturer was specified in your enquiry for the "
            "following item(s), and we could not identify a suitable match without one, so it has not been "
            "included in the attached quotation -- kindly specify the brand you require so we can quote it "
            "separately:"
        )
        lines.append("")
        for description in unmatched_items:
            lines.append(description)

    lines += [
        "",
        "Should you have any questions or require any modifications to the quotation, please feel free to contact us.",
        "",
        f"Regards,\n{company}",
    ]
    return "\n".join(lines)


def send_quotation_email(request, quotation_id):
    """Manual "Send Quotation" action -- emails the quotation PDF to a
    client-supplied address. Never triggered automatically; only fires when
    a user submits the send form from view_quotation_details."""
    quotation = get_object_or_404(Quotation, id=quotation_id)

    if request.method != 'POST':
        return redirect('view_quotation_details', quotation_id=quotation_id)

    can_proceed = (quotation.status == 'Approved') and quotation.discount_approval_status in ('NOT_REQUIRED', 'APPROVED')
    if not can_proceed:
        messages.error(request, 'This quotation must be approved (and any discount cleared) before it can be sent to the client.')
        return redirect('view_quotation_details', quotation_id=quotation_id)

    to_raw = request.POST.get('to_email', '').strip()
    cc_raw = request.POST.get('cc_email', '').strip()
    custom_message = request.POST.get('message', '').strip()

    to_list = [e.strip() for e in to_raw.split(',') if e.strip()]
    cc_list = [e.strip() for e in cc_raw.split(',') if e.strip()]

    if not to_list:
        messages.error(request, 'Please enter the client email address.')
        return redirect('view_quotation_details', quotation_id=quotation_id)

    from django.core.validators import validate_email
    from django.core.exceptions import ValidationError
    try:
        for addr in to_list + cc_list:
            validate_email(addr)
    except ValidationError:
        messages.error(request, 'One or more email addresses are invalid.')
        return redirect('view_quotation_details', quotation_id=quotation_id)

    if not settings.EMAIL_HOST_USER or not settings.EMAIL_HOST_PASSWORD:
        messages.error(request, 'Outbound email is not configured. Set EMAIL_HOST_USER / EMAIL_HOST_PASSWORD in .env.')
        return redirect('view_quotation_details', quotation_id=quotation_id)

    from emailagent import supervisor
    from emailagent.models import AgentRun
    source_email = getattr(_agent_draft_for_quotation(quotation), 'tracked_email', None)
    send_recorder = supervisor.AgentRunRecorder(AgentRun.AGENT_SEND, tracked_email=source_email, quotation=quotation)

    pdf_content = _render_quotation_pdf(quotation)

    company ='Alabama' if quotation.division == 'ALABAMA' else 'Junaid World'
    subject = f"Quotation {quotation.quotation_number} from {company}"
    body = custom_message or _build_default_send_message(quotation, source_email)
    filename = f"Quotation_{quotation.quotation_number}_{quotation.quotation_date.strftime('%Y%m%d')}.pdf"

    # This email is sent over plain SMTP, not through the watched Gmail
    # account/API -- Gmail therefore has no record of it, so if the client
    # replies, Gmail may assign that reply a brand-new thread_id instead of
    # linking it to the original enquiry's thread (observed to cause a
    # customer's brand-change reply to be treated as an unrelated new
    # enquiry and quoted twice). Setting our own Message-ID here -- and
    # saving it below -- lets emailagent/services.py recognize a reply to
    # THIS email by its In-Reply-To/References headers even when Gmail's
    # thread_id disagrees. Also chaining In-Reply-To/References to the
    # original enquiry's own Message-ID (when known) gives mail clients a
    # second, standard way to keep the conversation threaded on their end.
    from email.utils import make_msgid
    msgid_domain = (settings.DEFAULT_FROM_EMAIL or 'junaid.ae').split('@')[-1] or 'junaid.ae'
    outbound_message_id = make_msgid(domain=msgid_domain)
    email_headers = {'Message-ID': outbound_message_id}
    if source_email:
        orig_message_id = next(
            (h.get('value') for h in (source_email.raw_headers or [])
             if (h.get('name') or '').lower() == 'message-id' and h.get('value')),
            '',
        )
        # IMAP/Outlook headers can arrive folded (e.g. '\r\n <id@host>') --
        # keep only the bare <id>, since header values can't hold newlines.
        import re
        match = re.search(r'<[^<>\s]+>', orig_message_id)
        orig_message_id = match.group(0) if match else ' '.join(orig_message_id.split())
        if orig_message_id:
            email_headers['In-Reply-To'] = orig_message_id
            email_headers['References'] = orig_message_id

    from django.core.mail import EmailMessage
    email = EmailMessage(
        subject=subject,
        body=body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=to_list,
        cc=cc_list or None,
        reply_to=[settings.DEFAULT_FROM_EMAIL],
        headers=email_headers,
    )
    email.attach(filename, pdf_content, 'application/pdf')

    # Datasheets suggested from the Submittal module's material library
    # (checked by the user in the modal -- see _suggested_datasheets) plus
    # any files manually attached, since not every brand/item has a
    # datasheet in that library yet (only 47 Pegler materials are loaded as
    # of writing) -- the manual upload is the reliable fallback.
    extra_attachment_names = []
    failed_datasheets = []
    material_ids = request.POST.getlist('datasheet_material_ids')
    if material_ids:
        from submittal.models import SubmittalMaterial
        for material in (SubmittalMaterial.objects.filter(id__in=material_ids)
                          .exclude(technical_pdf='').select_related('brand')):
            try:
                with material.technical_pdf.open('rb') as f:
                    datasheet_name = f"{material.brand.name}_{material.model_no}_Datasheet.pdf".replace(' ', '_')
                    email.attach(datasheet_name, f.read(), 'application/pdf')
                extra_attachment_names.append(datasheet_name)
            except Exception:
                failed_datasheets.append(f"{material.brand.name} {material.model_no}")

    for uploaded in request.FILES.getlist('attachments'):
        email.attach(uploaded.name, uploaded.read(), uploaded.content_type)
        extra_attachment_names.append(uploaded.name)

    if failed_datasheets:
        messages.warning(
            request,
            f"Could not attach datasheet file(s) for: {', '.join(failed_datasheets)} (file missing on "
            "server) -- sending the rest without them.",
        )

    try:
        email.send(fail_silently=False)
    except Exception as e:
        send_recorder.fail(e)
        send_recorder.finish()
        messages.error(request, f'Failed to send quotation: {e}')
        return redirect('view_quotation_details', quotation_id=quotation_id)

    from django.utils import timezone
    sent_at = timezone.now()
    quotation.emailed_to = to_raw
    quotation.emailed_at = sent_at
    quotation.emailed_message_id = outbound_message_id
    quotation.save(update_fields=['emailed_to', 'emailed_at', 'emailed_message_id'])

    # File a copy in the Sent folder. Strictly after the send and deliberately
    # not allowed to fail the request: the client already has the quotation, so
    # reporting an error here would prompt a re-send and they would receive it
    # twice. A failure is recorded on the AgentRun (and warned about) instead.
    from emailagent.sent_mail import save_to_sent
    copied_to_sent = save_to_sent(email, sent_at=sent_at.timestamp())

    send_recorder.finish(
        summary=f"sent to {', '.join(to_list)}" + (f" (cc: {', '.join(cc_list)})" if cc_list else "") +
                (f" with {len(extra_attachment_names)} extra attachment(s)" if extra_attachment_names else "") +
                f" by {request.user.get_username()}" +
                ("" if copied_to_sent else " -- copy to Sent folder FAILED"),
        issues=None if copied_to_sent else [
            "The quotation was delivered, but a copy could not be filed in the Sent folder -- "
            "check the IMAP settings/credentials for the sending account."
        ],
    )
    messages.success(request, f'Quotation sent to {", ".join(to_list)}.')
    if not copied_to_sent:
        messages.warning(
            request,
            'The quotation was sent successfully, but a copy could not be saved to the Sent folder, '
            'so it will not appear there. No need to resend -- the client has received it.',
        )
    return redirect('view_quotation_details', quotation_id=quotation_id)


def export_quotation_to_excel(request, quotation_id):
    """Export a single quotation to Excel (.xlsx)."""
    import openpyxl
    from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
    from openpyxl.utils import get_column_letter

    quotation = get_object_or_404(Quotation, id=quotation_id)

    if quotation.discount_approval_status not in ('NOT_REQUIRED', 'APPROVED'):
        messages.error(request, 'This quotation has a discount pending manager approval and cannot be exported yet.')
        return redirect('view_quotation_details', quotation_id=quotation_id)

    quotation_items = quotation.items.select_related('item', 'alabama_item').all()

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"Quotation_{quotation.quotation_number[:30]}"

    # Styles
    header_font = Font(name='Arial', size=16, bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="2C3E50", end_color="2C3E50", fill_type="solid")
    header_alignment = Alignment(horizontal="center", vertical="center")
    table_header_font = Font(name='Arial', size=11, bold=True, color="FFFFFF")
    table_header_fill = PatternFill(start_color="34495E", end_color="34495E", fill_type="solid")
    table_header_alignment = Alignment(horizontal="center", vertical="center")
    thin_border = Border(
        left=Side(style='thin'), right=Side(style='thin'),
        top=Side(style='thin'), bottom=Side(style='thin')
    )
    thick_border = Border(
        left=Side(style='thin'), right=Side(style='thin'),
        top=Side(style='thick'), bottom=Side(style='thin')
    )
    currency_format = '#,##0.00'

    row_num = 1

    # Header
    ws.merge_cells(f'A{row_num}:G{row_num}')
    company_cell = ws[f'A{row_num}']
    company_cell.value = "QUOTATION"
    company_cell.font = header_font
    company_cell.fill = header_fill
    company_cell.alignment = header_alignment
    ws.row_dimensions[row_num].height = 30
    row_num += 2

    # Quotation info
    display_name = quotation.customer_print_name
    order_info = [
        ("Quotation Number:", quotation.quotation_number),
        ("Date:", quotation.quotation_date.strftime("%d-%m-%Y")),
        ("Customer:", display_name),
        ("Customer Code:", quotation.customer.customer_code),
        ("Salesman:", quotation.salesman.salesman_name if quotation.salesman else "N/A"),
        ("Division:", quotation.division or "N/A"),
    ]
    for label, value in order_info:
        ws[f'A{row_num}'] = label
        ws[f'A{row_num}'].font = Font(bold=True, size=10)
        ws[f'B{row_num}'] = value
        ws[f'B{row_num}'].font = Font(size=10)
        ws.merge_cells(f'B{row_num}:D{row_num}')
        row_num += 1

    if quotation.remarks:
        row_num += 1
        ws[f'A{row_num}'] = "Remarks:"
        ws[f'A{row_num}'].font = Font(bold=True, size=10)
        row_num += 1
        ws[f'A{row_num}'] = quotation.remarks
        ws.merge_cells(f'A{row_num}:G{row_num}')
        ws[f'A{row_num}'].alignment = Alignment(wrap_text=True, vertical="top")
        row_num += 1

    row_num += 1

    # Items table header
    headers = ['S.No', 'Item Code', 'Item Description', 'Qty', 'Unit', 'Unit Price', 'Total']
    col_widths = [8, 15, 40, 10, 8, 15, 15]
    for col_num, (header, width) in enumerate(zip(headers, col_widths), 1):
        cell = ws.cell(row=row_num, column=col_num, value=header)
        cell.font = table_header_font
        cell.fill = table_header_fill
        cell.alignment = table_header_alignment
        cell.border = thin_border
        ws.column_dimensions[get_column_letter(col_num)].width = width
    row_num += 1

    # Item rows
    subtotal = 0.0
    for idx, qi in enumerate(quotation_items, 1):
        line_total = qi.quantity * qi.price
        subtotal += line_total
        desc = qi.catalog_item.item_description if qi.catalog_item else "N/A"
        code = qi.catalog_item.item_code if qi.catalog_item else "N/A"
        row_data = [idx, code, desc, qi.quantity, qi.unit or 'pcs', float(qi.price), float(line_total)]
        for col_num, value in enumerate(row_data, 1):
            cell = ws.cell(row=row_num, column=col_num, value=value)
            cell.border = thin_border
            cell.alignment = Alignment(
                horizontal="center" if col_num in [1, 4, 5] else "left",
                vertical="center"
            )
            if col_num in [6, 7]:
                cell.number_format = currency_format
                cell.alignment = Alignment(horizontal="right", vertical="center")
        row_num += 1

    # Summary
    row_num += 1
    vat_rate = 0.05
    vat_amount = round(subtotal * vat_rate, 2)
    grand_total = round(subtotal + vat_amount, 2)

    ws[f'E{row_num}'] = "Subtotal:"
    ws[f'E{row_num}'].font = Font(bold=True, size=10)
    ws[f'E{row_num}'].alignment = Alignment(horizontal="right")
    ws[f'G{row_num}'] = float(subtotal)
    ws[f'G{row_num}'].number_format = currency_format
    ws[f'G{row_num}'].font = Font(bold=True, size=10)
    ws[f'G{row_num}'].border = thick_border
    row_num += 1

    ws[f'E{row_num}'] = f"VAT ({vat_rate:.0%}):"
    ws[f'E{row_num}'].font = Font(size=10)
    ws[f'E{row_num}'].alignment = Alignment(horizontal="right")
    ws[f'G{row_num}'] = float(vat_amount)
    ws[f'G{row_num}'].number_format = currency_format
    ws[f'G{row_num}'].border = thin_border
    row_num += 1

    ws[f'E{row_num}'] = "Grand Total:"
    ws[f'E{row_num}'].font = Font(bold=True, size=12)
    ws[f'E{row_num}'].alignment = Alignment(horizontal="right")
    ws[f'G{row_num}'] = float(grand_total)
    ws[f'G{row_num}'].number_format = currency_format
    ws[f'G{row_num}'].font = Font(bold=True, size=12, color="2C3E50")
    ws[f'G{row_num}'].fill = PatternFill(start_color="E8F5E9", end_color="E8F5E9", fill_type="solid")
    ws[f'G{row_num}'].border = thin_border

    # Response
    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    filename = f"Quotation_{quotation.quotation_number}_{quotation.quotation_date.strftime('%Y%m%d')}.xlsx"
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    wb.save(response)
    return response

# ==========================================
# 2. JUNAID GENERATOR (Green/White Theme)
# ==========================================
LICENSE_NAME_MAP = {
    'JUNAID_SME': "JUNAID SANITARY AND ELECTRICAL REQUISITES TRADING L.L.C - DUBAI BRANCH",
    'JUNAID_MAT': "JUNAID SANITARY & ELECTRICAL MATERIALS TRADING (LLC.) (DUBAI BR)",
}

def generate_junaid_quotation(buffer, quotation):
    quotation_items = quotation.items.select_related('item', 'alabama_item').all()

    company_display_name = LICENSE_NAME_MAP.get(
        quotation.license_name or 'JUNAID_SME',
        "JUNAID SANITARY AND ELECTRICAL REQUISITES TRADING L.L.C - DUBAI BRANCH"
    )

    # --- CONFIGURATION ---
    company_config = {
        'name': company_display_name,
        'address': "Dubai Investment Parks 2, Dubai, UAE",
        'contact': "Email: sales@junaid.ae | Phone: +97142367723",
        'logo_url': "https://junaidworld.com/wp-content/uploads/2023/09/footer-logo.png.webp",
        'local_logo_path': os.path.join(settings.BASE_DIR, 'static', 'images', 'footer-logo.png.webp')
    }
    
    # Colors
    PRIMARY_COLOR = HexColor('#2C5530')  # Dark Green
    SECONDARY_COLOR = HexColor('#4A7C59') # Light Green
    ROW_BG_COLOR = HexColor('#F0F7F4')    # Very light green
    
    theme_config = {'primary': PRIMARY_COLOR}

    # --- DOCUMENT SETUP ---
    main_table_width = 7.2 * inch 
    doc = QuotationPDFTemplate(
        buffer,
        company_config=company_config,
        theme_config=theme_config,
        pagesize=A4,
        rightMargin=0.5*inch,
        leftMargin=0.5*inch,
        topMargin=0.5*inch,
        bottomMargin=1.0*inch
    )
    
    elements = []
    
    # --- Title ---
    elements.append(Spacer(1, -1.3*inch))
    title_table_data = [[Paragraph('QUOTATION', styles['MainTitle'])]]
    title_table = Table(title_table_data, colWidths=[5.2*inch, 2*inch])
    title_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ('FONTNAME', (1, 0), (1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (1, 0), (1, 0), 12),
        ('TEXTCOLOR', (1, 0), (1, 0), PRIMARY_COLOR),
    ]))
    elements.append(title_table)
    elements.append(Spacer(1, 0.1*inch))

    # --- Info Tables ---
    quotation_data = [
        [Paragraph('Quotation Details', styles['SectionHeader'])],
        [Paragraph(f'<b>Number:</b> {quotation.quotation_number}', styles['Normal'])],
        [Paragraph(f'<b>Date:</b> {quotation.quotation_date.strftime("%d-%b-%Y")}', styles['Normal'])],
    ]

    quotation_info_table = Table(quotation_data, colWidths=[main_table_width / 2])
    quotation_info_table.setStyle(TableStyle([
        ('FONTSIZE', (0, 1), (-1, -1), 10),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('TOPPADDING', (0, 1), (-1, -1), 2),
        ('GRID', (0, 0), (-1, -1), 0.5, HexColor('#808080')),
        ('BACKGROUND', (0, 0), (0, 0), SECONDARY_COLOR),
    ]))

    # Use customer_display_name if available, otherwise use customer.customer_name
    display_name = quotation.customer_print_name
    customer_data = [
        [Paragraph('Customer Information', styles['SectionHeader'])],
        [Paragraph(f'<b>Name:</b> {display_name}', styles['Normal'])],
    ]

    if quotation.salesman:
        sm = quotation.salesman
        sm_line = f'<b>Salesman:</b> {sm.salesman_name}'
        if sm.phone:
            sm_line += f'&nbsp;&nbsp;<b>Contact:</b> {sm.phone}'
        customer_data.append([Paragraph(sm_line, styles['Normal'])])
    else:
        customer_data.append([Paragraph('', styles['Normal'])])

    customer_info_table = Table(customer_data, colWidths=[main_table_width / 2])
    customer_info_table.setStyle(TableStyle([
        ('FONTSIZE', (0, 1), (-1, -1), 10),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('TOPPADDING', (0, 1), (-1, -1), 2),
        ('GRID', (0, 0), (-1, -1), 0.5, HexColor('#808080')),
        ('BACKGROUND', (0, 0), (0, 0), SECONDARY_COLOR),
    ]))

    info_table = Table([[quotation_info_table, customer_info_table]], colWidths=[main_table_width / 2, main_table_width / 2])
    info_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    elements.append(info_table)
    elements.append(Spacer(1, 0.2 * inch))

    # --- Items Table ---
    items_header = ['#', 'Item Code', 'UPC Code', 'Description', 'Qty', 'Unit Price', 'Total']
    items_data = [items_header]
    subtotal = 0.0

    for idx, item in enumerate(quotation_items, 1):
        line_total = item.quantity * item.price
        subtotal += line_total

        desc_style = styles['ItemDescription']
        description_text = getattr(item.catalog_item, 'item_description', 'No description available')
        description_para = Paragraph(description_text, desc_style)

        upc_raw = getattr(item.catalog_item, 'item_upvc', '')
        if upc_raw is None: upc_raw = ""
        upc_para = Paragraph(str(upc_raw), styles['ItemCode'])

        code_raw = getattr(item.catalog_item, 'item_code', '')
        if code_raw is None: code_raw = ""
        code_para = Paragraph(str(code_raw), styles['ItemCode'])

        items_data.append([
            str(idx),
            code_para,
            upc_para,
            description_para,
            f"{item.quantity} {item.unit}",
            f"AED {item.price:,.2f}",
            f"AED {line_total:,.2f}"
        ])

    items_table = Table(
        items_data,
        colWidths=[
            main_table_width * 0.05,
            main_table_width * 0.12,
            main_table_width * 0.13,
            main_table_width * 0.36,
            main_table_width * 0.07,
            main_table_width * 0.14,
            main_table_width * 0.13
        ],
        repeatRows=1
    )
    items_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), PRIMARY_COLOR),
        ('TEXTCOLOR', (0, 0), (-1, 0), white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 10),
        ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('GRID', (0, 0), (-1, -1), 0.5, HexColor('#808080')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [ROW_BG_COLOR, white]),
        ('ALIGN', (0, 1), (2, -1), 'CENTER'),
        ('ALIGN', (4, 1), (4, -1), 'CENTER'),
        ('ALIGN', (5, 1), (-1, -1), 'RIGHT'),
    ]))
    
    elements.append(items_table)
    elements.append(Spacer(1, 0.1 * inch))

    # --- Summary Table ---
    tax_rate = 0.05
    tax_amount = subtotal * tax_rate
    grand_total = subtotal + tax_amount

    summary_data = [
        ['Subtotal:', f"AED {subtotal:,.2f}"],
        [f'VAT ({tax_rate:.0%}):', f"AED {tax_amount:,.2f}"],
        ['Grand Total:', f"AED {grand_total:,.2f}"],
    ]
    summary_table = Table(summary_data, colWidths=[main_table_width * 0.5, main_table_width * 0.5])
    summary_table.setStyle(TableStyle([
        ('ALIGN', (0, 0), (-1, -1), 'RIGHT'),
        ('FONTNAME', (0, 0), (-1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 0), (-1, -1), 10),
        ('GRID', (0, 0), (-1, -1), 0.5, HexColor('#808080')),
        ('FONTNAME', (0, 2), (-1, 2), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 2), (-1, 2), 12),
        ('BACKGROUND', (0, 2), (-1, 2), PRIMARY_COLOR),
        ('TEXTCOLOR', (0, 2), (-1, 2), white),
    ]))
    
    summary_wrapper = Table([[summary_table]], colWidths=[main_table_width])
    summary_wrapper.setStyle(TableStyle([
        ('ALIGN', (0, 0), (-1, -1), 'RIGHT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    
    elements.append(KeepTogether(summary_wrapper))
    elements.append(Spacer(1, 0.3 * inch))
    
    # --- Remarks & Terms ---
    if hasattr(quotation, 'remarks') and quotation.remarks:
        remarks_section = [
            Paragraph("Remarks:", styles['h3']),
            Paragraph(quotation.remarks, styles['Normal']),
            Spacer(1, 0.2 * inch)
        ]
        elements.extend(remarks_section)

    terms_section = [
        Paragraph("Terms & Conditions:", styles['h3'])
    ]
    terms = [
        "1. This quotation is valid as Agreed.",
        "2. Prices are subject to change without prior notice after the validity period.",
        "3. Delivery timelines will be confirmed upon order confirmation.",
        "4. This is a system-generated document and does not require a signature.",
    ]
    for term in terms:
        terms_section.append(Paragraph(term, styles['Normal']))
    
    elements.extend(terms_section)
    
    doc.multiBuild(elements)

# ==========================================
# 3. ALABAMA GENERATOR (Red/Black Theme)
# ==========================================
def generate_alabama_quotation(buffer, quotation):
    quotation_items = quotation.items.select_related('item', 'alabama_item').all()
    
    # --- CONFIGURATION ---
    company_config = {
        'name': "ALABAMA BUILDING MATERIALS TRADING", # Or full legal name
        'address': "Dubai Investment Parks 2, Dubai, UAE",
        'contact': "Email: sales@alabamauae.com", # Update if needed
        'logo_url': "https://alabamauae.com/alabama4.png",
        'local_logo_path': os.path.join(settings.BASE_DIR, 'static', 'images', 'alabama-logo.png')
    }
    
    # Colors (Red & Black Theme)
    PRIMARY_COLOR = HexColor("#211F1F")  # Dark Red
    SECONDARY_COLOR = HexColor('#211F1F') # Black/Dark Grey
    ROW_BG_COLOR = HexColor('#FFF5F5')    # Very light red for rows
    
    theme_config = {'primary': PRIMARY_COLOR}

    # --- DOCUMENT SETUP ---
    main_table_width = 7.2 * inch 
    doc = QuotationPDFTemplate(
        buffer,
        company_config=company_config,
        theme_config=theme_config,
        pagesize=A4,
        rightMargin=0.5*inch,
        leftMargin=0.5*inch,
        topMargin=0.5*inch,
        bottomMargin=1.0*inch
    )
    
    elements = []
    
    # --- Title ---
    elements.append(Spacer(1, -1.3*inch))
    title_table_data = [[Paragraph('QUOTATION', styles['MainTitle'])]]
    title_table = Table(title_table_data, colWidths=[5.2*inch, 2*inch])
    title_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ('FONTNAME', (1, 0), (1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (1, 0), (1, 0), 12),
        ('TEXTCOLOR', (1, 0), (1, 0), PRIMARY_COLOR),
    ]))
    elements.append(title_table)
    elements.append(Spacer(1, 0.1*inch))

    # --- Info Tables ---
    quotation_data = [
        [Paragraph('Quotation Details', styles['SectionHeader'])],
        [Paragraph(f'<b>Number:</b> {quotation.quotation_number}', styles['Normal'])],
        [Paragraph(f'<b>Date:</b> {quotation.quotation_date.strftime("%d-%b-%Y")}', styles['Normal'])],
    ]

    quotation_info_table = Table(quotation_data, colWidths=[main_table_width / 2])
    quotation_info_table.setStyle(TableStyle([
        ('FONTSIZE', (0, 1), (-1, -1), 10),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('TOPPADDING', (0, 1), (-1, -1), 2),
        ('GRID', (0, 0), (-1, -1), 0.5, HexColor('#808080')),
        ('BACKGROUND', (0, 0), (0, 0), PRIMARY_COLOR), # Use Red for headers
    ]))

    # Use customer_display_name if available, otherwise use customer.customer_name
    display_name = quotation.customer_print_name
    customer_data = [
        [Paragraph('Customer Information', styles['SectionHeader'])],
        [Paragraph(f'<b>Name:</b> {display_name}', styles['Normal'])],
    ]

    if quotation.salesman:
        sm = quotation.salesman
        sm_line = f'<b>Salesman:</b> {sm.salesman_name}'
        if sm.phone:
            sm_line += f'&nbsp;&nbsp;<b>Contact:</b> {sm.phone}'
        customer_data.append([Paragraph(sm_line, styles['Normal'])])
    else:
        customer_data.append([Paragraph('', styles['Normal'])])

    customer_info_table = Table(customer_data, colWidths=[main_table_width / 2])
    customer_info_table.setStyle(TableStyle([
        ('FONTSIZE', (0, 1), (-1, -1), 10),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('TOPPADDING', (0, 1), (-1, -1), 2),
        ('GRID', (0, 0), (-1, -1), 0.5, HexColor('#808080')),
        ('BACKGROUND', (0, 0), (0, 0), PRIMARY_COLOR), # Use Red for headers
    ]))

    info_table = Table([[quotation_info_table, customer_info_table]], colWidths=[main_table_width / 2, main_table_width / 2])
    info_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    elements.append(info_table)
    elements.append(Spacer(1, 0.2 * inch))

    # --- Items Table ---
    items_header = ['#', 'Item Code', 'UPC Code', 'Description', 'Qty', 'Unit Price', 'Total']
    items_data = [items_header]
    subtotal = 0.0

    for idx, item in enumerate(quotation_items, 1):
        line_total = item.quantity * item.price
        subtotal += line_total

        desc_style = styles['ItemDescription']
        # Set text color to black/grey for readability
        desc_style.textColor = black 
        
        description_text = getattr(item.catalog_item, 'item_description', 'No description available')
        description_para = Paragraph(description_text, desc_style)

        upc_raw = getattr(item.catalog_item, 'item_upvc', '')
        if upc_raw is None: upc_raw = ""
        upc_para = Paragraph(str(upc_raw), styles['ItemCode'])

        code_raw = getattr(item.catalog_item, 'item_code', '')
        if code_raw is None: code_raw = ""
        code_para = Paragraph(str(code_raw), styles['ItemCode'])

        items_data.append([
            str(idx),
            code_para,
            upc_para,
            description_para,
            f"{item.quantity} {item.unit}",
            f"AED {item.price:,.2f}",
            f"AED {line_total:,.2f}"
        ])

    items_table = Table(
        items_data,
        colWidths=[
            main_table_width * 0.05,
            main_table_width * 0.12,
            main_table_width * 0.13,
            main_table_width * 0.36,
            main_table_width * 0.07,
            main_table_width * 0.14,
            main_table_width * 0.13
        ],
        repeatRows=1
    )
    items_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), SECONDARY_COLOR), # Black Header
        ('TEXTCOLOR', (0, 0), (-1, 0), white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 10),
        ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('GRID', (0, 0), (-1, -1), 0.5, HexColor('#808080')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [ROW_BG_COLOR, white]),
        ('ALIGN', (0, 1), (2, -1), 'CENTER'),
        ('ALIGN', (4, 1), (4, -1), 'CENTER'),
        ('ALIGN', (5, 1), (-1, -1), 'RIGHT'),
        ('FONTSIZE', (0, 1), (-1, -1), 8),  # Set row content fontsize to 9
    ]))
    
    elements.append(items_table)
    elements.append(Spacer(1, 0.1 * inch))

    # --- Summary Table ---
    tax_rate = 0.05
    tax_amount = subtotal * tax_rate
    grand_total = subtotal + tax_amount

    summary_data = [
        ['Subtotal:', f"AED {subtotal:,.2f}"],
        [f'VAT ({tax_rate:.0%}):', f"AED {tax_amount:,.2f}"],
        ['Grand Total:', f"AED {grand_total:,.2f}"],
    ]
    summary_table = Table(summary_data, colWidths=[main_table_width * 0.5, main_table_width * 0.5])
    summary_table.setStyle(TableStyle([
        ('ALIGN', (0, 0), (-1, -1), 'RIGHT'),
        ('FONTNAME', (0, 0), (-1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 0), (-1, -1), 10),
        ('GRID', (0, 0), (-1, -1), 0.5, HexColor('#808080')),
        ('FONTNAME', (0, 2), (-1, 2), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 2), (-1, 2), 12),
        ('BACKGROUND', (0, 2), (-1, 2), PRIMARY_COLOR), # Red Total Background
        ('TEXTCOLOR', (0, 2), (-1, 2), white),
    ]))
    
    summary_wrapper = Table([[summary_table]], colWidths=[main_table_width])
    summary_wrapper.setStyle(TableStyle([
        ('ALIGN', (0, 0), (-1, -1), 'RIGHT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
    ]))
    
    elements.append(KeepTogether(summary_wrapper))
    elements.append(Spacer(1, 0.3 * inch))
    
    # --- Remarks & Terms ---
    if hasattr(quotation, 'remarks') and quotation.remarks:
        remarks_section = [
            Paragraph("Remarks:", styles['h3']),
            Paragraph(quotation.remarks, styles['Normal']),
            Spacer(1, 0.2 * inch)
        ]
        elements.extend(remarks_section)

    terms_section = [
        Paragraph("Terms & Conditions:", styles['h3'])
    ]
    terms = [
        "1. This quotation is valid as Agreed.",
        "2. Prices are subject to change without prior notice after the validity period.",
        "3. Delivery timelines will be confirmed upon order confirmation.",
        "4. This is a system-generated document and does not require a signature.",
    ]
    for term in terms:
        terms_section.append(Paragraph(term, styles['Normal']))
    
    elements.extend(terms_section)
    
    doc.multiBuild(elements)
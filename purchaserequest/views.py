from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from .approvals import levels_without_approver, sources_without_purchaser
from .exports import build_excel
from .forms import MAX_LINES, HeaderForm, parse_lines, parse_quantity, selectable_items, supplier_names
from .models import ApprovalAction, ApprovalLevel, PurchaseRequest, PurchaseRequestItem
from .notices import approval_q, waiting_q
from .permissions import approval_level_ids, is_admin, purchaser_sources
from .supplier_mail import build_export_pdf

SEARCH_LIMIT = 30


def _visible_requests(user):
    """Admins see every request; approvers also everything that is not a draft; purchasers also the ones with their
    Local / Import items; everyone else only their own."""
    qs = PurchaseRequest.objects.select_related('requested_by', 'decided_by', 'branch', 'department', 'level')
    if is_admin(user):
        return qs
    if approval_level_ids(user):
        return qs.filter(Q(requested_by=user) | ~Q(status=PurchaseRequest.DRAFT))
    sources = purchaser_sources(user)
    if sources:
        theirs = PurchaseRequestItem.objects.filter(source__in=sources).values('request')
        return qs.filter(Q(requested_by=user) | (Q(pk__in=theirs) & ~Q(status=PurchaseRequest.DRAFT)))
    return qs.filter(requested_by=user)


def _get_request(user, pk, lock=False):
    qs = _visible_requests(user)
    if lock:
        # Lock only the request row, so two clicks / two admins cannot both act on it.
        qs = PurchaseRequest.objects.select_for_update().filter(pk__in=qs.values('pk'))
    return get_object_or_404(qs, pk=pk)


def _with_stock(lines):
    """Attaches the current stock of each line's item (it is shown, never stored)."""
    for line in lines:
        item = line['item']
        line['total_stock'] = item.total_available_stock if item else None
        line['dip_stock'] = item.dip_warehouse_stock if item else None
    return lines


@login_required
@require_GET
def request_list(request):
    approver = (is_admin(request.user) or bool(approval_level_ids(request.user))
                or bool(purchaser_sources(request.user)))
    qs = _visible_requests(request.user)

    counts = dict(qs.order_by().values_list('status').annotate(n=Count('id')))
    status = request.GET.get('status', '')
    waiting = qs.filter(waiting_q(request.user)).count()
    if status == 'mine':
        qs = qs.filter(waiting_q(request.user))
    elif status in dict(PurchaseRequest.STATUS_CHOICES):
        qs = qs.filter(status=status)
    else:
        status = ''
        if approver:
            qs = qs.exclude(Q(status=PurchaseRequest.DRAFT) & ~Q(requested_by=request.user))

    query = request.GET.get('q', '').strip()
    if query:
        match = (Q(lines__item_code__icontains=query) | Q(lines__description__icontains=query)
                 | Q(lines__brand__icontains=query) | Q(lines__model_number__icontains=query)
                 | Q(remarks__icontains=query)
                 | Q(requested_by__username__icontains=query)
                 | Q(branch__name__icontains=query) | Q(department__name__icontains=query))
        number = query.upper().rsplit('-', 1)[-1]
        if number.isdecimal() and len(number) <= 9:
            match |= Q(pk=int(number))
        qs = qs.filter(pk__in=qs.filter(match).values('pk'))

    page = Paginator(qs.annotate(line_count=Count('lines'), total_qty=Sum('lines__quantity')).order_by('-id'), 25).get_page(request.GET.get('page'))
    tabs = [('', 'All', None)] + [(value, label, counts.get(value, 0)) for value, label in PurchaseRequest.STATUS_CHOICES]
    return render(request, 'purchaserequest/list.html', {
        'page': page, 'tabs': tabs, 'status': status, 'query': query,
        'approver': approver, 'waiting': waiting,
    })


@login_required
@require_GET
def item_search(request):
    """Every word typed must match the item code, UPC or description."""
    terms = request.GET.get('q', '').split()
    if sum(len(t) for t in terms) < 2:
        return JsonResponse({'results': [], 'total': 0})
    qs = selectable_items(request.user)
    for term in terms:
        qs = qs.filter(Q(item_code__icontains=term) | Q(item_upvc__icontains=term) | Q(item_description__icontains=term))
    qs = qs.order_by('item_description', 'item_code')
    return JsonResponse({'results': [_item_data(i) for i in qs[:SEARCH_LIMIT]], 'total': qs.count()})


def _item_data(item):
    """What the form needs to add a row."""
    def stock(value):
        return None if value is None else f'{value.normalize():f}'

    return {'id': item.pk, 'item_code': item.item_code, 'description': item.item_description, 'upc': item.item_upvc or '',
            'total_stock': stock(item.total_available_stock), 'dip_stock': stock(item.dip_warehouse_stock)}


@login_required
@require_GET
def brand_list(request):
    """Brands that have items this user may add, with how many."""
    rows = (selectable_items(request.user).exclude(item_firm__isnull=True).exclude(item_firm='')
            .values('item_firm').annotate(count=Count('id')).order_by('item_firm'))
    return JsonResponse({'results': [{'name': r['item_firm'], 'count': r['count']} for r in rows]})


@login_required
@require_GET
def brand_items(request):
    brand = request.GET.get('brand', '')
    qs = selectable_items(request.user).filter(item_firm=brand).order_by('item_description', 'item_code') if brand else []
    return JsonResponse({'results': [_item_data(i) for i in qs]})


@login_required
def request_form(request, pk=None):
    """New request, or editing your own request until it is approved."""
    pr = None
    if pk:
        pr = get_object_or_404(PurchaseRequest, pk=pk, requested_by=request.user)
        if not pr.is_editable:
            messages.error(request, f'{pr.number} can no longer be edited.')
            return redirect('purchaserequest:detail', pk=pr.pk)

    errors = []
    if request.method == 'POST':
        action = request.POST.get('action')
        submit = action in ('submit', 'price_check')    # send it on: to confirm, or for prices first
        header = HeaderForm(request.POST, instance=pr)
        with transaction.atomic():
            if pr:
                pr = PurchaseRequest.objects.select_for_update().get(pk=pr.pk)
                if not pr.is_editable:
                    messages.error(request, f'{pr.number} can no longer be edited.')
                    return redirect('purchaserequest:detail', pk=pr.pk)
            lines, errors = parse_lines(request.POST, request.user, pr)
            if not header.is_valid():
                errors = [f'{header.fields[name].label or name.title()}: {message}'
                          for name, found in header.errors.items() for message in found] + errors
            if not errors and (submit or (pr and pr.status in PurchaseRequest.PURCHASER_STATUSES)):
                missing = sources_without_purchaser({line['source'] for line in lines})
                if missing:
                    errors = [f'No purchaser is set for {", ".join(missing)}. Ask an admin to add one, or save as draft.']
            if submit and not errors:
                missing = levels_without_approver(request.user)
                if missing:
                    errors = [f'No approver is set for {", ".join(missing)}. Ask an admin to add one, or save as draft.']
            if not errors:
                pr = pr or PurchaseRequest(requested_by=request.user)
                pr.branch = header.cleaned_data['branch']
                pr.department = header.cleaned_data['department']
                pr.needed_by = header.cleaned_data['needed_by']
                pr.remarks = header.cleaned_data['remarks']
                for name, _ in PurchaseRequest.PAYMENT_TERMS:
                    setattr(pr, name, header.cleaned_data[name])
                    setattr(pr, f'{name}_note', header.cleaned_data[f'{name}_note'])
                if submit:
                    pr.status = PurchaseRequest.PRICING if action == 'price_check' else PurchaseRequest.CONFIRMING
                    pr.submitted_at = timezone.now()
                    pr.decided_by = pr.decided_at = None
                    pr.reject_reason = ''
                    pr.level = None    # the approvals start once the purchaser has confirmed
                pr.requester_notice = False
                pr.save()
                # Prices are the purchaser's: a line that stays keeps the one it had.
                prices = {str(line.pk): (line.source, line.unit_price) for line in pr.lines.all()}
                for line in lines:
                    source, price = prices.get(line['line_id'], ('', None))
                    line['unit_price'] = price if source == line['source'] else None
                pr.lines.all().delete()
                PurchaseRequestItem.objects.bulk_create([PurchaseRequestItem(
                    request=pr, item=line['item'], item_code=line['item_code'], description=line['description'],
                    upc=line['upc'], quantity=line['quantity'], requested_quantity=line['quantity'],
                    item_type=line['item_type'], source=line['source'], supplier=line['supplier'],
                    unit_price=line['unit_price'], remarks=line['remarks'],
                    is_new=line.get('is_new', False), brand=line.get('brand', ''), model_number=line.get('model_number', ''),
                ) for line in lines])
                sent = {'price_check': 'sent for price check', 'submit': 'sent to the purchaser'}
                messages.success(request, f'{pr.number} {sent.get(action, "saved")}.')
                return redirect('purchaserequest:detail', pk=pr.pk)
        chosen = {name: request.POST.get(name, '') for name in ('branch', 'department')}
        needed_by = request.POST.get('needed_by', '')
        remarks = request.POST.get('remarks', '')
        payment = [(name, label, name in request.POST, request.POST.get(f'{name}_note', ''))
                   for name, label in PurchaseRequest.PAYMENT_TERMS]
    else:
        header = HeaderForm(instance=pr)
        # A new request starts with what this user picked last time.
        source = pr or PurchaseRequest.objects.filter(requested_by=request.user).order_by('-id').first()
        chosen = {name: str(getattr(source, f'{name}_id', None) or '') for name in ('branch', 'department')}
        needed_by = pr.needed_by.isoformat() if pr else ''
        remarks = pr.remarks if pr else ''
        payment = [(name, label, getattr(pr, name, False), getattr(pr, f'{name}_note', ''))
                   for name, label in PurchaseRequest.PAYMENT_TERMS]
        lines = [{
            'line_id': str(line.pk), 'item_id': str(line.item_id or ''), 'item': line.item,
            'item_code': line.item_code, 'description': line.description, 'upc': line.upc,
            'quantity': line.quantity, 'item_type': line.item_type, 'source': line.source,
            'remarks': line.remarks,
            'supplier': line.supplier,
            'is_new': line.is_new, 'brand': line.brand, 'model_number': line.model_number,
        } for line in pr.lines.select_related('item')] if pr else []

    dropdowns = []
    for name, value in chosen.items():
        options = [(str(o.pk), o.name) for o in header.fields[name].queryset]
        if not value and len(options) == 1:
            value = options[0][0]
        dropdowns.append({'name': name, 'label': header.fields[name].label, 'value': value, 'options': options})

    return render(request, 'purchaserequest/form.html', {
        'dropdowns': dropdowns, 'suppliers': supplier_names(), 'max_lines': MAX_LINES,
        'pr': pr, 'errors': errors, 'needed_by': needed_by, 'remarks': remarks, 'payment': payment,
        'lines': _with_stock(lines), 'today': timezone.localdate().isoformat(),
    })


@login_required
@require_GET
def request_detail(request, pk):
    pr = _get_request(request.user, pk)
    lines = list(pr.lines.select_related('item'))
    admin = is_admin(request.user)
    owner = pr.requested_by_id == request.user.pk
    if owner and pr.requester_notice:    # seen now (update() leaves updated_at, which the approval page checks)
        PurchaseRequest.objects.filter(pk=pr.pk).update(requester_notice=False)
    mine = purchaser_sources(request.user) if pr.status in PurchaseRequest.PURCHASER_STATUSES else set()
    for line in lines:
        line.to_purchase = line.source in mine and not line.purchaser_done
    can_purchase = any(line.to_purchase for line in lines)
    totals = [line.total for line in lines if line.total is not None]
    return render(request, 'purchaserequest/detail.html', {
        'can_purchase': can_purchase, 'line_ids': ','.join(str(line.pk) for line in lines),
        'show_price': bool(totals) or can_purchase, 'grand_total': sum(totals) if totals else None,
        'unpriced': len(lines) - len(totals), 'suppliers': supplier_names() if can_purchase else [],
        'can_answer_price': owner and pr.status == PurchaseRequest.PRICED,
        'pr': pr, 'lines': lines, 'actions': pr.actions.select_related('user'), 'emails': pr.emails.select_related('user'),
        'can_edit': owner and pr.is_editable,
        'can_delete': owner and pr.is_deletable,
        'can_decide': PurchaseRequest.objects.filter(approval_q(request.user), pk=pr.pk).exists(),
        'can_order': admin and pr.status == PurchaseRequest.APPROVED,
        'can_export': pr.status in (PurchaseRequest.APPROVED, PurchaseRequest.ORDERED),
    })


@login_required
@require_POST
@transaction.atomic
def request_decide(request, pk):
    """An approver of the current level approves (optionally changing quantities) or rejects."""
    mine = approval_level_ids(request.user)
    if not mine:
        raise PermissionDenied
    pr = _get_request(request.user, pk, lock=True)
    back = redirect('purchaserequest:detail', pk=pr.pk)
    if pr.status != PurchaseRequest.SUBMITTED:
        messages.error(request, f'{pr.number} is already {pr.get_status_display().lower()}.')
        return back
    # The requester may have changed and resubmitted while the admin had the old page open.
    if request.POST.get('version') != pr.updated_at.isoformat():
        messages.error(request, f'{pr.number} changed after you opened it. Check it again.')
        return back
    level = pr.level
    if level is None or level.pk not in mine or pr.requested_by_id == request.user.pk:
        raise PermissionDenied

    action = request.POST.get('action')
    if action == 'approve':
        lines = list(pr.lines.all())
        changes = []
        for line in lines:
            quantity = parse_quantity(request.POST.get(f'quantity_{line.pk}', ''))
            if quantity is None:
                messages.error(request, f'{line.label}: enter a quantity above 0, with up to 2 decimals.')
                return back
            if quantity != line.quantity:
                changes.append(f'{line.label}: quantity {line.quantity.normalize():f} to {quantity.normalize():f}')
            line.quantity = quantity
        PurchaseRequestItem.objects.bulk_update(lines, ['quantity'])
        note = '\n'.join(changes)
        pr.level = ApprovalLevel.objects.filter(number__gt=level.number).first()
        if pr.level is None:    # that was the last level
            pr.status = PurchaseRequest.APPROVED
    elif action == 'reject':
        note = request.POST.get('reject_reason', '').strip()[:2000]
        if not note:
            messages.error(request, 'Write the reason for rejecting.')
            return back
        pr.status = PurchaseRequest.REJECTED
        pr.reject_reason = note
        pr.level = None
    else:
        return back
    if pr.status != PurchaseRequest.SUBMITTED:
        pr.decided_by = request.user
        pr.decided_at = timezone.now()
    pr.requester_notice = pr.status != PurchaseRequest.SUBMITTED
    pr.save()
    ApprovalAction.objects.create(request=pr, level_name=level.name, user=request.user,
                                  approved=action == 'approve', note=note)
    messages.success(request, f'{pr.number}: {"approved" if action == "approve" else "rejected"} as {level.name}.')
    return back


@login_required
@require_POST
@transaction.atomic
def request_ordered(request, pk):
    if not is_admin(request.user):
        raise PermissionDenied
    pr = _get_request(request.user, pk, lock=True)
    if pr.status == PurchaseRequest.APPROVED:
        pr.status = PurchaseRequest.ORDERED
        pr.ordered_at = timezone.now()
        pr.save()
        messages.success(request, f'{pr.number} marked as ordered.')
    else:
        messages.error(request, f'{pr.number} is not waiting to be ordered.')
    return redirect('purchaserequest:detail', pk=pr.pk)


@login_required
@require_POST
@transaction.atomic
def request_delete(request, pk):
    """Only the requester, and only before it is approved or rejected."""
    pr = get_object_or_404(PurchaseRequest.objects.select_for_update(), pk=pk, requested_by=request.user)
    if not pr.is_deletable:
        messages.error(request, f'{pr.number} can no longer be deleted.')
        return redirect('purchaserequest:detail', pk=pr.pk)
    number = pr.number
    pr.delete()
    messages.success(request, f'{number} deleted.')
    return redirect('purchaserequest:list')


@login_required
@require_GET
def request_export(request, pk, fmt):
    pr = _get_request(request.user, pk)
    if pr.status not in (PurchaseRequest.APPROVED, PurchaseRequest.ORDERED):
        messages.error(request, 'Only an approved request can be downloaded.')
        return redirect('purchaserequest:detail', pk=pr.pk)
    if fmt == 'pdf':
        content, content_type, extension = build_export_pdf(pr), 'application/pdf', 'pdf'
    else:
        content = build_excel(pr)
        content_type = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        extension = 'xlsx'
    response = HttpResponse(content, content_type=content_type)
    response['Content-Disposition'] = f'attachment; filename="{pr.number}.{extension}"'
    return response

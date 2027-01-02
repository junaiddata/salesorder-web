"""The purchaser's step (price check / confirmation), and the requester's answer to the prices."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import redirect
from django.views.decorators.http import require_POST

from .approvals import levels_without_approver, sources_without_purchaser
from .forms import parse_quantity
from .models import ApprovalAction, ApprovalLevel, PurchaseRequest, PurchaseRequestItem
from .permissions import purchaser_sources
from .views import _get_request


def line_ids(lines):
    """Changes whenever the requester saves the request again, so an old page cannot be used on new lines."""
    return ','.join(str(line.pk) for line in lines)


def _read_lines(post, lines, price_required):
    """Puts the purchaser's quantity, supplier and price on the lines. Returns (changes, error)."""
    changes = []
    for line in lines:
        quantity = parse_quantity(post.get(f'quantity_{line.pk}', ''))
        if quantity is None:
            return None, f'{line.label}: enter a quantity above 0, with up to 2 decimals.'
        raw_price = post.get(f'price_{line.pk}', '').strip()
        price = parse_quantity(raw_price) if raw_price else None
        if price is None and (raw_price or price_required):
            return None, f'{line.label}: enter a price above 0, with up to 2 decimals.'
        supplier = ' '.join(post.get(f'supplier_{line.pk}', '').split())
        if len(supplier) > 255:
            return None, f'{line.label}: the supplier name can be up to 255 characters.'
        if quantity != line.quantity:
            changes.append(f'{line.label}: quantity {line.quantity.normalize():f} to {quantity.normalize():f}')
        if supplier != line.supplier:
            changes.append(f'{line.label}: supplier "{line.supplier or "-"}" to "{supplier or "-"}"')
        if price != line.unit_price:
            changes.append(f'{line.label}: price {"-" if price is None else f"{price:,.2f}"}')
        line.quantity, line.supplier, line.unit_price, line.purchaser_done = quantity, supplier, price, True
    return changes, ''


@login_required
@require_POST
@transaction.atomic
def request_purchase(request, pk):
    """A purchaser prices or confirms their own items, or sends the request back to the requester."""
    mine = purchaser_sources(request.user)
    if not mine:
        raise PermissionDenied
    pr = _get_request(request.user, pk, lock=True)
    back = redirect('purchaserequest:detail', pk=pr.pk)
    lines = list(pr.lines.all())
    pending = [line for line in lines if line.source in mine and not line.purchaser_done]
    if pr.status not in PurchaseRequest.PURCHASER_STATUSES or not pending:
        messages.error(request, f'{pr.number} is no longer waiting for you.')
        return back
    if request.POST.get('lines') != line_ids(lines):
        messages.error(request, f'{pr.number} changed after you opened it. Check it again.')
        return back

    step = f'Purchaser ({", ".join(sorted({line.get_source_display() for line in pending}, reverse=True))})'
    pricing = pr.status == PurchaseRequest.PRICING
    action = request.POST.get('action')
    if action == 'done':
        changes, error = _read_lines(request.POST, pending, price_required=pricing)
        if error:
            messages.error(request, error)
            return back
        PurchaseRequestItem.objects.bulk_update(pending, ['quantity', 'supplier', 'unit_price', 'purchaser_done'])
        decision, note = ('Priced' if pricing else 'Confirmed'), '\n'.join(changes)
        if all(line.purchaser_done for line in lines):
            if pricing:
                pr.status = PurchaseRequest.PRICED
                pr.requester_notice = True
            else:
                pr.status = PurchaseRequest.SUBMITTED
                pr.level = ApprovalLevel.objects.first()
        message = f'{pr.number}: {"prices saved" if pricing else "confirmed"}.'
    elif action == 'return':
        note = request.POST.get('reason', '').strip()[:2000]
        if not note:
            messages.error(request, 'Write the reason for sending it back.')
            return back
        decision = 'Sent back'
        pr.status = PurchaseRequest.DRAFT
        pr.reject_reason = note
        pr.requester_notice = True
        pr.lines.update(purchaser_done=False)
        message = f'{pr.number} sent back to {pr.requester_name}.'
    else:
        return back
    pr.save()
    ApprovalAction.objects.create(request=pr, level_name=step, user=request.user, approved=action == 'done',
                                  decision=decision, note=note)
    messages.success(request, message)
    # A sent back request is a draft again, which only its requester (and admins) can open.
    return redirect('purchaserequest:list') if action == 'return' else back


@login_required
@require_POST
@transaction.atomic
def request_price_answer(request, pk):
    """The requester has seen the prices: make it a purchase request, or change it first."""
    pr = _get_request(request.user, pk, lock=True)
    if pr.requested_by_id != request.user.pk:
        raise PermissionDenied
    back = redirect('purchaserequest:detail', pk=pr.pk)
    if pr.status != PurchaseRequest.PRICED:
        messages.error(request, f'{pr.number} is not waiting for your answer on prices.')
        return back
    action = request.POST.get('action')
    if action == 'purchase':
        missing = sources_without_purchaser({line.source for line in pr.lines.all()})
        if missing:
            messages.error(request, f'No purchaser is set for {", ".join(missing)}. Ask an admin to add one.')
            return back
        missing = levels_without_approver(request.user)
        if missing:
            messages.error(request, f'No approver is set for {", ".join(missing)}. Ask an admin to add one.')
            return back
        pr.status = PurchaseRequest.CONFIRMING
    elif action == 'change':
        pr.status = PurchaseRequest.DRAFT
    else:
        return back
    pr.lines.update(purchaser_done=False)
    pr.save()
    if action == 'change':
        return redirect('purchaserequest:edit', pk=pr.pk)
    messages.success(request, f'{pr.number} sent to the purchaser to confirm.')
    return back

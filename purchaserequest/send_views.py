"""The "Send mail" page: one card per supplier of an approved request."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import redirect, render

from quotation.mailer import parse_addresses

from . import supplier_mail
from .models import PurchaseRequest, SupplierContact, SupplierEmail
from .views import _get_request

MAX_ADDRESSES = 10


def _defaults(pr, key, name):
    contact = SupplierContact.objects.filter(key=key).first() if key else None
    return {
        'name': name, 'to': contact.email if contact else '', 'cc': '',
        'subject': f'Purchase Request {pr.number} - Junaid World',
        'message': f'Dear Sir/Madam,\n\nPlease find attached our purchase request {pr.number}.\n\nRegards,\nJunaid World',
    }


@login_required
def request_send(request, pk):
    """Anyone who can open the request may send it, once it is approved."""
    pr = _get_request(request.user, pk)
    if not pr.can_be_sent:
        messages.error(request, 'A request can be sent to suppliers only after it is approved.')
        return redirect('purchaserequest:detail', pk=pr.pk)

    groups = supplier_mail.supplier_groups(pr)
    typed, errors = None, []
    if request.method == 'POST':
        key = request.POST.get('supplier', '')
        if key not in groups:
            return redirect('purchaserequest:send', pk=pr.pk)
        typed = {field: request.POST.get(field, '').strip() for field in ('name', 'to', 'cc', 'subject', 'message')}
        typed['name'] = ' '.join((groups[key]['name'] or typed['name']).split())[:255]
        typed['subject'] = ' '.join(typed['subject'].split())[:200]

        if request.POST.get('action') == 'preview':
            response = HttpResponse(supplier_mail.build_supplier_pdf(pr, typed['name'], groups[key]['lines']),
                                    content_type='application/pdf')
            response['Content-Disposition'] = f'inline; filename="{pr.number}.pdf"'
            return response

        to, bad_to = parse_addresses(typed['to'])
        cc, bad_cc = parse_addresses(typed['cc'])
        if not supplier_mail.is_configured():
            errors.append('Email is not set up yet. Ask an admin.')
        if not typed['name']:
            errors.append('Enter the supplier name.')
        if bad_to or bad_cc:
            errors.append(f'Not a valid email address: {", ".join(bad_to + bad_cc)}')
        elif not to:
            errors.append("Enter the supplier's email address.")
        if len(to) + len(cc) > MAX_ADDRESSES or len(', '.join(to)) > 500 or len(', '.join(cc)) > 500:
            errors.append(f'Use at most {MAX_ADDRESSES} email addresses.')
        if not typed['subject'] or not typed['message']:
            errors.append('Enter the subject and the message.')

        if not errors:
            record = _reserve(pr, key, request, typed, to, cc)
            if record is None:
                messages.error(request, f'{typed["name"]}: someone sent this while you had the page open. '
                                        'Check the history below before sending again.')
                return redirect('purchaserequest:send', pk=pr.pk)
            pdf = supplier_mail.build_supplier_pdf(pr, typed['name'], groups[key]['lines'])
            record.error = supplier_mail.send(to=to, cc=cc, subject=typed['subject'], message=typed['message'],
                                              pdf=pdf, filename=f'{pr.number}.pdf')
            record.status = SupplierEmail.FAILED if record.error else SupplierEmail.SENT
            record.save(update_fields=['status', 'error'])
            if not record.error:
                SupplierContact.objects.update_or_create(
                    key=supplier_mail.supplier_key(typed['name']), defaults={'email': ', '.join(to)})
                messages.success(request, f'{pr.number} sent to {typed["name"]}.')
                return redirect('purchaserequest:send', pk=pr.pk)
            errors.append(f'The email was not sent. {record.error}')

    history = list(pr.emails.select_related('user'))
    cards = []
    for key, group in groups.items():
        sent = [e for e in history if e.group == key and e.status != SupplierEmail.FAILED]
        mine = typed is not None and request.POST.get('supplier') == key
        cards.append({'key': key, 'named': bool(key), 'lines': group['lines'], 'count': len(sent),
                      'last': sent[-1] if sent else None, 'errors': errors if mine else [],
                      **(typed if mine else _defaults(pr, key, group['name']))})
    return render(request, 'purchaserequest/send.html', {
        'pr': pr, 'cards': cards, 'history': history, 'configured': supplier_mail.is_configured(),
    })


@transaction.atomic
def _reserve(pr, key, request, typed, to, cc):
    """Records the send before it starts, so a double click or two users cannot mail the supplier twice by accident.
    Returns None if it was sent since this page was opened."""
    PurchaseRequest.objects.select_for_update().get(pk=pr.pk)
    count = pr.emails.filter(group=key).exclude(status=SupplierEmail.FAILED).count()
    if request.POST.get('count') != str(count):
        return None
    return SupplierEmail.objects.create(
        request=pr, group=key, supplier=typed['name'], to=', '.join(to), cc=', '.join(cc),
        subject=typed['subject'], message=typed['message'], user=request.user)

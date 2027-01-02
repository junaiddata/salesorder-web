"""What is waiting for a user. Notifications are shown in the application only (no emails), and are counted from the
requests themselves, so a number goes away as soon as the work is done."""
from django.db.models import Q

from .models import PurchaseRequest, PurchaseRequestItem
from .permissions import approval_level_ids, purchaser_sources


def approval_q(user):
    """Requests this user can approve or reject now. Nobody approves their own."""
    return Q(status=PurchaseRequest.SUBMITTED, level__in=approval_level_ids(user)) & ~Q(requested_by=user)


def purchaser_q(user):
    """Requests with items this user still has to price or confirm."""
    lines = PurchaseRequestItem.objects.filter(source__in=purchaser_sources(user), purchaser_done=False)
    return Q(status__in=PurchaseRequest.PURCHASER_STATUSES, pk__in=lines.values('request'))


def waiting_q(user):
    own = Q(requested_by=user) & (Q(status=PurchaseRequest.PRICED) | Q(requester_notice=True))
    return own | approval_q(user) | purchaser_q(user)


def waiting_count(user):
    return PurchaseRequest.objects.filter(waiting_q(user)).count()


def reason(pr, user):
    """Why a waiting request is waiting for this user."""
    if pr.requested_by_id == user.pk:
        if pr.status == PurchaseRequest.PRICED:
            return 'Prices are ready'
        if pr.requester_notice:
            return 'Sent back to you' if pr.status == PurchaseRequest.DRAFT else pr.get_status_display()
    if pr.status == PurchaseRequest.PRICING:
        return 'Enter the price'
    if pr.status == PurchaseRequest.CONFIRMING:
        return 'Waiting for your confirmation'
    return 'Waiting for your approval'


def notifications(user, limit=10):
    """The number on the bell, and the latest waiting requests for its popup."""
    qs = PurchaseRequest.objects.filter(waiting_q(user))
    latest = qs.select_related('requested_by').order_by('-updated_at')[:limit]
    return {'count': qs.count(), 'items': [{'pr': pr, 'reason': reason(pr, user)} for pr in latest]}

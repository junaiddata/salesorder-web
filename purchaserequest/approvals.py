"""The approval chain: who must approve, and the emails sent as a request moves along it."""
import logging

from django.core.mail import get_connection, send_mail
from django.db import transaction
from django.urls import reverse

from .models import ApprovalLevel

log = logging.getLogger(__name__)


def approvers(level, requester_id):
    """Who can act on this level. Nobody approves their own request."""
    return level.approvers.filter(is_active=True).exclude(pk=requester_id)


def levels_without_approver(requester):
    return [level.name for level in ApprovalLevel.objects.all() if not approvers(level, requester.pk).exists()]


def notify(request, pr):
    """Emails whoever has to act next, or the requester once it is decided. A mail problem never blocks the request."""
    if pr.status == pr.SUBMITTED:
        users, what = approvers(pr.level, pr.requested_by_id), 'is waiting for your approval'
    else:
        users, what = [pr.requested_by], f'was {pr.get_status_display().lower()}'
    to = [user.email for user in users if user.email]
    if not to:
        return
    subject = f'Purchase request {pr.number} {what}'
    body = f'{subject}.\nRequester: {pr.requester_name}\n\n{request.build_absolute_uri(reverse("purchaserequest:detail", args=[pr.pk]))}'

    def send():
        try:
            send_mail(subject, body, None, to, connection=get_connection(timeout=10))
        except Exception:
            log.exception('Email for %s was not sent', pr.number)

    transaction.on_commit(send)

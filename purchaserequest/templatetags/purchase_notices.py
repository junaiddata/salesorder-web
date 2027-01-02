import logging

from django import template

from ..notices import notifications, waiting_count, waiting_q, reason
from ..models import PurchaseRequest

register = template.Library()


@register.simple_tag(takes_context=True)
def pr_waiting_count(context):
    """The red number. Never breaks the page it is on (the home pages use it too)."""
    request = context.get('request')
    if not request or not request.user.is_authenticated:
        return 0
    try:
        return waiting_count(request.user)
    except Exception:
        logging.getLogger(__name__).exception('Could not count the waiting purchase requests')
        return 0


@register.simple_tag(takes_context=True)
def pr_notifications(context):
    """For the bell. Never breaks the page it is on."""
    request = context.get('request')
    if not request or not request.user.is_authenticated:
        return {'count': 0, 'items': []}
    try:
        return notifications(request.user)
    except Exception:
        logging.getLogger(__name__).exception('Could not list the waiting purchase requests')
        return {'count': 0, 'items': []}


@register.simple_tag(takes_context=True)
def pr_waiting_reason(context, pr):
    """Why this request is waiting for the user, or '' when it is not."""
    request = context.get('request')
    if not request or not PurchaseRequest.objects.filter(waiting_q(request.user), pk=pr.pk).exists():
        return ''
    return reason(pr, request.user)

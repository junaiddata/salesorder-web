"""Who must approve, and who must price or confirm. Nobody is emailed: see notices.py."""
from .models import ApprovalLevel, Purchaser, PurchaseRequestItem


def approvers(level, requester_id):
    """Who can act on this level. Nobody approves their own request."""
    return level.approvers.filter(is_active=True).exclude(pk=requester_id)


def levels_without_approver(requester):
    return [level.name for level in ApprovalLevel.objects.all() if not approvers(level, requester.pk).exists()]


def sources_without_purchaser(sources):
    """The labels ("Local", "Import") among these that have no active purchaser."""
    have = set(Purchaser.objects.filter(users__is_active=True).values_list('source', flat=True))
    return [label for value, label in PurchaseRequestItem.SOURCE_CHOICES if value in sources and value not in have]

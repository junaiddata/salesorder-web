"""Comment thread on Alabama quotations (SAP-uploaded and in-app). Internal only: never on a PDF or email."""
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from django.contrib import messages

from .models import AlabamaQuotationComment, AlabamaSAPQuotation
from .permissions import is_alabama_admin

MAX_COMMENT_LEN = 2000


def _is_admin_side(user):
    """Alabama admin, manager account, or Django staff/superuser."""
    return bool(
        user.is_superuser or user.is_staff
        or (user.username or '').strip().lower() == 'manager'
        or is_alabama_admin(user)
    )


def _is_other_admin(user):
    """An Admin role that is NOT Alabama's (e.g. a Junaid admin): no access to Alabama comments."""
    role = getattr(user, 'role', None)
    return bool(role and role.role == 'Admin')


def _comment_role(user, kind, ref):
    """'Admin' / 'Salesman' if this user may read+write comments on the quotation, else None."""
    if not user.is_authenticated:
        return None
    if _is_admin_side(user):
        return 'Admin'
    if _is_other_admin(user):
        return None
    from .views import alabama_salesman_scope_q
    if kind == AlabamaQuotationComment.KIND_SAP:
        qs = AlabamaSAPQuotation.objects.filter(q_number=ref)
        field = 'salesman_name'
    else:
        from so.models import Quotation
        qs = Quotation.objects.filter(pk=ref, division='ALABAMA')
        field = 'salesman__salesman_name'
    return 'Salesman' if qs.filter(alabama_salesman_scope_q(user, field=field)).exists() else None


def comments_context(user, kind, ref):
    """Template context for the comments panel; `visible` False hides it."""
    ref = str(ref)
    role = _comment_role(user, kind, ref)
    if not role:
        return {'visible': False}
    return {
        'visible': True,
        'kind': kind,
        'ref': ref,
        'my_role': role,
        'comments': list(AlabamaQuotationComment.objects.filter(kind=kind, ref=ref)),
        'max_len': MAX_COMMENT_LEN,
    }


@login_required
@require_POST
def add_quotation_comment(request, kind, ref):
    kind = (kind or '').upper()
    if kind not in (AlabamaQuotationComment.KIND_SAP, AlabamaQuotationComment.KIND_APP):
        raise Http404
    role = _comment_role(request.user, kind, ref)
    if not role:
        messages.error(request, "You do not have permission to comment on this quotation.")
    else:
        text = (request.POST.get('text') or '').strip()
        if not text:
            messages.error(request, "Please enter a comment.")
        elif len(text) > MAX_COMMENT_LEN:
            messages.error(request, f"Comment is too long (max {MAX_COMMENT_LEN} characters).")
        else:
            AlabamaQuotationComment.objects.create(
                kind=kind, ref=str(ref), text=text, author=request.user, author_role=role,
                author_name=(request.user.get_full_name() or request.user.get_username())[:150],
            )
            messages.success(request, "Comment added.")
    nxt = request.POST.get('next', '')
    if not url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        nxt = '/alabama/quotations/combined/'
    return redirect(nxt)

from django import template

from ..quotation_comments import comments_context

register = template.Library()


@register.inclusion_tag('alabama/partials/_quotation_comments.html', takes_context=True)
def alabama_quotation_comments(context, kind, ref):
    request = context.get('request')
    ctx = comments_context(request.user, kind, ref) if request is not None else {'visible': False}
    ctx['request'] = request
    ctx['csrf_token'] = context.get('csrf_token')
    return ctx

"""Reads and checks the posted request lines."""
import json
from decimal import Decimal, InvalidOperation

from django import forms
from django.db.models import Q
from django.utils import timezone

from so.item_status import active_items, limit_to_user_brands
from so.models import DetailedPurchaseOrder, Items, SAPPurchaseOrder

from .models import Branch, Department, PurchaseRequest, PurchaseRequestItem

MAX_QUANTITY = Decimal('9999999999.99')
# Each row posts 9 fields and Django refuses a form with more than 1000.
MAX_LINES = 100


class HeaderForm(forms.Form):
    branch = forms.ModelChoiceField(label='Branch', queryset=Branch.objects.none(), empty_label='Select branch')
    department = forms.ModelChoiceField(label='Department', queryset=Department.objects.none(),
                                        empty_label='Select department')
    needed_by = forms.DateField(label='Required Date', input_formats=['%Y-%m-%d'])
    remarks = forms.CharField(required=False, max_length=2000)
    advance = forms.BooleanField(label='Advance', required=False)
    advance_note = forms.CharField(label='Advance description', required=False, max_length=200)
    pdc = forms.BooleanField(label='PDC', required=False)
    pdc_note = forms.CharField(label='PDC description', required=False, max_length=200)

    def __init__(self, *args, instance=None, **kwargs):
        super().__init__(*args, **kwargs)
        for name, model in (('branch', Branch), ('department', Department)):
            # Active values, plus the one already on this request even if it was switched off since.
            current = getattr(instance, f'{name}_id', None)
            self.fields[name].queryset = model.objects.filter(Q(is_active=True) | Q(pk=current))

    def clean(self):
        data = super().clean()
        for name, label in PurchaseRequest.PAYMENT_TERMS:
            note = f'{name}_note'
            if not data.get(name):
                data[note] = ''    # text left in a hidden box is not kept
            elif note not in self.errors and not data.get(note):
                self.add_error(note, f'Enter the description, or untick {label}.')
        return data

    def clean_needed_by(self):
        value = self.cleaned_data['needed_by']
        if value < timezone.localdate():
            raise forms.ValidationError('The required date cannot be in the past.')
        return value


def selectable_items(user):
    """Items a user may add to a new line: active items, within the user's brands."""
    return limit_to_user_brands(active_items(Items.objects.all()), user)


def supplier_names():
    """Every supplier on the SAP purchase orders (local and import), once each, to suggest while typing."""
    names = {}
    for model in (SAPPurchaseOrder, DetailedPurchaseOrder):
        for name in model.objects.values_list('supplier_name', flat=True).distinct():
            name = ' '.join((name or '').split())
            if name:
                names.setdefault(name.lower(), name)
    return [names[key] for key in sorted(names)]


def parse_quantity(raw):
    """A positive quantity with at most 2 decimals, or None."""
    try:
        value = Decimal(str(raw).strip())
        if not value.is_finite() or value <= 0 or value > MAX_QUANTITY:
            return None
        if value != value.quantize(Decimal('0.01')):
            return None
    except InvalidOperation:
        return None
    return value.quantize(Decimal('0.01'))


NEW_ITEM_FIELDS = ('description', 'brand', 'model_number')


def parse_lines(post, user, existing_request=None):
    """Returns (lines, errors). Each row posts line_id (a line already on the request), item_id (an item picked from
    the list) or is_new=1 with a typed description (an item that is not in the list)."""
    line_ids = post.getlist('line_id')
    item_ids = post.getlist('item_id')
    quantities = post.getlist('quantity')
    item_types = post.getlist('item_type')
    if not (len(line_ids) == len(item_ids) == len(quantities) == len(item_types)):
        return [], ['The item rows were not received correctly. Please reload the page and try again.']

    # One value per row; a page that never had a new item may leave these out.
    typed = {name: post.getlist(name) or [''] * len(line_ids) for name in ('is_new',) + NEW_ITEM_FIELDS}
    if any(len(values) != len(line_ids) for values in typed.values()):
        return [], ['The item rows were not received correctly. Please reload the page and try again.']
    suppliers = post.getlist('supplier') or [''] * len(line_ids)
    if len(suppliers) != len(line_ids):
        return [], ['The item rows were not received correctly. Please reload the page and try again.']

    # Local / Import of all rows comes in one field ("local,import,..."), to stay under Django's field limit.
    sources = post['sources'].split(',') if 'sources' in post else []
    if line_ids and len(sources) != len(line_ids):
        return [], ['The item rows were not received correctly. Please reload the page and try again.']

    # The item remarks come the same way, as a JSON list because the text may hold commas. They are optional.
    remarks = [''] * len(line_ids)
    if line_ids and post.get('line_remarks'):
        try:
            remarks = json.loads(post['line_remarks'])
        except ValueError:
            remarks = None
        if not (isinstance(remarks, list) and len(remarks) == len(line_ids) and all(isinstance(r, str) for r in remarks)):
            return [], ['The item rows were not received correctly. Please reload the page and try again.']

    if len(line_ids) > MAX_LINES:
        return [], [f'A request can have up to {MAX_LINES} items. Split it into more than one request.']

    existing = {str(line.pk): line for line in existing_request.lines.all()} if existing_request else {}
    new_ids = [i for line_id, i in zip(line_ids, item_ids) if line_id not in existing and i.isdecimal()]
    items = {str(item.pk): item for item in selectable_items(user).filter(pk__in=new_ids)}

    lines, errors, seen = [], [], set()
    for number, (line_id, item_id, raw_quantity) in enumerate(zip(line_ids, item_ids, quantities), start=1):
        old = existing.get(line_id)
        item = items.get(item_id)
        if old.is_new if old else typed['is_new'][number - 1] == '1':
            text = {name: ' '.join(typed[name][number - 1].split()) for name in NEW_ITEM_FIELDS}
            line = {'line_id': str(old.pk) if old else '', 'item_id': '', 'item': None, 'item_code': '', 'upc': '',
                    'is_new': True, **text}
            if not text['description']:
                errors.append(f'Row {number}: enter a description for the new item.')
            if any(len(value) > 100 for value in text.values()):
                errors.append(f'Row {number}: description, brand and model can be up to 100 characters each.')
        elif old:
            line = {'line_id': str(old.pk), 'item_id': str(old.item_id or ''), 'item': old.item,
                    'item_code': old.item_code, 'description': old.description, 'upc': old.upc}
        elif item:
            line = {'line_id': '', 'item_id': str(item.pk), 'item': item, 'item_code': item.item_code,
                    'description': item.item_description, 'upc': item.item_upvc or ''}
        else:
            errors.append(f'Row {number}: this item is not available. Remove it and search again.')
            continue

        item_type = item_types[number - 1]
        if item_type not in dict(PurchaseRequestItem.ITEM_TYPE_CHOICES):
            errors.append(f'Row {number} ({line["item_code"] or line["description"]}): select Regular or Special.')
            item_type = ''
        line['item_type'] = item_type
        source = sources[number - 1]
        if source not in dict(PurchaseRequestItem.SOURCE_CHOICES):
            errors.append(f'Row {number} ({line["item_code"] or line["description"]}): select Local or Import.')
            source = ''
        line['source'] = source
        line['remarks'] = ' '.join(remarks[number - 1].split())
        if len(line['remarks']) > 255:
            errors.append(f'Row {number}: the item remarks can be up to 255 characters.')
        line['supplier'] = ' '.join(suppliers[number - 1].split())
        if len(line['supplier']) > 255:
            errors.append(f'Row {number}: the supplier name can be up to 255 characters.')
        quantity = parse_quantity(raw_quantity)
        if quantity is None:
            errors.append(f'Row {number} ({line["item_code"] or line["description"]}): enter a quantity above 0, with up to 2 decimals.')
        key = line['item_code'] or tuple(line[name].lower() for name in NEW_ITEM_FIELDS)
        if key in seen:
            errors.append(f'Row {number} ({line["item_code"] or line["description"]}): the item is listed twice.')
        seen.add(key)
        line['quantity'] = quantity if quantity is not None else raw_quantity
        lines.append(line)

    if not lines and not errors:
        errors.append('Add at least one item.')
    return lines, errors

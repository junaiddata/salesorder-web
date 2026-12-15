"""Alabama customer helpers: keep AlabamaCustomer names in step with the Alabama files.

Only ever touches alabama.AlabamaCustomer -- never so.Customer (Junaid)."""
import re

NAME_MAX = 255
CODE_MAX = 50
PLACEHOLDER_NAMES = {'', '-', '—', '–'}      # what the SAP uploads store when a name is blank


def norm_name(name):
    """Comparison key: case, spacing and punctuation are ignored (so 'Al-Ain  Co.' == 'AL AIN CO')."""
    return re.sub(r'[\W_]+', '', (name or '').lower())


def clean_name(name):
    return re.sub(r'\s+', ' ', (name or '').strip())[:NAME_MAX]


def get_or_create_alabama_customer(code, name, cache=None):
    """The AlabamaCustomer for an uploaded (code, name) row.

    * Found by customer code (exactly as before).
    * The name in the Alabama file is the truth for Alabama: when it differs from the stored name (ignoring case /
      spacing / punctuation) the stored name is replaced. This is what fixes names that were copied from Junaid.
    * A blank / placeholder name never overwrites a real one.
    `cache` (a dict) avoids a query per row inside one upload."""
    from .models import AlabamaCustomer

    code = (code or '').strip()
    name = clean_name(name)
    key = code
    customer = cache.get(key) if cache is not None else None
    real_name = bool(name) and name not in PLACEHOLDER_NAMES
    if customer is None:
        customer, _ = AlabamaCustomer.objects.get_or_create(
            customer_code=code, defaults={'customer_name': name, 'name_verified': real_name})
    if real_name and (norm_name(name) != norm_name(customer.customer_name) or not customer.name_verified):
        if norm_name(name) != norm_name(customer.customer_name):
            customer.customer_name = name
        customer.name_verified = True      # the name now comes from an Alabama file
        customer.save(update_fields=['customer_name', 'name_verified', 'updated_at'])
    if cache is not None:
        cache[key] = customer
    return customer


def alabama_print_name(junaid_customer):
    """For an in-app ALABAMA quotation: the name Alabama uses for this customer code, when it differs from the name on
    the shared so.Customer row (which may still be Junaid's name). None = nothing to override.

    Read-only; matches by customer code (the code is the same in both companies, only the name differs)."""
    from .models import AlabamaCustomer

    code = (getattr(junaid_customer, 'customer_code', '') or '').strip()
    if not code:
        return None
    ac = AlabamaCustomer.objects.filter(customer_code=code).only('customer_name').first()
    if ac and ac.customer_name and norm_name(ac.customer_name) != norm_name(getattr(junaid_customer, 'customer_name', '')):
        return ac.customer_name
    return None


def link_alabama_customer(junaid_customer, current=None):
    """The AlabamaCustomer an ALABAMA quotation / sales order should point to for this shared customer (by code).

    * Keeps `current` when it is already the same code.
    * Finds the Alabama customer by code, or creates it (with the shared name, not verified) so the document never ends
      up unlinked. Walk-in / CASH customers are not linked (their printed name is typed on the document).
    Never touches so.Customer."""
    from .models import AlabamaCustomer
    try:
        from so.quotation_customer_details import is_walkin_customer
    except Exception:                                    # pragma: no cover - defensive
        is_walkin_customer = lambda c: False

    code = (getattr(junaid_customer, 'customer_code', '') or '').strip()[:CODE_MAX]
    if not code or is_walkin_customer(junaid_customer):
        return None
    if current is not None and (current.customer_code or '').strip().upper() == code.upper():
        return current
    existing = AlabamaCustomer.objects.filter(customer_code=code).first()
    if existing:
        return existing
    ac, _ = AlabamaCustomer.objects.get_or_create(
        customer_code=code,
        defaults={'customer_name': clean_name(getattr(junaid_customer, 'customer_name', '')) or code,
                  'salesman': getattr(junaid_customer, 'salesman', None), 'name_verified': False})
    return ac


class SalesmanResolver:
    """Alabama file salesman text -> so.Salesman id, through the Settings mapping (AlabamaSalesmanMapping).

    Only a clean, single match counts; anything else resolves to None (the customer simply keeps no salesman)."""

    def __init__(self):
        from collections import defaultdict
        from so.models import Salesman
        from .models import AlabamaSalesmanMapping
        self.mapping = {(raw or '').strip().lower(): (norm or '').strip()
                        for raw, norm in AlabamaSalesmanMapping.objects.values_list('raw_name', 'normalized_name')}
        self.by_name = defaultdict(list)
        for pk, name in Salesman.objects.values_list('pk', 'salesman_name'):
            self.by_name[(name or '').strip().upper()].append(pk)

    @staticmethod
    def usable(text):
        t = (text or '').strip()
        return bool(t) and t not in PLACEHOLDER_NAMES and not (t.startswith('-') and t.endswith('-'))

    def resolve(self, text):
        """(canonical name, so.Salesman id or None, note)."""
        text = (text or '').strip()
        canonical = self.mapping.get(text.lower(), text)
        ids = self.by_name.get(canonical.strip().upper()) or self.by_name.get(text.upper()) or []
        if len(ids) == 1:
            return canonical, ids[0], ''
        return canonical, None, 'several salesmen share this name' if len(ids) > 1 else 'no matching salesman'


def sync_customers_from_rows(rows):
    """After a SAP quotation / sales order upload: keep Alabama's customer table in step with the file.

    `rows` = iterable of (customer code, customer name, salesman text). Per unique code the customer is found or
    created and takes the file's name (same rules as the other uploads), and an EMPTY salesman is filled when the
    salesman text resolves cleanly. Writes only AlabamaCustomer. Never raises: a problem here must not fail an upload.
    Returns (customers touched, salesmen filled)."""
    from django.db import transaction
    from .models import AlabamaCustomer
    touched = filled = 0
    try:
        with transaction.atomic():                       # savepoint: a failure here leaves the upload's own data alone
            cache, resolver, seen = {}, SalesmanResolver(), {}
            for code, name, salesman in rows:
                code = (code or '').strip()
                if not code or code in seen:
                    continue
                seen[code] = (name, salesman)
            for code, (name, salesman) in seen.items():
                customer = get_or_create_alabama_customer(code[:CODE_MAX], name, cache=cache)
                touched += 1
                if customer.salesman_id is None and resolver.usable(salesman):
                    sid = resolver.resolve(salesman)[1]
                    if sid:
                        AlabamaCustomer.objects.filter(pk=customer.pk, salesman__isnull=True).update(salesman_id=sid)
                        filled += 1
    except Exception:
        return 0, 0
    return touched, filled

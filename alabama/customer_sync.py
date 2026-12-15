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

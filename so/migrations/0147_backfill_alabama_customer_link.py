"""Link every existing ALABAMA quotation / sales order to Alabama's own customer (matched by customer code).

Only ALABAMA rows are touched, only the new `alabama_customer` column is written, and nothing is deleted. An Alabama
customer that does not exist yet is created from the shared customer's details (not 'name verified'). Walk-in / CASH
customers are left unlinked: their printed name is typed on the document. Safe to re-run; the reverse is a no-op."""
from django.db import migrations


def link(apps, schema_editor):
    from so.quotation_customer_details import is_walkin_customer
    Quotation = apps.get_model('so', 'Quotation')
    SalesOrder = apps.get_model('so', 'SalesOrder')
    Customer = apps.get_model('so', 'Customer')
    AlabamaCustomer = apps.get_model('alabama', 'AlabamaCustomer')

    by_code = {(c.customer_code or '').strip().upper(): c for c in AlabamaCustomer.objects.all()}
    for Model in (Quotation, SalesOrder):
        cust_ids = (Model.objects.filter(division='ALABAMA', alabama_customer__isnull=True)
                    .values_list('customer_id', flat=True).distinct())
        for cust in Customer.objects.filter(pk__in=list(cust_ids)):
            code = (cust.customer_code or '').strip()
            if not code or is_walkin_customer(cust):
                continue
            ac = by_code.get(code.upper())
            if ac is None:
                ac = AlabamaCustomer.objects.create(
                    customer_code=code[:50], customer_name=(cust.customer_name or code)[:255],
                    salesman_id=cust.salesman_id, legacy_customer_id=cust.pk, name_verified=False)
                by_code[code.upper()] = ac
            Model.objects.filter(division='ALABAMA', customer_id=cust.pk,
                                 alabama_customer__isnull=True).update(alabama_customer=ac)


class Migration(migrations.Migration):

    dependencies = [
        ('so', '0146_alabama_customer_link'),
    ]

    operations = [
        migrations.RunPython(link, migrations.RunPython.noop),
    ]

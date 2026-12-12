"""Step 2 of 3: copy the Junaid customers that Alabama already uses into AlabamaCustomer and link every existing
Alabama sales line / delivery order to its copy BY ID (never by name, so nothing can be mis-matched).

Customers copied: every so.Customer used by an Alabama sales line or delivery order, plus those used by in-app
quotations / sales orders of the ALABAMA division (not linked here -- copied so the later in-app step has them ready).
so.Customer rows are only READ. The old link stays in `legacy_customer`, so this is fully reversible.
Idempotent: safe to run again (existing copies are reused)."""

from django.db import migrations
from django.db.models import OuterRef, Subquery


def forwards(apps, schema_editor):
    SoCustomer = apps.get_model('so', 'Customer')
    Quotation = apps.get_model('so', 'Quotation')
    SalesOrder = apps.get_model('so', 'SalesOrder')
    AlabamaCustomer = apps.get_model('alabama', 'AlabamaCustomer')
    SalesLine = apps.get_model('alabama', 'AlabamaSalesLine')
    DeliveryOrder = apps.get_model('alabama', 'AlabamaDeliveryOrder')

    used = set(SalesLine.objects.exclude(legacy_customer__isnull=True).values_list('legacy_customer_id', flat=True).distinct())
    used |= set(DeliveryOrder.objects.exclude(legacy_customer__isnull=True).values_list('legacy_customer_id', flat=True).distinct())
    used |= set(Quotation.objects.filter(division='ALABAMA').values_list('customer_id', flat=True).distinct())
    used |= set(SalesOrder.objects.filter(division='ALABAMA').values_list('customer_id', flat=True).distinct())
    used.discard(None)

    already = set(AlabamaCustomer.objects.exclude(legacy_customer_id__isnull=True).values_list('legacy_customer_id', flat=True))
    taken_codes = set(AlabamaCustomer.objects.values_list('customer_code', flat=True))

    to_create = []
    todo = sorted(used - already)
    for start in range(0, len(todo), 500):
        for c in SoCustomer.objects.filter(pk__in=todo[start:start + 500]):
            if c.customer_code in taken_codes:      # an AlabamaCustomer with this code already exists: reuse it
                AlabamaCustomer.objects.filter(customer_code=c.customer_code, legacy_customer_id__isnull=True) \
                    .update(legacy_customer_id=c.pk)
                continue
            taken_codes.add(c.customer_code)
            to_create.append(AlabamaCustomer(
                customer_code=c.customer_code,
                customer_name=c.customer_name,
                salesman_id=c.salesman_id,
                phone_number=c.phone_number,
                address=c.address,
                vat_number=c.vat_number,
                legacy_customer_id=c.pk,
            ))
    AlabamaCustomer.objects.bulk_create(to_create, batch_size=500)

    # One statement per table: point each row at the copy made from its old customer.
    for model in (SalesLine, DeliveryOrder):
        model.objects.filter(customer__isnull=True, legacy_customer__isnull=False).update(
            customer_id=Subquery(
                AlabamaCustomer.objects.filter(legacy_customer_id=OuterRef('legacy_customer_id')).values('pk')[:1]
            )
        )

    # Safety net: refuse to continue (rolls the step back) if any row was left without a customer.
    for model in (SalesLine, DeliveryOrder):
        missing = model.objects.filter(customer__isnull=True).count()
        if missing:
            raise RuntimeError(
                f'{model.__name__}: {missing} row(s) have no customer after the Alabama customer backfill; '
                f'aborting so nothing is lost. Fix those rows and run the migration again.'
            )


class Migration(migrations.Migration):

    dependencies = [
        ('alabama', '0014_alabama_customer'),
        ('so', '0145_itemplanpercent_basis_itemplanpercentlog_new_basis_and_more'),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]

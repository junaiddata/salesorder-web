"""Step 1 of 3 for Alabama's own customer table: add AlabamaCustomer and a NULLABLE new `customer` link.

The old `customer` -> so.Customer column is renamed to `legacy_customer` (data untouched, kept as the rollback record),
and a new nullable `customer` -> AlabamaCustomer is added next to it. 0015 fills it, 0016 makes it required."""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('alabama', '0013_alabama_item_media'),
        ('so', '0145_itemplanpercent_basis_itemplanpercentlog_new_basis_and_more'),
    ]

    operations = [
        migrations.CreateModel(
            name='AlabamaCustomer',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('customer_code', models.CharField(max_length=50, unique=True)),
                ('customer_name', models.CharField(max_length=255)),
                ('phone_number', models.CharField(blank=True, max_length=50, null=True)),
                ('address', models.TextField(blank=True, null=True)),
                ('vat_number', models.CharField(blank=True, max_length=100, null=True)),
                ('legacy_customer_id', models.IntegerField(
                    blank=True, db_index=True, null=True,
                    help_text='id of the so.Customer this was copied from (migration only).')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('salesman', models.ForeignKey(
                    blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+',
                    to='so.salesman')),
            ],
            options={
                'verbose_name': 'Alabama customer',
                'verbose_name_plural': 'Alabama customers',
                'ordering': ['customer_name'],
                'indexes': [models.Index(fields=['customer_name'], name='alabama_ala_custome_bcb5b1_idx')],
            },
        ),

        # db_index=False drops the old FK index first: on PostgreSQL a renamed column keeps its index name, which would
        # collide with the index of the new `customer` column added below.
        # --- sales lines: old link -> legacy_customer, new nullable link -> customer ---
        migrations.AlterField(
            model_name='alabamasalesline',
            name='customer',
            field=models.ForeignKey(null=True, blank=True, db_index=False, on_delete=django.db.models.deletion.SET_NULL,
                                    related_name='+', to='so.customer'),
        ),
        migrations.RenameField(model_name='alabamasalesline', old_name='customer', new_name='legacy_customer'),
        migrations.AddField(
            model_name='alabamasalesline',
            name='customer',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE,
                                    related_name='sales_lines', to='alabama.alabamacustomer'),
        ),

        # --- delivery orders: same ---
        migrations.AlterField(
            model_name='alabamadeliveryorder',
            name='customer',
            field=models.ForeignKey(null=True, blank=True, db_index=False, on_delete=django.db.models.deletion.SET_NULL,
                                    related_name='+', to='so.customer'),
        ),
        migrations.RenameField(model_name='alabamadeliveryorder', old_name='customer', new_name='legacy_customer'),
        migrations.AddField(
            model_name='alabamadeliveryorder',
            name='customer',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE,
                                    related_name='delivery_orders', to='alabama.alabamacustomer'),
        ),
    ]

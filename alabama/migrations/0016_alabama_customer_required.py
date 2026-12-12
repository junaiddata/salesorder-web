"""Step 3 of 3: now that every Alabama sales line / delivery order has an AlabamaCustomer, make the link required."""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('alabama', '0015_backfill_alabama_customers'),
    ]

    operations = [
        migrations.AlterField(
            model_name='alabamasalesline',
            name='customer',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='sales_lines',
                                    to='alabama.alabamacustomer'),
        ),
        migrations.AlterField(
            model_name='alabamadeliveryorder',
            name='customer',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='delivery_orders',
                                    to='alabama.alabamacustomer'),
        ),
    ]

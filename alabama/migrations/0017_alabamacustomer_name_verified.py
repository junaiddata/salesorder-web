from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('alabama', '0016_alabama_customer_required'),
    ]

    operations = [
        migrations.AddField(
            model_name='alabamacustomer',
            name='name_verified',
            field=models.BooleanField(
                db_index=True, default=False,
                help_text='True once the name came from an Alabama source (upload / SAP data / manual fix). '
                          'False = still the name copied from Junaid.'),
        ),
    ]

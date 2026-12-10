from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('bangladeshpi', '0010_issuing_bank_bin'),
    ]

    operations = [
        migrations.AddField(model_name='bangladeshcommercialinvoice', name='issuing_bank_tin',
                            field=models.CharField(blank=True, max_length=40)),
    ]

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('bangladeshpi', '0011_issuing_bank_tin'),
    ]

    operations = [
        migrations.AddField(model_name='bangladeshcommercialinvoice', name='irc_number',
                            field=models.CharField(blank=True, max_length=40)),
    ]

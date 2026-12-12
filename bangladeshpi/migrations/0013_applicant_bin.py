from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('bangladeshpi', '0012_irc_number'),
    ]

    operations = [
        migrations.AddField(model_name='bangladeshcommercialinvoice', name='applicant_bin',
                            field=models.CharField(blank=True, max_length=40)),
    ]

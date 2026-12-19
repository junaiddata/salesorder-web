from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('bangladeshpi', '0013_applicant_bin'),
    ]

    operations = [
        migrations.AddField(model_name='bangladeshcommercialinvoice', name='heading_code',
                            field=models.CharField(blank=True, max_length=20)),
    ]

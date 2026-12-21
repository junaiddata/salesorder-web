from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('bangladeshpi', '0014_heading_code'),
    ]

    operations = [
        migrations.AddField(model_name='bangladeshcommercialinvoice', name='use_e_labels',
                            field=models.BooleanField(default=False)),
    ]

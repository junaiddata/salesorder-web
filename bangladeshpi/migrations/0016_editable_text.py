from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('bangladeshpi', '0015_use_e_labels'),
    ]

    operations = [
        migrations.AddField(model_name='bangladeshcommercialinvoice', name='notify_text',
                            field=models.TextField(blank=True)),
        migrations.AddField(model_name='bangladeshcommercialinvoice', name='goods_text',
                            field=models.TextField(blank=True)),
        migrations.AddField(model_name='bangladeshcommercialinvoice', name='legal_text',
                            field=models.TextField(blank=True)),
        migrations.CreateModel(
            name='BangladeshCommercialText',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('notify_text', models.TextField(blank=True)),
                ('goods_text', models.TextField(blank=True)),
                ('legal_text', models.TextField(blank=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
        ),
    ]

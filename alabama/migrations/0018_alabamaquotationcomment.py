from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('alabama', '0017_alabamacustomer_name_verified'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='AlabamaQuotationComment',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('kind', models.CharField(choices=[('SAP', 'SAP quotation'), ('APP', 'App quotation')], max_length=3)),
                ('ref', models.CharField(max_length=100)),
                ('text', models.TextField()),
                ('author_name', models.CharField(blank=True, default='', max_length=150)),
                ('author_role', models.CharField(blank=True, default='', max_length=20)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('author', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['created_at', 'id'],
                'indexes': [models.Index(fields=['kind', 'ref'], name='alabama_ala_kind_92e57b_idx')],
            },
        ),
    ]

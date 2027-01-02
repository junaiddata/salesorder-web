from django.db import migrations


def add_purchasers(apps, schema_editor):
    Purchaser = apps.get_model('purchaserequest', 'Purchaser')
    for source in ('local', 'import'):
        Purchaser.objects.get_or_create(source=source)


class Migration(migrations.Migration):
    dependencies = [('purchaserequest', '0011_approvalaction_decision_and_more')]
    operations = [migrations.RunPython(add_purchasers, migrations.RunPython.noop)]

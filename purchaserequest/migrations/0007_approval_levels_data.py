from django.db import migrations

LEVELS = [(1, 'Sales Director'), (2, 'Finance / Accounts'), (3, 'Manager')]


def add_levels(apps, schema_editor):
    ApprovalLevel = apps.get_model('purchaserequest', 'ApprovalLevel')
    for number, name in LEVELS:
        ApprovalLevel.objects.get_or_create(number=number, defaults={'name': name})
    # Requests already waiting start at the first level.
    apps.get_model('purchaserequest', 'PurchaseRequest').objects.filter(status='submitted', level=None).update(
        level=ApprovalLevel.objects.get(number=1))


class Migration(migrations.Migration):
    dependencies = [('purchaserequest', '0006_approvalaction_approvallevel_purchaserequest_level')]

    operations = [migrations.RunPython(add_levels, migrations.RunPython.noop)]

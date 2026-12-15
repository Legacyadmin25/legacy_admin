from django.conf import settings
from django.db import migrations


def clear_placeholder_easypay_numbers(apps, schema_editor):
    """Clear placeholder 95047... EasyPay numbers unless 5047 is explicitly configured."""
    if (getattr(settings, 'EASY_PAY_RECEIVER_ID', '') or '').strip() == '5047':
        return
    Policy = apps.get_model('members', 'Policy')
    Policy.objects.filter(easypay_number__startswith='95047').exclude(
        scheme__easypay_biller_code__isnull=False,
        scheme__easypay_biller_code__gt='',
    ).update(easypay_number='')


class Migration(migrations.Migration):

    dependencies = [
        ('members', '0015_switch_existing_debit_orders_to_eft'),
    ]

    operations = [
        migrations.RunPython(
            clear_placeholder_easypay_numbers,
            reverse_code=migrations.RunPython.noop,
        ),
    ]

from django.db import migrations


def switch_debit_orders_to_eft(apps, schema_editor):
    """Switch existing DEBIT_ORDER policies to EFT; leave PayFast/EasyPay untouched."""
    Policy = apps.get_model('members', 'Policy')
    Policy.objects.filter(payment_method='DEBIT_ORDER').update(
        payment_method='EFT',
        eft_agreed=True,
    )


class Migration(migrations.Migration):

    dependencies = [
        ('members', '0014_policy_payfast_billing_date_and_more'),
    ]

    operations = [
        migrations.RunPython(
            switch_debit_orders_to_eft,
            reverse_code=migrations.RunPython.noop,
        ),
    ]

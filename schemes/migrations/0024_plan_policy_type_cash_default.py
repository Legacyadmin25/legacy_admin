from django.db import migrations, models


def convert_existing_plans_to_cash(apps, schema_editor):
    Plan = apps.get_model('schemes', 'Plan')
    SchemeProduct = apps.get_model('schemes', 'SchemeProduct')
    Plan.objects.filter(policy_type='service').update(policy_type='cash')
    SchemeProduct.objects.filter(policy_type='service').update(policy_type='cash')


class Migration(migrations.Migration):

    dependencies = [
        ('schemes', '0023_scheme_owner_contact_fields'),
    ]

    operations = [
        migrations.AlterField(
            model_name='plan',
            name='policy_type',
            field=models.CharField(
                choices=[('cash', 'Cash Based'), ('service', 'Service Based')],
                default='cash',
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name='schemeproduct',
            name='policy_type',
            field=models.CharField(
                choices=[('cash', 'Cash Based'), ('service', 'Service Based')],
                default='cash',
                max_length=20,
            ),
        ),
        migrations.RunPython(
            convert_existing_plans_to_cash,
            migrations.RunPython.noop,
        ),
    ]

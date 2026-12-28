from django.db import migrations, models


def enable_auto_approve_for_existing_schemes(apps, schema_editor):
    Scheme = apps.get_model('schemes', 'Scheme')
    Scheme.objects.filter(allow_direct_retail_pricing=False).update(
        allow_direct_retail_pricing=True
    )


class Migration(migrations.Migration):

    dependencies = [
        ('schemes', '0026_scheme_billing_paid_by_branch'),
    ]

    operations = [
        migrations.AlterField(
            model_name='scheme',
            name='allow_direct_retail_pricing',
            field=models.BooleanField(
                default=True,
                help_text=(
                    "If enabled (default), Scheme / Parlour Managers' retail selling prices "
                    "at or above Wholesale Cost are automatically approved and applied immediately "
                    "with audit logging. Below-wholesale prices show a warning and must be amended before saving."
                ),
            ),
        ),
        migrations.RunPython(
            enable_auto_approve_for_existing_schemes,
            migrations.RunPython.noop,
        ),
    ]

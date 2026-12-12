from django.db import migrations


def seed_banks(apps, schema_editor):
    from branches.banks import sync_south_african_banks

    Bank = apps.get_model("branches", "Bank")
    sync_south_african_banks(Bank)


def noop_reverse(apps, schema_editor):
    # Preserve existing Bank records on rollback to avoid breaking foreign keys.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("branches", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(seed_banks, reverse_code=noop_reverse),
    ]

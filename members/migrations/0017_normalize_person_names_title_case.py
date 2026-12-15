import re
from django.db import migrations


def _format_person_name(value):
    text = re.sub(r'\s+', ' ', str(value or '').strip())
    if not text:
        return ''
    return ' '.join(
        re.sub(
            r"([A-Za-zÀ-ÖØ-öø-ÿ])([A-Za-zÀ-ÖØ-öø-ÿ]*)",
            lambda m: m.group(1).upper() + m.group(2).lower(),
            part,
        )
        for part in text.split(' ')
    )


def normalize_existing_person_names(apps, schema_editor):
    Member = apps.get_model('members', 'Member')
    Dependent = apps.get_model('members', 'Dependent')
    Beneficiary = apps.get_model('members', 'Beneficiary')

    for m in Member.objects.all().iterator():
        changed = []
        for field in ('first_name', 'last_name', 'spouse_first_name', 'spouse_last_name'):
            orig = getattr(m, field, '') or ''
            formatted = _format_person_name(orig)
            if orig != formatted:
                setattr(m, field, formatted)
                changed.append(field)
        if changed:
            m.save(update_fields=changed)

    for model in (Dependent, Beneficiary):
        for obj in model.objects.all().iterator():
            changed = []
            for field in ('first_name', 'last_name'):
                orig = getattr(obj, field, '') or ''
                formatted = _format_person_name(orig)
                if orig != formatted:
                    setattr(obj, field, formatted)
                    changed.append(field)
            if changed:
                obj.save(update_fields=changed)


class Migration(migrations.Migration):

    dependencies = [
        ('members', '0016_clear_placeholder_easypay_numbers'),
    ]

    operations = [
        migrations.RunPython(
            normalize_existing_person_names,
            reverse_code=migrations.RunPython.noop,
        ),
    ]

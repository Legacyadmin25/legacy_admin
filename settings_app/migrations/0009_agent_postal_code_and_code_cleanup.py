import re
from django.db import migrations, models


def _build_unique_agent_code(Agent, agent):
    raw_prefix = getattr(agent.scheme, 'prefix', '') if agent.scheme_id else ''
    clean_prefix = re.sub(r'[^A-Za-z0-9]', '', (raw_prefix or '').strip()).upper()[:6] or 'AG'
    candidate = f"{clean_prefix}-{agent.pk:04d}"[:20]
    suffix = 1
    while Agent.objects.filter(code__iexact=candidate).exclude(pk=agent.pk).exists():
        candidate = f"{clean_prefix}-{agent.pk:04d}-{suffix}"[:20]
        suffix += 1
    return candidate


def migrate_agent_postal_codes(apps, schema_editor):
    """Move 4-digit postal codes out of Agent.code into Agent.postal_code and replace bank/blank codes with Agent Codes."""
    Agent = apps.get_model('settings_app', 'Agent')
    for agent in Agent.objects.select_related('scheme').all().iterator():
        raw = (agent.code or '').strip()
        is_postal = raw.isdigit() and len(raw) == 4
        is_bank_code = raw.isdigit() and len(raw) == 6
        if is_postal:
            update_fields = []
            if not (agent.postal_code or '').strip():
                agent.postal_code = raw
                update_fields.append('postal_code')
            agent.code = _build_unique_agent_code(Agent, agent)
            update_fields.append('code')
            agent.save(update_fields=update_fields)
        elif not raw or is_bank_code:
            agent.code = _build_unique_agent_code(Agent, agent)
            agent.save(update_fields=['code'])


class Migration(migrations.Migration):

    dependencies = [
        ('settings_app', '0008_alter_underwriter_contact_number_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='agent',
            name='postal_code',
            field=models.CharField(blank=True, default='', max_length=20, verbose_name='Postal Code'),
        ),
        migrations.AlterField(
            model_name='agent',
            name='code',
            field=models.CharField(blank=True, default='', max_length=20, verbose_name='Agent Code'),
        ),
        migrations.RunPython(
            migrate_agent_postal_codes,
            reverse_code=migrations.RunPython.noop,
        ),
    ]

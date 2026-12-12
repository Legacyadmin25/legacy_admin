"""
AI Summary functionality for policy profiles.

Generates a plain-language servicing overview from anonymized policy metrics,
honoring tenant scoping and POPIA privacy controls with an instant built-in fallback.
"""

import json
import logging

from django.contrib.auth.decorators import login_required
from django.db.models import Count, Sum
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST

from config.permissions import user_has_role
from members.views_policy_detail import _get_scoped_policy_or_none
from payments.models import Payment
from settings_app.models import AIRequestLog, AIUserConsent
from settings_app.utils.ai_providers import get_active_ai_config

logger = logging.getLogger(__name__)


def _build_anonymized_policy_snapshot(policy):
    member = policy.member
    completed_qs = Payment.objects.filter(policy=policy, status='COMPLETED').order_by('-date')
    latest_payment = completed_qs.first()
    total_paid = completed_qs.aggregate(total=Sum('amount'))['total'] or 0

    dep_counts = list(policy.dependents.values('relationship').annotate(total=Count('id')))
    beneficiaries = list(policy.beneficiaries.all())
    total_share = sum(int(b.share or 0) for b in beneficiaries)

    return {
        'policy_ref': f"POLICY_{policy.id}",
        'status': policy.get_status_display(),
        'plan_name': policy.plan.name if policy.plan else 'Unassigned',
        'underwriter': policy.plan.underwriter if policy.plan else 'Unassigned',
        'scheme_name': policy.scheme.name if policy.scheme else 'Unassigned',
        'branch_name': policy.scheme.branch.name if (policy.scheme and policy.scheme.branch) else 'Unassigned',
        'main_cover': float(policy.cover_amount or (policy.plan.main_cover if policy.plan else 0) or 0),
        'monthly_premium': float(policy.premium_amount or (policy.plan.premium if policy.plan else 0) or 0),
        'payment_method': policy.get_payment_method_display(),
        'debit_day': policy.debit_instruction_day or None,
        'start_date': policy.start_date.strftime('%Y-%m-%d') if policy.start_date else None,
        'inception_date': policy.inception_date.strftime('%Y-%m-%d') if policy.inception_date else None,
        'cover_date': policy.cover_date.strftime('%Y-%m-%d') if policy.cover_date else None,
        'lapse_warning': policy.lapse_warning,
        'has_spouse': bool(member and (member.spouse_first_name or '').strip()),
        'dependents_breakdown': {row['relationship']: row['total'] for row in dep_counts},
        'dependent_count': sum(row['total'] for row in dep_counts),
        'beneficiary_count': len(beneficiaries),
        'beneficiary_total_share_pct': total_share,
        'completed_payments_count': completed_qs.count(),
        'total_paid': float(total_paid),
        'last_payment_date': latest_payment.date.strftime('%Y-%m-%d') if latest_payment else None,
        'last_payment_amount': float(latest_payment.amount) if latest_payment else None,
    }


def _build_deterministic_summary(snapshot):
    lines = [
        '### Policy Overview',
        f"- **Status:** {snapshot['status']} on **{snapshot['plan_name']}** ({snapshot['scheme_name']} / {snapshot['underwriter']})",
        f"- **Main Cover:** R{snapshot['main_cover']:,.2f} | **Monthly Premium:** R{snapshot['monthly_premium']:,.2f} ({snapshot['payment_method']})",
    ]
    if snapshot['inception_date'] or snapshot['cover_date']:
        lines.append(
            f"- **Dates:** Start {snapshot['start_date'] or '—'} | Inception {snapshot['inception_date'] or '—'} | Cover Effective {snapshot['cover_date'] or '—'}"
        )

    lines.append('')
    lines.append('### Covered Lives & Beneficiaries')
    dep_bits = [f"{k}: {v}" for k, v in snapshot['dependents_breakdown'].items()]
    spouse_txt = 'Spouse included' if snapshot['has_spouse'] else 'No spouse recorded'
    lines.append(f"- **Family Structure:** Main Member, {spouse_txt}, {snapshot['dependent_count']} dependent(s)" + (f" ({', '.join(dep_bits)})" if dep_bits else ''))
    share_note = 'Complete (100%)' if snapshot['beneficiary_total_share_pct'] == 100 else f"Attention needed ({snapshot['beneficiary_total_share_pct']}% allocated)"
    lines.append(f"- **Beneficiaries:** {snapshot['beneficiary_count']} nominated — {share_note}")

    lines.append('')
    lines.append('### Payment & Lapse Health')
    if snapshot['completed_payments_count'] > 0:
        lines.append(
            f"- **Payments Recorded:** {snapshot['completed_payments_count']} completed payment(s) totalling **R{snapshot['total_paid']:,.2f}** (latest: R{snapshot['last_payment_amount']:,.2f} on {snapshot['last_payment_date']})"
        )
    else:
        lines.append('- **Payments Recorded:** No completed payments yet.')

    if snapshot['lapse_warning'] == 'lapsed':
        lines.append('- **Lapse Risk:** High — policy is currently flagged as lapsed.')
    elif snapshot['lapse_warning'] == 'warning':
        lines.append('- **Lapse Risk:** Elevated — follow up on overdue premium.')
    else:
        lines.append('- **Lapse Risk:** None — within expected billing window.')

    lines.append('')
    lines.append('---')
    lines.append('*Generated from anonymized policy metrics using Legacy Core built-in policy analytics.*')
    return '\n'.join(lines)


@login_required
@require_POST
def generate_policy_summary(request, policy_id):
    """
    Generate a plain-language summary of anonymized policy data.
    Accessible to superusers, Administrators, Branch Owners, Scheme Managers, and Internal Admins.
    """
    allowed = request.user.is_superuser or user_has_role(
        request.user, 'Administrator', 'Branch Owner', 'Scheme Manager', 'Internal Admin'
    )
    if not allowed:
        return JsonResponse(
            {'success': False, 'error': 'You do not have permission to use the AI Summary feature.'},
            status=403,
        )

    policy = _get_scoped_policy_or_none(request, policy_id)
    if policy is None:
        return JsonResponse(
            {'success': False, 'error': 'You do not have access to this policy.'},
            status=403,
        )

    policy.check_lapse_risk()
    snapshot = _build_anonymized_policy_snapshot(policy)

    config = get_active_ai_config()
    provider = config.get('provider', 'heuristic')
    consent = AIUserConsent.objects.filter(user=request.user).first()
    has_consent = bool(consent and consent.summary_consent)

    system_prompt = (
        'You analyze anonymized South African funeral policy servicing data and return a concise markdown summary covering: '
        '1) Policy status & cover/premium, 2) Family & beneficiaries, 3) Payment behavior & lapse risk, 4) Actionable servicing notes. '
        'Never invent missing figures and never include personal names or ID numbers.'
    )

    if has_consent and provider == 'gemini' and config.get('gemini_api_key'):
        try:
            from google import genai
            client = genai.Client(api_key=config['gemini_api_key'], http_options={'timeout': 15000})
            interaction = client.interactions.create(
                model=config.get('gemini_model') or 'gemini-4-hydrogen',
                system_instruction=system_prompt,
                input=json.dumps(snapshot),
                store=False,
                timeout=15.0,
            )
            text = (interaction.output_text or '').strip()
            if text:
                AIRequestLog.objects.create(
                    user=request.user,
                    action='summary',
                    prompt_summary=f"Gemini policy summary for {snapshot['policy_ref']}",
                    model_used=config.get('gemini_model') or 'gemini',
                    response_status=True,
                )
                disclaimer = '\n\n---\n*AI summary generated from anonymized data. Always verify details directly in the policy tabs.*'
                return JsonResponse({'success': True, 'summary': text + disclaimer})
        except Exception as exc:
            logger.warning('Gemini policy summary fell back to built-in summary: %s', exc)

    elif has_consent and provider == 'openai' and config.get('openai_api_key'):
        try:
            import openai
            client = openai.OpenAI(api_key=config['openai_api_key'])
            response = client.chat.completions.create(
                model=config.get('openai_model') or 'gpt-4o',
                messages=[
                    {'role': 'system', 'content': system_prompt},
                    {'role': 'user', 'content': json.dumps(snapshot)},
                ],
                temperature=0.3,
                max_tokens=700,
                user='anonymous',
            )
            text = (response.choices[0].message.content or '').strip()
            if text:
                AIRequestLog.objects.create(
                    user=request.user,
                    action='summary',
                    prompt_summary=f"OpenAI policy summary for {snapshot['policy_ref']}",
                    model_used=config.get('openai_model') or 'gpt-4o',
                    response_status=True,
                )
                disclaimer = '\n\n---\n*AI summary generated from anonymized data. Always verify details directly in the policy tabs.*'
                return JsonResponse({'success': True, 'summary': text + disclaimer})
        except Exception as exc:
            logger.warning('OpenAI policy summary fell back to built-in summary: %s', exc)

    # Built-in instant summary (used offline, when external API key isn't configured, or when AI consent hasn't been opted into)
    AIRequestLog.objects.create(
        user=request.user,
        action='summary',
        prompt_summary=f"Built-in policy summary for {snapshot['policy_ref']}",
        model_used='built-in-analytics',
        response_status=True,
    )
    return JsonResponse({
        'success': True,
        'summary': _build_deterministic_summary(snapshot),
    })

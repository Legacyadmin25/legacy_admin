from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.urls import reverse

from config.permissions import filter_by_user_scope
from members.models import Policy
from members.services_policy_search import (
    detect_policy_match_reason,
    find_exact_policy_redirect,
    search_policies,
)


@login_required
def search_suggestions(request):
    """
    Live autocomplete suggestions across all policy lookup methods (encrypted IDs,
    passports, names, phone/WhatsApp, EasyPay, UW policy no., spouse/dependents/beneficiaries),
    strictly tenant-scoped via filter_by_user_scope.
    """
    query = (request.GET.get('q') or '').strip()
    if len(query) < 2:
        return JsonResponse({'suggestions': [], 'exact_match': False, 'redirect_url': None})

    base_qs = filter_by_user_scope(
        Policy.objects.select_related('member', 'scheme', 'plan', 'scheme__branch', 'underwritten_by')
        .prefetch_related('dependents', 'beneficiaries'),
        request.user,
        Policy,
    )

    exact_match = None
    exact_policy = find_exact_policy_redirect(base_qs, query)
    if exact_policy:
        exact_match = {
            'id': exact_policy.id,
            'redirect_url': reverse('members:policy_detail', kwargs={'policy_id': exact_policy.id}),
        }

    matched_qs, encrypted_reasons = search_policies(base_qs, query, include_reasons=True)
    policies = list(matched_qs.order_by('-created_at', '-id')[:10])

    suggestions = []
    for policy in policies:
        member = policy.member
        policy_ref = policy.membership_number or policy.policy_number or policy.uw_membership_number or f"ID #{policy.pk}"
        reason = detect_policy_match_reason(policy, query, encrypted_reasons)
        extra_bits = [f"#{policy_ref}"]
        if reason:
            extra_bits.append(reason)
        if policy.scheme:
            extra_bits.append(policy.scheme.name)
        suggestions.append({
            'id': policy_ref,
            'text': f"{member.first_name} {member.last_name}".strip(),
            'type': policy.get_status_display() or 'Policy',
            'extra': ' • '.join(extra_bits),
            'redirect_url': reverse('members:policy_detail', kwargs={'policy_id': policy.id}),
        })

    return JsonResponse({
        'suggestions': suggestions,
        'exact_match': exact_match is not None,
        'redirect_url': exact_match['redirect_url'] if exact_match else None,
    })

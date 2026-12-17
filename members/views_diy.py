"""Agent DIY referral link entry point into the unified 9-step policy wizard."""

from django.core import signing
from django.shortcuts import redirect, render

from settings_app.models import Agent


def _resolve_agent_from_token(token):
    agent = Agent.objects.select_related('scheme', 'scheme__branch').filter(diy_token=token).first()
    if agent:
        return agent

    try:
        agent_pk = signing.TimestampSigner().unsign(token)
        if str(agent_pk).isdigit():
            return Agent.objects.select_related('scheme', 'scheme__branch').filter(pk=int(agent_pk)).first()
    except signing.BadSignature:
        return None
    return None


def diy_signup_start(request, token=None):
    """Validate an agent DIY referral token, seed session context, and enter Step 1."""
    agent = _resolve_agent_from_token(token) if token else None
    if not agent or not agent.scheme_id or not getattr(agent.scheme, 'active', False):
        return render(
            request,
            'members/public_enrollment/link_invalid.html',
            {'error': 'This agent referral link is invalid, inactive, or not linked to an active scheme.'},
            status=404,
        )

    from members.views_short_links import _is_link_preview_bot, _render_scheme_og_preview
    if _is_link_preview_bot(request):
        return _render_scheme_og_preview(
            request,
            agent.scheme,
            target_url=request.build_absolute_uri(),
            canonical_url=request.build_absolute_uri(),
            agent=agent,
        )

    request.session['enrollment_token'] = f'agent-diy-{agent.pk}'
    request.session['enrollment_scheme_id'] = agent.scheme_id
    request.session['enrollment_branch_id'] = agent.scheme.branch_id if agent.scheme_id else None
    request.session['enrollment_agent_id'] = agent.pk
    request.session.pop('policy_id', None)

    return redirect('members:step1_personal')


__all__ = ['diy_signup_start']

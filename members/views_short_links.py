import re

from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse

from members.models_public_enrollment import EnrollmentLink
from settings_app.models import Agent

_PREVIEW_BOT_TOKENS = (
    'whatsapp',
    'facebookexternalhit',
    'facebot',
    'twitterbot',
    'telegrambot',
    'linkedinbot',
    'slackbot',
    'discordbot',
    'applebot',
    'skypeuripreview',
    'pinterest',
)


def _is_link_preview_bot(request) -> bool:
    if request.GET.get('preview') == '1':
        return True
    ua = (request.META.get('HTTP_USER_AGENT') or '').lower()
    return any(tok in ua for tok in _PREVIEW_BOT_TOKENS)


def _build_og_image_url(request, scheme) -> str:
    if scheme and getattr(scheme, 'logo', None) and getattr(scheme.logo, 'name', ''):
        try:
            return request.build_absolute_uri(scheme.logo.url)
        except Exception:
            pass
    if scheme and getattr(scheme, 'branch_id', None):
        branch = scheme.branch
        if getattr(branch, 'logo', None) and getattr(branch.logo, 'name', ''):
            try:
                return request.build_absolute_uri(branch.logo.url)
            except Exception:
                pass
    try:
        return request.build_absolute_uri(static('images/company-logo.png'))
    except Exception:
        return ''


def _render_scheme_og_preview(request, scheme, target_url, canonical_url=None, agent=None):
    agent_name = ''
    if agent:
        agent_name = f"{getattr(agent, 'full_name', '')} {getattr(agent, 'surname', '')}".strip() or getattr(agent, 'code', '') or ''
    join_url = canonical_url or request.build_absolute_uri()
    return render(
        request,
        'members/diy_og_preview.html',
        {
            'scheme': scheme,
            'agent': agent,
            'agent_name': agent_name,
            'og_image_url': _build_og_image_url(request, scheme),
            'join_url': join_url,
            'target_url': target_url,
            'preview_only': request.GET.get('preview') == '1',
        },
    )


def _resolve_agent_for_join(agent_ref: str):
    """
    Resolve `/join/<agent_ref>/` safely without ever crossing schemes:
    1. Disambiguated `<prefix>-<code>-<pk>` or `<code>-<pk>` suffix match.
    2. Unique case-insensitive `Agent.code` match (fails closed if ambiguous).
    3. Exact numeric `Agent.pk` fallback.
    """
    ref = (agent_ref or '').strip()
    if not ref:
        return None

    m = re.search(r'-(\d+)$', ref)
    if m:
        pk = int(m.group(1))
        candidate = Agent.objects.select_related('scheme', 'scheme__branch').filter(pk=pk).first()
        if candidate and (
            candidate.get_join_slug().lower() == ref.lower()
            or (candidate.postal_code and ref.lower().endswith(f"-{candidate.postal_code.lower()}-{candidate.pk}"))
        ):
            return candidate

    matches = list(Agent.objects.select_related('scheme', 'scheme__branch').filter(code__iexact=ref)[:2])
    if len(matches) == 1:
        return matches[0]

    if ref.isdigit() and len(matches) == 0:
        pk_match = Agent.objects.select_related('scheme', 'scheme__branch').filter(pk=int(ref)).first()
        if pk_match:
            return pk_match

    postal_matches = list(
        Agent.objects.select_related('scheme', 'scheme__branch').filter(postal_code__iexact=ref)[:2]
    )
    if len(postal_matches) == 1:
        return postal_matches[0]

    return None


def _handle_agent_diy_entry(request, agent, canonical_url=None):
    if not agent or not agent.scheme_id or not getattr(agent.scheme, 'active', False):
        return render(
            request,
            'members/public_enrollment/link_invalid.html',
            {'error': 'This agent referral link is invalid, inactive, or not linked to an active scheme.'},
            status=404,
        )

    if not agent.diy_token:
        agent.generate_diy_token()

    target_url = reverse('members:diy_signup_start', args=[agent.diy_token])

    if _is_link_preview_bot(request):
        scheme = agent.scheme
        join_url = canonical_url or request.build_absolute_uri(reverse('diy_join', args=[agent.get_join_slug()]))
        return _render_scheme_og_preview(
            request,
            scheme,
            target_url=request.build_absolute_uri(target_url),
            canonical_url=join_url,
            agent=agent,
        )

    return redirect('members:diy_signup_start', token=agent.diy_token)


def enrollment_short_redirect(request, link_id):
    link = get_object_or_404(
        EnrollmentLink.objects.select_related('scheme', 'scheme__branch', 'agent'),
        pk=link_id,
    )
    apply_url = link.get_apply_url(request)
    if _is_link_preview_bot(request):
        return _render_scheme_og_preview(
            request,
            link.scheme,
            target_url=apply_url,
            canonical_url=request.build_absolute_uri(),
            agent=link.agent,
        )
    return redirect(apply_url)


def diy_short_redirect(request, agent_id):
    agent = Agent.objects.select_related('scheme', 'scheme__branch').filter(pk=agent_id).first()
    if not agent:
        return _handle_agent_diy_entry(request, None)
    return _handle_agent_diy_entry(request, agent, canonical_url=request.build_absolute_uri())


def diy_join_redirect(request, agent_ref):
    agent = _resolve_agent_for_join(agent_ref)
    return _handle_agent_diy_entry(request, agent, canonical_url=request.build_absolute_uri())

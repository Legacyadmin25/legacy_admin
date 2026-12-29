"""
AI Search Assistant for Find Policy.

Supports:
1. Fast deterministic direct lookup for ID numbers, passports, names, phone/WhatsApp,
   emails, policy/UW/EasyPay numbers (zero external API calls, zero PII sent externally).
2. Deterministic natural-language parser translating plain-English criteria into real
   `find_policy` query parameters (strictly tenant-scoped to accessible branches/schemes).
3. Optional POPIA-redacted LLM enhancement (Google Gemini via google-genai, OpenAI, or
   local Ollama/vLLM via `AISettings`), always falling back cleanly to the deterministic parser.
"""

import logging
import re
from datetime import timedelta
from typing import Optional

from dateutil.relativedelta import relativedelta
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST
from pydantic import BaseModel

from config.permissions import (
    filter_by_user_scope,
    get_user_branches,
    get_user_schemes,
    user_has_role,
)
from members.models import Policy
from settings_app.models import Agent
from settings_app.utils.ai_privacy import redact_pii
from settings_app.utils.ai_providers import (
    _call_gemini_structured,
    _call_openai_compatible_structured,
    _log_ai_call,
    get_active_ai_config,
)

logger = logging.getLogger(__name__)

_NL_KEYWORDS = {
    'find', 'show', 'give', 'list', 'get', 'all', 'members', 'member', 'policies',
    'policy', 'clients', 'client', 'active', 'lapsed', 'waiting', 'grace', 'cancelled',
    'canceled', 'claimed', 'easypay', 'easy', 'eft', 'debit', 'joined', 'after',
    'before', 'since', 'last', 'this', 'year', 'month', 'months', 'days', 'under',
    'branch', 'scheme', 'plan', 'with', 'without', 'no', 'has', 'dependents',
    'dependent', 'children', 'child', 'spouse', 'cover', 'above', 'over', 'below',
    'min', 'max', 'underwriter', 'agent', 'between', 'from', 'who',
}

_COMMON_UNDERWRITERS = [
    ('rand mutual assurance', 'Rand Mutual Assurance'),
    ('rma', 'Rand Mutual Assurance'),
    ('clientele', 'Clientele'),
    ('hollard', 'Hollard'),
    ('old mutual', 'Old Mutual'),
    ('sanlam', 'Sanlam'),
    ('assupol', 'Assupol'),
    ('safrican', 'Safrican'),
]


class AIPolicyFilterSchema(BaseModel):
    q: str = ''
    status: str = ''
    payment_method: str = ''
    branch_name: str = ''
    scheme_name: str = ''
    underwriter: str = ''
    date_from: str = ''
    date_to: str = ''
    cover_min: str = ''
    cover_max: str = ''
    has_dependents: str = ''
    has_spouse: str = ''


def _is_authorized_for_ai_search(user):
    return user.is_superuser or user_has_role(
        user, 'Administrator', 'Branch Owner', 'Scheme Manager', 'Internal Admin'
    )


def _is_direct_identifier_query(query: str) -> bool:
    """True when query is clearly a direct ID, policy/EasyPay/phone/email or plain person name."""
    cleaned = query.strip()
    if not cleaned:
        return False

    digits = ''.join(ch for ch in cleaned if ch.isdigit())
    # SA ID, passport, policy ref, UW ref, phone, email
    if '@' in cleaned and ' ' not in cleaned:
        return True
    if len(digits) >= 5 and all(ch.isdigit() or ch in ' -+' for ch in cleaned):
        return True
    if ' ' not in cleaned and any(ch.isdigit() for ch in cleaned) and len(cleaned) >= 4:
        return True

    words = [re.sub(r'[^\w]', '', w).lower() for w in cleaned.split()]
    words = [w for w in words if w]
    if 1 <= len(words) <= 3 and not any(w in _NL_KEYWORDS for w in words):
        return True
    return False


def _match_scoped_entity(text_lower: str, items, attr='name', extra_attr=None):
    """Find best longest accessible Branch/Scheme/Agent match inside `text_lower`."""
    candidates = []
    for obj in items:
        val = (getattr(obj, attr, '') or '').strip()
        extra = (getattr(obj, extra_attr, '') or '').strip() if extra_attr else ''
        if val:
            candidates.append((len(val), val.lower(), obj))
        if extra and len(extra) >= 2:
            candidates.append((len(extra), extra.lower(), obj))

    candidates.sort(key=lambda x: -x[0])
    # Pass 1: full phrase match (e.g. "greytown branch" or "shepstone funeral scheme")
    for _, low, obj in candidates:
        if low in text_lower:
            return obj

    # Pass 2: significant word match >= 4 chars (e.g. "greytown" matches "Greytown Branch")
    stopwords = {'branch', 'scheme', 'funeral', 'burial', 'society', 'parlour', 'plan', 'group', 'the', 'and'}
    for _, low, obj in candidates:
        for word in re.findall(r'[a-z0-9]+', low):
            if len(word) >= 4 and word not in stopwords and re.search(rf'\b{re.escape(word)}\b', text_lower):
                return obj
    return None


def _parse_natural_language_query(query: str, user) -> dict:
    """Deterministically extract real `find_policy` GET parameters within the user's tenant scope."""
    low = query.lower()
    today = timezone.localdate()
    filters = {}

    # 1. Status
    status_rules = [
        (r'\bwaiting(?:\s+period)?\b', 'waiting'),
        (r'\bgrace(?:\s+period)?\b', 'grace'),
        (r'\blapsed\b', 'lapsed'),
        (r'\bcancell?ed\b', 'cancelled'),
        (r'\bclaimed\b', 'claimed'),
        (r'\bactive\b', 'active'),
    ]
    for pattern, code in status_rules:
        if re.search(pattern, low):
            filters['status'] = code
            break

    # 2. Payment method
    if re.search(r'\beasy\s*pay\b', low):
        filters['payment_method'] = 'EASYPAY'
    elif re.search(r'\beft\b', low):
        filters['payment_method'] = 'EFT'
    elif re.search(r'\bdebit(?:\s*order)?\b|\blinkserv\b', low):
        filters['payment_method'] = 'DEBIT_ORDER'

    # 3. Accessible branches, schemes, agents, underwriters (strictly tenant-scoped)
    branches = list(get_user_branches(user).order_by('name'))
    schemes = list(get_user_schemes(user).order_by('name'))
    agents = list(Agent.objects.filter(scheme__in=schemes).order_by('full_name', 'surname'))

    matched_scheme = _match_scoped_entity(low, schemes, attr='name', extra_attr='prefix')
    if matched_scheme:
        filters['scheme'] = str(matched_scheme.id)

    matched_branch = _match_scoped_entity(low, branches, attr='name', extra_attr='code')
    if matched_branch:
        filters['branch'] = str(matched_branch.id)

    for ag in agents:
        ag_full = f"{ag.full_name} {ag.surname}".strip().lower()
        if ag_full and len(ag_full) >= 4 and ag_full in low:
            filters['agent'] = str(ag.id)
            break

    # Underwriter check across scoped policies + common SA underwriters
    scoped_policies = filter_by_user_scope(Policy.objects.all(), user, Policy)
    scoped_uws = sorted({
        u.strip()
        for u in scoped_policies.exclude(plan__underwriter__isnull=True).exclude(plan__underwriter='').values_list('plan__underwriter', flat=True)
        if u and u.strip()
    }, key=lambda s: -len(s))
    for uw in scoped_uws:
        if uw.lower() in low:
            filters['underwriter'] = uw
            break
    if 'underwriter' not in filters:
        for alias, canonical in _COMMON_UNDERWRITERS:
            if re.search(rf'\b{re.escape(alias)}\b', low):
                filters['underwriter'] = canonical
                break

    # 4. Dependents & Spouse flags
    if re.search(r'\b(?:no|without)\s+(?:any\s+)?dependents?\b|\bno\s+children\b', low):
        filters['has_dependents'] = 'no'
    elif re.search(r'\b(?:with|has|have)\s+dependents?\b|\bwith\s+children\b', low):
        filters['has_dependents'] = 'yes'

    if re.search(r'\b(?:no|without)\s+(?:a\s+)?spouse\b', low):
        filters['has_spouse'] = 'no'
    elif re.search(r'\b(?:with|has|have)\s+(?:a\s+)?spouse\b', low):
        filters['has_spouse'] = 'yes'

    # 5. Date filters
    if re.search(r'\bthis\s+year\b', low):
        filters['date_from'] = f'{today.year}-01-01'
    elif re.search(r'\blast\s+year\b', low):
        filters['date_from'] = f'{today.year - 1}-01-01'
        filters['date_to'] = f'{today.year - 1}-12-31'
    elif re.search(r'\bthis\s+month\b', low):
        filters['date_from'] = today.replace(day=1).strftime('%Y-%m-%d')
    elif re.search(r'\blast\s+month\b', low):
        prev_start = (today.replace(day=1) - relativedelta(months=1))
        prev_end = today.replace(day=1) - timedelta(days=1)
        filters['date_from'] = prev_start.strftime('%Y-%m-%d')
        filters['date_to'] = prev_end.strftime('%Y-%m-%d')
    else:
        m_months = re.search(r'\blast\s+(\d+)\s+months?\b', low)
        m_days = re.search(r'\blast\s+(\d+)\s+days?\b', low)
        m_year = re.search(r'\bin\s+(20\d{2})\b', low)
        m_after = re.search(r'\b(?:after|since|from)\s+(\d{4}-\d{2}-\d{2})\b', low)
        m_before = re.search(r'\b(?:before|until|to)\s+(\d{4}-\d{2}-\d{2})\b', low)
        if m_months:
            filters['date_from'] = (today - relativedelta(months=int(m_months.group(1)))).strftime('%Y-%m-%d')
        elif m_days:
            filters['date_from'] = (today - timedelta(days=int(m_days.group(1)))).strftime('%Y-%m-%d')
        elif m_year:
            yr = int(m_year.group(1))
            filters['date_from'] = f'{yr}-01-01'
            filters['date_to'] = f'{yr}-12-31'
        if m_after:
            filters['date_from'] = m_after.group(1)
        if m_before:
            filters['date_to'] = m_before.group(1)

    # 6. Cover min/max
    m_cov_min = re.search(r'(?:cover|benefit)\s+(?:over|above|at\s+least|>=?|min)\s*r?\s*(\d[\d,\s]*)', low)
    if m_cov_min:
        filters['cover_min'] = ''.join(ch for ch in m_cov_min.group(1) if ch.isdigit())
    m_cov_max = re.search(r'(?:cover|benefit)\s+(?:under|below|at\s+most|<=?|max)\s*r?\s*(\d[\d,\s]*)', low)
    if m_cov_max:
        filters['cover_max'] = ''.join(ch for ch in m_cov_max.group(1) if ch.isdigit())

    # 7. Quoted text or explicit "Plan <X>" phrase -> `q`
    quoted = re.search(r'"([^"]+)"|\'([^\']+)\'', query)
    if quoted:
        filters['q'] = (quoted.group(1) or quoted.group(2) or '').strip()
    else:
        plan_m = re.search(
            r'\b(plan\s+[a-z0-9\-]+(?:\s+r?\d+k?)?)\b',
            low,
        )
        if plan_m:
            filters['q'] = plan_m.group(1).strip()

    if not filters:
        filters['q'] = query.strip()

    return filters


def _maybe_enhance_with_llm(query: str, user, base_filters: dict) -> Optional[dict]:
    """
    Optionally ask the active configured AI provider (Gemini / OpenAI / Local) to parse
    complex NL queries using only POPIA-redacted text. Never blocks if no AI key is present.
    """
    config = get_active_ai_config()
    provider = config.get('provider', 'gemini')
    if provider == 'gemini' and not config.get('gemini_api_key'):
        return None
    if provider == 'openai' and not config.get('openai_api_key'):
        return None
    if provider == 'local' and not config.get('local_base_url'):
        return None

    branches = list(get_user_branches(user).values_list('name', flat=True))
    schemes = list(get_user_schemes(user).values_list('name', flat=True))
    today_str = timezone.localdate().strftime('%Y-%m-%d')
    safe_query = redact_pii(query)

    system_instruction = (
        "Convert a plain-English funeral policy search query into JSON filter fields. "
        f"Today is {today_str}. "
        "Allowed status: draft, active, waiting, grace, lapsed, cancelled, claimed. "
        "Allowed payment_method: DEBIT_ORDER, EFT, EASYPAY. "
        "Allowed has_dependents / has_spouse: yes, no, or empty. "
        f"Accessible branches: {branches[:20]}. Accessible schemes: {schemes[:20]}. "
        "Dates must be YYYY-MM-DD. Numeric cover_min/cover_max digits only. Never invent PII."
    )

    try:
        if provider == 'gemini':
            parsed = _call_gemini_structured(safe_query, AIPolicyFilterSchema, config, system_instruction)
            model_used = config.get('_resolved_gemini_model', config.get('gemini_model', 'gemini'))
        elif provider == 'openai':
            parsed = _call_openai_compatible_structured(
                safe_query,
                AIPolicyFilterSchema,
                'https://api.openai.com/v1',
                config['openai_api_key'],
                config['openai_model'],
                system_instruction,
                temperature=0.1,
                max_tokens=400,
            )
            model_used = config['openai_model']
        else:
            parsed = _call_openai_compatible_structured(
                safe_query,
                AIPolicyFilterSchema,
                config['local_base_url'],
                '',
                config['local_model'],
                system_instruction,
                temperature=0.1,
                max_tokens=400,
            )
            model_used = config['local_model']
    except Exception as exc:
        logger.info('AI Search external LLM fallback (%s): %s', provider, exc)
        return None

    _log_ai_call(user, 'search', f"AI search: {safe_query[:80]}", model_used, success=True)

    merged = dict(base_filters)
    valid_statuses = {c for c, _ in Policy.STATUS_CHOICES}
    if parsed.status in valid_statuses and 'status' not in merged:
        merged['status'] = parsed.status
    if parsed.payment_method in {'DEBIT_ORDER', 'EFT', 'EASYPAY'} and 'payment_method' not in merged:
        merged['payment_method'] = parsed.payment_method
    if parsed.has_dependents in {'yes', 'no'} and 'has_dependents' not in merged:
        merged['has_dependents'] = parsed.has_dependents
    if parsed.has_spouse in {'yes', 'no'} and 'has_spouse' not in merged:
        merged['has_spouse'] = parsed.has_spouse
    if parsed.date_from and re.match(r'^\d{4}-\d{2}-\d{2}$', parsed.date_from) and 'date_from' not in merged:
        merged['date_from'] = parsed.date_from
    if parsed.date_to and re.match(r'^\d{4}-\d{2}-\d{2}$', parsed.date_to) and 'date_to' not in merged:
        merged['date_to'] = parsed.date_to
    if parsed.cover_min and parsed.cover_min.isdigit() and 'cover_min' not in merged:
        merged['cover_min'] = parsed.cover_min
    if parsed.cover_max and parsed.cover_max.isdigit() and 'cover_max' not in merged:
        merged['cover_max'] = parsed.cover_max
    if parsed.underwriter and 'underwriter' not in merged:
        merged['underwriter'] = parsed.underwriter.strip()
    if parsed.branch_name and 'branch' not in merged:
        b = _match_scoped_entity(parsed.branch_name.lower(), get_user_branches(user))
        if b:
            merged['branch'] = str(b.id)
    if parsed.scheme_name and 'scheme' not in merged:
        s = _match_scoped_entity(parsed.scheme_name.lower(), get_user_schemes(user))
        if s:
            merged['scheme'] = str(s.id)
    if parsed.q and parsed.q.strip() and ('q' not in merged or merged['q'] == query.strip()):
        # Only adopt LLM `q` if it's more focused than the raw query
        if len(parsed.q.strip()) < len(query.strip()):
            merged['q'] = parsed.q.strip()

    # If structured filters were found and `q` only echoed the entire raw NL sentence, drop raw `q`
    structured_keys = set(merged.keys()) - {'q'}
    if structured_keys and merged.get('q') == query.strip():
        merged.pop('q', None)

    return merged


def _build_filter_description(filters: dict, user) -> str:
    parts = []
    status_map = dict(Policy.STATUS_CHOICES)
    pm_map = dict(Policy.PAYMENT_METHODS)

    if filters.get('q'):
        parts.append(f"Search: \"{filters['q']}\"")
    if filters.get('status'):
        parts.append(f"Status: {status_map.get(filters['status'], filters['status'])}")
    if filters.get('payment_method'):
        parts.append(f"Payment: {pm_map.get(filters['payment_method'], filters['payment_method'])}")
    if filters.get('branch'):
        branch = get_user_branches(user).filter(pk=filters['branch']).first()
        parts.append(f"Branch: {branch.name if branch else filters['branch']}")
    if filters.get('scheme'):
        scheme = get_user_schemes(user).filter(pk=filters['scheme']).first()
        parts.append(f"Scheme: {scheme.name if scheme else filters['scheme']}")
    if filters.get('underwriter'):
        parts.append(f"Underwriter: {filters['underwriter']}")
    if filters.get('agent'):
        ag = Agent.objects.filter(pk=filters['agent']).first()
        parts.append(f"Agent: {ag.full_name} {ag.surname}".strip() if ag else f"Agent #{filters['agent']}")
    if filters.get('date_from'):
        parts.append(f"Joined from: {filters['date_from']}")
    if filters.get('date_to'):
        parts.append(f"Joined to: {filters['date_to']}")
    if filters.get('cover_min'):
        parts.append(f"Min cover: R{filters['cover_min']}")
    if filters.get('cover_max'):
        parts.append(f"Max cover: R{filters['cover_max']}")
    if filters.get('has_dependents') == 'yes':
        parts.append('Has Dependents')
    elif filters.get('has_dependents') == 'no':
        parts.append('No Dependents')
    if filters.get('has_spouse') == 'yes':
        parts.append('Has Spouse')
    elif filters.get('has_spouse') == 'no':
        parts.append('No Spouse')

    return ' · '.join(parts) if parts else f'Search: "{filters.get("q", "")}"'


@login_required
@require_POST
def ai_search_assistant(request):
    """
    Convert either a direct identifier/name or a plain-English query into exact
    tenant-scoped `find_policy` GET parameters.
    """
    if not _is_authorized_for_ai_search(request.user):
        return JsonResponse(
            {
                'success': False,
                'error': 'You do not have permission to use the AI Search Assistant.',
            },
            status=403,
        )

    query = (request.POST.get('query') or '').strip()
    if not query:
        return JsonResponse({'success': False, 'error': 'Please enter a search query.'}, status=400)

    # Fast-path for ID numbers, passports, phones, emails, policy/UW/EasyPay numbers & plain names
    if _is_direct_identifier_query(query):
        filters = {'q': query}
        return JsonResponse({
            'success': True,
            'filters': filters,
            'filter_description': f'Direct lookup for "{query}" (ID / Policy / EasyPay / Name / Phone)',
            'provider': 'direct',
        })

    # Natural-language deterministic extraction
    filters = _parse_natural_language_query(query, request.user)

    # Optional LLM enrichment for tricky natural-language queries (when API key is configured)
    enhanced = _maybe_enhance_with_llm(query, request.user, filters)
    if enhanced:
        filters = enhanced

    return JsonResponse({
        'success': True,
        'filters': filters,
        'filter_description': _build_filter_description(filters, request.user),
        'provider': 'ai_search',
    })

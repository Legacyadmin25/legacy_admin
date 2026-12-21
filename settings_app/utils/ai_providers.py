"""
Pluggable AI Provider Service for Legacyadmin.

Supports:
- Google Gemini (current google-genai SDK >= 3.8.0 via Interactions API, store=False for POPIA)
- OpenAI (Chat Completions JSON mode)
- Local Open-Source LLMs (Ollama / vLLM / OpenAI-compatible HTTP endpoint)
- Deterministic Heuristic Fallback (always works offline with zero external calls)

POPIA Safeguard:
- Spreadsheet column mapping redacts all PII from sample rows before calling any AI provider.
- Gemini Interactions calls explicitly pass store=False so prompts are not retained server-side.
"""
import base64
import json
import logging
import os
import time
from typing import Dict, List, Optional, Tuple

import requests
from django.conf import settings
from pydantic import BaseModel, Field

from settings_app.models import AISettings, AIRequestLog
from settings_app.utils.ai_privacy import redact_pii

logger = logging.getLogger(__name__)

# Canonical target fields for branch policy schedule imports
CANONICAL_IMPORT_FIELDS = [
    'scheme_name',
    'member_branch',
    'policy_number',
    'underwriter_policy_number',
    'relationship_type',
    'first_name',
    'last_name',
    'id_number',
    'passport_number',
    'date_of_birth',
    'gender',
    'phone_number',
    'email',
    'address',
    'city',
    'province',
    'postal_code',
    'inception_date',
    'start_date',
    'cover_date',
    'policy_status',
    'plan_code',
    'plan_name',
    'underwriter_cover',
    'underwriter_premium',
    'retail_premium',
]

# Deterministic header alias lookup used as baseline & offline fallback
HEADER_ALIASES = {
    'scheme_name': ['scheme name', 'scheme', 'burial society', 'society', 'parlour'],
    'member_branch': ['member branch', 'office', 'branch name', 'sub branch', 'parlour branch'],
    'policy_number': ['policy number', 'policy no', 'policy_no', 'policy_number', 'membership number', 'membership no', 'member no'],
    'underwriter_policy_number': [
        'underwriter policy number', 'underwriter policy no', 'uw policy number',
        'uw policy no', 'uw_policy_number', 'insurer policy number', 'insurer policy no',
        'underwriter ref', 'uw ref',
    ],
    'relationship_type': ['relationship type', 'relationship', 'member type', 'life type', 'dependant type', 'dependent type', 'role'],
    'first_name': ['full names', 'first name', 'first_name', 'names', 'name', 'client name', 'given name'],
    'last_name': ['surname', 'last name', 'last_name', 'client surname', 'family name'],
    'id_number': [
        'id number', 'id_number', 'sa id', 'identity number', 'id no',
        'id', 'id no.', 'member id', 'identity no', 'sa id number', 'sa id no',
    ],
    'passport_number': ['passport', 'passport no', 'passport number', 'passport_number'],
    'date_of_birth': ['date of birth', 'dob', 'birth date', 'date_of_birth', 'birthdate'],
    'gender': ['gender', 'sex'],
    'phone_number': ['cellphone', 'cell', 'phone', 'phone number', 'phone_number', 'mobile', 'contact number', 'contact'],
    'email': ['email', 'email address', 'e-mail'],
    'address': ['address 1', 'address1', 'street address', 'physical address', 'address'],
    'city': ['address 3', 'city', 'town', 'suburb'],
    'province': ['address 4', 'province', 'state', 'region'],
    'postal_code': ['area code', 'postal code', 'postal_code', 'zip', 'code'],
    'inception_date': ['inception date', 'inception_date', 'join date', 'date joined'],
    'start_date': ['start date', 'start_date', 'effective date'],
    'cover_date': ['cover date', 'cover_date', 'benefit date'],
    'policy_status': ['policy status', 'status', 'state'],
    'plan_code': [
        'plan code', 'plan_code', 'template code', 'template_code', 'product code', 'benefit code',
        'policy type code', 'policy code', 'plan_type_code',
    ],
    'plan_name': [
        'plan name', 'plan', 'plan_name', 'policy type', 'product', 'option', 'package',
        'policy type name', 'plan type', 'benefit option', 'cover option', 'funeral plan', 'scheme plan',
    ],
    'underwriter_cover': ['underwriter cover', 'uw cover', 'cover amount', 'cover'],
    'underwriter_premium': ['underwriter premium', 'uw premium', 'gross underwriter premium', 'wholesale premium'],
    'retail_premium': ['retail rate', 'retail premium', 'monthly premium', 'premium'],
}


class BranchColumnMapping(BaseModel):
    """Structured schema returned by AI when mapping messy spreadsheet headers."""
    column_map: Dict[str, str] = Field(
        default_factory=dict,
        description='Maps canonical target field name -> exact source column header from the file.',
    )
    detected_scheme_name: str = Field(
        default='',
        description='Best guess of scheme name from sheet name or sample headers (no PII).',
    )
    notes: str = Field(
        default='',
        description='Short summary of mapping assumptions or data hygiene warnings.',
    )


class ExtractedPolicyRow(BaseModel):
    scheme_name: str = ''
    member_branch: str = ''
    policy_number: str = ''
    underwriter_policy_number: str = ''
    relationship_type: str = 'Main member'
    first_name: str = ''
    last_name: str = ''
    id_number: str = ''
    passport_number: str = ''
    date_of_birth: str = ''
    gender: str = ''
    phone_number: str = ''
    email: str = ''
    address: str = ''
    city: str = ''
    province: str = ''
    postal_code: str = ''
    inception_date: str = ''
    start_date: str = ''
    cover_date: str = ''
    policy_status: str = 'Active'
    plan_name: str = ''
    underwriter_cover: Optional[float] = None
    underwriter_premium: Optional[float] = None
    retail_premium: Optional[float] = None


class ExtractedBranchSchedule(BaseModel):
    detected_scheme_name: str = ''
    notes: str = ''
    rows: List[ExtractedPolicyRow] = Field(default_factory=list)


def get_active_ai_config(provider_override=None):
    """Return active AI provider settings, safely merging DB AISettings with env vars."""
    ai_settings = AISettings.get_settings()
    provider = (provider_override or ai_settings.provider or getattr(settings, 'AI_DEFAULT_PROVIDER', 'gemini')).strip().lower()
    gemini_key = getattr(settings, 'GEMINI_API_KEY', '') or os.getenv('GEMINI_API_KEY', '') or os.getenv('GOOGLE_API_KEY', '')
    openai_key = getattr(settings, 'OPENAI_API_KEY', '') or os.getenv('OPENAI_API_KEY', '')
    return {
        'provider': provider,
        'gemini_model': ai_settings.gemini_model or getattr(settings, 'AI_DEFAULT_GEMINI_MODEL', 'gemini-4-hydrogen'),
        'openai_model': ai_settings.default_model or 'gpt-4o',
        'local_base_url': ai_settings.local_base_url or getattr(settings, 'AI_LOCAL_BASE_URL', 'http://localhost:11434/v1'),
        'local_model': ai_settings.local_model or getattr(settings, 'AI_LOCAL_MODEL', 'llama3.1'),
        'gemini_api_key': gemini_key,
        'openai_api_key': openai_key,
        'temperature': ai_settings.temperature,
        'max_tokens': ai_settings.max_tokens,
        'enable_logging': ai_settings.enable_logging,
        'allow_multimodal_pii_extraction': ai_settings.allow_multimodal_pii_extraction,
    }


def _log_ai_call(user, action, summary, model_used, success=True):
    try:
        AIRequestLog.objects.create(
            user=user if getattr(user, 'is_authenticated', False) else None,
            action=action,
            prompt_summary=(summary or '')[:250],
            model_used=(model_used or '')[:50],
            response_status=success,
        )
    except Exception as exc:
        logger.warning('Could not record AIRequestLog: %s', exc)


def heuristic_map_columns(headers: List[str], sheet_name: str = '') -> BranchColumnMapping:
    """Fast deterministic column mapper that matches LGGS & standard policy schedules offline."""
    normalized = {h: str(h or '').strip().lower() for h in headers if str(h or '').strip()}
    column_map: Dict[str, str] = {}
    used_headers = set()

    # Pass 1: exact matches across all canonical fields first (prevents shorter aliases stealing specific headers)
    for canonical, aliases in HEADER_ALIASES.items():
        for orig, low in normalized.items():
            if orig in used_headers:
                continue
            if low in aliases:
                column_map[canonical] = orig
                used_headers.add(orig)
                break

    # Pass 2: substring fallback for remaining unmapped fields
    for canonical, aliases in HEADER_ALIASES.items():
        if canonical in column_map:
            continue
        for orig, low in normalized.items():
            if orig in used_headers:
                continue
            if any(alias in low for alias in aliases):
                column_map[canonical] = orig
                used_headers.add(orig)
                break

    guessed_scheme = ''
    if sheet_name and sheet_name.lower().endswith('_lggs'):
        guessed_scheme = sheet_name[:-5].replace('_', ' ').strip()

    return BranchColumnMapping(
        column_map=column_map,
        detected_scheme_name=guessed_scheme,
        notes='Mapped automatically using standard LGGS & policy header rules.',
    )


def _thinking_level_for_model(model_name: str) -> str:
    """Return lowest-latency supported thinking_level for structured JSON tasks."""
    low = (model_name or '').strip().lower()
    if 'flash-lite' in low:
        return 'minimal'
    return 'low'


def _call_gemini_structured(
    prompt_input,
    schema_cls,
    config,
    system_instruction,
    timeout_seconds=45.0,
    fast_mode=False,
    max_total_seconds=None,
):
    """
    Call Google Gemini via the current google-genai SDK (>=3.8.0) Interactions API
    with structured JSON output, store=False for POPIA compliance, low/minimal thinking
    for fast structured extraction, and automatic failover to sibling current Gemini models
    on transient 503/429 demand spikes or timeouts.
    """
    api_key = config.get('gemini_api_key')
    if not api_key:
        raise RuntimeError('GEMINI_API_KEY is not configured.')

    try:
        from google import genai
    except ImportError as exc:
        raise RuntimeError('google-genai SDK is not installed (pip install -U google-genai).') from exc

    primary_model = config.get('gemini_model') or 'gemini-4-hydrogen'
    if fast_mode:
        fallback_order = [
            'gemini-3.5-flash-lite',
            primary_model,
            'gemini-4-hydrogen',
            'gemini-3.8-flash',
            'gemini-3.6-flash',
        ]
    else:
        fallback_order = [
            primary_model,
            'gemini-3.5-flash-lite',
            'gemini-4-hydrogen',
            'gemini-3.8-flash',
            'gemini-3.6-flash',
        ]
    models_to_try = list(dict.fromkeys(fallback_order))

    timeout_float = float(timeout_seconds or 45.0)
    effective_max_total = (
        float(max_total_seconds)
        if max_total_seconds is not None
        else min(max(timeout_float * 2.0, 30.0), 55.0)
    )
    client = genai.Client(
        api_key=api_key,
        http_options={'timeout': int(timeout_float * 1000), 'retry_options': {'attempts': 1}},
    )
    started = time.monotonic()
    last_exc = None

    for idx, model_name in enumerate(models_to_try):
        elapsed = time.monotonic() - started
        if idx > 0 and elapsed >= effective_max_total:
            break
        per_call_timeout = min(timeout_float, max(3.0, effective_max_total - elapsed))
        try:
            interaction = client.interactions.create(
                model=model_name,
                system_instruction=system_instruction,
                input=prompt_input,
                store=False,
                timeout=per_call_timeout,
                generation_config={'thinking_level': _thinking_level_for_model(model_name)},
                response_format={
                    'type': 'text',
                    'mime_type': 'application/json',
                    'schema': schema_cls.model_json_schema(),
                },
            )
            raw_text = interaction.output_text
            if not raw_text:
                raise RuntimeError(f'Gemini ({model_name}) returned an empty structured response.')
            config['_resolved_gemini_model'] = model_name
            return schema_cls.model_validate_json(raw_text)
        except Exception as exc:
            last_exc = exc
            err_str = str(exc).lower()
            transient_tokens = (
                '503', 'service_unavailable', 'high demand',
                '429', 'overloaded', 'resource_exhausted',
                'too_many_requests', 'rate limit',
                'timeout', 'timed out', 'deadline', 'readtimeout', 'connecttimeout',
            )
            if any(tok in err_str for tok in transient_tokens):
                logger.warning('Gemini model %s slow/busy (%s); trying next current model.', model_name, exc)
                continue
            raise

    raise last_exc or RuntimeError('All Gemini models were unavailable.')


def _call_openai_compatible_structured(prompt_text, schema_cls, base_url, api_key, model_name, system_instruction, temperature=0.2, max_tokens=2000):
    """Call OpenAI or a local OpenAI-compatible endpoint (Ollama/vLLM) with JSON response."""
    headers = {'Content-Type': 'application/json'}
    if api_key:
        headers['Authorization'] = f'Bearer {api_key}'

    schema_hint = json.dumps(schema_cls.model_json_schema(), indent=2)
    payload = {
        'model': model_name,
        'messages': [
            {
                'role': 'system',
                'content': f"{system_instruction}\nReturn ONLY valid JSON conforming strictly to this JSON Schema:\n{schema_hint}",
            },
            {'role': 'user', 'content': prompt_text},
        ],
        'temperature': temperature,
        'max_tokens': max_tokens,
        'response_format': {'type': 'json_object'},
    }
    url = base_url.rstrip('/') + '/chat/completions'
    resp = requests.post(url, headers=headers, json=payload, timeout=45)
    resp.raise_for_status()
    data = resp.json()
    content = data['choices'][0]['message']['content']
    return schema_cls.model_validate_json(content)


def redact_sample_rows(sample_rows: List[Dict]) -> List[Dict]:
    """Strip PII from sample values before sending spreadsheet previews to external AI."""
    redacted_rows = []
    safe_non_pii_keys = ('plan name', 'scheme name', 'branch name', 'member branch', 'product name', 'policy type', 'relationship')
    pii_sensitive_keys = ('id', 'passport', 'phone', 'cell', 'email', 'account', 'surname', 'first name', 'last name', 'full name', 'client name', 'address')
    for row in sample_rows[:4]:
        clean_row = {}
        for k, v in row.items():
            key_low = str(k or '').strip().lower()
            val_str = str(v or '').strip()
            if not val_str:
                clean_row[k] = ''
            elif any(safe in key_low for safe in safe_non_pii_keys):
                clean_row[k] = redact_pii(val_str)[:60]
            elif any(tok in key_low for tok in pii_sensitive_keys) or key_low == 'name':
                if val_str.isdigit() and len(val_str) == 13:
                    clean_row[k] = '<13_DIGIT_SA_ID>'
                elif '@' in val_str:
                    clean_row[k] = '<EMAIL>'
                elif val_str.replace(' ', '').isdigit() and len(val_str.replace(' ', '')) >= 9:
                    clean_row[k] = '<PHONE_NUMBER>'
                else:
                    clean_row[k] = '<REDACTED_TEXT>'
            else:
                clean_row[k] = redact_pii(val_str)[:60]
        redacted_rows.append(clean_row)
    return redacted_rows


def ai_map_branch_columns(
    headers: List[str],
    sample_rows: List[Dict],
    available_plans: List[str],
    sheet_name: str = '',
    provider_override: Optional[str] = None,
    user=None,
) -> Tuple[BranchColumnMapping, str, str]:
    """
    POPIA-safe zero-PII column mapping for Excel/CSV branch imports.
    Returns (BranchColumnMapping, provider_used, model_used).
    Always falls back gracefully to deterministic heuristic mapping if no AI key is available.
    """
    baseline = heuristic_map_columns(headers, sheet_name=sheet_name)
    config = get_active_ai_config(provider_override=provider_override)
    provider = config['provider']

    if provider == 'heuristic':
        return baseline, 'heuristic', 'rule-based'

    safe_samples = redact_sample_rows(sample_rows)
    system_instruction = (
        'You map spreadsheet headers from South African funeral/group insurance policy schedules '
        'onto canonical Legacyadmin database fields. Never invent headers not present in the input list.'
    )
    prompt = json.dumps({
        'sheet_name': sheet_name,
        'source_headers': headers,
        'redacted_sample_rows': safe_samples,
        'canonical_fields': CANONICAL_IMPORT_FIELDS,
        'existing_branch_plans': available_plans[:40],
        'baseline_suggestion': baseline.column_map,
    }, indent=2)

    try:
        if provider == 'gemini' and config['gemini_api_key']:
            mapped = _call_gemini_structured(
                prompt,
                BranchColumnMapping,
                config,
                system_instruction,
                timeout_seconds=12.0,
                fast_mode=True,
                max_total_seconds=18.0,
            )
            used_model = config.get('_resolved_gemini_model', config['gemini_model'])
            # Keep only headers that genuinely exist in the uploaded file
            valid_header_set = set(headers)
            mapped.column_map = {
                k: v for k, v in mapped.column_map.items()
                if k in CANONICAL_IMPORT_FIELDS and v in valid_header_set
            }
            for k, v in baseline.column_map.items():
                mapped.column_map.setdefault(k, v)
            _log_ai_call(user, 'other', f'AI Branch Import column map ({sheet_name})', used_model, True)
            return mapped, 'gemini', used_model

        if provider == 'openai' and config['openai_api_key']:
            mapped = _call_openai_compatible_structured(
                prompt,
                BranchColumnMapping,
                'https://api.openai.com/v1',
                config['openai_api_key'],
                config['openai_model'],
                system_instruction,
                temperature=config['temperature'],
                max_tokens=config['max_tokens'],
            )
            valid_header_set = set(headers)
            mapped.column_map = {
                k: v for k, v in mapped.column_map.items()
                if k in CANONICAL_IMPORT_FIELDS and v in valid_header_set
            }
            for k, v in baseline.column_map.items():
                mapped.column_map.setdefault(k, v)
            _log_ai_call(user, 'other', f'AI Branch Import column map ({sheet_name})', config['openai_model'], True)
            return mapped, 'openai', config['openai_model']

        if provider == 'local' and config['local_base_url']:
            mapped = _call_openai_compatible_structured(
                prompt,
                BranchColumnMapping,
                config['local_base_url'],
                '',
                config['local_model'],
                system_instruction,
                temperature=config['temperature'],
                max_tokens=config['max_tokens'],
            )
            valid_header_set = set(headers)
            mapped.column_map = {
                k: v for k, v in mapped.column_map.items()
                if k in CANONICAL_IMPORT_FIELDS and v in valid_header_set
            }
            for k, v in baseline.column_map.items():
                mapped.column_map.setdefault(k, v)
            _log_ai_call(user, 'other', f'Local LLM column map ({sheet_name})', config['local_model'], True)
            return mapped, 'local', config['local_model']

    except Exception as exc:
        logger.warning('AI column mapping fell back to heuristic (%s): %s', provider, exc)
        _log_ai_call(user, 'other', f'AI map fallback ({provider}): {exc}', provider, False)
        err_low = str(exc).lower()
        if 'timed out' in err_low or 'timeout' in err_low:
            baseline.notes = (
                f'{provider.title()} took too long to respond — applied built-in LGGS header mapping automatically.'
            )
        elif any(tok in err_low for tok in ('429', 'rate limit', 'too_many_requests', 'resource_exhausted')):
            baseline.notes = (
                f"{provider.title()} rate limit reached on your API key's current tier — applied built-in LGGS header mapping automatically."
            )
        else:
            baseline.notes = f'AI provider ({provider}) unavailable ({exc}); applied deterministic LGGS header mapping.'
        return baseline, 'heuristic', 'rule-based-fallback'

    baseline.notes = (
        f'Provider "{provider}" API key not configured; applied deterministic LGGS header mapping. '
        'Add GEMINI_API_KEY or OPENAI_API_KEY in .env to enable AI-assisted mapping.'
    )
    return baseline, 'heuristic', 'rule-based-no-key'


def ai_extract_schedule_from_unstructured(
    raw_content,
    mime_type: str,
    available_plans: List[str],
    provider_override: Optional[str] = None,
    user=None,
) -> Tuple[ExtractedBranchSchedule, str, str]:
    """
    Extract structured member/policy rows from a PDF document or pasted unstructured schedule text.
    Uses Google Gemini Interactions API multimodal input when provider='gemini' (store=False).
    """
    config = get_active_ai_config(provider_override=provider_override)
    provider = config['provider']

    system_instruction = (
        'You extract South African funeral/group insurance policy schedule rows into structured JSON. '
        'Normalize dates to YYYY-MM-DD, relationships to Main member / Spouse / Child / Extended, '
        'and preserve exact policy numbers including -1/-2 or /1//2 sub-policy suffixes.'
    )
    plan_hint = f"Available plans in this branch: {', '.join(available_plans[:30])}" if available_plans else ''

    if provider == 'gemini' and config['gemini_api_key']:
        if mime_type == 'application/pdf' and isinstance(raw_content, (bytes, bytearray)):
            encoded = base64.b64encode(raw_content).decode('ascii')
            prompt_input = [
                {'type': 'text', 'text': f'Extract all policy and member rows from this PDF schedule. {plan_hint}'},
                {'type': 'document', 'mime_type': 'application/pdf', 'data': encoded},
            ]
        else:
            text_data = raw_content.decode('utf-8', errors='replace') if isinstance(raw_content, (bytes, bytearray)) else str(raw_content)
            prompt_input = f'Extract all policy and member rows from this schedule text:\n{plan_hint}\n\n{text_data}'

        extracted = _call_gemini_structured(
            prompt_input,
            ExtractedBranchSchedule,
            config,
            system_instruction,
            timeout_seconds=25.0,
            max_total_seconds=50.0,
        )
        used_model = config.get('_resolved_gemini_model', config['gemini_model'])
        _log_ai_call(user, 'other', f'Gemini multimodal branch extract ({mime_type})', used_model, True)
        return extracted, 'gemini', used_model

    if provider in ('openai', 'local') and mime_type != 'application/pdf':
        text_data = raw_content.decode('utf-8', errors='replace') if isinstance(raw_content, (bytes, bytearray)) else str(raw_content)
        prompt_text = f'Extract all policy and member rows from this schedule text:\n{plan_hint}\n\n{text_data}'
        base_url = 'https://api.openai.com/v1' if provider == 'openai' else config['local_base_url']
        api_key = config['openai_api_key'] if provider == 'openai' else ''
        model_name = config['openai_model'] if provider == 'openai' else config['local_model']
        if provider == 'openai' and not api_key:
            raise RuntimeError('OPENAI_API_KEY is not configured.')
        extracted = _call_openai_compatible_structured(
            prompt_text,
            ExtractedBranchSchedule,
            base_url,
            api_key,
            model_name,
            system_instruction,
            temperature=config['temperature'],
            max_tokens=config['max_tokens'],
        )
        _log_ai_call(user, 'other', f'{provider} text branch extract', model_name, True)
        return extracted, provider, model_name

    raise RuntimeError(
        'PDF/unstructured AI extraction requires a configured GEMINI_API_KEY (recommended for PDFs) '
        'or OPENAI_API_KEY / Local LLM for text schedules.'
    )

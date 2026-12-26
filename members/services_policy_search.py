from datetime import datetime
from functools import reduce
from operator import and_

from django.db.models import Q

from members.models import Beneficiary, Dependent


def _digits_only(value):
    """Strip all non-digit characters from a string."""
    return ''.join(ch for ch in str(value or '') if ch.isdigit())


def _norm_token(value):
    """Normalize a string by removing whitespace/hyphens and lowercasing."""
    return ''.join(ch for ch in str(value or '').strip().lower() if ch not in (' ', '-', '\t'))


def _sa_phone_variants(raw):
    """Return normalized South African phone variants for matching 078/+2778/2778/78..."""
    digits = _digits_only(raw)
    if len(digits) < 7:
        return []
    variants = {raw.strip(), digits}
    if digits.startswith('27') and len(digits) >= 11:
        local = '0' + digits[2:]
        variants.update({local, '+' + digits, digits[2:]})
    elif digits.startswith('0') and len(digits) >= 10:
        intl = '27' + digits[1:]
        variants.update({intl, '+' + intl, digits[1:]})
    elif len(digits) == 9:
        variants.update({'0' + digits, '27' + digits, '+27' + digits})
    return sorted(v for v in variants if v)


def _parse_search_date(raw):
    """Parse common South African / ISO / compact date formats into a date object."""
    text = ' '.join(str(raw or '').replace(',', ' ').split())
    if not text:
        return None
    max_year = datetime.now().year + 1
    for fmt in (
        '%Y-%m-%d',
        '%d/%m/%Y',
        '%d-%m-%Y',
        '%Y/%m/%d',
        '%d.%m.%Y',
        '%Y.%m.%d',
        '%d %b %Y',
        '%d %B %Y',
        '%b %d %Y',
        '%B %d %Y',
    ):
        try:
            dt = datetime.strptime(text, fmt).date()
            if 1900 <= dt.year <= max_year:
                return dt
        except ValueError:
            continue
    if text.isdigit() and len(text) == 8:
        for fmt in ('%Y%m%d', '%d%m%Y'):
            try:
                dt = datetime.strptime(text, fmt).date()
                if 1900 <= dt.year <= max_year:
                    return dt
            except ValueError:
                continue
    return None


def _all_tokens_match_name(tokens, first_field, last_field):
    """Build a Q object requiring every whitespace token to match first_field or last_field."""
    if not (2 <= len(tokens) <= 4):
        return Q()
    token_clauses = [Q(**{f'{first_field}__icontains': tok}) | Q(**{f'{last_field}__icontains': tok}) for tok in tokens]
    return reduce(and_, token_clauses)


def _phone_q(field, raw_q, variants):
    clause = Q(**{f'{field}__icontains': raw_q})
    for v in variants:
        clause |= Q(**{f'{field}__icontains': v})
    return clause


def _safe_decrypted_value(obj, attr):
    """Safely read an EncryptedCharField without crashing on legacy/corrupt ciphertext."""
    try:
        return getattr(obj, attr, '') or ''
    except Exception:
        return ''


def _matches_query(candidate, norm_q, digits_q, allow_digits=True):
    if not candidate:
        return False
    norm_val = _norm_token(candidate)
    if norm_q and norm_q in norm_val:
        return True
    if allow_digits and digits_q and len(digits_q) >= 3:
        cand_digits = _digits_only(candidate)
        if cand_digits and digits_q in cand_digits:
            return True
    return False


def find_exact_policy_redirect(base_qs, q):
    """
    Return a single Policy when `q` is an exact policy/membership/underwriter/EasyPay number.
    Intentionally does NOT redirect on ID numbers so members with multiple policies see all results.
    """
    cleaned = (q or '').strip()
    if len(cleaned) < 4:
        return None

    exact_q = (
        Q(policy_number__iexact=cleaned)
        | Q(membership_number__iexact=cleaned)
        | Q(uw_membership_number__iexact=cleaned)
        | Q(underwriter_policy_number__iexact=cleaned)
        | Q(unique_policy_number__iexact=cleaned)
        | Q(easypay_number__iexact=cleaned)
    )
    digits = _digits_only(cleaned)
    if len(digits) >= 10:
        exact_q |= Q(easypay_number__iexact=digits)

    return base_qs.filter(exact_q).first()


def _find_encrypted_matches(base_qs, q):
    """
    Match encrypted PII fields in Python within the already-scoped `base_qs`.
    Returns dict {policy_id: match_reason}.
    """
    norm_q = _norm_token(q)
    digits_q = _digits_only(q)
    has_alpha = any(ch.isalpha() for ch in (q or ''))
    allow_digits = not has_alpha
    if len(norm_q) < 3 and len(digits_q) < 3:
        return {}

    reasons = {}

    lightweight_policies = (
        base_qs.select_related(None)
        .prefetch_related(None)
        .select_related('member')
        .only(
            'id',
            'member_id',
            'account_number',
            'member__id',
            'member__id_number',
            'member__passport_number',
            'member__spouse_id_number',
            'member__spouse_passport_number',
        )
    )
    for pol in lightweight_policies:
        member = getattr(pol, 'member', None)
        if member:
            if _matches_query(_safe_decrypted_value(member, 'id_number'), norm_q, digits_q, allow_digits=allow_digits):
                reasons[pol.id] = 'Main Member ID'
                continue
            if _matches_query(_safe_decrypted_value(member, 'passport_number'), norm_q, digits_q, allow_digits=allow_digits):
                reasons[pol.id] = 'Main Member Passport'
                continue
            if _matches_query(_safe_decrypted_value(member, 'spouse_id_number'), norm_q, digits_q, allow_digits=allow_digits):
                reasons[pol.id] = 'Spouse ID'
                continue
            if _matches_query(_safe_decrypted_value(member, 'spouse_passport_number'), norm_q, digits_q, allow_digits=allow_digits):
                reasons[pol.id] = 'Spouse Passport'
                continue

        if allow_digits and len(digits_q) >= 4 and _matches_query(
            _safe_decrypted_value(pol, 'account_number'), norm_q, digits_q, allow_digits=True
        ):
            reasons[pol.id] = 'Bank Account No.'

    for dep in Dependent.objects.filter(policy__in=base_qs).only(
        'policy_id', 'id_number', 'first_name', 'last_name', 'relationship'
    ):
        if dep.policy_id in reasons:
            continue
        if _matches_query(_safe_decrypted_value(dep, 'id_number'), norm_q, digits_q, allow_digits=allow_digits):
            dep_name = f"{dep.first_name or ''} {dep.last_name or ''}".strip()
            reasons[dep.policy_id] = f'Dependent ID ({dep_name})' if dep_name else 'Dependent ID'

    for ben in Beneficiary.objects.filter(policy__in=base_qs).only(
        'policy_id', 'id_number', 'first_name', 'last_name'
    ):
        if ben.policy_id in reasons:
            continue
        if _matches_query(_safe_decrypted_value(ben, 'id_number'), norm_q, digits_q, allow_digits=allow_digits):
            ben_name = f"{ben.first_name or ''} {ben.last_name or ''}".strip()
            reasons[ben.policy_id] = f'Beneficiary ID ({ben_name})' if ben_name else 'Beneficiary ID'

    return reasons


def search_policies(base_qs, q, include_reasons=False):
    """
    Search policies across plaintext SQL fields AND encrypted PII fields (ID/passport/account),
    strictly within `base_qs` tenant boundaries.
    Returns `(filtered_qs, encrypted_reasons_dict)`.
    """
    cleaned = (q or '').strip()
    if not cleaned:
        return base_qs, {}

    digits = _digits_only(cleaned)
    tokens = [tok for tok in cleaned.split() if tok]
    phone_variants = _sa_phone_variants(cleaned)
    parsed_date = _parse_search_date(cleaned)

    # Policy identifiers
    has_alpha = any(ch.isalpha() for ch in cleaned)
    sql_q = (
        Q(policy_number__icontains=cleaned)
        | Q(membership_number__icontains=cleaned)
        | Q(uw_membership_number__icontains=cleaned)
        | Q(underwriter_policy_number__icontains=cleaned)
        | Q(unique_policy_number__icontains=cleaned)
        | Q(base_policy_number__icontains=cleaned)
        | Q(easypay_number__icontains=cleaned)
    )
    if not has_alpha and len(digits) >= 4:
        sql_q |= Q(easypay_number__icontains=digits)

    # Main member details
    sql_q |= (
        Q(member__first_name__icontains=cleaned)
        | Q(member__last_name__icontains=cleaned)
        | Q(member__email__icontains=cleaned)
        | Q(member__physical_address_line_1__icontains=cleaned)
        | Q(member__physical_address_city__icontains=cleaned)
        | _phone_q('member__phone_number', cleaned, phone_variants)
        | _phone_q('member__whatsapp_number', cleaned, phone_variants)
    )
    if 2 <= len(tokens) <= 4:
        sql_q |= _all_tokens_match_name(tokens, 'member__first_name', 'member__last_name')
    if parsed_date:
        sql_q |= (
            Q(member__date_of_birth=parsed_date)
            | Q(member__spouse_date_of_birth=parsed_date)
            | Q(dependents__date_of_birth=parsed_date)
            | Q(beneficiaries__date_of_birth=parsed_date)
        )

    # Spouse details
    sql_q |= (
        Q(member__spouse_first_name__icontains=cleaned)
        | Q(member__spouse_last_name__icontains=cleaned)
        | Q(member__spouse_email__icontains=cleaned)
        | _phone_q('member__spouse_phone_number', cleaned, phone_variants)
    )
    if 2 <= len(tokens) <= 4:
        sql_q |= _all_tokens_match_name(tokens, 'member__spouse_first_name', 'member__spouse_last_name')

    # Dependents (Children & Extended Family)
    sql_q |= Q(dependents__first_name__icontains=cleaned) | Q(dependents__last_name__icontains=cleaned)
    if 2 <= len(tokens) <= 4:
        sql_q |= _all_tokens_match_name(tokens, 'dependents__first_name', 'dependents__last_name')

    # Beneficiaries
    sql_q |= Q(beneficiaries__first_name__icontains=cleaned) | Q(beneficiaries__last_name__icontains=cleaned)
    if 2 <= len(tokens) <= 4:
        sql_q |= _all_tokens_match_name(tokens, 'beneficiaries__first_name', 'beneficiaries__last_name')

    # Plan / Scheme / Branch / Underwriter / Referring Agent
    sql_q |= (
        Q(plan__name__icontains=cleaned)
        | Q(plan__template_code__icontains=cleaned)
        | Q(plan__underwriter__icontains=cleaned)
        | Q(scheme__name__icontains=cleaned)
        | Q(scheme__prefix__icontains=cleaned)
        | Q(scheme__branch__name__icontains=cleaned)
        | Q(member_branch__icontains=cleaned)
        | Q(underwritten_by__full_name__icontains=cleaned)
        | Q(underwritten_by__surname__icontains=cleaned)
    )
    if 2 <= len(tokens) <= 4:
        sql_q |= _all_tokens_match_name(tokens, 'underwritten_by__full_name', 'underwritten_by__surname')

    encrypted_reasons = _find_encrypted_matches(base_qs, cleaned)
    if encrypted_reasons:
        sql_q |= Q(pk__in=list(encrypted_reasons.keys()))

    filtered_qs = base_qs.filter(sql_q).distinct()
    return filtered_qs, (encrypted_reasons if include_reasons else {})


def detect_policy_match_reason(pol, q, encrypted_reasons=None):
    """Return a concise human-readable reason why `pol` matched query `q`."""
    if encrypted_reasons and pol.id in encrypted_reasons:
        return encrypted_reasons[pol.id]

    cleaned = (q or '').strip()
    if not cleaned:
        return ''
    ql = cleaned.lower()
    digits = _digits_only(cleaned)
    phone_variants = [v.lower() for v in _sa_phone_variants(cleaned)]

    for attr, label in (
        ('policy_number', 'Policy No.'),
        ('membership_number', 'Membership No.'),
        ('uw_membership_number', 'UW Membership Ref'),
        ('underwriter_policy_number', 'Underwriter Policy No.'),
        ('unique_policy_number', 'Unique Policy No.'),
        ('base_policy_number', 'Base Policy No.'),
    ):
        val = (getattr(pol, attr, '') or '').lower()
        if val and ql in val:
            return label

    ep = (pol.easypay_number or '').lower()
    if ep and (ql in ep or (len(digits) >= 4 and digits in _digits_only(ep))):
        return 'EasyPay No.'

    parsed_date = _parse_search_date(cleaned)
    member = getattr(pol, 'member', None)
    if member:
        if parsed_date and member.date_of_birth == parsed_date:
            return 'Date of Birth'
        if parsed_date and member.spouse_date_of_birth == parsed_date:
            return 'Spouse Date of Birth'
        full_name = f"{member.first_name or ''} {member.last_name or ''}".lower()
        if ql in full_name or all(tok in full_name for tok in ql.split()):
            return 'Main Member'
        for p_attr in ('phone_number', 'whatsapp_number'):
            pval = (getattr(member, p_attr, '') or '').lower()
            if pval and (ql in pval or any(v in pval for v in phone_variants)):
                return 'Phone / WhatsApp'
        if member.email and ql in member.email.lower():
            return 'Email'
        spouse_full = f"{member.spouse_first_name or ''} {member.spouse_last_name or ''}".lower()
        if spouse_full.strip() and (ql in spouse_full or all(tok in spouse_full for tok in ql.split())):
            return 'Spouse'
        if member.spouse_phone_number and (
            ql in member.spouse_phone_number.lower()
            or any(v in member.spouse_phone_number.lower() for v in phone_variants)
        ):
            return 'Spouse Phone'

    for dep in pol.dependents.all():
        if parsed_date and dep.date_of_birth == parsed_date:
            return f'Dependent Date of Birth ({dep.first_name} {dep.last_name})'.strip()
        dep_full = f"{dep.first_name or ''} {dep.last_name or ''}".lower()
        if dep_full.strip() and (ql in dep_full or all(tok in dep_full for tok in ql.split())):
            return f'Dependent ({dep.first_name} {dep.last_name})'.strip()

    for ben in pol.beneficiaries.all():
        if parsed_date and ben.date_of_birth == parsed_date:
            return f'Beneficiary Date of Birth ({ben.first_name} {ben.last_name})'.strip()
        ben_full = f"{ben.first_name or ''} {ben.last_name or ''}".lower()
        if ben_full.strip() and (ql in ben_full or all(tok in ben_full for tok in ql.split())):
            return f'Beneficiary ({ben.first_name} {ben.last_name})'.strip()

    if pol.underwritten_by:
        ag_full = f"{pol.underwritten_by.full_name or ''} {pol.underwritten_by.surname or ''}".lower()
        if ql in ag_full or all(tok in ag_full for tok in ql.split()):
            return 'Referring Agent'

    if pol.plan and (ql in (pol.plan.name or '').lower() or ql in (pol.plan.underwriter or '').lower()):
        return 'Plan / Underwriter'

    if pol.scheme and ql in (pol.scheme.name or '').lower():
        return 'Scheme'

    return 'Profile Match'


def annotate_match_reasons(policies_page, q, encrypted_reasons=None):
    """Attach `.search_match_reason` to each Policy in the current page."""
    if not q:
        return policies_page
    for pol in policies_page:
        pol.search_match_reason = detect_policy_match_reason(pol, q, encrypted_reasons)
    return policies_page

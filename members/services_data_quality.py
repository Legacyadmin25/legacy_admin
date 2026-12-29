"""Live data-quality checks and Scheme-level action-required task builders."""

from datetime import date
import re

from reports.services import luhn_sa_id_valid

PLACEHOLDER_DOBS = {
    date(2000, 1, 1),
    date(1900, 1, 1),
    date(1900, 1, 2),
}


def _is_missing_or_placeholder_dob(dob) -> bool:
    return dob is None or dob in PLACEHOLDER_DOBS


def _name_tokens(first_name: str, last_name: str) -> set[str]:
    return {
        tok
        for tok in re.split(r'[^a-z]+', f'{first_name or ""} {last_name or ""}'.lower())
        if len(tok) >= 2
    }


def _find_duplicate_id_conflicts(candidates) -> dict[int, list[dict]]:
    """
    Detect valid 13-digit SA IDs shared across different people on separate active policies.
    Entries sharing at least one name token (e.g. dual-covered dependents with minor spelling
    differences) are skipped so only genuine cross-person conflicts are surfaced.
    """
    by_id: dict[str, list[dict]] = {}
    for policy in candidates:
        member = getattr(policy, 'member', None)
        pol_no = policy.effective_policy_number
        if member:
            id_no = (member.id_number or '').strip()
            if re.fullmatch(r'\d{13}', id_no):
                by_id.setdefault(id_no, []).append({
                    'policy_pk': policy.pk,
                    'policy_number': pol_no,
                    'tab': 'personal',
                    'name': f'{member.first_name} {member.last_name}'.strip() or 'Main Member',
                    'tokens': _name_tokens(member.first_name, member.last_name),
                })

            if (member.spouse_first_name or '').strip():
                sp_id = (member.spouse_id_number or '').strip()
                if re.fullmatch(r'\d{13}', sp_id):
                    sp_fn = member.spouse_first_name
                    sp_ln = member.spouse_last_name
                    by_id.setdefault(sp_id, []).append({
                        'policy_pk': policy.pk,
                        'policy_number': pol_no,
                        'tab': 'dependents',
                        'name': f'{sp_fn} {sp_ln}'.strip() or 'Spouse',
                        'tokens': _name_tokens(sp_fn, sp_ln),
                    })

        for dep in policy.dependents.all():
            dep_id = (dep.id_number or '').strip()
            if re.fullmatch(r'\d{13}', dep_id):
                by_id.setdefault(dep_id, []).append({
                    'policy_pk': policy.pk,
                    'policy_number': pol_no,
                    'tab': 'dependents',
                    'name': f'{dep.first_name} {dep.last_name}'.strip() or 'Dependent',
                    'tokens': _name_tokens(dep.first_name, dep.last_name),
                })

    conflicts: dict[int, list[dict]] = {}
    seen_policy_id: set[tuple[int, str]] = set()
    for id_no, entries in by_id.items():
        if len({e['policy_pk'] for e in entries}) < 2:
            continue
        for i in range(len(entries)):
            a = entries[i]
            if not a['tokens']:
                continue
            for j in range(i + 1, len(entries)):
                b = entries[j]
                if a['policy_pk'] == b['policy_pk'] or not b['tokens']:
                    continue
                if a['tokens'] & b['tokens']:
                    continue
                for entry, other in ((a, b), (b, a)):
                    key = (entry['policy_pk'], id_no)
                    if key in seen_policy_id:
                        continue
                    seen_policy_id.add(key)
                    conflicts.setdefault(entry['policy_pk'], []).append({
                        'code': 'duplicate_id_conflict',
                        'severity': 'error',
                        'tab': entry['tab'],
                        'label': f"Duplicate ID Conflict: {entry['name']}",
                        'detail': f"ID '{id_no}' is also recorded for {other['name']} on policy {other['policy_number']}.",
                    })
    return conflicts


def is_valid_sa_cell(phone: str) -> bool:
    """Return True if phone looks like a real South African mobile/landline number (not blank or placeholder 0000000000)."""
    digits = re.sub(r'\D', '', str(phone or ''))
    if not digits or len(set(digits)) == 1:
        return False
    if digits.startswith('27') and len(digits) == 11:
        digits = f'0{digits[2:]}'
    return len(digits) == 10 and digits.startswith('0') and not digits.startswith('00')


def get_policy_data_issues(policy, dependents=None):
    """
    Evaluate missing/invalid contact, address, and ID details for a Policy and its insured lives.
    Returns a list of dicts: {code, severity, tab, label, detail}.
    """
    issues = []
    member = getattr(policy, 'member', None)

    if member:
        id_no = (member.id_number or '').strip()
        passport_no = (member.passport_number or '').strip()
        if id_no:
            if not re.fullmatch(r'\d{13}', id_no) or not luhn_sa_id_valid(id_no):
                issues.append({
                    'code': 'invalid_main_id',
                    'severity': 'error',
                    'tab': 'personal',
                    'label': 'Invalid Main Member ID Number',
                    'detail': f"ID '{id_no}' is not a valid 13-digit SA ID (failed checksum).",
                })
        elif not passport_no:
            issues.append({
                'code': 'missing_main_id',
                'severity': 'error',
                'tab': 'personal',
                'label': 'Missing Main Member ID / Passport',
                'detail': 'Add a valid 13-digit SA ID or Passport Number on the Personal tab.',
            })

        if not is_valid_sa_cell(member.phone_number):
            issues.append({
                'code': 'invalid_cell',
                'severity': 'warning',
                'tab': 'personal',
                'label': 'Missing or Invalid Cell Number',
                'detail': 'Add a valid 10-digit South African cell number for client notifications.',
            })

        addr1 = (member.physical_address_line_1 or '').strip()
        city = (member.physical_address_city or '').strip()
        if not addr1 and not city:
            issues.append({
                'code': 'missing_address',
                'severity': 'warning',
                'tab': 'address',
                'label': 'Missing Physical Address',
                'detail': 'Capture street address and town/city on the Address tab.',
            })
        elif not addr1 or not city:
            issues.append({
                'code': 'incomplete_address',
                'severity': 'warning',
                'tab': 'address',
                'label': 'Incomplete Physical Address',
                'detail': 'Complete both street address and town/city on the Address tab.',
            })

        if (member.spouse_first_name or '').strip():
            sp_id = (member.spouse_id_number or '').strip()
            sp_pass = (member.spouse_passport_number or '').strip()
            if sp_id:
                if not re.fullmatch(r'\d{13}', sp_id) or not luhn_sa_id_valid(sp_id):
                    issues.append({
                        'code': 'invalid_spouse_id',
                        'severity': 'error',
                        'tab': 'dependents',
                        'label': 'Invalid Spouse ID Number',
                        'detail': f"Spouse ID '{sp_id}' failed SA ID checksum validation.",
                    })
            elif not sp_pass:
                issues.append({
                    'code': 'missing_spouse_id',
                    'severity': 'warning',
                    'tab': 'dependents',
                    'label': 'Missing Spouse ID / Passport',
                    'detail': 'Add Spouse ID or Passport Number under the Dependents tab.',
                })

    deps = dependents if dependents is not None else list(policy.dependents.all())
    for dep in deps:
        dep_name = f"{dep.first_name} {dep.last_name}".strip() or 'Dependent'
        dep_id = (dep.id_number or '').strip()
        if _is_missing_or_placeholder_dob(dep.date_of_birth):
            if dep_id:
                if not re.fullmatch(r'\d{13}', dep_id) or not luhn_sa_id_valid(dep_id):
                    issues.append({
                        'code': 'invalid_dep_id',
                        'severity': 'error',
                        'tab': 'dependents',
                        'label': f'Invalid Dependent ID: {dep_name}',
                        'detail': f"Dependent ID '{dep_id}' failed SA ID checksum validation.",
                    })
            elif dep.date_of_birth in PLACEHOLDER_DOBS:
                issues.append({
                    'code': 'missing_dep_id_dob',
                    'severity': 'error',
                    'tab': 'dependents',
                    'label': f'Missing Dependent ID: {dep_name}',
                    'detail': 'Add a valid 13-digit SA ID number and real date of birth for this dependent (placeholder DOB on file).',
                })
            else:
                issues.append({
                    'code': 'missing_dep_id_dob',
                    'severity': 'warning',
                    'tab': 'dependents',
                    'label': f'Missing Dependent ID & DOB: {dep_name}',
                    'detail': 'Add ID number or date of birth for this dependent.',
                })

    if not getattr(policy, 'plan_id', None):
        issues.append({
            'code': 'missing_plan',
            'severity': 'error',
            'tab': 'policy',
            'label': 'No Plan Assigned',
            'detail': 'Assign a Scheme Plan on the Policy & Servicing tab.',
        })

    return issues


def build_scheme_action_tasks(policies_qs, limit=25):
    """Scan active/in-force policies under a Scheme and summarize members needing fixes."""
    candidates = list(
        policies_qs.exclude(status__in=['cancelled', 'claimed', 'draft'])
        .select_related('member', 'plan')
        .prefetch_related('dependents')
    )
    dup_conflicts = _find_duplicate_id_conflicts(candidates)
    tasks = []
    id_error_count = 0
    missing_contact_count = 0

    for policy in candidates:
        issues = get_policy_data_issues(policy, dependents=list(policy.dependents.all()))
        issues.extend(dup_conflicts.get(policy.pk, []))
        if not issues:
            continue

        error_count = sum(1 for item in issues if item['severity'] == 'error')
        warning_count = sum(1 for item in issues if item['severity'] == 'warning')
        if any('id' in item['code'] for item in issues):
            id_error_count += 1
        if any(item['code'] in ('invalid_cell', 'missing_address', 'incomplete_address') for item in issues):
            missing_contact_count += 1

        primary_issue = next((item for item in issues if item['severity'] == 'error'), issues[0])
        tasks.append({
            'policy': policy,
            'issues': issues,
            'error_count': error_count,
            'warning_count': warning_count,
            'primary_tab': primary_issue['tab'],
        })

    tasks.sort(key=lambda t: (-t['error_count'], -len(t['issues']), t['policy'].effective_policy_number))
    return {
        'total_policies_with_issues': len(tasks),
        'id_error_count': id_error_count,
        'missing_contact_count': missing_contact_count,
        'tasks': tasks[:limit],
    }

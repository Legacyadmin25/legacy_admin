"""Service helpers for promoting a spouse, dependent, or extended family member to main member."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import re

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from audit.models import AuditLog
from members.models import Dependent, Member, Policy, PolicyNote
from members.services_policy_pricing import calculate_age, recalculate_policy_pricing


def derive_dob_from_sa_id(id_number: str | None) -> date | None:
    """Parse YYMMDD from a 13-digit SA ID number, returning None if invalid."""
    digits = re.sub(r'\D', '', str(id_number or '').strip())
    if len(digits) != 13:
        return None
    try:
        yy = int(digits[0:2])
        mm = int(digits[2:4])
        dd = int(digits[4:6])
        current_yy = timezone.now().date().year % 100
        year = (2000 + yy) if yy <= current_yy else (1900 + yy)
        return date(year, mm, dd)
    except ValueError:
        return None


def _build_candidate_dict(
    *,
    key: str,
    role: str,
    full_name: str,
    id_number: str,
    passport_number: str,
    dob: date | None,
    gender: str,
    phone: str = '',
    email: str = '',
) -> dict:
    age = calculate_age(dob) if dob else None
    if dob is None or age is None:
        is_eligible = False
        ineligible_reason = 'Missing Date of Birth — add DOB on Dependents tab first'
    elif age < 18:
        is_eligible = False
        ineligible_reason = 'Under 18 (must be 18+ to be main member)'
    else:
        is_eligible = True
        ineligible_reason = ''

    return {
        'key': key,
        'role': role,
        'full_name': full_name.strip(),
        'id_number': (id_number or '').strip(),
        'passport_number': (passport_number or '').strip(),
        'dob': dob,
        'age': age,
        'gender': (gender or 'Female').strip() or 'Female',
        'phone': (phone or '').strip(),
        'email': (email or '').strip(),
        'is_eligible': is_eligible,
        'ineligible_reason': ineligible_reason,
    }


def get_replacement_candidates(policy: Policy) -> list[dict]:
    """
    Return ordered list of spouse + dependents/extended family candidates on `policy`
    with eligibility metadata for promotion to main member.
    """
    candidates: list[dict] = []
    member = policy.member
    if member and (member.spouse_first_name or '').strip():
        sp_dob = member.spouse_date_of_birth or derive_dob_from_sa_id(member.spouse_id_number)
        sp_full = f'{member.spouse_first_name} {member.spouse_last_name or ""}'.strip()
        candidates.append(
            _build_candidate_dict(
                key='spouse',
                role='Spouse',
                full_name=sp_full,
                id_number=member.spouse_id_number or '',
                passport_number=member.spouse_passport_number or '',
                dob=sp_dob,
                gender=member.spouse_gender or 'Female',
                phone=member.spouse_phone_number or '',
                email=member.spouse_email or '',
            )
        )

    for dep in policy.dependents.all().order_by('id'):
        dep_dob = dep.date_of_birth or derive_dob_from_sa_id(dep.id_number)
        candidates.append(
            _build_candidate_dict(
                key=f'dependent:{dep.pk}',
                role=(dep.relationship or 'Dependent').strip() or 'Dependent',
                full_name=dep.full_name,
                id_number=dep.id_number or '',
                passport_number='',
                dob=dep_dob,
                gender=dep.gender or 'Female',
            )
        )

    return candidates


def _check_age_band_warning(plan, age: int | None) -> str:
    if not plan or age is None:
        return ''
    age_from = getattr(plan, 'main_age_from', None)
    age_to = getattr(plan, 'main_age_to', None)
    if age_from is not None and age_to is not None and age_to > 0:
        if age < int(age_from) or age > int(age_to):
            return (
                f"New main member age ({age}) is outside the current plan's age band "
                f"({plan.name}: {age_from}-{age_to} yrs). Please review or update the plan."
            )
    return ''


def promote_to_main_member(
    policy: Policy,
    *,
    candidate_key: str,
    user=None,
    request=None,
    reason: str = '',
    phone_number: str = '',
    email: str = '',
    new_plan=None,
    keep_surviving_spouse_as_dependent: bool = True,
) -> dict:
    """
    Promote the selected spouse or adult dependent/extended member on `policy` to become
    a NEW Member record attached to `policy.member`, preserving `old_member` for historical
    claims and any other policies.

    Runs atomically with full pricing recalculation, PolicyNote, and AuditLog entry.
    """
    key = (candidate_key or '').strip()
    reason_text = (reason or '').strip()

    with transaction.atomic():
        if policy.status == 'cancelled':
            raise ValidationError('Cannot replace main member on a cancelled policy.')

        if new_plan is not None:
            if new_plan.is_master_template:
                raise ValidationError('Cannot assign a master template plan directly to a policy.')
            if policy.scheme_id and new_plan.scheme_id != policy.scheme_id:
                raise ValidationError('Selected plan does not belong to this policy scheme.')

        old_member = policy.member
        if old_member is None:
            raise ValidationError('Policy has no current main member to replace.')

        source_role = ''
        source_dep: Dependent | None = None
        first_name = ''
        last_name = ''
        id_number = ''
        passport_number = ''
        gender = 'Female'
        dob: date | None = None
        resolved_phone = (phone_number or '').strip()
        resolved_email = (email or '').strip()
        nationality = old_member.nationality or ''
        country_of_birth = old_member.country_of_birth or ''
        country_of_residence = old_member.country_of_residence or ''
        marital_status = None

        if key == 'spouse':
            if not (old_member.spouse_first_name or '').strip():
                raise ValidationError('No spouse is recorded on this policy.')
            source_role = 'Spouse'
            first_name = old_member.spouse_first_name
            last_name = old_member.spouse_last_name or ''
            id_number = old_member.spouse_id_number or ''
            passport_number = old_member.spouse_passport_number or ''
            gender = old_member.spouse_gender or 'Female'
            dob = old_member.spouse_date_of_birth or derive_dob_from_sa_id(id_number)
            resolved_phone = resolved_phone or (old_member.spouse_phone_number or '').strip() or old_member.phone_number or ''
            resolved_email = resolved_email or (old_member.spouse_email or '').strip() or old_member.email or ''
            nationality = old_member.spouse_nationality or nationality
            country_of_birth = old_member.spouse_country_of_birth or country_of_birth
            country_of_residence = old_member.spouse_country_of_residence or country_of_residence
            marital_status = 'Widowed'
        elif key.startswith('dependent:'):
            raw_id = key.split(':', 1)[1].strip()
            if not raw_id.isdigit():
                raise ValidationError('Invalid dependent selection.')
            source_dep = Dependent.objects.filter(pk=int(raw_id), policy=policy).first()
            if source_dep is None:
                raise ValidationError('Selected dependent does not belong to this policy.')
            source_role = (source_dep.relationship or 'Dependent').strip() or 'Dependent'
            first_name = source_dep.first_name
            last_name = source_dep.last_name or ''
            id_number = source_dep.id_number or ''
            gender = source_dep.gender or 'Female'
            dob = source_dep.date_of_birth or derive_dob_from_sa_id(id_number)
            resolved_phone = resolved_phone or old_member.phone_number or ''
            resolved_email = resolved_email or old_member.email or ''
        else:
            raise ValidationError('Please select a valid spouse or dependent to promote.')

        age = calculate_age(dob) if dob else None
        if dob is None or age is None:
            raise ValidationError(
                'Selected person has no valid Date of Birth. Please add their DOB before promoting.'
            )
        if age < 18:
            raise ValidationError(
                f'Selected person is {age} years old. Main member must be at least 18 years old.'
            )

        old_name = old_member.full_name
        old_id = old_member.id_number or ''
        old_plan = policy.plan
        old_plan_name = old_plan.name if old_plan else 'No Plan'
        old_premium = Decimal(policy.premium_amount or 0).quantize(Decimal('0.01'))

        new_member = Member.objects.create(
            first_name=first_name,
            last_name=last_name,
            id_number=id_number or None,
            passport_number=passport_number,
            gender=gender,
            date_of_birth=dob,
            phone_number=resolved_phone,
            email=resolved_email,
            marital_status=marital_status,
            nationality=nationality,
            country_of_birth=country_of_birth,
            country_of_residence=country_of_residence,
            physical_address_line_1=old_member.physical_address_line_1 or '',
            physical_address_line_2=old_member.physical_address_line_2 or '',
            physical_address_city=old_member.physical_address_city or '',
            physical_address_postal_code=old_member.physical_address_postal_code or '',
            phone_verified_at=None,
            phone_verified_by=None,
        )

        update_fields = ['member', 'updated_at']
        policy.member = new_member
        plan_changed = False
        if new_plan is not None and new_plan.pk != policy.plan_id:
            policy.plan = new_plan
            update_fields.append('plan')
            plan_changed = True
        policy.updated_at = timezone.now()
        policy.save(update_fields=update_fields)

        surviving_spouse_retained = False
        surviving_spouse_note = ''
        if source_dep is not None:
            source_dep.delete()
            if hasattr(policy, '_prefetched_objects_cache'):
                policy._prefetched_objects_cache.pop('dependents', None)

            if keep_surviving_spouse_as_dependent and (old_member.spouse_first_name or '').strip():
                sp_dob = old_member.spouse_date_of_birth or derive_dob_from_sa_id(old_member.spouse_id_number)
                sp_full = f'{old_member.spouse_first_name} {old_member.spouse_last_name or ""}'.strip()
                if sp_dob is not None:
                    Dependent.objects.create(
                        policy=policy,
                        relationship='Extended Family',
                        first_name=old_member.spouse_first_name,
                        last_name=old_member.spouse_last_name or '',
                        id_number=old_member.spouse_id_number or '',
                        gender=old_member.spouse_gender or 'Female',
                        date_of_birth=sp_dob,
                    )
                    surviving_spouse_retained = True
                    surviving_spouse_note = (
                        f'Surviving spouse {sp_full} retained as Extended Family dependent.'
                    )
                else:
                    surviving_spouse_note = (
                        f'Surviving spouse {sp_full} could not be retained automatically (missing DOB).'
                    )

        recalculate_policy_pricing(policy, save=True)
        policy.refresh_from_db(fields=['cover_amount', 'premium_amount', 'plan'])
        new_plan_obj = policy.plan
        new_plan_name = new_plan_obj.name if new_plan_obj else 'No Plan'
        new_premium = Decimal(policy.premium_amount or 0).quantize(Decimal('0.01'))
        age_band_warning = _check_age_band_warning(new_plan_obj, age)

        note_lines = [
            f'Main member replaced: {old_name} (ID: {old_id or "—"}) -> '
            f'{new_member.full_name} (ID: {new_member.id_number or "—"}, '
            f'promoted from {source_role}, age {age}).',
        ]
        if reason_text:
            note_lines.append(f'Reason / Reference: {reason_text}')
        if surviving_spouse_note:
            note_lines.append(surviving_spouse_note)
        if plan_changed:
            note_lines.append(f'Plan updated: {old_plan_name} -> {new_plan_name}.')
        note_lines.append(f'Monthly premium: R{old_premium:.2f} -> R{new_premium:.2f}.')
        if age_band_warning:
            note_lines.append(f'Warning: {age_band_warning}')

        PolicyNote.objects.create(
            policy=policy,
            created_by=user,
            content='\n'.join(note_lines),
            category='servicing',
            priority='high',
            is_important=True,
            tags='deceased,main-member-replaced',
        )

        try:
            AuditLog.log_update(
                policy,
                user=user,
                request=request,
                changes={
                    'field': 'main_member_replacement',
                    'old_value': f'{old_name} ({old_id or "—"})',
                    'new_value': f'{new_member.full_name} ({new_member.id_number or "—"})',
                    'source_role': source_role,
                    'reason': reason_text,
                    'old_plan': old_plan_name,
                    'new_plan': new_plan_name,
                    'old_premium': f'{old_premium:.2f}',
                    'new_premium': f'{new_premium:.2f}',
                    'surviving_spouse_retained': surviving_spouse_retained,
                },
            )
        except Exception:
            pass

        return {
            'new_member': new_member,
            'old_name': old_name,
            'new_name': new_member.full_name,
            'source_role': source_role,
            'age': age,
            'old_premium': old_premium,
            'new_premium': new_premium,
            'surviving_spouse_retained': surviving_spouse_retained,
            'age_band_warning': age_band_warning,
        }

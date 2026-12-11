from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from config.permissions import filter_by_user_scope, is_read_only_user, user_has_role
from members.communications.sms_sender import send_bulksms
from members.models import Dependent, Policy

from .models import Claim, ClaimDocument
from .services import evaluate_claim_eligibility, resolve_insured_life_cover

ALLOWED_DOC_EXTENSIONS = {'pdf', 'doc', 'docx', 'jpg', 'jpeg', 'png'}
MAX_DOC_BYTES = 20 * 1024 * 1024


def _can_view_claims(user):
    return user.is_superuser or user_has_role(
        user,
        'Administrator', 'Claims Officer', 'Finance Officer', 'Compliance Auditor',
        'Branch Owner', 'Scheme Manager', 'Internal Admin', 'Agent',
    )


def _can_submit_claim(user):
    if user.is_superuser:
        return True
    if is_read_only_user(user):
        return False
    return user_has_role(
        user, 'Administrator', 'Claims Officer', 'Branch Owner', 'Scheme Manager', 'Internal Admin', 'Agent'
    )


def _can_assess_claim(user):
    if user.is_superuser:
        return True
    if is_read_only_user(user):
        return False
    return user_has_role(user, 'Administrator', 'Claims Officer')


def _can_pay_claim(user):
    if user.is_superuser:
        return True
    if is_read_only_user(user):
        return False
    return user_has_role(user, 'Administrator', 'Claims Officer', 'Finance Officer')


def _scoped_claims_qs(user):
    qs = Claim.objects.select_related(
        'policy', 'policy__scheme', 'policy__scheme__branch', 'policy__plan',
        'member', 'dependent', 'submitted_by', 'assessed_by', 'paid_by',
    )
    if user.is_superuser or user_has_role(user, 'Administrator', 'Claims Officer', 'Finance Officer', 'Compliance Auditor'):
        return qs
    accessible_policies = filter_by_user_scope(Policy.objects.all(), user, Policy)
    return qs.filter(Q(policy__in=accessible_policies) | Q(policy__isnull=True, member__policies__in=accessible_policies)).distinct()


def _parse_date(raw_val):
    raw = (raw_val or '').strip()
    if not raw:
        return None
    for fmt in ('%Y-%m-%d', '%d/%m/%Y'):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


@login_required
def claims_home(request):
    if not _can_view_claims(request.user):
        raise PermissionDenied('You do not have permission to view claims.')

    base_qs = _scoped_claims_qs(request.user)
    status_filter = (request.GET.get('status') or '').strip()
    search_term = (request.GET.get('search') or '').strip()

    claims = base_qs
    valid_statuses = {code for code, _ in Claim.STATUS_CHOICES}
    if status_filter in valid_statuses:
        claims = claims.filter(status=status_filter)

    if search_term:
        claims = claims.filter(
            Q(claim_number__icontains=search_term)
            | Q(deceased_name__icontains=search_term)
            | Q(member__first_name__icontains=search_term)
            | Q(member__last_name__icontains=search_term)
            | Q(policy__policy_number__icontains=search_term)
            | Q(policy__membership_number__icontains=search_term)
            | Q(policy__underwriter_policy_number__icontains=search_term)
        )

    kpis = {
        'total': base_qs.count(),
        'pending': base_qs.filter(status=Claim.PENDING).count(),
        'under_review': base_qs.filter(status=Claim.UNDER_REVIEW).count(),
        'approved': base_qs.filter(status=Claim.APPROVED).count(),
        'paid': base_qs.filter(status=Claim.PAID).count(),
        'rejected': base_qs.filter(status=Claim.REJECTED).count(),
        'approved_amount_total': base_qs.filter(status=Claim.APPROVED).aggregate(s=Sum('approved_amount'))['s'] or Decimal('0.00'),
        'paid_amount_total': base_qs.filter(status=Claim.PAID).aggregate(s=Sum('approved_amount'))['s'] or Decimal('0.00'),
    }

    return render(request, 'claims/claims_home.html', {
        'claims': claims[:100],
        'kpis': kpis,
        'status_choices': Claim.STATUS_CHOICES,
        'status_filter': status_filter,
        'search_term': search_term,
        'can_submit_claim': _can_submit_claim(request.user),
        'can_assess_claim': _can_assess_claim(request.user),
    })


@login_required
def policy_insured_lives_api(request, policy_id):
    """Return insured lives (Main Member + Dependents) and resolved benefit cover for a scoped policy."""
    if not _can_view_claims(request.user):
        return JsonResponse({'error': 'Permission denied'}, status=403)

    scoped_policies = filter_by_user_scope(
        Policy.objects.select_related('member', 'plan', 'scheme'), request.user, Policy
    )
    policy = get_object_or_404(scoped_policies, pk=policy_id)

    main_cover = resolve_insured_life_cover(policy, dependent=None, insured_life_type='main_member')
    lives = [{
        'key': 'main_member',
        'dependent_id': '',
        'life_type': 'main_member',
        'label': f"Main Member: {policy.member.full_name}",
        'name': policy.member.full_name,
        'cover': f"{main_cover:.2f}",
    }]
    if policy.member.spouse_first_name:
        spouse_name = f"{policy.member.spouse_first_name} {policy.member.spouse_last_name}".strip()
        spouse_cover = resolve_insured_life_cover(policy, dependent=None, insured_life_type='spouse')
        lives.append({
            'key': 'spouse',
            'dependent_id': '',
            'life_type': 'spouse',
            'label': f"Spouse: {spouse_name}",
            'name': spouse_name,
            'cover': f"{spouse_cover:.2f}",
        })
    for dep in policy.dependents.all():
        dep_cover = resolve_insured_life_cover(policy, dependent=dep)
        rel = (dep.relationship or '').strip().lower()
        life_type = 'spouse' if 'spouse' in rel else ('child' if 'child' in rel else 'extended')
        lives.append({
            'key': f"dep_{dep.id}",
            'dependent_id': str(dep.id),
            'life_type': life_type,
            'label': f"{dep.relationship}: {dep.first_name} {dep.last_name}",
            'name': f"{dep.first_name} {dep.last_name}".strip(),
            'cover': f"{dep_cover:.2f}",
        })

    return JsonResponse({
        'policy_id': policy.id,
        'policy_number': policy.membership_number or policy.policy_number,
        'underwriter_policy_number': policy.underwriter_policy_number or '',
        'status': policy.get_status_display(),
        'plan_name': policy.plan.name if policy.plan else '',
        'lives': lives,
    })


@login_required
def submit_claim(request, policy_id=None):
    if not _can_submit_claim(request.user):
        raise PermissionDenied('You do not have permission to submit claims.')

    scoped_policies = filter_by_user_scope(
        Policy.objects.select_related('member', 'scheme', 'scheme__branch', 'plan').order_by('-created_at', '-id'),
        request.user,
        Policy,
    )
    selected_policy = None
    if policy_id is not None:
        selected_policy = get_object_or_404(scoped_policies, pk=policy_id)

    if request.method == 'POST':
        post_policy_id = request.POST.get('policy') or (str(selected_policy.pk) if selected_policy else '')
        policy = scoped_policies.filter(pk=post_policy_id).first() if str(post_policy_id).isdigit() else None
        if not policy:
            messages.error(request, 'Please select a valid policy within your access scope.')
            return redirect('claims:submit')

        dependent_id = (request.POST.get('dependent') or '').strip()
        dependent = None
        if dependent_id.isdigit():
            dependent = Dependent.objects.filter(pk=int(dependent_id), policy=policy).first()

        insured_life_type = (request.POST.get('insured_life_type') or 'main_member').strip()
        if dependent is not None:
            rel = (dependent.relationship or '').strip().lower()
            insured_life_type = 'spouse' if 'spouse' in rel else ('child' if 'child' in rel else 'extended')

        deceased_name = (request.POST.get('deceased_name') or '').strip()
        if not deceased_name:
            if dependent:
                deceased_name = f"{dependent.first_name} {dependent.last_name}".strip()
            elif insured_life_type == 'spouse' and policy.member.spouse_first_name:
                deceased_name = f"{policy.member.spouse_first_name} {policy.member.spouse_last_name}".strip()
            else:
                deceased_name = policy.member.full_name

        date_of_death = _parse_date(request.POST.get('date_of_death'))
        cause_of_death = (request.POST.get('cause_of_death') or 'natural').strip()
        claim_type = (request.POST.get('claim_type') or 'funeral').strip()
        description = (request.POST.get('description') or '').strip()

        raw_amount = (request.POST.get('amount') or '').strip()
        try:
            amount = Decimal(raw_amount) if raw_amount else resolve_insured_life_cover(
                policy, dependent=dependent, insured_life_type=insured_life_type
            )
        except InvalidOperation:
            messages.error(request, 'Please enter a valid numeric claim amount.')
            return redirect(request.path)

        if not description or amount <= 0:
            messages.error(request, 'A positive claim amount and incident description are required.')
            return redirect(request.path)

        uploaded_doc = request.FILES.get('document')
        doc_type = (request.POST.get('document_type') or 'death_certificate').strip()
        if uploaded_doc:
            if uploaded_doc.size > MAX_DOC_BYTES:
                messages.error(request, 'Supporting document exceeds 20MB limit.')
                return redirect(request.path)
            ext = uploaded_doc.name.rsplit('.', 1)[-1].lower() if '.' in uploaded_doc.name else ''
            if ext not in ALLOWED_DOC_EXTENSIONS:
                messages.error(request, f"Unsupported file type '.{ext}'. Allowed: {', '.join(sorted(ALLOWED_DOC_EXTENSIONS))}.")
                return redirect(request.path)

        eligibility = evaluate_claim_eligibility(
            policy=policy,
            dependent=dependent,
            insured_life_type=insured_life_type,
            date_of_death=date_of_death,
            cause_of_death=cause_of_death,
            claim_amount=amount,
        )

        claim = Claim.objects.create(
            policy=policy,
            member=policy.member,
            dependent=dependent,
            insured_life_type=insured_life_type,
            deceased_name=deceased_name,
            date_of_death=date_of_death,
            cause_of_death=cause_of_death,
            claim_type=claim_type,
            amount=amount,
            description=description,
            document=uploaded_doc,
            claimant_name=(request.POST.get('claimant_name') or '').strip(),
            claimant_relationship=(request.POST.get('claimant_relationship') or '').strip(),
            claimant_phone=(request.POST.get('claimant_phone') or '').strip(),
            claimant_id_number=(request.POST.get('claimant_id_number') or '').strip(),
            payout_bank_name=(request.POST.get('payout_bank_name') or '').strip(),
            payout_account_number=(request.POST.get('payout_account_number') or '').strip(),
            payout_branch_code=(request.POST.get('payout_branch_code') or '').strip(),
            submitted_by=request.user,
            eligibility_snapshot=eligibility,
        )

        if uploaded_doc:
            ClaimDocument.objects.create(
                claim=claim,
                document_type=doc_type,
                file=claim.document,
                uploaded_by=request.user,
                notes='Uploaded at claim submission',
            )

        messages.success(
            request,
            f"Claim {claim.claim_number} submitted for {claim.deceased_name} "
            f"(Eligibility: {eligibility['status_label']}).",
        )
        return redirect('claims:detail', pk=claim.pk)

    dependents = selected_policy.dependents.all() if selected_policy else Dependent.objects.none()
    default_cover = (
        resolve_insured_life_cover(selected_policy)
        if selected_policy
        else Decimal('0.00')
    )
    return render(request, 'claims/submit.html', {
        'policies': scoped_policies[:200],
        'selected_policy': selected_policy,
        'dependents': dependents,
        'default_cover': default_cover,
        'claim_types': Claim.CLAIM_TYPE_CHOICES,
        'cause_choices': Claim.CAUSE_OF_DEATH_CHOICES,
        'document_types': ClaimDocument.DOCUMENT_TYPE_CHOICES,
    })


@login_required
def claim_detail(request, pk):
    if not _can_view_claims(request.user):
        raise PermissionDenied('You do not have permission to view claims.')

    claim = get_object_or_404(_scoped_claims_qs(request.user), pk=pk)

    # Refresh live eligibility check for assessment visibility
    live_eligibility = evaluate_claim_eligibility(
        policy=claim.policy,
        dependent=claim.dependent,
        insured_life_type=claim.insured_life_type,
        date_of_death=claim.date_of_death,
        cause_of_death=claim.cause_of_death,
        claim_amount=claim.amount,
        exclude_claim_id=claim.pk,
    )

    documents = claim.documents.select_related('uploaded_by').all()
    uploaded_types = {d.document_type for d in documents}
    required_checklist = [
        ('death_certificate', 'Death Certificate (DHA-5)', 'death_certificate' in uploaded_types),
        ('bi_1663', 'Notification of Death (BI-1663)', 'bi_1663' in uploaded_types),
        ('deceased_id', 'Deceased ID / Passport', 'deceased_id' in uploaded_types),
        ('claimant_id', 'Claimant ID Copy', 'claimant_id' in uploaded_types),
        ('bank_confirmation', 'Bank Confirmation Letter', 'bank_confirmation' in uploaded_types),
    ]
    if claim.cause_of_death in ('accidental', 'unnatural'):
        required_checklist.append(
            ('police_report', 'Police Report (Accidental / Unnatural)', 'police_report' in uploaded_types)
        )

    return render(request, 'claims/claim_detail.html', {
        'claim': claim,
        'eligibility': live_eligibility,
        'documents': documents,
        'required_checklist': required_checklist,
        'document_types': ClaimDocument.DOCUMENT_TYPE_CHOICES,
        'can_submit_docs': _can_submit_claim(request.user),
        'can_assess_claim': _can_assess_claim(request.user),
        'can_pay_claim': _can_pay_claim(request.user),
    })


@login_required
@require_http_methods(['POST'])
def assess_claim(request, pk):
    claim = get_object_or_404(_scoped_claims_qs(request.user), pk=pk)
    action = (request.POST.get('action') or '').strip().lower()

    if action in ('start_review', 'approve', 'reject') and not _can_assess_claim(request.user):
        raise PermissionDenied('Only Claims Officers and Administrators can assess, approve, or reject claims.')
    if action == 'mark_paid' and not _can_pay_claim(request.user):
        raise PermissionDenied('Only Claims Officers, Finance Officers, and Administrators can mark claims paid.')

    # Always store fresh eligibility snapshot on decision
    claim.eligibility_snapshot = evaluate_claim_eligibility(
        policy=claim.policy,
        dependent=claim.dependent,
        insured_life_type=claim.insured_life_type,
        date_of_death=claim.date_of_death,
        cause_of_death=claim.cause_of_death,
        claim_amount=claim.amount,
        exclude_claim_id=claim.pk,
    )

    if action == 'start_review':
        claim.start_assessment(user=request.user, notes=request.POST.get('assessment_notes', ''))
        messages.info(request, f"Claim {claim.claim_number} is now Under Assessment.")

    elif action == 'approve':
        raw_approved = (request.POST.get('approved_amount') or '').strip()
        try:
            approved_amt = Decimal(raw_approved) if raw_approved else claim.amount
        except InvalidOperation:
            messages.error(request, 'Invalid approved payout amount.')
            return redirect('claims:detail', pk=claim.pk)
        claim.approve(
            user=request.user,
            approved_amount=approved_amt,
            notes=request.POST.get('assessment_notes', ''),
        )
        messages.success(request, f"Claim {claim.claim_number} approved for R{approved_amt:.2f}.")

    elif action == 'reject':
        reason = (request.POST.get('rejection_reason') or '').strip()
        if not reason:
            messages.error(request, 'Please provide a rejection reason.')
            return redirect('claims:detail', pk=claim.pk)
        claim.reject(user=request.user, reason=reason)
        messages.warning(request, f"Claim {claim.claim_number} rejected.")

    elif action == 'mark_paid':
        if claim.status != Claim.APPROVED:
            messages.error(request, 'Only APPROVED claims can be marked as Paid / Settled.')
            return redirect('claims:detail', pk=claim.pk)
        payout_ref = (request.POST.get('payout_reference') or '').strip()
        if not payout_ref:
            messages.error(request, 'Please enter a bank/EFT payout reference.')
            return redirect('claims:detail', pk=claim.pk)
        claim.mark_paid(
            user=request.user,
            payout_reference=payout_ref,
            notes=request.POST.get('payout_notes', ''),
        )
        if request.POST.get('notify_sms') == '1':
            phone = claim.claimant_phone or (claim.member.phone_number if claim.member_id else '')
            if phone:
                sms_log = send_bulksms(
                    phone,
                    f"Claim {claim.claim_number} has been settled for R{claim.approved_amount:.2f} (Ref: {payout_ref}).",
                )
                sms_log.policy = claim.policy
                sms_log.sent_by = request.user
                sms_log.save(update_fields=['policy', 'sent_by'])
        messages.success(request, f"Claim {claim.claim_number} marked as PAID (Ref: {payout_ref}).")
    else:
        messages.error(request, 'Unknown claim action.')

    return redirect('claims:detail', pk=claim.pk)


@login_required
@require_http_methods(['POST'])
def upload_claim_document(request, pk):
    if not _can_submit_claim(request.user):
        raise PermissionDenied('You do not have permission to upload claim documents.')

    claim = get_object_or_404(_scoped_claims_qs(request.user), pk=pk)
    uploaded = request.FILES.get('file')
    if not uploaded:
        messages.error(request, 'Please select a document file to upload.')
        return redirect('claims:detail', pk=claim.pk)

    if uploaded.size > MAX_DOC_BYTES:
        messages.error(request, 'Document exceeds the 20MB maximum file size.')
        return redirect('claims:detail', pk=claim.pk)

    ext = uploaded.name.rsplit('.', 1)[-1].lower() if '.' in uploaded.name else ''
    if ext not in ALLOWED_DOC_EXTENSIONS:
        messages.error(request, f"Unsupported file type '.{ext}'.")
        return redirect('claims:detail', pk=claim.pk)

    ClaimDocument.objects.create(
        claim=claim,
        document_type=(request.POST.get('document_type') or 'other').strip(),
        file=uploaded,
        uploaded_by=request.user,
        notes=(request.POST.get('notes') or '').strip()[:255],
    )
    messages.success(request, 'Supporting claim document uploaded.')
    return redirect('claims:detail', pk=claim.pk)


@login_required
def claim_status(request):
    if not _can_view_claims(request.user):
        raise PermissionDenied('You do not have permission to view claim status.')

    claims = _scoped_claims_qs(request.user)
    search_term = (request.GET.get('search') or '').strip()
    if search_term:
        claims = claims.filter(
            Q(claim_number__icontains=search_term)
            | Q(deceased_name__icontains=search_term)
            | Q(member__first_name__icontains=search_term)
            | Q(member__last_name__icontains=search_term)
            | Q(policy__membership_number__icontains=search_term)
            | Q(policy__underwriter_policy_number__icontains=search_term)
        )

    return render(request, 'claims/status.html', {
        'claims': claims[:100],
        'search_term': search_term,
        'can_submit_claim': _can_submit_claim(request.user),
    })

from decimal import Decimal

from django.conf import settings
from django.db import models, transaction
from django.utils import timezone

from members.models import Dependent, Member, Policy, PolicyNote
from payments.models import Payment


class Claim(models.Model):
    PENDING = 'pending'
    UNDER_REVIEW = 'under_review'
    APPROVED = 'approved'
    PAID = 'paid'
    REJECTED = 'rejected'

    STATUS_CHOICES = [
        (PENDING, 'Pending Review'),
        (UNDER_REVIEW, 'Under Assessment'),
        (APPROVED, 'Approved'),
        (PAID, 'Paid / Settled'),
        (REJECTED, 'Rejected'),
    ]

    CLAIM_TYPE_CHOICES = [
        ('funeral', 'Funeral Benefit'),
        ('accidental', 'Accidental Death'),
        ('repatriation', 'Repatriation'),
        ('cash_payout', 'Cash / Tombstone Payout'),
        ('other', 'Other'),
    ]

    INSURED_LIFE_CHOICES = [
        ('main_member', 'Main Member'),
        ('spouse', 'Spouse'),
        ('child', 'Child'),
        ('extended', 'Extended Family'),
    ]

    CAUSE_OF_DEATH_CHOICES = [
        ('natural', 'Natural Causes'),
        ('accidental', 'Accidental'),
        ('unnatural', 'Unnatural / Under Investigation'),
        ('other', 'Other'),
    ]

    claim_number = models.CharField(max_length=32, blank=True, default='', db_index=True)
    policy = models.ForeignKey(
        Policy,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='claims',
    )
    member = models.ForeignKey(Member, on_delete=models.CASCADE, related_name='claims')
    dependent = models.ForeignKey(
        Dependent,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='claims',
        help_text='Leave blank if claiming for the Main Member.',
    )
    insured_life_type = models.CharField(
        max_length=20,
        choices=INSURED_LIFE_CHOICES,
        default='main_member',
    )
    deceased_name = models.CharField(max_length=255, blank=True, default='')
    date_of_death = models.DateField(null=True, blank=True)
    cause_of_death = models.CharField(
        max_length=20,
        choices=CAUSE_OF_DEATH_CHOICES,
        default='natural',
    )

    claim_type = models.CharField(max_length=30, choices=CLAIM_TYPE_CHOICES, default='funeral')
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    approved_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    description = models.TextField()
    document = models.FileField(upload_to='claim_docs/', blank=True, null=True)

    # Claimant & Payout Details
    claimant_name = models.CharField(max_length=255, blank=True, default='')
    claimant_relationship = models.CharField(max_length=80, blank=True, default='')
    claimant_phone = models.CharField(max_length=25, blank=True, default='')
    claimant_id_number = models.CharField(max_length=20, blank=True, default='')
    payout_bank_name = models.CharField(max_length=100, blank=True, default='')
    payout_account_number = models.CharField(max_length=40, blank=True, default='')
    payout_branch_code = models.CharField(max_length=20, blank=True, default='')

    # Workflow & Assessment Tracking
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=PENDING, db_index=True)
    submitted_date = models.DateTimeField(auto_now_add=True)
    created_at = models.DateTimeField(auto_now_add=True)
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='submitted_claims',
    )
    assessed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='assessed_claims',
    )
    assessed_at = models.DateTimeField(null=True, blank=True)
    assessment_notes = models.TextField(blank=True, default='')
    rejection_reason = models.TextField(blank=True, default='')

    paid_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='paid_claims',
    )
    paid_at = models.DateTimeField(null=True, blank=True)
    payout_reference = models.CharField(max_length=120, blank=True, default='')

    eligibility_snapshot = models.JSONField(default=dict, blank=True)
    payments = models.ManyToManyField(Payment, related_name='claims', blank=True)

    # Audit tracking
    _original_status = None

    class Meta:
        ordering = ['-submitted_date', '-id']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._original_status = self.status

    def __str__(self):
        label = self.claim_number or f"Claim #{self.id}"
        return f"{label} - {self.member.first_name} {self.member.last_name} (R{self.amount})"

    @property
    def effective_deceased_name(self):
        if self.deceased_name:
            return self.deceased_name
        if self.dependent_id:
            return f"{self.dependent.first_name} {self.dependent.last_name}".strip()
        if self.member_id:
            return f"{self.member.first_name} {self.member.last_name}".strip()
        return ''

    def save(self, *args, **kwargs):
        if self.policy_id and not self.member_id:
            self.member = self.policy.member
        if not self.deceased_name:
            self.deceased_name = self.effective_deceased_name
        if self.dependent_id and self.insured_life_type == 'main_member':
            rel = (self.dependent.relationship or '').strip().lower()
            if 'spouse' in rel:
                self.insured_life_type = 'spouse'
            elif 'child' in rel:
                self.insured_life_type = 'child'
            else:
                self.insured_life_type = 'extended'

        super().save(*args, **kwargs)

        if not self.claim_number:
            date_part = (self.submitted_date or timezone.now()).strftime('%Y%m%d')
            self.claim_number = f"CLM-{date_part}-{self.pk:04d}"
            super().save(update_fields=['claim_number'])

        if self._original_status and self._original_status != self.status:
            try:
                from audit.operations import audit_claim_status_change
                from audit.middleware import get_request_context
                request = get_request_context()
                user = request.user if request and hasattr(request, 'user') else None
                audit_claim_status_change(
                    self,
                    old_status=self._original_status,
                    new_status=self.status,
                    user=user,
                    reason=self.rejection_reason or self.assessment_notes or 'Claim status updated',
                )
            except Exception:
                pass
            self._original_status = self.status

    def _log_policy_note(self, user, content):
        if not self.policy_id:
            return
        try:
            PolicyNote.objects.create(
                policy=self.policy,
                created_by=user,
                content=content,
                category='servicing',
                priority='high',
                is_important=True,
                tags='claim',
            )
        except Exception:
            pass

    def start_assessment(self, user=None, notes=''):
        with transaction.atomic():
            self.status = self.UNDER_REVIEW
            self.assessed_by = user
            self.assessed_at = timezone.now()
            if notes:
                self.assessment_notes = notes.strip()
            self.save()
            self._log_policy_note(
                user,
                f"Claim {self.claim_number} moved to Under Assessment."
                + (f"\nNotes: {self.assessment_notes}" if self.assessment_notes else ''),
            )
        return self

    def approve(self, user=None, approved_amount=None, notes=''):
        with transaction.atomic():
            self.status = self.APPROVED
            self.assessed_by = user
            self.assessed_at = timezone.now()
            self.approved_amount = Decimal(approved_amount) if approved_amount is not None else Decimal(self.amount or 0)
            if notes:
                self.assessment_notes = notes.strip()
            self.save()
            self._log_policy_note(
                user,
                f"Claim {self.claim_number} APPROVED for R{self.approved_amount:.2f} "
                f"({self.effective_deceased_name})."
                + (f"\nNotes: {self.assessment_notes}" if self.assessment_notes else ''),
            )
        return self

    def reject(self, user=None, reason=''):
        with transaction.atomic():
            self.status = self.REJECTED
            self.assessed_by = user
            self.assessed_at = timezone.now()
            self.rejection_reason = (reason or '').strip()
            self.save()
            self._log_policy_note(
                user,
                f"Claim {self.claim_number} REJECTED.\nReason: {self.rejection_reason or 'Not specified'}",
            )
        return self

    def mark_paid(self, user=None, payout_reference='', paid_amount=None, notes=''):
        with transaction.atomic():
            self.status = self.PAID
            self.paid_by = user
            self.paid_at = timezone.now()
            self.payout_reference = (payout_reference or '').strip()
            if paid_amount is not None:
                self.approved_amount = Decimal(paid_amount)
            elif self.approved_amount is None:
                self.approved_amount = Decimal(self.amount or 0)
            if notes:
                self.assessment_notes = (
                    f"{self.assessment_notes}\nPayout: {notes.strip()}".strip()
                    if self.assessment_notes
                    else notes.strip()
                )
            self.save()

            # Main Member death claim settles the policy -> mark policy status as 'claimed'
            if self.policy_id and self.insured_life_type == 'main_member' and not self.dependent_id:
                self.policy.status = 'claimed'
                self.policy.save(update_fields=['status', 'updated_at'])

            self._log_policy_note(
                user,
                f"Claim {self.claim_number} PAID (R{self.approved_amount:.2f}, Ref: {self.payout_reference or '—'}).",
            )
        return self

    def is_recent(self):
        return (timezone.now() - self.submitted_date).days <= 30


class ClaimDocument(models.Model):
    DOCUMENT_TYPE_CHOICES = [
        ('death_certificate', 'Death Certificate (DHA-5)'),
        ('bi_1663', 'Notification of Death (BI-1663 / DHA-1663)'),
        ('deceased_id', 'Deceased ID / Passport'),
        ('claimant_id', 'Claimant ID Copy'),
        ('bank_confirmation', 'Bank Confirmation Letter'),
        ('police_report', 'Police Report (Accidental / Unnatural)'),
        ('other', 'Other Supporting Document'),
    ]

    claim = models.ForeignKey(Claim, on_delete=models.CASCADE, related_name='documents')
    document_type = models.CharField(max_length=30, choices=DOCUMENT_TYPE_CHOICES, default='other')
    file = models.FileField(upload_to='claim_docs/')
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='uploaded_claim_documents',
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)
    notes = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        ordering = ['-uploaded_at']

    def __str__(self):
        return f"{self.get_document_type_display()} ({self.claim.claim_number})"

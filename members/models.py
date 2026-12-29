import re
from decimal import Decimal
from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.timezone import now
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.db.models import Max
from encrypted_model_fields.fields import EncryptedCharField


def format_person_name(value):
    """Normalize person name(s) / surname to Title Case (capital first letter per word/segment, rest lowercase)."""
    text = re.sub(r'\s+', ' ', str(value or '').strip())
    if not text:
        return ''
    return ' '.join(
        re.sub(
            r"([A-Za-zÀ-ÖØ-öø-ÿ])([A-Za-zÀ-ÖØ-öø-ÿ]*)",
            lambda m: m.group(1).upper() + m.group(2).lower(),
            part,
        )
        for part in text.split(' ')
    )


class Member(models.Model):
    TITLE_CHOICES = [
        ('Mr', 'Mr.'), ('Mrs', 'Mrs.'), ('Ms', 'Ms.'),
        ('Miss', 'Miss.'), ('Dr', 'Dr.'), ('Prof', 'Prof.'),
        ('Other', 'Other...')
    ]
    MARITAL_STATUS_CHOICES = [
        ('Single', 'Single'),
        ('Married', 'Married'),
        ('Widowed', 'Widowed'),
        ('Partnered', 'Partnered'),
        ('Divorced', 'Divorced'),
    ]

    title = models.CharField(max_length=20, choices=TITLE_CHOICES, blank=True, null=True)
    first_name = models.CharField(max_length=255, verbose_name=_('First Name'))
    last_name = models.CharField(max_length=255, verbose_name=_('Last Name'))
    id_number = EncryptedCharField(max_length=13, blank=True, null=True, verbose_name=_('ID Number'), db_index=True)
    passport_number = EncryptedCharField(max_length=20, blank=True, verbose_name=_('Passport Number'))
    gender = models.CharField(max_length=6, choices=[('Female','Female'),('Male','Male')], verbose_name=_('Gender'))
    date_of_birth = models.DateField(verbose_name=_('Date of Birth'))
    phone_number = models.CharField(max_length=20, verbose_name=_('Phone Number'))
    whatsapp_number = models.CharField(max_length=20, blank=True, verbose_name=_('WhatsApp Number'))
    phone_verified_at = models.DateTimeField(null=True, blank=True, verbose_name=_('Phone Verified At'))
    phone_verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='verified_member_phones',
        verbose_name=_('Phone Verified By'),
    )
    email = models.EmailField(blank=True, verbose_name=_('Email'), db_index=True)
    marital_status = models.CharField(max_length=10, choices=MARITAL_STATUS_CHOICES, verbose_name=_('Marital Status'), blank=True, null=True)

    nationality = models.CharField(max_length=100, blank=True, verbose_name=_('Nationality'))
    country_of_birth = models.CharField(max_length=100, blank=True, verbose_name=_('Country of Birth'))
    country_of_residence = models.CharField(max_length=100, blank=True, verbose_name=_('Country of Residence'))

    physical_address_line_1 = models.CharField(max_length=255, blank=True, verbose_name=_('Address line 1'))
    physical_address_line_2 = models.CharField(max_length=255, blank=True, verbose_name=_('Address line 2'))
    physical_address_city = models.CharField(max_length=100, blank=True, verbose_name=_('City'))
    physical_address_postal_code = models.CharField(max_length=10, blank=True, verbose_name=_('Postal code'))
    
    # Spouse information
    spouse_first_name = models.CharField(max_length=100, blank=True, verbose_name=_("Spouse's First Name"))
    spouse_last_name = models.CharField(max_length=100, blank=True, verbose_name=_("Spouse's Last Name"))
    spouse_id_number = EncryptedCharField(max_length=13, blank=True, null=True, verbose_name=_("Spouse's ID Number"))
    spouse_date_of_birth = models.DateField(null=True, blank=True, verbose_name=_("Spouse's Date of Birth"))
    spouse_gender = models.CharField(
        max_length=6, 
        choices=[('Female', 'Female'), ('Male', 'Male')], 
        blank=True, 
        verbose_name=_("Spouse's Gender")
    )
    spouse_phone_number = models.CharField(max_length=20, blank=True, verbose_name=_("Spouse's Phone Number"))
    spouse_email = models.EmailField(blank=True, verbose_name=_("Spouse's Email"))
    spouse_passport_number = EncryptedCharField(max_length=50, blank=True, null=True, verbose_name=_("Spouse's Passport Number"))
    spouse_nationality = models.CharField(max_length=100, blank=True, null=True, verbose_name=_("Spouse's Nationality"))
    spouse_country_of_birth = models.CharField(max_length=100, blank=True, null=True, verbose_name=_("Spouse's Country of Birth"))
    spouse_country_of_residence = models.CharField(max_length=100, blank=True, null=True, verbose_name=_("Spouse's Country of Residence"))

    created_at = models.DateTimeField(auto_now_add=True)
    
    def validate_id_number(self, id_number):
        """Validate South African ID number using Luhn algorithm"""
        from members.utils import luhn_check
        return luhn_check(id_number)

    def save(self, *args, **kwargs):
        self.first_name = format_person_name(self.first_name)
        self.last_name = format_person_name(self.last_name)
        self.spouse_first_name = format_person_name(self.spouse_first_name)
        self.spouse_last_name = format_person_name(self.spouse_last_name)
        super().save(*args, **kwargs)

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip()

    def __str__(self):
        return f"{self.first_name} {self.last_name}"


from django.conf import settings
from django.db import models

class Policy(models.Model):
    member = models.ForeignKey('members.Member', on_delete=models.CASCADE, related_name='policies')
    scheme = models.ForeignKey('schemes.Scheme', on_delete=models.PROTECT, null=True, blank=True)
    plan = models.ForeignKey('schemes.Plan', on_delete=models.PROTECT, null=True, blank=True)
    membership_number = models.CharField(max_length=50, blank=True, null=True)
    uw_membership_number = models.CharField(max_length=50, blank=True, null=True)
    underwriter_policy_number = models.CharField(
        max_length=100,
        blank=True,
        default='',
        db_index=True,
        verbose_name=_('Underwriter Policy Number'),
        help_text='External policy number assigned by the underwriter (e.g., Clientele, Hollard).',
    )
    start_date = models.DateField(null=True, blank=True)
    inception_date = models.DateField(null=True, blank=True)
    cover_date = models.DateField(null=True, blank=True)
    policy_number = models.CharField(max_length=20, unique=True, editable=False, null=True, blank=True)
    is_complete = models.BooleanField(default=False)
    created_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(null=True, blank=True)

    PAYMENT_METHODS = [
        ('DEBIT_ORDER', 'Debit Order'),
        ('EFT', 'EFT'),
        ('EASYPAY', 'Easypay'),
        ('PAYFAST', 'PayFast Recurring Card'),
    ]
    payment_method = models.CharField(max_length=20, choices=PAYMENT_METHODS, default='DEBIT_ORDER')
    bank = models.ForeignKey('branches.Bank', null=True, blank=True, on_delete=models.SET_NULL)
    branch_code = models.CharField(max_length=10, blank=True)
    account_holder_name = models.CharField(max_length=100, blank=True)
    account_number = EncryptedCharField(max_length=20, blank=True)  # 🔒 ENCRYPTED
    debit_instruction_day = models.CharField(max_length=20, blank=True)
    eft_agreed = models.BooleanField(default=False)
    easypay_number = models.CharField(
        max_length=20,
        blank=True,
        null=True,
    )
    PAYFAST_STATUS_CHOICES = [
        ('NONE', 'Not Linked'),
        ('PENDING', 'Pending Authorization'),
        ('ACTIVE', 'Active'),
        ('PAUSED', 'Paused'),
        ('CANCELLED', 'Cancelled'),
        ('FAILED', 'Payment Failed'),
    ]
    payfast_token = models.CharField(max_length=100, blank=True, default='', db_index=True)
    payfast_status = models.CharField(max_length=20, choices=PAYFAST_STATUS_CHOICES, default='NONE')
    payfast_billing_date = models.DateField(null=True, blank=True)
    payfast_last_payment_id = models.CharField(max_length=100, blank=True, default='')
    payfast_updated_at = models.DateTimeField(null=True, blank=True)
    qr_code = models.ImageField(upload_to='qrcodes/', blank=True, null=True)
    barcode = models.ImageField(upload_to='barcodes/', blank=True, null=True)
    document = models.FileField(upload_to='policies/', blank=True, null=True, help_text='PDF policy document')
    email_sent_at = models.DateTimeField(blank=True, null=True, help_text='When the policy document was emailed to the member')

    otp_confirmed = models.BooleanField(default=False)
    
    # Reference to Agent model (using string reference to avoid circular imports)
    underwritten_by = models.ForeignKey('settings_app.Agent', on_delete=models.SET_NULL, null=True, blank=True)
    
    cover_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    premium_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    unique_policy_number = models.CharField(max_length=50, blank=True, null=True)
    
    # Policy status & sub-policy grouping
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('active', 'Active'),
        ('waiting', 'Waiting Period'),
        ('grace', 'Grace Period'),
        ('lapsed', 'Lapsed'),
        ('cancelled', 'Cancelled'),
        ('claimed', 'Claimed'),
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active', db_index=True)
    parent_policy = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='sub_policies',
        help_text='Parent base policy if this is a linked sub-policy (e.g. -1, /1).',
    )
    base_policy_number = models.CharField(
        max_length=50,
        blank=True,
        default='',
        db_index=True,
        help_text='Normalized base policy number without -1/-2 or /1//2 sub-policy suffix.',
    )
    member_branch = models.CharField(
        max_length=120,
        blank=True,
        default='',
        help_text='Sub-branch or parlour office label for reporting (optional).',
    )

    # Lapse warning flag
    LAPSE_WARNING_CHOICES = [
        ('none', 'No Warning'),
        ('warning', 'At Risk'),
        ('lapsed', 'Lapsed'),
    ]
    lapse_warning = models.CharField(max_length=10, choices=LAPSE_WARNING_CHOICES, default='none')

    # Policy lifecycle servicing (cancellation, reinstatement, servicing summary)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='cancelled_policies',
    )
    cancellation_reason = models.TextField(blank=True, default='')
    reinstated_at = models.DateTimeField(null=True, blank=True)
    reinstated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='reinstated_policies',
    )
    reinstatement_notes = models.TextField(blank=True, default='')
    servicing_notes = models.TextField(blank=True, default='', help_text='General policy servicing notes.')

    @staticmethod
    def extract_base_policy_number(value):
        import re
        raw = (value or '').strip()
        if not raw:
            return ''
        return re.sub(r'[-/]\d+$', '', raw).strip()

    @property
    def effective_policy_number(self):
        return self.policy_number or self.unique_policy_number or self.membership_number or f"POL-{self.pk}"

    @property
    def agent(self):
        """Compatibility alias for legacy code paths that still reference policy.agent."""
        return self.underwritten_by

    def save(self, *args, **kwargs):
        # Set timestamps
        now = timezone.now()
        if not self.pk:
            self.created_at = now
        self.updated_at = now
        
        # Generate policy number if new
        if not self.policy_number:
            import uuid
            self.policy_number = f"POL-{uuid.uuid4().hex[:8].upper()}"

        # Normalize base policy number for sub-policy grouping (-1/-2 or /1//2)
        if not self.base_policy_number:
            source_number = self.membership_number or self.policy_number or self.unique_policy_number or ''
            self.base_policy_number = self.extract_base_policy_number(source_number)
        
        # Save to get a PK if new
        super().save(*args, **kwargs)
        
        # Generate UW membership number if not set (needs PK)
        if not self.uw_membership_number:
            prefix = "POL"
            if self.scheme and self.scheme.name:
                prefix = self.scheme.name[:3].upper().replace(' ', '')
            self.uw_membership_number = f"{prefix}-{self.pk:06d}"
            kwargs['force_insert'] = False
            kwargs['force_update'] = True
            super().save(*args, **kwargs)

        # Auto-generate valid EasyPay number when a scheme biller code or EASY_PAY_RECEIVER_ID is configured.
        if not self.easypay_number and self.pk:
            from utils.easypay import generate_easypay_number_for_policy
            generated = generate_easypay_number_for_policy(self)
            if generated:
                self.easypay_number = generated
                Policy.objects.filter(pk=self.pk).update(easypay_number=generated)
    
    def __str__(self):
        return f"Policy #{self.policy_number or self.pk} for {self.member}"

    def get_share_message(self):
        return (
            f"Hi {self.member.first_name}, your funeral policy is now active.\n\n"
            f"📄 Membership No: {self.membership_number or '—'}\n"
            f"📘 Plan: {self.plan.name}\n"
            f"💰 EasyPay No: {self.easypay_number or 'Currently not available'}\n\n"
            "Download your full policy document here:\n"
            f"https://yourdomain.com{reverse('members:download_policy_by_policy', args=[self.pk])}"
        )
        
    def check_lapse_risk(self):
        """
        Check if the policy is at risk of lapsing based on payment history and inception date.
        Newly created or pre-inception policies are never marked at risk within 30 days of inception.
        """
        from payments.models import Payment

        if self.status in ('cancelled', 'claimed', 'draft'):
            if self.lapse_warning != 'none':
                self.lapse_warning = 'none'
                self.save(update_fields=['lapse_warning'])
            return self.lapse_warning

        today = timezone.now().date()
        lapse_months = getattr(self.plan, 'lapse_period', 2) if self.plan_id else 2
        lapse_days = max(60, int(lapse_months or 2) * 30)
        warning_days = max(35, lapse_days - 15)

        latest_payment = Payment.objects.filter(
            policy=self,
            status='COMPLETED'
        ).order_by('-date').first()

        if not latest_payment:
            reference_date = (
                self.inception_date
                or self.start_date
                or (self.created_at.date() if self.created_at else today)
            )
            days_since_inception = (today - reference_date).days
            if days_since_inception <= 30:
                if self.lapse_warning != 'none':
                    self.lapse_warning = 'none'
                    self.save(update_fields=['lapse_warning'])
                return self.lapse_warning
            elif days_since_inception > lapse_days:
                self.lapse_warning = 'lapsed'
                self.status = 'lapsed'
                self.save(update_fields=['lapse_warning', 'status'])
                return self.lapse_warning
            else:
                self.lapse_warning = 'warning'
                self.save(update_fields=['lapse_warning'])
                return self.lapse_warning

        days_since_payment = (today - latest_payment.date).days

        if days_since_payment > lapse_days:
            self.lapse_warning = 'lapsed'
            if self.status not in ('cancelled', 'claimed', 'draft'):
                self.status = 'lapsed'
        elif days_since_payment > warning_days:
            self.lapse_warning = 'warning'
            if self.status == 'active':
                self.status = 'grace'
        else:
            self.lapse_warning = 'none'
            if self.status in ('grace', 'lapsed'):
                self.status = 'active'

        self.save(update_fields=['lapse_warning', 'status'])
        return self.lapse_warning

    def cancel(self, user=None, reason='', log_audit=True):
        """Cancel this policy, record lifecycle metadata, PolicyNote, and AuditLog."""
        previous_status = self.status
        self.status = 'cancelled'
        self.cancelled_at = timezone.now()
        self.cancelled_by = user
        self.cancellation_reason = (reason or '').strip()
        self.save(update_fields=['status', 'cancelled_at', 'cancelled_by', 'cancellation_reason', 'updated_at'])

        note_text = f"Policy cancelled (previous status: {previous_status})."
        if self.cancellation_reason:
            note_text += f"\nReason: {self.cancellation_reason}"
        PolicyNote.objects.create(
            policy=self,
            created_by=user,
            content=note_text,
            category='cancellation',
            priority='high',
            is_important=True,
            tags='cancellation,status-change',
        )
        if log_audit:
            try:
                from audit.models import AuditLog
                AuditLog.log_update(
                    self,
                    user=user,
                    changes={
                        'field': 'status',
                        'old_value': previous_status,
                        'new_value': 'cancelled',
                        'reason': self.cancellation_reason,
                    },
                )
            except Exception:
                pass
        if self.payfast_token and self.payfast_status in ('ACTIVE', 'PAUSED'):
            try:
                from payments.services_payfast import cancel_payfast_subscription
                cancel_payfast_subscription(self)
            except Exception:
                pass
        return self

    def reinstate(self, user=None, notes='', new_status='active', log_audit=True):
        """Reinstate a lapsed or cancelled policy and record PolicyNote + AuditLog."""
        previous_status = self.status
        self.status = new_status
        self.lapse_warning = 'none'
        self.reinstated_at = timezone.now()
        self.reinstated_by = user
        self.reinstatement_notes = (notes or '').strip()
        self.save(
            update_fields=[
                'status', 'lapse_warning', 'reinstated_at', 'reinstated_by',
                'reinstatement_notes', 'updated_at',
            ]
        )

        note_text = f"Policy reinstated from {previous_status} to {new_status}."
        if self.reinstatement_notes:
            note_text += f"\nNotes: {self.reinstatement_notes}"
        PolicyNote.objects.create(
            policy=self,
            created_by=user,
            content=note_text,
            category='reinstatement',
            priority='high',
            is_important=True,
            tags='reinstatement,status-change',
        )
        if log_audit:
            try:
                from audit.models import AuditLog
                AuditLog.log_update(
                    self,
                    user=user,
                    changes={
                        'field': 'status',
                        'old_value': previous_status,
                        'new_value': new_status,
                        'reason': self.reinstatement_notes,
                    },
                )
            except Exception:
                pass
        return self


class PolicyNote(models.Model):
    CATEGORY_CHOICES = [
        ('general', 'General'),
        ('servicing', 'Servicing'),
        ('cancellation', 'Cancellation'),
        ('reinstatement', 'Reinstatement'),
        ('underwriting', 'Underwriting'),
        ('billing', 'Billing / Payment'),
        ('follow_up', 'Follow Up'),
    ]
    PRIORITY_CHOICES = [
        ('low', 'Low'),
        ('medium', 'Medium'),
        ('high', 'High'),
    ]

    policy = models.ForeignKey(Policy, on_delete=models.CASCADE, related_name='policy_notes')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_policy_notes',
    )
    content = models.TextField()
    category = models.CharField(max_length=25, choices=CATEGORY_CHOICES, default='general')
    priority = models.CharField(max_length=10, choices=PRIORITY_CHOICES, default='medium')
    is_important = models.BooleanField(default=False)
    needs_follow_up = models.BooleanField(default=False)
    tags = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    @property
    def tag_list(self):
        return [t.strip() for t in (self.tags or '').split(',') if t.strip()]

    def __str__(self):
        return f"Note #{self.pk} on {self.policy} ({self.category})"



class Dependent(models.Model):
    GENDER_CHOICES = [
        ('Female', 'Female'),
        ('Male', 'Male'),
    ]
    policy = models.ForeignKey(Policy, on_delete=models.CASCADE, related_name='dependents')
    relationship = models.CharField(max_length=50, verbose_name=_('Relationship'))
    id_number = EncryptedCharField(max_length=13, blank=True, verbose_name=_('ID Number'))  # 🔒 ENCRYPTED
    first_name = models.CharField(max_length=255, verbose_name=_('First Name'))
    last_name = models.CharField(max_length=255, verbose_name=_('Last Name'))
    gender = models.CharField(max_length=6, choices=GENDER_CHOICES, verbose_name=_('Gender'))
    date_of_birth = models.DateField(verbose_name=_('Date of Birth'))
    cover_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    premium_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    def save(self, *args, **kwargs):
        self.first_name = format_person_name(self.first_name)
        self.last_name = format_person_name(self.last_name)
        self.spouse_first_name = format_person_name(self.spouse_first_name)
        self.spouse_last_name = format_person_name(self.spouse_last_name)
        super().save(*args, **kwargs)

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def age(self):
        if not self.date_of_birth:
            return None
        today = timezone.now().date()
        return today.year - self.date_of_birth.year - (
            (today.month, today.day) < (self.date_of_birth.month, self.date_of_birth.day)
        )

    @property
    def is_included_free(self):
        return Decimal(self.premium_amount or 0) == Decimal('0')

    def save(self, *args, **kwargs):
        self.first_name = format_person_name(self.first_name)
        self.last_name = format_person_name(self.last_name)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.first_name} {self.last_name} ({self.relationship})"


class Beneficiary(models.Model):
    GENDER_CHOICES = [
        ('M', _('Male')),
        ('F', _('Female')),
    ]
    
    policy = models.ForeignKey(Policy, on_delete=models.CASCADE, related_name='beneficiaries')
    relationship_to_main_member = models.CharField(max_length=50, verbose_name=_('Relationship to Main Member'))
    id_number = EncryptedCharField(max_length=13, blank=True, verbose_name=_('ID Number'))  # 🔒 ENCRYPTED
    first_name = models.CharField(max_length=255, verbose_name=_('First Name'))
    last_name = models.CharField(max_length=255, verbose_name=_('Last Name'))
    date_of_birth = models.DateField(null=True, blank=True, verbose_name=_('Date of Birth'))
    gender = models.CharField(max_length=1, choices=GENDER_CHOICES, blank=True, verbose_name=_('Gender'))
    share = models.PositiveSmallIntegerField(default=100)

    def __str__(self):
        return f"{self.first_name} {self.last_name} ({self.share}% share)"
        
    def save(self, *args, **kwargs):
        self.first_name = format_person_name(self.first_name)
        self.last_name = format_person_name(self.last_name)
        # If we have an ID number but no date of birth or gender, try to extract them
        if self.id_number and (not self.date_of_birth or not self.gender):
            try:
                from members.utils_public_enrollment import extract_dob_from_id, extract_gender_from_id
                if not self.date_of_birth:
                    extracted_dob = extract_dob_from_id(self.id_number)
                    if extracted_dob:
                        self.date_of_birth = extracted_dob
                if not self.gender:
                    extracted_gender = extract_gender_from_id(self.id_number)
                    if extracted_gender:
                        self.gender = extracted_gender
            except Exception:
                pass
        super().save(*args, **kwargs)


class OtpVerification(models.Model):
    policy = models.OneToOneField(Policy, on_delete=models.CASCADE, related_name='otp')
    code_hash = models.CharField(max_length=128)
    sent_at = models.DateTimeField(auto_now_add=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    resent_count = models.PositiveSmallIntegerField(default=0)

    def generate_new_code(self):
        import random, string, hashlib
        otp = ''.join(random.choices(string.digits, k=6))
        self.code_hash = hashlib.sha256(otp.encode()).hexdigest()
        self.sent_at = timezone.now()
        self.resent_count += 1
        self.attempts = 0
        self.save()
        return otp

    def check_code(self, code):
        import hashlib
        if self.attempts >= 3:
            return False
        if timezone.now() - self.sent_at > timezone.timedelta(minutes=15):
            return False
        if hashlib.sha256(code.encode()).hexdigest() == self.code_hash:
            self.attempts += 1
            self.save()
            return True
        self.attempts += 1
        self.save()
        return False

class DiySignupLog(models.Model):
    agent        = models.ForeignKey('settings_app.Agent', on_delete=models.CASCADE)  # String reference to avoid circular imports
    member       = models.ForeignKey("self", null=True, on_delete=models.SET_NULL)
    completed_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.agent} – {self.completed_at:%Y-%m-%d %H:%M}"


from .models_public_enrollment import EnrollmentLink, PublicApplication  # noqa: E402,F401

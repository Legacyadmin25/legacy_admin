from decimal import Decimal
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone
from branches.models import Branch, Bank
from .constants import PROVINCE_CHOICES

class Scheme(models.Model):
    # — assign each Scheme to a Branch
    branch = models.ForeignKey(
        Branch,
        on_delete=models.CASCADE,
        related_name="schemes",
        help_text="Which branch this scheme belongs to"
    )

    name = models.CharField(max_length=200, unique=True)
    prefix = models.CharField(max_length=20, blank=True, null=True, help_text="Short code like CHB-001")

    registration_no = models.CharField(max_length=100)
    fsp_number = models.CharField(max_length=50)
    owner_first_name = models.CharField(max_length=100, blank=True, default='', verbose_name='Owner / Contact First Name')
    owner_last_name = models.CharField(max_length=100, blank=True, default='', verbose_name='Owner / Contact Surname')
    email = models.EmailField()
    extra_email = models.EmailField(blank=True, null=True, help_text="Additional email address")
    phone = models.CharField(max_length=20)
    logo = models.ImageField(upload_to='logos/', blank=True, null=True)
    terms = models.TextField(blank=True)
    debit_order_no = models.CharField(max_length=50)
    bank = models.ForeignKey(
        Bank,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='schemes',
        help_text="Bank for this scheme"
    )
    

    account_no = models.CharField(max_length=50)
    account_type = models.CharField(
        max_length=50,
        choices=[('Savings', 'Savings'), ('Current', 'Current')],
        default='Savings'
    )
    branch_code = models.CharField(max_length=20, blank=True, null=True, help_text="Auto-filled when bank is selected")
    address = models.CharField(max_length=255, blank=True, null=True)
    city = models.CharField(max_length=100, blank=True, null=True)
    province = models.CharField(
        max_length=3,
        choices=PROVINCE_CHOICES,
        blank=True,
        null=True,
        help_text="Select the province where the scheme is located"
    )
    village = models.CharField(max_length=100, blank=True, null=True)
    country = models.CharField(max_length=100, blank=True, null=True)
    postal_code = models.CharField(max_length=20, blank=True, null=True)
    allow_auto_policy_number = models.BooleanField(default=False)
    bypass_otp = models.BooleanField(
        default=False,
        help_text="If enabled, the OTP verification step is skipped for applications under this scheme."
    )
    allow_direct_retail_pricing = models.BooleanField(
        default=True,
        help_text="If enabled (default), Scheme / Parlour Managers' retail selling prices at or above Wholesale Cost are automatically approved and applied immediately with audit logging. Below-wholesale prices show a warning and must be amended before saving.",
    )
    allow_eft = models.BooleanField(
        default=True,
        verbose_name="Allow EFT Payments",
        help_text="Allow EFT (Bank Transfer) as a payment option during policy capture for this scheme.",
    )
    allow_easypay = models.BooleanField(
        default=True,
        verbose_name="Allow EasyPay Payments",
        help_text="Allow EasyPay retail payments as a payment option during policy capture for this scheme.",
    )
    allow_debit_order = models.BooleanField(
        default=True,
        verbose_name="Allow Debit Order Payments",
        help_text="Allow Debit Order as a payment option during policy capture for this scheme.",
    )
    allow_payfast = models.BooleanField(
        default=True,
        verbose_name="Allow PayFast Recurring Card",
        help_text="Allow PayFast Recurring Card as a payment option during policy capture for this scheme.",
    )
    billing_paid_by_branch = models.BooleanField(
        default=False,
        verbose_name="Branch Pays System Fee",
        help_text="If enabled, this scheme is excluded from direct monthly LegacyCore system invoices and payment-due banners because its Branch covers the fee.",
    )
    active = models.BooleanField(default=True)

    def get_allowed_payment_methods(self):
        """Return enabled Policy.payment_method codes for this scheme."""
        mapping = [
            ('EASYPAY', self.allow_easypay),
            ('DEBIT_ORDER', self.allow_debit_order),
            ('EFT', self.allow_eft),
            ('PAYFAST', self.allow_payfast),
        ]
        allowed = [code for code, enabled in mapping if enabled]
        return allowed or ['EFT']

    # EasyPay integration — gated by FEATURE_FLAGS['EASYPAY_INTEGRATION']
    # Each scheme receives a unique biller code from EasyPay.
    # When set, easypay_reference is auto-generated on each policy in this scheme.
    easypay_biller_code = models.CharField(
        max_length=20,
        blank=True,
        null=True,
        help_text="EasyPay biller code assigned to this scheme (leave blank if not using EasyPay)",
    )

    @property
    def owner_full_name(self) -> str:
        return f"{self.owner_first_name} {self.owner_last_name}".strip()

    def save(self, *args, **kwargs):
        for attr in ('owner_first_name', 'owner_last_name'):
            raw = (getattr(self, attr, '') or '').strip()
            if raw and (raw.isupper() or raw.islower()):
                raw = ' '.join(part.capitalize() for part in raw.split())
            setattr(self, attr, raw)
        # Update branch_code when bank is set
        if self.bank:
            self.branch_code = self.bank.branch_code
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} ({self.branch.name})"


class SchemeSubBranch(models.Model):
    """Physical office / parlour sub-branch belonging to a Scheme (for policy capture & reporting)."""

    scheme = models.ForeignKey(
        Scheme,
        on_delete=models.CASCADE,
        related_name='sub_branches',
    )
    name = models.CharField(max_length=120)
    code = models.CharField(max_length=30, blank=True, default='')
    city = models.CharField(max_length=100, blank=True, default='')
    phone = models.CharField(max_length=25, blank=True, default='')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['scheme__name', 'name']
        unique_together = [('scheme', 'name')]

    def __str__(self):
        return self.name


class Plan(models.Model):
    CATALOG_SCOPE_CHOICES = [
        ('branch', 'Branch-Specific (Own Branch Only)'),
        ('global', 'Global (All Branches)'),
    ]

    name = models.CharField(max_length=100)
    plan_type_group = models.CharField(
        max_length=120,
        blank=True,
        default='',
        db_index=True,
        verbose_name='Plan Type Group',
        help_text='Optional product group (e.g. CLIENTELE SINGLE MEMBERS, CLIENTELE FAMILY, CLIENTELE MEMBER + 6).',
    )
    is_wholesale = models.BooleanField(default=False)
    is_master_template = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name='Central Master Plan',
        help_text='Mark this plan as a central master template so its rules & tiers can be pulled into schemes using its Plan Code.',
    )
    catalog_scope = models.CharField(
        max_length=20,
        choices=CATALOG_SCOPE_CHOICES,
        default='branch',
        db_index=True,
        verbose_name='Catalog Visibility Scope',
        help_text='Branch-Specific master plans are isolated to their own branch; Global master plans are shared across all branches.',
    )
    master_branch = models.ForeignKey(
        Branch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='master_plans',
        verbose_name='Master Branch',
        help_text='Owning branch for branch-specific master plans (auto-filled from Scheme branch if left blank).',
    )
    template_code = models.CharField(
        max_length=50,
        blank=True,
        db_index=True,
        verbose_name='Plan Code',
        help_text='Standardized plan code (e.g. CNTFAM1864R10K) used to pull central plan rules, clone into schemes, and match imports.',
    )
    master_plan = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='derived_plans',
        help_text='Central master plan this scheme plan was pulled from.',
    )
    description = models.TextField(blank=True)
    POLICY_TYPE_CHOICES = [
        ('cash', 'Cash Based'),
        ('service', 'Service Based'),
    ]
    policy_type = models.CharField(max_length=20, choices=POLICY_TYPE_CHOICES, default='cash')
    premium = models.DecimalField(max_digits=10, decimal_places=2)
    underwriter = models.CharField(max_length=100, blank=True, default='')
    scheme = models.ForeignKey(Scheme, on_delete=models.CASCADE, related_name="plans")
    min_age = models.PositiveIntegerField(default=0)
    max_age = models.PositiveIntegerField(default=100)

    # Policy Details
    main_cover = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    main_premium = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    main_uw_cover = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    main_uw_premium = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name='Net Risk Rate (Insurer Cost)',
        help_text='Confidential net risk rate paid to the insurer/underwriter. Visible to Executive & Finance only.',
    )
    binder_rate = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name='Binder / Branch Buy Rate',
        help_text='Rate charged to the Branch (Net Risk Rate + Executive Spread). Visible to Executive & Branch Owner only.',
    )
    wholesale_rate = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name='Wholesale Rate (Scheme Cost)',
        help_text='Rate the Scheme / Parlour pays the Branch (Binder Rate + Branch Markup).',
    )
    main_age_from = models.PositiveIntegerField(default=0)
    main_age_to = models.PositiveIntegerField(default=100)
    waiting_period = models.PositiveIntegerField(default=6)
    lapse_period = models.PositiveIntegerField(default=2)
    
    # Member Allowances & Eligibility Rules
    max_members = models.PositiveIntegerField(
        default=0,
        help_text='Maximum total insured lives allowed on the policy (0 = derive from allowances).',
    )
    dependent_min_age = models.PositiveIntegerField(default=0)
    dependent_max_age = models.PositiveIntegerField(default=99)
    spouses_allowed = models.PositiveIntegerField(default=0)
    children_allowed = models.PositiveIntegerField(default=0)
    extended_allowed = models.PositiveIntegerField(default=0)
    spouse_counts_as_extended = models.BooleanField(
        default=False,
        help_text='If enabled (e.g. Member + 6/9/13/15 plans), a spouse counts toward the combined spouse + extended allowance.',
    )
    total_extended_and_spouse_allowed = models.PositiveIntegerField(
        default=0,
        help_text='Combined cap for Spouse + Extended members when Spouse counts toward the extended pool.',
    )

    # Fee Distribution
    joining_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    admin_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    cash_payout = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    agent_commission = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    office_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    scheme_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    manager_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    loyalty_programme = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    other_fees = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    service_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    penalty_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    
    # Terms & Conditions
    terms_text = models.TextField(blank=True, null=True, help_text="Terms and conditions text if no PDF is available")
    terms_pdf = models.FileField(upload_to='plan_terms/', blank=True, null=True, help_text="PDF document containing terms and conditions")

    # Other Settings
    is_active = models.BooleanField(default=True)
    is_diy_visible = models.BooleanField(default=True, help_text="Whether this plan is visible in the DIY application flow")

    modified = models.DateField(auto_now=True)

    @property
    def effective_net_risk_rate(self):
        return Decimal(self.main_uw_premium or 0)

    @property
    def effective_binder_rate(self):
        binder = Decimal(self.binder_rate or 0)
        return binder if binder > 0 else self.effective_net_risk_rate

    @property
    def effective_wholesale_rate(self):
        explicit = Decimal(self.wholesale_rate or 0)
        if explicit > 0:
            return explicit
        fee_sum = (
            self.effective_binder_rate
            + Decimal(self.admin_fee or 0)
            + Decimal(self.scheme_fee or 0)
            + Decimal(self.office_fee or 0)
            + Decimal(self.manager_fee or 0)
            + Decimal(self.cash_payout or 0)
            + Decimal(self.loyalty_programme or 0)
            + Decimal(self.service_fee or 0)
            + Decimal(self.other_fees or 0)
        )
        if fee_sum == 0 and getattr(self, 'is_wholesale', False):
            return self.effective_retail_rate
        return fee_sum

    @property
    def effective_retail_rate(self):
        return Decimal(self.premium or self.main_premium or 0)

    @property
    def executive_spread(self):
        """Executive / Broker spread = Binder Rate - Net Risk Rate."""
        return self.effective_binder_rate - self.effective_net_risk_rate

    @property
    def branch_markup(self):
        """Branch profit markup = Wholesale Rate - Binder Rate."""
        return self.effective_wholesale_rate - self.effective_binder_rate

    @property
    def scheme_markup(self):
        """Scheme / Parlour profit markup = Retail Rate - Wholesale Rate."""
        return self.effective_retail_rate - self.effective_wholesale_rate

    def save(self, *args, **kwargs):
        if self.template_code is not None:
            self.template_code = self.template_code.strip().upper()
        if self.catalog_scope == 'global':
            self.master_branch = None
        elif not self.master_branch_id and self.scheme_id:
            self.master_branch_id = self.scheme.branch_id
        super().save(*args, **kwargs)

    @property
    def effective_branch(self):
        if self.master_branch_id:
            return self.master_branch
        if self.scheme_id:
            return self.scheme.branch
        return None

    @property
    def insurer_plan_name(self):
        """Original Master Plan name reported to the insurer when linked to a central master plan."""
        if self.master_plan_id:
            return self.master_plan.name or self.name or ''
        return self.name or ''

    @property
    def insurer_plan_code(self):
        """Original Master Product Code reported to the insurer when linked."""
        if self.master_plan_id:
            return self.master_plan.template_code or self.template_code or ''
        return self.template_code or ''

    @property
    def insurer_underwriter(self):
        """Underwriter reported to the insurer (Master Plan fallback)."""
        if self.master_plan_id:
            return self.master_plan.underwriter or self.underwriter or ''
        return self.underwriter or ''

    @property
    def display_underwriter(self):
        """Human-friendly underwriter label for UI filters (falls back from master/code/name)."""
        uw = (self.insurer_underwriter or '').strip()
        if uw:
            return uw
        code = (self.template_code or '').upper()
        name = (self.name or '').upper()
        if code.startswith('RMA') or 'RMA' in name or 'RAND MUTUAL' in name:
            return 'Rand Mutual Assurance'
        if code.startswith('CNT') or 'CLIENTELE' in name or name.startswith('CNT '):
            return 'Clientele'
        if 'OLD MUTUAL' in name or code.startswith('OM'):
            return 'Old Mutual'
        return 'Other'

    @property
    def insurer_uw_cover(self):
        """Full underwriting cover reported to the insurer (even if client cover is lower)."""
        uw = Decimal(self.main_uw_cover or 0)
        if uw > Decimal('0'):
            return uw
        if self.master_plan_id:
            master_uw = Decimal(self.master_plan.main_uw_cover or self.master_plan.main_cover or 0)
            if master_uw > Decimal('0'):
                return master_uw
        return Decimal(self.main_cover or 0)

    @property
    def is_bespoke_linked(self):
        """True when a scheme plan customizes name, service/cash type, or lesser client cover over its master plan."""
        if not self.master_plan_id:
            return False
        master = self.master_plan
        return bool(
            (self.name or '').strip().lower() != (master.name or '').strip().lower()
            or self.policy_type != master.policy_type
            or Decimal(self.main_cover or 0) != Decimal(self.main_uw_cover or 0)
        )

    def __str__(self):
        return self.name


class PlanTier(models.Model):
    """Tiered pricing structure for plans based on member type and age range"""
    
    USER_TYPE_CHOICES = [
        ('main', 'Main Member'),
        ('spouse', 'Spouse'),
        ('child', 'Child'),
        ('extended', 'Extended Family'),
    ]
    
    plan = models.ForeignKey(Plan, on_delete=models.CASCADE, related_name='plan_tiers')
    user_type = models.CharField(max_length=20, choices=USER_TYPE_CHOICES)
    age_from = models.PositiveIntegerField(default=0)
    age_to = models.PositiveIntegerField(default=100)
    cover_amount = models.DecimalField(max_digits=10, decimal_places=2)
    premium_amount = models.DecimalField(max_digits=10, decimal_places=2)
    uw_cover = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text='Underwriter cover amount')
    uw_premium = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text='Underwriter premium')
    tier_admin_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text='Admin fee for this tier')
    description = models.CharField(max_length=255, blank=True, null=True)
    
    class Meta:
        verbose_name = 'Plan Tier'
        verbose_name_plural = 'Plan Tiers'
        ordering = ['plan', 'user_type', 'age_from']
        unique_together = [('plan', 'user_type', 'age_from', 'age_to')]
    
    def __str__(self):
        return f"{self.plan.name} - {self.get_user_type_display()} ({self.age_from}-{self.age_to})"


class RetailMarkupRequest(models.Model):
    """
    Lightweight retail selling-price / markup change request submitted by a
    Scheme / Parlour Manager and approved by their Branch Owner or Executive.

    Exposes ONLY Wholesale Cost and Retail Selling Price to the parlour —
    never Plan Creator, Binder Rate, or Net Risk Rate.
    """
    STATUS_CHOICES = [
        ('pending', 'Pending Approval'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    ]

    plan = models.ForeignKey(
        Plan,
        on_delete=models.CASCADE,
        related_name='retail_markup_requests',
    )
    scheme = models.ForeignKey(
        Scheme,
        on_delete=models.CASCADE,
        related_name='retail_markup_requests',
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='retail_markup_requests',
    )
    current_wholesale_rate = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        help_text='Wholesale cost snapshot at request submission.',
    )
    current_retail_rate = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        help_text='Current retail selling price snapshot at request submission.',
    )
    requested_retail_rate = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text='Proposed new client-facing retail selling price.',
    )
    requested_markup = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        help_text='Proposed scheme markup (Requested Retail Rate minus Wholesale Cost).',
    )
    reason = models.TextField(blank=True, default='')
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='pending',
        db_index=True,
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reviewed_retail_markup_requests',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_notes = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']
        verbose_name = 'Retail Markup Request'
        verbose_name_plural = 'Retail Markup Requests'

    def clean(self):
        super().clean()
        wholesale = (
            Decimal(self.current_wholesale_rate)
            if self.current_wholesale_rate is not None
            else (self.plan.effective_wholesale_rate if self.plan_id else Decimal('0.00'))
        )
        if self.requested_retail_rate is not None and Decimal(self.requested_retail_rate) < wholesale:
            raise ValidationError({
                'requested_retail_rate': (
                    f'Requested retail price (R{self.requested_retail_rate:.2f}) cannot be lower '
                    f'than your wholesale cost (R{wholesale:.2f}).'
                )
            })

    def save(self, *args, **kwargs):
        if self.plan_id and not self.scheme_id:
            self.scheme_id = self.plan.scheme_id
        if self.requested_retail_rate is not None:
            self.requested_markup = (
                Decimal(self.requested_retail_rate) - Decimal(self.current_wholesale_rate or 0)
            ).quantize(Decimal('0.01'))
        super().save(*args, **kwargs)

    @property
    def requested_margin_pct(self):
        retail = Decimal(self.requested_retail_rate or 0)
        if retail <= 0:
            return Decimal('0.00')
        return ((Decimal(self.requested_markup or 0) / retail) * Decimal('100')).quantize(Decimal('0.01'))

    @transaction.atomic
    def approve(self, user, notes='', request=None):
        if self.status != 'pending':
            raise ValueError('Only pending retail markup requests can be approved.')

        live_wholesale = self.plan.effective_wholesale_rate
        if Decimal(self.requested_retail_rate) < live_wholesale:
            raise ValidationError(
                f'Cannot approve: requested retail rate (R{self.requested_retail_rate:.2f}) '
                f'is below the current wholesale rate (R{live_wholesale:.2f}).'
            )

        old_premium = self.plan.premium
        old_main_premium = self.plan.main_premium

        self.plan.premium = self.requested_retail_rate
        self.plan.main_premium = self.requested_retail_rate
        self.plan.save(update_fields=['premium', 'main_premium', 'modified'])

        self.status = 'approved'
        self.reviewed_by = user
        self.reviewed_at = timezone.now()
        self.review_notes = (notes or '').strip()
        self.save(update_fields=['status', 'reviewed_by', 'reviewed_at', 'review_notes', 'updated_at'])

        try:
            from audit.models import AuditLog
            AuditLog.log_update(
                self.plan,
                user=user,
                request=request,
                changes={
                    'premium': {'old': str(old_premium), 'new': str(self.plan.premium)},
                    'main_premium': {'old': str(old_main_premium), 'new': str(self.plan.main_premium)},
                    'retail_markup_request_id': self.pk,
                    'review_notes': self.review_notes,
                },
            )
        except Exception:
            pass
        return self

    @transaction.atomic
    def reject(self, user, notes='', request=None):
        if self.status != 'pending':
            raise ValueError('Only pending retail markup requests can be rejected.')

        self.status = 'rejected'
        self.reviewed_by = user
        self.reviewed_at = timezone.now()
        self.review_notes = (notes or '').strip()
        self.save(update_fields=['status', 'reviewed_by', 'reviewed_at', 'review_notes', 'updated_at'])

        try:
            from audit.models import AuditLog
            AuditLog.log_update(
                self,
                user=user,
                request=request,
                changes={
                    'status': {'old': 'pending', 'new': 'rejected'},
                    'review_notes': self.review_notes,
                },
            )
        except Exception:
            pass
        return self

    def __str__(self):
        return (
            f"{self.scheme.name} / {self.plan.name}: "
            f"R{self.current_retail_rate} -> R{self.requested_retail_rate} ({self.get_status_display()})"
        )


# Register onboarding model under the schemes app without changing live routes.
from schemes.onboarding.models import BranchSchemeOnboarding  # noqa: E402,F401

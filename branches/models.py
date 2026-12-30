from datetime import timedelta
from decimal import Decimal
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class Bank(models.Model):
    name = models.CharField(max_length=255)
    branch_code = models.CharField(max_length=10)

    def __str__(self):
        return self.name


class Branch(models.Model):
    name = models.CharField(max_length=255)
    location = models.CharField(max_length=255, blank=True, null=True)  # Location of the branch
    bank = models.ForeignKey('Bank', on_delete=models.CASCADE, related_name='branches')  # Link to Bank
    code = models.CharField(max_length=100, blank=True, null=True)
    phone = models.CharField(max_length=20, blank=True, null=True)
    cell = models.CharField(max_length=20, blank=True, null=True)
    physical_address = models.CharField(max_length=255, blank=True, null=True)
    street = models.CharField(max_length=255, blank=True, null=True)
    town = models.CharField(max_length=100, blank=True, null=True)
    PROVINCE_CHOICES = [
        ('EC', 'Eastern Cape'),
        ('FS', 'Free State'),
        ('GP', 'Gauteng'),
        ('KZN', 'KwaZulu-Natal'),
        ('LP', 'Limpopo'),
        ('MP', 'Mpumalanga'),
        ('NC', 'Northern Cape'),
        ('NW', 'North West'),
        ('WC', 'Western Cape'),
    ]
    province = models.CharField(max_length=100, choices=PROVINCE_CHOICES, blank=True, null=True)
    account_no = models.CharField(max_length=50, blank=True, null=True)
    region = models.CharField(max_length=100, blank=True, null=True)
    postal_code = models.CharField(max_length=10, blank=True, null=True)
    modified_user = models.CharField(max_length=255, blank=True, null=True)
    modified_date = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name


class BranchBookQuote(models.Model):
    """Prospective funeral-book quote created by a Branch Owner / Admin (auto-purged after 90 days unless taken up)."""

    UNDERWRITER_MODE_CHOICES = [
        ('auto_cheapest', 'Cheapest Option (Auto-Compare)'),
        ('specific', 'Specific Underwriter'),
    ]
    WAITING_PERIOD_CHOICES = [
        ('any', 'Any / Cheapest Waiting Period'),
        ('3', '3 Months Waiting Period'),
        ('6', '6 Months Waiting Period'),
    ]
    STATUS_CHOICES = [
        ('quoted', 'Quoted (Active)'),
        ('taken_up', 'Taken Up (Retained)'),
    ]

    branch = models.ForeignKey(Branch, on_delete=models.CASCADE, related_name='book_quotes')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_book_quotes',
    )
    reference_code = models.CharField(max_length=32, unique=True, db_index=True)
    prospect_name = models.CharField(max_length=200)
    notes = models.TextField(blank=True, default='')

    underwriter_mode = models.CharField(
        max_length=20,
        choices=UNDERWRITER_MODE_CHOICES,
        default='auto_cheapest',
    )
    selected_underwriter = models.CharField(max_length=120, blank=True, default='')
    waiting_period_preference = models.CharField(
        max_length=10,
        choices=WAITING_PERIOD_CHOICES,
        default='any',
    )
    markup_pct = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text='Optional extra percentage added on top of standard branch wholesale rates.',
    )

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='quoted', db_index=True)
    taken_up_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField(db_index=True)

    # Cached summary metrics
    total_policies = models.PositiveIntegerField(default=0)
    total_lives = models.PositiveIntegerField(default=0)
    quoted_policies = models.PositiveIntegerField(default=0)
    unquoted_policies = models.PositiveIntegerField(default=0)
    total_monthly_binder = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    total_monthly_wholesale = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    total_monthly_branch_margin = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    comparison_summary_json = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        now = timezone.now()
        if not self.reference_code:
            self.reference_code = f"QT-{now.strftime('%Y%m%d')}-{uuid.uuid4().hex[:4].upper()}"
        if not self.expires_at:
            self.expires_at = now + timedelta(days=90)
        super().save(*args, **kwargs)

    @property
    def is_expired(self) -> bool:
        return self.status != 'taken_up' and self.expires_at <= timezone.now()

    @property
    def days_until_expiry(self) -> int:
        if self.status == 'taken_up':
            return 0
        delta = self.expires_at - timezone.now()
        return max(0, delta.days)

    def __str__(self):
        return f"{self.reference_code} — {self.prospect_name} ({self.branch.name})"


class BranchBookQuoteRow(models.Model):
    """Per-policy quote evaluation row (raw SA ID numbers are never stored — masked only)."""

    STATUS_CHOICES = [
        ('quoted', 'Quoted'),
        ('warning', 'Quoted with Note'),
        ('unquoted', 'Unable to Quote'),
    ]

    quote = models.ForeignKey(BranchBookQuote, on_delete=models.CASCADE, related_name='rows')
    row_order = models.PositiveIntegerField(default=0)
    policy_ref = models.CharField(max_length=80)
    main_member_name = models.CharField(max_length=200, blank=True, default='')
    main_id_masked = models.CharField(max_length=32, blank=True, default='')
    main_dob = models.DateField(null=True, blank=True)
    main_age = models.IntegerField(null=True, blank=True)
    requested_cover = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))

    spouse_count = models.PositiveSmallIntegerField(default=0)
    children_count = models.PositiveSmallIntegerField(default=0)
    extended_count = models.PositiveSmallIntegerField(default=0)
    extended_members_json = models.JSONField(default=list, blank=True)

    matched_plan = models.ForeignKey(
        'schemes.Plan',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    matched_underwriter = models.CharField(max_length=120, blank=True, default='')
    matched_plan_code = models.CharField(max_length=80, blank=True, default='')
    matched_plan_name = models.CharField(max_length=160, blank=True, default='')
    matched_waiting_period = models.PositiveSmallIntegerField(null=True, blank=True)
    matched_cover = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))

    base_binder_rate = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    base_wholesale_rate = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    extended_binder_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    extended_wholesale_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    total_binder_rate = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    total_wholesale_rate = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    branch_margin = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='quoted')
    notes = models.TextField(blank=True, default='')
    alternatives_json = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ['row_order', 'id']

    @property
    def total_lives(self) -> int:
        return 1 + int(self.spouse_count or 0) + int(self.children_count or 0) + int(self.extended_count or 0)

    def __str__(self):
        return f"{self.quote.reference_code} / {self.policy_ref}"

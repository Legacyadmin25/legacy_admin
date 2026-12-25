from django.db import models
from django.utils import timezone


class WhatsAppOptInLog(models.Model):
    """Tracks explicit transactional WhatsApp opt-in / opt-out consent per policyholder."""

    SOURCE_CHOICES = [
        ('otp_application', 'OTP Policy Application'),
        ('admin_import', 'Admin / Bulk Import'),
        ('web_portal', 'Web Portal / Self-Service'),
        ('manual_staff', 'Manual Staff Capture'),
        ('webhook_opt_out', 'WhatsApp Inbound STOP'),
    ]

    member = models.ForeignKey(
        'members.Member',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='whatsapp_opt_ins',
        help_text='Linked policyholder / client record.',
    )
    scheme = models.ForeignKey(
        'schemes.Scheme',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='whatsapp_opt_ins',
        help_text='Funeral scheme / parlour on whose behalf consent was recorded.',
    )
    scheme_name = models.CharField(
        max_length=255,
        blank=True,
        default='',
        help_text='Snapshot of the scheme / parlour name for audit traceability.',
    )
    phone_e164 = models.CharField(
        max_length=20,
        db_index=True,
        help_text='Digits-only E.164 phone number (e.g. 27821234567).',
    )
    opted_in_at = models.DateTimeField(default=timezone.now)
    source = models.CharField(
        max_length=32,
        choices=SOURCE_CHOICES,
        default='otp_application',
    )
    otp_verified = models.BooleanField(default=False)
    opted_out = models.BooleanField(default=False, db_index=True)
    opted_out_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'WhatsApp Opt-In Log'
        verbose_name_plural = 'WhatsApp Opt-In Logs'
        ordering = ['-updated_at', '-id']
        indexes = [
            models.Index(fields=['phone_e164', 'opted_out']),
            models.Index(fields=['member', 'opted_out']),
        ]

    def __str__(self):
        state = 'OPTED OUT' if self.opted_out else ('VERIFIED' if self.otp_verified else 'OPTED IN')
        return f'{self.phone_e164} [{state}] ({self.scheme_name or "LegacyCore"})'

    def mark_opted_out(self, save=True):
        self.opted_out = True
        self.opted_out_at = timezone.now()
        if save:
            self.save(update_fields=['opted_out', 'opted_out_at', 'updated_at'])


class WhatsAppMessageLog(models.Model):
    """Audit and delivery-status log for every Meta WhatsApp Cloud API message."""

    CATEGORY_CHOICES = [
        ('authentication', 'Authentication'),
        ('utility', 'Utility'),
    ]

    STATUS_CHOICES = [
        ('queued', 'Queued'),
        ('sent', 'Sent'),
        ('delivered', 'Delivered'),
        ('read', 'Read'),
        ('failed', 'Failed'),
        ('skipped_opt_out', 'Skipped (Opted Out)'),
    ]

    wamid = models.CharField(
        max_length=191,
        blank=True,
        default='',
        db_index=True,
        help_text='Meta WhatsApp Message ID returned by Graph API.',
    )
    policy = models.ForeignKey(
        'members.Policy',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='whatsapp_messages',
    )
    scheme = models.ForeignKey(
        'schemes.Scheme',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='whatsapp_messages',
    )
    branch = models.ForeignKey(
        'branches.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='whatsapp_messages',
    )
    client_phone = models.CharField(
        max_length=20,
        db_index=True,
        help_text='Recipient phone in digits-only E.164 format (e.g. 27821234567).',
    )
    scheme_name = models.CharField(max_length=255, blank=True, default='')
    template_name = models.CharField(max_length=128, db_index=True)
    category = models.CharField(
        max_length=20,
        choices=CATEGORY_CHOICES,
        default='utility',
        db_index=True,
    )
    billing_cycle = models.CharField(
        max_length=7,
        blank=True,
        default='',
        db_index=True,
        help_text='Optional YYYY-MM cycle key used to deduplicate scheduled reminders.',
    )
    status = models.CharField(
        max_length=24,
        choices=STATUS_CHOICES,
        default='queued',
        db_index=True,
    )
    error_code = models.CharField(max_length=64, blank=True, default='')
    error_message = models.TextField(blank=True, default='')
    payload_json = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'WhatsApp Message Log'
        verbose_name_plural = 'WhatsApp Message Logs'
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['policy', 'template_name', 'billing_cycle']),
            models.Index(fields=['status', 'created_at']),
            models.Index(fields=['branch', 'created_at']),
            models.Index(fields=['scheme', 'created_at']),
        ]

    def save(self, *args, **kwargs):
        if not self.scheme_id and self.policy_id:
            try:
                if self.policy.scheme_id:
                    self.scheme_id = self.policy.scheme_id
            except Exception:
                pass
        if self.scheme_id:
            try:
                if not self.branch_id and self.scheme.branch_id:
                    self.branch_id = self.scheme.branch_id
                if not self.scheme_name and self.scheme.name:
                    self.scheme_name = self.scheme.name
            except Exception:
                pass
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.template_name} -> {self.client_phone} [{self.status}]'

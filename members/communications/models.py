from django.conf import settings
from django.db import models
from django.utils import timezone


class SMSLog(models.Model):
    policy = models.ForeignKey(
        'members.Policy', null=True, blank=True, on_delete=models.SET_NULL, related_name='sms_logs'
    )
    scheme = models.ForeignKey(
        'schemes.Scheme', null=True, blank=True, on_delete=models.SET_NULL, related_name='sms_logs'
    )
    branch = models.ForeignKey(
        'branches.Branch', null=True, blank=True, on_delete=models.SET_NULL, related_name='sms_logs'
    )
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='sent_sms_logs'
    )
    phone_number = models.CharField(max_length=20)
    message      = models.TextField()
    status       = models.CharField(max_length=20)       # e.g. "SENT", "TEST", or "FAILED"
    detail       = models.TextField(blank=True)           # provider response or error detail
    sent_at      = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-sent_at']
        indexes = [
            models.Index(fields=['branch', 'sent_at']),
            models.Index(fields=['scheme', 'sent_at']),
            models.Index(fields=['status', 'sent_at']),
        ]

    def save(self, *args, **kwargs):
        if not self.scheme_id and self.policy_id:
            try:
                if self.policy.scheme_id:
                    self.scheme_id = self.policy.scheme_id
            except Exception:
                pass
        if not self.branch_id and self.scheme_id:
            try:
                if self.scheme.branch_id:
                    self.branch_id = self.scheme.branch_id
            except Exception:
                pass
        if not self.branch_id and self.sent_by_id:
            try:
                if getattr(self.sent_by, 'branch_id', None):
                    self.branch_id = self.sent_by.branch_id
            except Exception:
                pass
        if not self.scheme_id and self.sent_by_id:
            try:
                assigned = self.sent_by.assigned_schemes.all()
                if assigned.count() == 1:
                    only_scheme = assigned.first()
                    self.scheme_id = only_scheme.pk
                    if not self.branch_id and only_scheme.branch_id:
                        self.branch_id = only_scheme.branch_id
            except Exception:
                pass
        super().save(*args, **kwargs)

    def __str__(self):
        return f"SMS to {self.phone_number} at {self.sent_at:%Y-%m-%d %H:%M}"


class EmailLog(models.Model):
    policy = models.ForeignKey(
        'members.Policy', null=True, blank=True, on_delete=models.SET_NULL, related_name='email_logs'
    )
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='sent_email_logs'
    )
    to           = models.EmailField()
    subject      = models.CharField(max_length=255)
    body         = models.TextField()
    status       = models.CharField(max_length=20)       # e.g. "SENT" or "FAILED"
    error        = models.TextField(blank=True)           # any exception message
    sent_at      = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-sent_at']

    def __str__(self):
        return f"Email to {self.to} at {self.sent_at:%Y-%m-%d %H:%M}"


class WhatsAppLog(models.Model):
    policy = models.ForeignKey(
        'members.Policy', null=True, blank=True, on_delete=models.SET_NULL, related_name='whatsapp_logs'
    )
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='sent_whatsapp_logs'
    )
    phone_number = models.CharField(max_length=20)
    message      = models.TextField()
    status       = models.CharField(max_length=20)       # e.g. "SENT" or "FAILED"
    error        = models.TextField(blank=True)
    sent_at      = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-sent_at']

    def __str__(self):
        return f"WhatsApp to {self.phone_number} at {self.sent_at:%Y-%m-%d %H:%M}"

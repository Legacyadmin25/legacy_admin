from django.conf import settings
from django.db import models
from django.utils import timezone


class SMSLog(models.Model):
    policy = models.ForeignKey(
        'members.Policy', null=True, blank=True, on_delete=models.SET_NULL, related_name='sms_logs'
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

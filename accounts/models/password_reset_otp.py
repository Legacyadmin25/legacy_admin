"""One-time SMS password reset tokens stored securely as hashed values."""

from datetime import timedelta
import secrets

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.db import models
from django.utils import timezone


class PasswordResetOTP(models.Model):
    """Short-lived, attempt-limited 6-digit SMS OTP for password resets."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='password_reset_otps',
    )
    phone_number = models.CharField(max_length=25)
    code_hash = models.CharField(max_length=128)
    attempts = models.PositiveSmallIntegerField(default=0)
    max_attempts = models.PositiveSmallIntegerField(default=5)
    is_used = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    request_ip = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'is_used', '-created_at']),
        ]

    def __str__(self):
        return f"PasswordResetOTP(user={self.user_id}, used={self.is_used})"

    def is_expired(self) -> bool:
        """Return True once the OTP has passed its expiry timestamp."""
        return timezone.now() >= self.expires_at

    def is_locked(self) -> bool:
        """Return True if too many failed verification attempts occurred."""
        return self.attempts >= self.max_attempts

    def verify_code(self, raw_code: str) -> bool:
        """
        Verify a submitted 6-digit OTP against the stored hash.
        Increments the attempt counter on mismatch.
        """
        if self.is_used or self.is_expired() or self.is_locked():
            return False

        candidate = (raw_code or '').strip()
        if check_password(candidate, self.code_hash):
            return True

        self.attempts += 1
        self.save(update_fields=['attempts'])
        return False

    @classmethod
    def create_for_user(cls, user, phone_number: str, request_ip=None, ttl_minutes: int = 10):
        """
        Invalidate previous unused OTPs for this user and create a fresh hashed 6-digit OTP.
        Returns (otp_obj, raw_code).
        """
        cls.objects.filter(user=user, is_used=False).update(is_used=True)
        raw_code = f"{secrets.randbelow(1000000):06d}"
        otp_obj = cls.objects.create(
            user=user,
            phone_number=phone_number,
            code_hash=make_password(raw_code),
            expires_at=timezone.now() + timedelta(minutes=ttl_minutes),
            request_ip=request_ip,
        )
        return otp_obj, raw_code

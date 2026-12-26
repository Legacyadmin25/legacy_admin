"""
POPIA-compliant PDF password protection helpers for outgoing client policy documents.

Outgoing policy PDFs sent via Email or WhatsApp are encrypted with AES-256 using
the Main Member's SA ID number (falling back to Passport number, then DOB YYYYMMDD).
Never include the resolved password itself in any email or WhatsApp message text —
only display `POPIA_PASSWORD_NOTICE`.
"""

from __future__ import annotations

import io
import logging
from datetime import date, datetime
from pathlib import Path
from typing import BinaryIO, Optional, Tuple, Union

logger = logging.getLogger(__name__)

POPIA_PASSWORD_NOTICE = (
    'For your security, enter your SA ID or Passport number to open the attached policy document.'
)


def read_pdf_source_bytes(
    pdf_source: Union[str, Path, bytes, BinaryIO]
) -> Tuple[bytes, str]:
    """Read raw PDF bytes from bytes, filesystem path, or binary stream."""
    if isinstance(pdf_source, (str, Path)):
        path = Path(pdf_source)
        return path.read_bytes(), path.name
    if isinstance(pdf_source, bytes):
        return pdf_source, ''
    if hasattr(pdf_source, 'read'):
        if hasattr(pdf_source, 'seek'):
            try:
                pdf_source.seek(0)
            except Exception:
                pass
        data = pdf_source.read()
        if isinstance(data, str):
            data = data.encode('latin-1')
        return bytes(data), ''
    raise TypeError('pdf_source must be a file path, bytes, or binary stream.')


def resolve_policy_pdf_password(
    policy=None,
    *,
    member=None,
    id_number: str = '',
    passport_number: str = '',
    date_of_birth: Optional[Union[date, datetime]] = None,
) -> str:
    """
    Resolve the member PDF open password in priority order:
      1. SA ID number (whitespace removed)
      2. Passport number (trimmed)
      3. Date of birth (YYYYMMDD)
      4. Empty string if none available
    """
    resolved_member = member or (getattr(policy, 'member', None) if policy is not None else None)

    raw_id = id_number or (getattr(resolved_member, 'id_number', '') if resolved_member else '')
    clean_id = ''.join(str(raw_id or '').split())
    if clean_id:
        return clean_id

    raw_passport = passport_number or (getattr(resolved_member, 'passport_number', '') if resolved_member else '')
    clean_passport = str(raw_passport or '').strip()
    if clean_passport:
        return clean_passport

    dob = date_of_birth or (getattr(resolved_member, 'date_of_birth', None) if resolved_member else None)
    if isinstance(dob, (date, datetime)):
        return dob.strftime('%Y%m%d')

    return ''


def encrypt_pdf_bytes(pdf_bytes: bytes, password: str) -> Tuple[bytes, bool]:
    """
    Encrypt PDF bytes using AES-256 (falling back to RC4-128 if needed).
    Returns `(output_bytes, is_encrypted)`. Falls back safely to `(pdf_bytes, False)`
    if `pypdf` is missing or the input is not a valid parseable PDF.
    """
    clean_password = str(password or '').strip()
    if not pdf_bytes or not clean_password:
        return pdf_bytes, False

    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError:
        logger.warning('pypdf is not installed; outgoing policy PDF could not be encrypted.')
        return pdf_bytes, False

    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        if reader.is_encrypted:
            return pdf_bytes, True

        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)

        try:
            writer.encrypt(user_password=clean_password, algorithm='AES-256')
        except Exception:
            writer.encrypt(user_password=clean_password, algorithm='RC4-128')

        out_buf = io.BytesIO()
        writer.write(out_buf)
        return out_buf.getvalue(), True
    except Exception as exc:
        logger.warning('Could not encrypt outgoing policy PDF bytes: %s', exc)
        return pdf_bytes, False


def protect_policy_pdf_bytes(
    pdf_bytes: bytes,
    policy=None,
    *,
    member=None,
    id_number: str = '',
    passport_number: str = '',
    date_of_birth: Optional[Union[date, datetime]] = None,
) -> Tuple[bytes, bool]:
    """Resolve the policy member password and encrypt the supplied PDF bytes."""
    password = resolve_policy_pdf_password(
        policy=policy,
        member=member,
        id_number=id_number,
        passport_number=passport_number,
        date_of_birth=date_of_birth,
    )
    if not password:
        return pdf_bytes, False
    return encrypt_pdf_bytes(pdf_bytes, password)

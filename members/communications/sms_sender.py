import logging
import base64
import os
import re
import requests
from django.conf import settings
from requests.auth import HTTPBasicAuth
from members.communications.models import SMSLog  # direct import

logger = logging.getLogger(__name__)

# Settings
BULKSMS_API_URL = 'https://api.bulksms.com/v1'


def normalize_phone_number(phone_number: str) -> str:
    """Normalize SA mobile numbers to +27 format for SMS delivery."""
    if not phone_number:
        return phone_number

    normalized = re.sub(r'\s+', '', str(phone_number))
    if normalized.startswith('+27'):
        return normalized
    if normalized.startswith('27'):
        return f'+{normalized}'
    if normalized.startswith('0'):
        return f'+27{normalized[1:]}'
    return normalized


def get_bulksms_auth():
    """
    Get BulkSMS authentication method.
    
    Supports two methods:
    1. API Token (recommended for MFA-enabled accounts)
       Format: TOKEN_ID:TOKEN_SECRET
    2. Basic Auth (username/password)
    """
    # BulkSMS API tokens are in the format "token_id:token_secret" and MUST be
    # used as Basic auth credentials, NOT as Bearer tokens.
    api_token = os.getenv('BULKSMS_API_TOKEN')
    if api_token and ':' in api_token:
        token_id, token_secret = api_token.split(':', 1)
        return {
            'auth_type': 'basic',
            'auth': HTTPBasicAuth(token_id, token_secret),
            'headers': {
                'Accept': 'application/json',
                'Content-Type': 'application/json'
            }
        }

    # Fall back to explicit username/password credentials
    username = os.getenv('BULKSMS_USERNAME')
    password = os.getenv('BULKSMS_PASSWORD')
    
    if username and password:
        # Use token ID and secret as basic auth
        return {
            'auth_type': 'basic',
            'auth': HTTPBasicAuth(username, password),
            'headers': {
                'Accept': 'application/json',
                'Content-Type': 'application/json'
            }
        }
    
    return None


def send_bulksms(
    to: str,
    message: str,
    test_mode: bool = False,
    *,
    policy=None,
    scheme=None,
    branch=None,
    sent_by=None,
) -> SMSLog:
    """
    Sends an SMS via BulkSMS API (JSON v1).
    
    Args:
        to: Phone number (e.g., "+27712345678")
        message: SMS message text
        test_mode: If True, logs to console instead of sending (development)
        policy: Optional linked Policy instance
        scheme: Optional linked Scheme instance (inferred from policy if omitted)
        branch: Optional linked Branch instance (inferred from scheme/sent_by if omitted)
        sent_by: Optional User who triggered the SMS
    
    Returns:
        SMSLog instance with status
    """
    
    to = normalize_phone_number(to)

    # Test mode: print to console instead of sending
    if test_mode or os.getenv('OTP_TEST_MODE') == 'True':
        logger.info(f"[TEST MODE] SMS to {to}: {message}")
        sms_log = SMSLog.objects.create(
            policy=policy,
            scheme=scheme,
            branch=branch,
            sent_by=sent_by,
            phone_number=to,
            message=message,
            status="TEST",
            detail=f"Test mode - message would be sent to {to}"
        )
        return sms_log
    
    # Get authentication
    auth_config = get_bulksms_auth()
    if not auth_config:
        logger.error("BulkSMS credentials not configured")
        sms_log = SMSLog.objects.create(
            policy=policy,
            scheme=scheme,
            branch=branch,
            sent_by=sent_by,
            phone_number=to,
            message=message,
            status="FAILED",
            detail="BulkSMS credentials not configured"
        )
        return sms_log
    
    # Prepare request
    url = f"{BULKSMS_API_URL}/messages"
    payload = {
        "to": to,
        "body": message,
        "encoding": "TEXT"
    }
    
    headers = auth_config.get('headers', {})
    headers['Accept'] = 'application/json'
    headers['Content-Type'] = 'application/json'
    
    try:
        # Send SMS using Basic auth (the only auth type we now produce)
        response = requests.post(
            url,
            json=payload,
            auth=auth_config['auth'],
            headers=headers,
            timeout=10
        )
        
        response.raise_for_status()

        # API returns a list of submitted message objects
        result = response.json()
        first = result[0] if isinstance(result, list) and result else {}
        api_status = first.get('status', {}).get('type', 'ACCEPTED')
        status = "SENT"
        detail = f"Message queued: id={first.get('id', '')} status={api_status}"

        logger.info(f"SMS sent to {to}: {detail}")
        
    except requests.exceptions.HTTPError as e:
        if response.status_code == 401:
            logger.error(f"BulkSMS authentication failed: {e}")
            status = "FAILED"
            detail = "Authentication failed - check credentials"
        else:
            logger.error(f"BulkSMS HTTP error {response.status_code}: {e}")
            status = "FAILED"
            detail = f"HTTP {response.status_code}: {response.text}"
    
    except requests.exceptions.Timeout:
        logger.error(f"BulkSMS timeout sending to {to}")
        status = "FAILED"
        detail = "Request timeout"
    
    except requests.exceptions.ConnectionError as e:
        logger.error(f"BulkSMS connection error: {e}")
        status = "FAILED"
        detail = f"Network error: {str(e)}"
    
    except Exception as e:
        logger.exception(f"Unexpected error sending SMS to {to}")
        status = "FAILED"
        detail = str(e)
    
    # Create SMS log record
    sms_log = SMSLog.objects.create(
        policy=policy,
        scheme=scheme,
        branch=branch,
        sent_by=sent_by,
        phone_number=to,
        message=message,
        status=status,
        detail=detail
    )
    return sms_log


def send_bulk_sms(to: str, message: str, **kwargs) -> SMSLog:
    """
    Legacy function name - delegates to send_bulksms()
    Kept for backward compatibility
    """
    return send_bulksms(to, message, **kwargs)


def send_otp_sms(
    to: str,
    otp_code: str,
    scheme_name: str = None,
    plan_name: str = None,
    premium_amount=None,
    policy=None,
    scheme=None,
    branch=None,
    sent_by=None,
) -> SMSLog:
    """
    Send OTP verification SMS confirming a funeral policy/product application.
    Keeps message concise (<= 160 chars) so single-part SMS never truncates the OTP.
    """
    details = []
    if plan_name:
        details.append(str(plan_name).strip())
    if premium_amount not in (None, '', 0, '0', '0.00'):
        try:
            prem_val = float(premium_amount)
            if prem_val > 0:
                details.append(f"R{prem_val:.2f}/pm")
        except (TypeError, ValueError):
            pass

    detail_str = f" ({', '.join(details)})" if details else ""
    scheme_str = f" with {str(scheme_name).strip()}" if scheme_name else ""

    message = (
        f"Confirm you are taking a funeral product{detail_str}{scheme_str}. "
        f"Your OTP is: {otp_code}. Valid 15 min. Do not share."
    )
    if len(message) > 160:
        message = (
            f"Confirm you are taking a funeral product{scheme_str}. "
            f"Your OTP is: {otp_code}. Valid 15 min. Do not share."
        )
    if len(message) > 160:
        message = (
            f"Confirm you are taking a funeral product. "
            f"Your OTP is: {otp_code}. Valid 15 min. Do not share this code."
        )
    return send_bulksms(to, message, policy=policy, scheme=scheme, branch=branch, sent_by=sent_by)


# Backward compatibility - allow old import path
send_sms = send_bulksms


from django.conf import settings


def calculate_luhn(num_str: str) -> str:
    """
    Calculate the single Luhn Mod-10 check digit to append to `num_str`.
    When appended on the right, position 1 (rightmost payload digit) becomes
    position 2 from the right, so odd indices from the right of `num_str` are doubled.
    """
    digits = [int(d) for d in str(num_str).strip() if d.isdigit()]
    total = 0
    for idx, d in enumerate(reversed(digits), start=1):
        if idx % 2 == 1:
            dbl = d * 2
            total += dbl if dbl < 10 else dbl - 9
        else:
            total += d
    return str((10 - (total % 10)) % 10)


def verify_easypay_luhn(full_number: str) -> bool:
    """Return True iff `full_number` is numeric (>= 10 digits) and passes Luhn Mod-10."""
    raw = str(full_number or '').strip()
    if not raw.isdigit() or len(raw) < 10:
        return False
    digits = [int(d) for d in raw]
    total = 0
    for idx, d in enumerate(reversed(digits), start=1):
        if idx % 2 == 0:
            dbl = d * 2
            total += dbl if dbl < 10 else dbl - 9
        else:
            total += d
    return total % 10 == 0


def resolve_easypay_receiver_id(scheme=None) -> str:
    """Resolve the EasyPay receiver / biller code from Scheme -> settings -> default."""
    scheme_biller = (getattr(scheme, 'easypay_biller_code', None) or '').strip() if scheme else ''
    if scheme_biller:
        return scheme_biller
    for attr in ('EASY_PAY_RECEIVER_ID', 'EASYPAY_RECEIVER_ID'):
        val = (getattr(settings, attr, None) or '').strip()
        if val:
            return val
    return '5047'


def generate_easypay_number(account_ref, receiver_id: str = None) -> str:
    """
    Build a valid EasyPay number:
      9 + RECEIVER_ID + zero-padded account_ref (default 12 digits) + Luhn check digit
    """
    receiver = ''.join(ch for ch in (receiver_id or resolve_easypay_receiver_id()).strip() if ch.isdigit()) or '5047'
    acct_len = int(getattr(settings, 'EASY_PAY_ACCOUNT_LENGTH', 12) or 12)
    ref_digits = ''.join(ch for ch in str(account_ref or '0') if ch.isdigit()) or '0'
    acct = ref_digits.zfill(acct_len)
    base = f"9{receiver}{acct}"
    check = calculate_luhn(base)
    return f"{base}{check}"


def generate_easypay_number_for_policy(policy) -> str:
    """Generate a valid EasyPay number scoped to a Policy PK and its Scheme's biller code."""
    scheme = getattr(policy, 'scheme', None)
    receiver = resolve_easypay_receiver_id(scheme)
    return generate_easypay_number(str(policy.pk), receiver_id=receiver)


def ensure_valid_easypay_number(policy, save: bool = True) -> str:
    """
    Return the policy's valid EasyPay number, generating or repairing it if missing,
    failing Luhn Mod-10, or mismatched against the scheme's configured receiver ID.
    """
    if not policy or not getattr(policy, 'pk', None):
        return ''
    expected_receiver = ''.join(
        ch for ch in resolve_easypay_receiver_id(getattr(policy, 'scheme', None)) if ch.isdigit()
    ) or '5047'
    current = (getattr(policy, 'easypay_number', None) or '').strip()
    if verify_easypay_luhn(current) and current.startswith(f"9{expected_receiver}"):
        return current

    new_num = generate_easypay_number(str(policy.pk), receiver_id=expected_receiver)
    policy.easypay_number = new_num
    if save:
        type(policy).objects.filter(pk=policy.pk).update(easypay_number=new_num)
    return new_num


def format_easypay_display(easypay_number: str) -> str:
    """Format an EasyPay number into readable 4-digit groups."""
    raw = (easypay_number or '').strip()
    if not raw:
        return ''
    return ' '.join(raw[i:i + 4] for i in range(0, len(raw), 4))

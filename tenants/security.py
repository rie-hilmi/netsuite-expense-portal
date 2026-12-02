"""
Login security: two-factor authentication (TOTP, RFC 6238 – any authenticator app) and each
account's password rules (Account settings → Security).

* A login has at most one authenticator (`TwoFactor`). Once confirmed, every login (web and API)
  asks for a 6-digit code, or one of 10 single-use recovery codes.
* An account can require two-factor authentication: people without it are sent to set it up
  before they can work in that account (middleware.SecurityMiddleware).
* A login can belong to several accounts: the strictest password rules among them apply.
"""
import base64
import hashlib
import hmac
import re
import secrets
import struct
import time

from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext

STEP = 30          # seconds per code
DIGITS = 6
WINDOW = 1         # also accept the previous and next code (clock drift)
ISSUER = "ClaimBucket"


# --- TOTP -------------------------------------------------------------------------------------
def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _code(secret: str, step: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10 ** DIGITS).zfill(DIGITS)


def code_at(secret: str, when: float | None = None) -> str:
    return _code(secret, int((when or time.time()) // STEP))


def matching_step(secret: str, code: str, after_step: int = 0, when: float | None = None):
    """The step a 6-digit code belongs to (within the window), or None. Steps <= after_step are refused."""
    code = re.sub(r"\s", "", code or "")
    if not re.fullmatch(r"\d{6}", code):
        return None
    now = int((when or time.time()) // STEP)
    for step in range(now - WINDOW, now + WINDOW + 1):
        if step > after_step and hmac.compare_digest(_code(secret, step), code):
            return step
    return None


def otpauth_uri(secret: str, account_label: str) -> str:
    from urllib.parse import quote

    return (f"otpauth://totp/{quote(ISSUER)}:{quote(account_label)}?secret={secret}&issuer={quote(ISSUER)}"
            f"&digits={DIGITS}&period={STEP}")


def qr_svg_data_uri(text: str) -> str:
    import segno

    return segno.make(text, error="m").svg_data_uri(scale=5, border=2)


# --- recovery codes -----------------------------------------------------------------------------
def _hash(code: str) -> str:
    return hashlib.sha256(re.sub(r"[\s-]", "", code).lower().encode()).hexdigest()


def new_recovery_codes(two_factor, count=10) -> list[str]:
    """Replace the recovery codes; returns them in clear (shown once)."""
    codes = [f"{secrets.token_hex(2)}-{secrets.token_hex(2)}" for _ in range(count)]
    two_factor.recovery_codes = [_hash(c) for c in codes]
    two_factor.save(update_fields=["recovery_codes"])
    return codes


# --- verifying a login ---------------------------------------------------------------------------
def has_two_factor(user) -> bool:
    tf = getattr(user, "two_factor", None) if user and user.pk else None
    try:
        return bool(tf and tf.active)
    except Exception:
        return False


def verify(user, code: str) -> bool:
    """A current authenticator code (each works once) or an unused recovery code (then removed)."""
    from .models import TwoFactor

    tf = TwoFactor.objects.filter(user=user, confirmed_at__isnull=False).first()
    if tf is None:
        return False
    step = matching_step(tf.secret, code, after_step=tf.last_step)
    if step is not None:
        TwoFactor.objects.filter(pk=tf.pk).update(last_step=step)
        return True
    hashed = _hash(code or "")
    if code and hashed in tf.recovery_codes:
        tf.recovery_codes = [h for h in tf.recovery_codes if h != hashed]
        tf.save(update_fields=["recovery_codes"])
        return True
    return False


def confirm(two_factor, code: str) -> bool:
    step = matching_step(two_factor.secret, code)
    if step is None:
        return False
    two_factor.confirmed_at = timezone.now()
    two_factor.last_step = step
    two_factor.save(update_fields=["confirmed_at", "last_step"])
    return True


# --- account rules -------------------------------------------------------------------------------
def accounts_of(user):
    from .models import Membership, Tenant

    if not user or not user.pk:
        return Tenant.objects.none()
    ids = Membership.all_tenants.filter(user=user, is_active=True).values("tenant_id")
    return Tenant.objects.filter(pk__in=ids, is_active=True)


def two_factor_required(user) -> bool:
    return accounts_of(user).filter(require_two_factor=True).exists()


def password_rules(user=None, tenants=None):
    """(minimum length, complexity) — the strictest among the user's accounts (or the given ones)."""
    accounts = list(tenants) if tenants is not None else list(accounts_of(user))
    length = max([8] + [a.min_password_length for a in accounts])
    complexity = any(a.password_complexity for a in accounts)
    return length, complexity


def check_password(password: str, user=None, tenants=None):
    """Raise ValidationError with every rule the password breaks (the account rules and Django's)."""
    from django.contrib.auth.password_validation import validate_password

    length, complexity = password_rules(user, tenants)
    errors = []
    if len(password or "") < length:
        errors.append(gettext("The password must have at least %(n)d characters.") % {"n": length})
    if complexity and not (re.search(r"[a-z]", password or "") and re.search(r"[A-Z]", password or "")
                           and re.search(r"\d", password or "")):
        errors.append(gettext("The password must contain an upper-case letter, a lower-case letter and a digit."))
    try:
        validate_password(password, user)
    except ValidationError as exc:
        errors += [m for e in exc.error_list for m in e.messages
                   if e.code != "password_too_short" or not errors]      # our own length rule already says it
    if errors:
        raise ValidationError(list(dict.fromkeys(errors)))

"""
Sign-in lockout: protection against password and code guessing.

* After LOGIN_MAX_FAILURES failed attempts for one e-mail address within LOGIN_LOCKOUT_MINUTES, that address is
  locked for LOGIN_LOCKOUT_MINUTES (counted from the last failure), even with the right password. Failures at the
  two-factor code step count too.
* After LOGIN_IP_MAX_FAILURES failures from one IP address in the same window, that address is locked
  (password spraying across many logins).
* A successful sign-in clears the e-mail's count. The lock applies to any address typed, existing or not, so it
  tells nothing about which logins exist.

Checked in the login backend (web, Django admin and API) and the 2FA code step; every attempt is recorded
(`LoginAttempt`) and shown to the system owner in the admin.
"""
from datetime import timedelta

from django.conf import settings
from django.utils import timezone


def client_ip(request):
    """The caller's IP. Behind NUM_PROXIES proxies, it is that many entries from the right of X-Forwarded-For."""
    if request is None:
        return None
    proxies = getattr(settings, "NUM_PROXIES", 0)
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if proxies and forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if parts:
            return parts[-min(proxies, len(parts))] or None
    return request.META.get("REMOTE_ADDR") or None


def _window():
    return timedelta(minutes=settings.LOGIN_LOCKOUT_MINUTES)


def _failures(**filters):
    from .models import LoginAttempt

    return LoginAttempt.objects.filter(successful=False, locked_out=False,
                                       at__gte=timezone.now() - _window(), **filters)


def locked_minutes(email, ip=None) -> int:
    """Minutes left on a lock for this e-mail or IP (0: not locked)."""
    from .models import LoginAttempt

    email = (email or "").strip().lower()
    now = timezone.now()
    ends = []
    if email:
        last_ok = (LoginAttempt.objects.filter(email=email, successful=True).order_by("-at")
                   .values_list("at", flat=True).first())
        failures = _failures(email=email)
        if last_ok:
            failures = failures.filter(at__gt=last_ok)
        times = list(failures.order_by("-at").values_list("at", flat=True)[:settings.LOGIN_MAX_FAILURES])
        if len(times) >= settings.LOGIN_MAX_FAILURES:
            ends.append(times[0] + _window())
    if ip:
        times = list(_failures(ip=ip).order_by("-at").values_list("at", flat=True)[:settings.LOGIN_IP_MAX_FAILURES])
        if len(times) >= settings.LOGIN_IP_MAX_FAILURES:
            ends.append(times[0] + _window())
    if not ends:
        return 0
    seconds = (max(ends) - now).total_seconds()
    return max(1, int(seconds // 60) + (1 if seconds % 60 else 0)) if seconds > 0 else 0


def record(request, email, successful, stage="password", locked_out=False):
    from .models import LoginAttempt

    agent = (request.META.get("HTTP_USER_AGENT", "") if request is not None else "")[:200]
    LoginAttempt.objects.create(email=(email or "").strip().lower()[:254], ip=client_ip(request),
                                successful=successful, stage=stage, locked_out=locked_out, user_agent=agent)


def message(minutes) -> str:
    from django.utils.translation import ngettext

    return ngettext(
        "Too many failed sign-in attempts. For your security, signing in is blocked for %(n)d minute. "
        "Use 'Forgot your password?' if you need a new one.",
        "Too many failed sign-in attempts. For your security, signing in is blocked for %(n)d minutes. "
        "Use 'Forgot your password?' if you need a new one.", minutes) % {"n": minutes}


def purge():
    """Delete attempts older than LOGIN_ATTEMPT_RETENTION_DAYS (daily job)."""
    from .models import LoginAttempt

    cutoff = timezone.now() - timedelta(days=settings.LOGIN_ATTEMPT_RETENTION_DAYS)
    return LoginAttempt.objects.filter(at__lt=cutoff).delete()[0]

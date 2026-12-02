"""
E-mail delivery problems: bounces and spam complaints.

* The mail provider reports hard bounces and complaints to `/webhooks/email/<provider>/<EMAIL_WEBHOOK_TOKEN>/`
  (Postmark, SendGrid, Mailgun, Amazon SES via SNS). Each address is added to `EmailSuppression`.
* `SuppressingBackend` (the EMAIL_BACKEND) drops suppressed addresses from every message before the real
  backend (EMAIL_DELIVERY_BACKEND) sends it, so the sender's reputation is not damaged by repeated bounces.
* The people concerned are shown: a banner for the person, "bounces" on the Users list, the approver on a
  report, and a list on Account settings where an administrator can clear an address once it is fixed.
"""
import json
import logging
import secrets
from urllib.parse import urlparse

from django.conf import settings
from django.core.mail import get_connection
from django.core.mail.backends.base import BaseEmailBackend
from django.http import HttpResponseForbidden, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

logger = logging.getLogger("tenants.mail")


class SuppressingBackend(BaseEmailBackend):
    def __init__(self, fail_silently=False, **kwargs):
        super().__init__(fail_silently=fail_silently)
        self.inner = get_connection(settings.EMAIL_DELIVERY_BACKEND, fail_silently=fail_silently, **kwargs)

    def open(self):
        return self.inner.open()

    def close(self):
        return self.inner.close()

    def send_messages(self, email_messages):
        from .models import EmailSuppression

        messages = list(email_messages or [])
        everyone = {a for m in messages for a in [*m.to, *m.cc, *m.bcc]}
        blocked = EmailSuppression.blocked(_address(a) for a in everyone)
        keep = []
        for m in messages:
            if blocked:
                m.to = [a for a in m.to if _address(a) not in blocked]
                m.cc = [a for a in m.cc if _address(a) not in blocked]
                m.bcc = [a for a in m.bcc if _address(a) not in blocked]
            if m.to or m.cc or m.bcc:
                keep.append(m)
            else:
                logger.info("E-mail '%s' not sent: every recipient is suppressed (bounced or complained)", m.subject)
        return self.inner.send_messages(keep) if keep else 0


def _address(value: str) -> str:
    from email.utils import parseaddr

    return parseaddr(value or "")[1].strip().lower()


# --- what each provider sends ------------------------------------------------------------------------
def _postmark(body):
    events = body if isinstance(body, list) else [body]
    for e in events:
        kind = e.get("RecordType")
        if kind == "Bounce" and e.get("Type") in ("HardBounce", "BadEmailAddress", "ManuallyDeactivated"):
            yield e.get("Email"), "bounce", e.get("Description") or e.get("Details", "")
        elif kind == "SpamComplaint":
            yield e.get("Email"), "complaint", "Marked as spam"


def _sendgrid(body):
    for e in body if isinstance(body, list) else [body]:
        if e.get("event") == "bounce" and e.get("type", "bounce") == "bounce":
            yield e.get("email"), "bounce", e.get("reason", "")
        elif e.get("event") == "spamreport":
            yield e.get("email"), "complaint", "Marked as spam"


def _mailgun(body):
    data = body.get("event-data", body)
    if data.get("event") == "failed" and data.get("severity") == "permanent":
        status = data.get("delivery-status", {})
        yield data.get("recipient"), "bounce", status.get("description") or status.get("message", "")
    elif data.get("event") == "complained":
        yield data.get("recipient"), "complaint", "Marked as spam"


def _ses(body):
    message = body.get("Message", body)
    if isinstance(message, str):
        message = json.loads(message)
    kind = message.get("notificationType") or message.get("eventType")
    if kind == "Bounce" and message.get("bounce", {}).get("bounceType") == "Permanent":
        for r in message["bounce"].get("bouncedRecipients", []):
            yield r.get("emailAddress"), "bounce", r.get("diagnosticCode", "")
    elif kind == "Complaint":
        for r in message.get("complaint", {}).get("complainedRecipients", []):
            yield r.get("emailAddress"), "complaint", "Marked as spam"


PROVIDERS = {"postmark": _postmark, "sendgrid": _sendgrid, "mailgun": _mailgun, "ses": _ses}


def suppress(email, reason, detail="", provider=""):
    from .models import EmailSuppression

    email = _address(email or "")
    if not email or "@" not in email:
        return None
    obj, _ = EmailSuppression.objects.update_or_create(
        email=email, defaults={"reason": reason, "detail": (detail or "")[:500], "provider": provider})
    return obj


def _confirm_sns(body):
    """Amazon SNS asks to confirm the subscription once: visit SubscribeURL (an amazonaws.com address only)."""
    import requests

    url = body.get("SubscribeURL", "")
    host = urlparse(url).hostname or ""
    if urlparse(url).scheme == "https" and host.startswith("sns.") and host.endswith(".amazonaws.com"):
        requests.get(url, timeout=10)
        return True
    return False


@csrf_exempt
@require_POST
def webhook(request, provider, token):
    expected = settings.EMAIL_WEBHOOK_TOKEN
    if not expected or not secrets.compare_digest(token, expected):
        return HttpResponseForbidden("Unknown token")
    parse = PROVIDERS.get(provider)
    if parse is None:
        return JsonResponse({"error": f"Unknown provider. Use one of: {', '.join(PROVIDERS)}."}, status=404)
    try:
        body = json.loads(request.body[:1_000_000] or b"{}")
        if provider == "ses" and body.get("Type") == "SubscriptionConfirmation":
            return JsonResponse({"confirmed": _confirm_sns(body)})
        added = [suppress(email, reason, detail, provider) for email, reason, detail in parse(body)]
    except (ValueError, AttributeError, TypeError):
        return JsonResponse({"error": "Not a JSON event"}, status=400)
    added = [a for a in added if a]
    if added:
        logger.warning("Suppressed %s address(es) after %s events", len(added), provider)
    return JsonResponse({"suppressed": len(added)})


def bounced_in_account():
    """Suppressed addresses of the active account's members and employees."""
    from expenses.models import Employee

    from .models import EmailSuppression, Membership

    emails = {e.lower() for e in Membership.objects.values_list("user__email", flat=True) if e}
    emails |= {e.lower() for e in Employee.objects.exclude(email="").values_list("email", flat=True)}
    return list(EmailSuppression.objects.filter(email__in=emails).order_by("email"))

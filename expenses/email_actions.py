"""
Approve or reject from the approval e-mail.

Each approver's e-mail carries personal links holding a signed token: the report, the approver,
the account and the approval step it was sent for. The link opens a confirmation page (an e-mail
scanner following links approves nothing); the action happens on the button press, after the usual
checks (services.can_approve). The token stops working after EMAIL_ACTION_DAYS, and as soon as the
report moves on (approved, returned, next step, resubmitted).
"""
from django.conf import settings
from django.core import signing
from django.urls import reverse

SALT = "expenses.email-approval"


class LinkInvalid(Exception):
    pass


def _step_key(report) -> str:
    from .routing import current_step

    step = current_step(report)
    submitted = report.submitted_at.isoformat() if report.submitted_at else ""
    return f"{report.status}:{step.sequence if step else 0}:{submitted}"


def make_token(report, user) -> str:
    return signing.dumps({"r": report.pk, "u": user.pk, "t": report.tenant_id, "s": _step_key(report)},
                         salt=SALT, compress=True)


def links(report, user) -> dict:
    """Absolute Approve / Reject URLs for one approver (none when approving from e-mail is turned off)."""
    from tenants.features import enabled

    if not enabled("email_approval"):
        return {}
    token = make_token(report, user)
    base = settings.PORTAL_BASE_URL
    return {"approve_url": base + reverse("expenses:email_action", args=["approve", token]),
            "reject_url": base + reverse("expenses:email_action", args=["reject", token])}


def resolve(token):
    """(tenant, user, report) for a valid token; raises LinkInvalid with a message for the page."""
    from django.contrib.auth import get_user_model

    from tenants.context import tenant_context
    from tenants.models import Tenant

    from .models import ExpenseReport

    try:
        data = signing.loads(token, salt=SALT, max_age=settings.EMAIL_ACTION_DAYS * 86400)
    except signing.SignatureExpired:
        raise LinkInvalid(f"This link has expired (links work for {settings.EMAIL_ACTION_DAYS} days). "
                          "Open the report in the portal instead.") from None
    except signing.BadSignature:
        raise LinkInvalid("This link is not valid.") from None
    tenant = Tenant.objects.filter(pk=data.get("t"), is_active=True).first()
    user = get_user_model().objects.filter(pk=data.get("u"), is_active=True).first()
    if tenant is None or user is None:
        raise LinkInvalid("This link is not valid any more.")
    with tenant_context(tenant, user):
        report = ExpenseReport.objects.filter(pk=data.get("r")).first()
        if report is None:
            raise LinkInvalid("This expense report no longer exists.")
        if _step_key(report) != data.get("s"):
            raise LinkInvalid(f"{report.reference} has moved on since this e-mail was sent "
                              f"(it is now {report.get_status_display()}). Open it in the portal to see where it is.")
    return tenant, user, report

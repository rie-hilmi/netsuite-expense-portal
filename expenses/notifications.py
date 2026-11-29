"""
Email notifications for the expense report workflow.

Services call `notify(event, report)`; the email itself is built and sent by
the background worker (`send`), so a slow mail server never slows a page.
"""
import logging

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.urls import reverse

logger = logging.getLogger("expenses")

EVENTS = {
    # event: (subject template, audience)
    "submitted": ("{ref} from {employee} needs your approval", "approvers"),
    "approved": ("Your expense report {ref} was approved", "employee"),
    "returned": ("Your expense report {ref} was returned", "employee"),
    "paid": ("Your expense report {ref} has been paid", "employee"),
    "payment_reversed": ("Payment for your expense report {ref} was reversed", "employee"),
    "reminder": ("Reminder: {ref} from {employee} is waiting for your approval", "approvers"),
    "netsuite_deleted": ("Action needed: the NetSuite transaction for {ref} was deleted", "approver_of_record"),
}


def notify(event: str, report, **extra):
    """Queue an email about `report` (no-op when notifications are switched off)."""
    if not settings.EMAIL_NOTIFICATIONS:
        return
    from .tasks import enqueue

    enqueue("expenses.notifications.send", event, report.pk, extra or None)


def _employee_address(report):
    user = report.employee.user
    return (user.email if user and user.email else "") or report.employee.email


def recipients(event: str, report) -> list[str]:
    from . import services

    audience = EVENTS[event][1]
    if audience == "employee":
        addresses = [_employee_address(report)]
        if report.entered_on_behalf and report.entered_by and report.entered_by.is_active:
            addresses.append(report.entered_by.email)   # the expense delegate who entered it
    elif audience == "approver_of_record" and report.approved_by and report.approved_by.is_active:
        addresses = [report.approved_by.email]
    else:
        addresses = [u.email for u in services.approval_recipients(report)]
    return sorted({a for a in addresses if a})


def send(event: str, report_id: int, extra=None) -> str:
    """Build and send one notification (runs in the worker)."""
    from .models import ExpenseReport

    report = ExpenseReport.objects.select_related("employee__user", "approved_by").filter(pk=report_id).first()
    if report is None:
        return "report gone"
    to = recipients(event, report)
    if not to:
        logger.warning("No email address for %s notification on %s", event, report.reference)
        return "no recipients"
    context = {
        "event": event,
        "report": report,
        "lines": list(report.lines.select_related("category", "currency")),
        "url": settings.PORTAL_BASE_URL + reverse("expenses:report_detail", args=[report.pk]),
        **(extra or {}),
    }
    subject = EVENTS[event][0].format(ref=report.reference, employee=report.employee.name)
    if (extra or {}).get("reminder") and not subject.startswith("Reminder"):
        subject = f"Reminder: {subject}"
    message = EmailMultiAlternatives(
        subject=subject,
        body=render_to_string(f"emails/{event}.txt", context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=to,
    )
    message.attach_alternative(render_to_string("emails/base.html", {**context, "subject": subject}), "text/html")
    message.send()
    return f"sent to {len(to)}"

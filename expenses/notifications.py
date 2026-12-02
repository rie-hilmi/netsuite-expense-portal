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
from django.utils import translation
from django.utils.translation import gettext as _, gettext_noop

logger = logging.getLogger("expenses")

EVENTS = {
    # event: (subject template, audience)
    "submitted": (gettext_noop("{ref} from {employee} needs your approval"), "approvers"),
    "approved": (gettext_noop("Your expense report {ref} was approved"), "employee"),
    "returned": (gettext_noop("Your expense report {ref} was returned"), "employee"),
    "paid": (gettext_noop("Your expense report {ref} has been paid"), "employee"),
    "payment_reversed": (gettext_noop("Payment for your expense report {ref} was reversed"), "employee"),
    "reminder": (gettext_noop("Reminder: {ref} from {employee} is waiting for your approval"), "approvers"),
    "netsuite_deleted": (gettext_noop("Action needed: the NetSuite transaction for {ref} was deleted"), "approver_of_record"),
    "settlement_reminder": (gettext_noop("Please settle your Cash Advance {ref}"), "employee"),
    "comment": (gettext_noop("New comment on {ref} ({employee})"), "participants"),
    "mention": (gettext_noop("{author} mentioned you on {ref} ({employee})"), "mentioned"),
    "recurring_created": (gettext_noop("Your monthly report {ref} is ready to check and submit"), "employee"),
}


def services_display(user):
    from .services import display_name

    return display_name(user)


def notify(event: str, report, **extra):
    """Queue an email about `report` (no-op when notifications are switched off)."""
    if not settings.EMAIL_NOTIFICATIONS:
        return
    from .tasks import enqueue

    enqueue("expenses.notifications.send", event, report.pk, extra or None)


def _employee_address(report):
    user = report.employee.user
    return (user.email if user and user.email else "") or report.employee.email


def recipients(event: str, report, extra=None) -> list[str]:
    from . import services

    audience = EVENTS[event][1]
    extra = extra or {}
    if audience == "employee":
        addresses = [_employee_address(report)]
        if report.entered_on_behalf and report.entered_by and report.entered_by.is_active:
            addresses.append(report.entered_by.email)   # the expense delegate who entered it
    elif audience == "participants":
        addresses = [u.email for u in services.comment_participants(report, extra.get("author_id"),
                                                                    extra.get("exclude_ids") or ())]
    elif audience == "mentioned":
        from django.contrib.auth import get_user_model

        addresses = list(get_user_model().objects.filter(pk__in=extra.get("mention_ids") or [], is_active=True)
                         .values_list("email", flat=True))
    elif audience == "approver_of_record" and report.approved_by and report.approved_by.is_active:
        addresses = [report.approved_by.email]
    else:
        addresses = [u.email for u in services.approval_recipients(report)]
    if extra.get("cc_supervisor"):   # e.g. the last settlement reminder
        supervisor, _ = services.responsible_approver(report)
        if supervisor and supervisor.is_active:
            addresses.append(supervisor.email)
    return sorted({a for a in addresses if a})


def send(event: str, report_id: int, extra=None) -> str:
    """Build and send one notification (runs in the worker)."""
    from .models import ExpenseReport

    report = ExpenseReport.objects.select_related("employee__user", "employee__subsidiary", "approved_by").filter(
        pk=report_id).first()
    if report is None:
        return "report gone"
    to = recipients(event, report, extra)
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
    if event in ("comment", "mention"):
        from .models import ReportComment

        context["comment"] = ReportComment.objects.select_related("author").filter(
            pk=(extra or {}).get("comment_id")).first()
        if context["comment"] is None:
            return "comment gone"

    def subject():
        author = context.get("comment") and context["comment"].author
        text = _(EVENTS[event][0]).format(ref=report.reference, employee=report.employee.name,
                                          author=services_display(author) if author else "")
        if (extra or {}).get("reminder") and event != "reminder":
            text = _("Reminder: %(subject)s") % {"subject": text}
        return text

    def deliver(addresses, ctx, language):
        from .local_formats import use as subsidiary_formats

        # the recipient's language (tenants/i18n.py), the report's subsidiary's date and amount formats
        with translation.override(language), subsidiary_formats(report.employee.subsidiary):
            title = subject()
            message = EmailMultiAlternatives(subject=title, body=render_to_string(f"emails/{event}.txt", ctx),
                                             from_email=settings.DEFAULT_FROM_EMAIL, to=addresses)
            message.attach_alternative(render_to_string("emails/base.html", {**ctx, "subject": title}),
                                       "text/html")
        message.send()

    from tenants.i18n import language_for

    if EVENTS[event][1] == "approvers":
        # One e-mail per approver: each carries personal Approve / Reject links.
        from . import services
        from .email_actions import links

        for user in services.approval_recipients(report):
            if user.email:
                deliver([user.email], {**context, **links(report, user)}, language_for(user))
        return f"sent to {len(to)}"
    from django.contrib.auth import get_user_model

    people = {u.email.lower(): u for u in get_user_model().objects.filter(email__in=to)}
    by_language = {}
    for address in to:
        by_language.setdefault(language_for(people.get(address.lower())), []).append(address)
    for language, addresses in sorted(by_language.items()):
        deliver(addresses, context, language)
    return f"sent to {len(to)}"

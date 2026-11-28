"""Approval workflow for expense reports."""
import logging

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.utils import timezone

from .models import Employee, ExpenseReport
from .notifications import notify

logger = logging.getLogger("expenses")
S = ExpenseReport.Status

# Drafts that were never submitted are private to their author. A draft that an
# approver returned stays visible to the team, so the approver can follow it.
PRIVATE_DRAFT = Q(status=S.DRAFT, rejection_reason="")


def can_approve(user, report: ExpenseReport) -> bool:
    """
    Only the employee's direct NetSuite supervisor (or Finance) approves.
    Managers higher up the chain can see the report but not approve it.
    """
    if not user.is_authenticated or report.employee.user_id == user.id:
        return False  # nobody approves their own expenses
    if user.has_perm("expenses.approve_any_expensereport"):
        return True
    supervisor = report.employee.supervisor
    return bool(supervisor and supervisor.user_id == user.id)


def approval_recipients(report: ExpenseReport):
    """Users who are asked (by email) to approve `report`."""
    supervisor = report.employee.supervisor
    if supervisor and supervisor.user and supervisor.user.is_active and supervisor.user_id != report.employee.user_id:
        return [supervisor.user]
    return list(finance_users())


def finance_users():
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Permission

    perm = Permission.objects.get(codename="approve_any_expensereport", content_type__app_label="expenses")
    User = get_user_model()
    return User.objects.filter(is_active=True).filter(
        Q(user_permissions=perm) | Q(groups__permissions=perm) | Q(is_superuser=True)).distinct()


def reports_awaiting(user):
    qs = ExpenseReport.objects.filter(status=S.PENDING_APPROVAL).exclude(employee__user=user)
    if user.has_perm("expenses.approve_any_expensereport"):
        return qs
    return qs.filter(employee__supervisor__user=user)


def is_finance(user) -> bool:
    return user.has_perm("expenses.approve_any_expensereport") or user.has_perm("expenses.sync_expensereport")


def subordinate_employee_ids(user) -> frozenset:
    """
    IDs of every employee record below the user in the NetSuite supervisor
    hierarchy: direct reports, their direct reports, and so on.

    The walk starts from all of the user's employee records (one per
    subsidiary) and follows the `supervisor` field record by record, exactly
    as NetSuite defines it. Cycles in the data are tolerated. The result is
    cached on the user object for the rest of the request.
    """
    cached = getattr(user, "_subordinate_ids", None)
    if cached is not None:
        return cached
    own = set(Employee.objects.filter(user=user).values_list("id", flat=True)) if user.is_authenticated else set()
    seen, frontier = set(own), set(own)
    while frontier:
        children = set(
            Employee.objects.filter(supervisor_id__in=frontier).exclude(id__in=seen).values_list("id", flat=True)
        )
        seen |= children
        frontier = children
    result = frozenset(seen - own)
    user._subordinate_ids = result
    return result


def team_reports(user):
    """
    Reports of everyone below the user in the hierarchy (all of them for
    Finance), excluding the user's own. Drafts stay private to their author
    until they are submitted.
    """
    qs = ExpenseReport.objects.exclude(employee__user=user)
    if not is_finance(user):
        qs = qs.filter(employee_id__in=subordinate_employee_ids(user))
    return qs.exclude(PRIVATE_DRAFT)


def visible_reports(user):
    """
    The single access rule for reading a report (detail page, receipts):
    the user's own reports in any subsidiary, plus `team_reports`.
    """
    if not user.is_authenticated:
        return ExpenseReport.objects.none()
    if is_finance(user):
        return ExpenseReport.objects.all()
    own = Q(employee__user=user)
    team = Q(employee_id__in=subordinate_employee_ids(user)) & ~PRIVATE_DRAFT
    return ExpenseReport.objects.filter(own | team)


def can_edit(user, report: ExpenseReport) -> bool:
    """Only the author edits, and only while the report is a Draft (new or returned by the approver)."""
    return report.employee.user_id == user.id and report.is_editable


def can_delete(user, report: ExpenseReport) -> bool:
    """Drafts that were never submitted. Returned reports keep their approval history."""
    return report.employee.user_id == user.id and report.status == S.DRAFT and not report.is_returned


def can_sync(user, report: ExpenseReport) -> bool:
    return user.has_perm("expenses.sync_expensereport") and report.status == S.APPROVED


def submit(report: ExpenseReport, user):
    if report.employee.user_id != user.id:
        raise PermissionDenied
    if not report.is_editable:
        raise ValidationError("Only Draft reports can be submitted.")
    lines = list(report.lines.select_related("category"))
    if not lines:
        raise ValidationError("Add at least one expense line before submitting.")
    missing = [l for l in lines if l.category.requires_receipt and not l.receipt]
    if missing:
        raise ValidationError(
            "A receipt is required for: " + ", ".join(f"{l.category} on {l.expense_date}" for l in missing)
        )
    report.apply_employee_segments()
    report.status = S.PENDING_APPROVAL
    report.submitted_at = timezone.now()
    report.rejection_reason = ""
    report.save()
    notify("submitted", report)


def approve(report: ExpenseReport, user):
    if not can_approve(user, report):
        raise PermissionDenied
    if report.status != S.PENDING_APPROVAL:
        raise ValidationError("Only reports pending approval can be approved.")
    report.status = S.APPROVED
    report.sync_status = ExpenseReport.SyncStatus.NOT_SENT
    report.approved_by = user
    report.approved_at = timezone.now()
    report.save()
    notify("approved", report)

    if settings.NETSUITE["SYNC_ON_APPROVE"]:
        # In the background: the approver never waits for NetSuite. Failures are
        # recorded on the report and retried every 15 minutes.
        from .tasks import enqueue

        enqueue("expenses.tasks.push_report", report.pk)


def reject(report: ExpenseReport, user, reason: str):
    if not can_approve(user, report):
        raise PermissionDenied
    if report.status != S.PENDING_APPROVAL:
        raise ValidationError("Only reports pending approval can be rejected.")
    if not reason.strip():
        raise ValidationError("Please give a reason for the rejection.")
    report.status = S.DRAFT  # back to the employee, with the reason
    report.rejection_reason = reason.strip()
    report.save()
    notify("returned", report)


def apply_netsuite_status(report: ExpenseReport, status: str, *, paid_date=None, payment_reference="",
                          ns_status="") -> bool:
    """
    Apply a status change reported by NetSuite. Only the payment step is owned
    by NetSuite: Approved -> Paid when the employee is reimbursed, and
    Paid -> Approved when that payment is voided or deleted.
    Returns True if the report changed; repeating the same update is a no-op.
    """
    if status not in (S.PAID, S.APPROVED):
        raise ValidationError("NetSuite can only set the status to 'paid' or 'approved'.")
    if report.status not in (S.APPROVED, S.PAID):
        raise ValidationError(
            f"{report.reference} is '{report.get_status_display()}'; only Approved or Paid reports can be "
            "updated by NetSuite.")
    if status == S.PAID and not paid_date:
        raise ValidationError("paid_date is required when the status is 'paid'.")

    was_paid = report.status == S.PAID
    before = (report.status, report.paid_date, report.payment_reference, report.ns_status)
    report.status = status
    if status == S.PAID:
        report.paid_date = paid_date
        report.payment_reference = payment_reference or report.payment_reference
    else:
        report.paid_date = None
        report.payment_reference = ""
    if ns_status:
        report.ns_status = ns_status
    changed = before != (report.status, report.paid_date, report.payment_reference, report.ns_status)
    if changed:
        report.save()
        if status == S.PAID and not was_paid:
            notify("paid", report)
        elif status == S.APPROVED and was_paid:
            notify("payment_reversed", report)
    return changed

"""Approval workflow for expense reports."""
import logging

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.utils import timezone

from .models import ExpenseReport

logger = logging.getLogger("expenses")
S = ExpenseReport.Status


def can_approve(user, report: ExpenseReport) -> bool:
    if not user.is_authenticated or report.employee.user_id == user.id:
        return False  # nobody approves their own expenses
    if user.has_perm("expenses.approve_any_expensereport"):
        return True
    supervisor = report.employee.supervisor
    return bool(supervisor and supervisor.user_id == user.id)


def reports_awaiting(user):
    qs = ExpenseReport.objects.filter(status=S.SUBMITTED).exclude(employee__user=user)
    if user.has_perm("expenses.approve_any_expensereport"):
        return qs
    return qs.filter(employee__supervisor__user=user)


def visible_reports(user):
    """
    Reports a user may open: their own (in every subsidiary they belong to),
    their direct reports', or all of them for Finance.

    Approvals are person-based rather than subsidiary-based: a supervisor sees
    every report whose employee record points at any of their own records,
    whichever subsidiary they are currently working in.
    """
    if user.has_perm("expenses.approve_any_expensereport") or user.has_perm("expenses.sync_expensereport"):
        return ExpenseReport.objects.all()
    return ExpenseReport.objects.filter(Q(employee__user=user) | Q(employee__supervisor__user=user))


def submit(report: ExpenseReport, user):
    if report.employee.user_id != user.id:
        raise PermissionDenied
    if not report.is_editable:
        raise ValidationError("Only draft or rejected reports can be submitted.")
    lines = list(report.lines.select_related("category"))
    if not lines:
        raise ValidationError("Add at least one expense line before submitting.")
    missing = [l for l in lines if l.category.requires_receipt and not l.receipt]
    if missing:
        raise ValidationError(
            "A receipt is required for: " + ", ".join(f"{l.category} on {l.expense_date}" for l in missing)
        )
    report.status = S.SUBMITTED
    report.submitted_at = timezone.now()
    report.rejection_reason = ""
    report.save()


def approve(report: ExpenseReport, user):
    if not can_approve(user, report):
        raise PermissionDenied
    if report.status != S.SUBMITTED:
        raise ValidationError("Only submitted reports can be approved.")
    report.status = S.APPROVED
    report.approved_by = user
    report.approved_at = timezone.now()
    report.save()

    if settings.NETSUITE["SYNC_ON_APPROVE"]:
        from netsuite.exceptions import NetSuiteError
        from netsuite.sync import push_expense_report

        try:
            push_expense_report(report)
        except NetSuiteError:
            # Error is recorded on the report and in SyncLog; the cron job retries.
            pass


def reject(report: ExpenseReport, user, reason: str):
    if not can_approve(user, report):
        raise PermissionDenied
    if report.status != S.SUBMITTED:
        raise ValidationError("Only submitted reports can be rejected.")
    if not reason.strip():
        raise ValidationError("Please give a reason for the rejection.")
    report.status = S.REJECTED
    report.rejection_reason = reason.strip()
    report.save()

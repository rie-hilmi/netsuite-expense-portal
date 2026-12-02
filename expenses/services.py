"""Approval workflow for expense reports."""
import logging

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.utils.translation import gettext as _
from django.utils import timezone

from tenants.features import enabled

from . import routing
from .models import ExpenseReport
from .org import get_chart
from .notifications import notify

logger = logging.getLogger("expenses")
S = ExpenseReport.Status

# Drafts that were never submitted are private to their author. A draft that an
# approver returned stays visible to the team, so the approver can follow it.
PRIVATE_DRAFT = Q(status=S.DRAFT, rejection_reason="")


def delegated_to(user, prefix="employee__"):
    """A Q for records of employees who made `user` their expense delegate (nothing when the
    account turned expense delegates off in Setup → Enable features)."""
    if not enabled("expense_delegates"):
        return Q(pk__in=[])
    return Q(**{f"{prefix}expense_delegates": user})


# ---------------------------------------------------------------------------
# Who approves
#
# 1. The employee's direct NetSuite supervisor.
# 2. If that person is inactive in NetSuite, has no portal login, or their login
#    is disabled: the next supervisor up the chain who is available.
# 3. If nobody up the chain is available: the Finance approval group.
# A responsible approver who is away can delegate (ApprovalDelegation); the
# delegate then approves "on behalf of" them. Nobody approves their own report.
# ---------------------------------------------------------------------------
def display_name(user) -> str:
    """How a person is shown: NetSuite employee name, else full name, else username."""
    return get_chart().name(user)


def responsible_approver(report: ExpenseReport, chart=None):
    """(user, escalated) for the first available supervisor up the chain, or (None, False)."""
    chart = chart or get_chart()
    user_id, escalated = chart.responsible_approver(report.employee_id)
    return (chart.users.get(user_id), escalated) if user_id else (None, False)


def active_delegations(delegator=None, delegate=None):
    from .models import ApprovalDelegation

    today = timezone.localdate()
    qs = ApprovalDelegation.objects.filter(start_date__lte=today, end_date__gte=today).select_related(
        "delegator", "delegate")
    if delegator is not None:
        qs = qs.filter(delegator=delegator)
    if delegate is not None:
        qs = qs.filter(delegate=delegate)
    return qs


def finance_users():
    chart = get_chart()
    return [chart.users[i] for i in chart.finance_ids]


def has_chain(report) -> bool:
    """True when a configured approval rule set this report's steps (see routing.py)."""
    return bool(routing.steps_of(report))


def approval_recipients(report: ExpenseReport, chart=None):
    """Users who may approve `report` right now (and get the emails)."""
    chart = chart or get_chart()
    if has_chain(report):
        return routing.recipients(report, chart)
    excluded = {chart.author_of(report.employee_id), report.entered_by_id}
    fallback = routing.default_approvers(report, chart)
    ids = list(fallback.ids)
    if fallback.kind == "supervisor":
        ids += [d for d in chart.delegates.get(ids[0], []) if chart.user_active(d) and d not in excluded]
    return [chart.users[i] for i in dict.fromkeys(ids) if i in chart.users]


def approval_role(user, report: ExpenseReport, chart=None) -> str:
    """Why `user` may approve `report`, for display; '' if they may not."""
    if not user.is_authenticated:
        return ""
    chart = chart or get_chart()
    if chart.author_of(report.employee_id) == user.id or report.entered_by_id == user.id:
        return ""  # nobody approves their own report, nor one they entered for someone else
    if has_chain(report):
        return routing.role(user, report, chart)
    fallback = routing.default_approvers(report, chart)
    if fallback.kind == "supervisor":
        approver_id = fallback.ids[0]
        if approver_id == user.pk:
            return _("Escalated: supervisor unavailable") if fallback.escalated else _("Direct supervisor")
        if user.pk in chart.delegates.get(approver_id, []):
            return _("Delegated by %(name)s") % {"name": chart.name(chart.users.get(approver_id))}
        return ""
    if user.pk in fallback.ids:
        return (_("Finance: no supervisor available") if fallback.kind == "finance"
                else _("Account administrator: nobody else can approve"))
    return ""


def can_approve(user, report: ExpenseReport, chart=None) -> bool:
    return bool(approval_role(user, report, chart))


def pending_with(report: ExpenseReport, chart=None) -> list[str]:
    """Names of the people the report is waiting for (for the employee)."""
    if report.status != S.PENDING_APPROVAL:
        return []
    chart = chart or get_chart()
    if has_chain(report):
        step = routing.current_step(report)
        if step is None:
            return []
        who = routing.approvers_for(step, report, chart)
        if who.last_resort:
            return [chart.name(chart.users[u]) for u in who.primary if u in chart.users]
        if who.finance_fallback or step.approver_type == "finance":
            return ["Finance"]
        if step.approver_type == "group":
            return [str(step.group)]
        return [chart.name(u) for u in routing.recipients(report, chart)]
    if routing.default_approvers(report, chart).kind == "finance":
        return ["Finance"]
    return [chart.name(u) for u in approval_recipients(report, chart)]


def reports_awaiting(user):
    """Pending reports `user` may approve, as a queryset."""
    qs = ExpenseReport.objects.filter(status=S.PENDING_APPROVAL).exclude(employee__user=user).exclude(entered_by=user)
    if not user.is_authenticated:
        return qs.none()
    chart = get_chart()
    if user.pk in chart.finance_ids or user.pk in chart.admin_ids:
        # Finance approves Finance steps and fallbacks, which can be anywhere in the organisation
        # (and administrators approve when nobody else can).
        candidates = qs.only("pk", "employee_id", "entered_by_id").prefetch_related("approval_steps__group")
        return qs.filter(pk__in=[r.pk for r in candidates if can_approve(user, r, chart)])
    # Only reports below the user, or below someone who delegated to them, can qualify.
    scope = set(chart.subordinates(user.pk))
    for delegator in chart.delegators.get(user.pk, []):
        scope |= chart.subordinates(delegator)
    # Rule-based chains can also name the user directly, through a group, or via a delegator.
    named = Q(approval_steps__status="pending") & (
        Q(approval_steps__user=user) | Q(approval_steps__group__in=[g for g, m in chart.group_members.items()
                                                                     if user.pk in m])
        | Q(approval_steps__user_id__in=chart.delegators.get(user.pk, [])))
    candidates = qs.filter(Q(employee_id__in=scope) | named).distinct().only("pk", "employee_id", "entered_by_id") \
        .prefetch_related("approval_steps__group")
    return qs.filter(pk__in=[r.pk for r in candidates if can_approve(user, r, chart)])


def is_finance(user) -> bool:
    """Sees every report: the active role's restriction is None (visibility only; see visibility.py)."""
    from .visibility import sees_all

    return sees_all(user)


def has_team(user) -> bool:
    """Whether 'Team reports' applies to the user's role: anyone else's reports can be visible to them."""
    from tenants.models import Restriction

    from .visibility import role_restrictions
    for restriction, segments in role_restrictions(user):
        if restriction == Restriction.OWN_AND_EMPLOYEE_SUBORDINATES:
            if subordinate_employee_ids(user):
                return True
        elif restriction == Restriction.NONE or segments:
            return True
    return False


def subordinate_employee_ids(user) -> frozenset:
    """
    IDs of every employee record below the user in the NetSuite supervisor
    hierarchy: direct reports, their direct reports, and so on. The walk starts
    from all of the user's employee records (one per subsidiary) and follows the
    `supervisor` field record by record, exactly as NetSuite defines it. Cycles in
    the data are tolerated.
    """
    if not user.is_authenticated:
        return frozenset()
    return get_chart().subordinates(user.pk)


def team_reports(user):
    """
    Other people's reports that the user's role restriction lets them see
    (see visibility.py), excluding the user's own. Drafts stay private to their
    author until they are submitted.
    """
    from .visibility import others_filter

    qs = ExpenseReport.objects.exclude(employee__user=user)
    restriction = others_filter(user)
    if restriction is not None:
        qs = qs.filter(restriction)
    return qs.exclude(PRIVATE_DRAFT)


def visible_reports(user):
    """
    The single access rule for reading a report (detail page, receipts):
    the user's own reports in any subsidiary, plus `team_reports`.
    """
    from .visibility import others_filter

    if not user.is_authenticated:
        return ExpenseReport.objects.none()
    restriction = others_filter(user)
    if restriction is None:          # role restriction "None"
        return ExpenseReport.objects.all()
    own = Q(employee__user=user) | delegated_to(user) | Q(entered_by=user)
    team = restriction & ~PRIVATE_DRAFT
    awaiting = Q(pk__in=reports_awaiting(user).values("pk"))  # e.g. as a delegate
    approved = Q(approved_by=user)                             # keeps access to what they approved
    from .models import ReportApprovalStep
    in_chain = Q(pk__in=ReportApprovalStep.objects.filter(      # named in, or acted on, an approval chain
        Q(user=user) | Q(acted_by=user) | Q(group__members=user)).values("report_id"))
    return ExpenseReport.objects.filter(own | team | awaiting | approved | in_chain)


def acts_for(user, employee) -> bool:
    """The employee themself, or one of their expense delegates (who enter reports for them)."""
    if not user.is_authenticated or employee is None:
        return False
    return employee.user_id == user.id or (enabled("expense_delegates")
                                           and employee.expense_delegates.filter(pk=user.pk).exists())


def enterable_employees(user):
    """Employee records the user can enter expense reports for: their own, and those who delegated to them."""
    from .models import Employee

    if not user.is_authenticated:
        return Employee.objects.none()
    return Employee.objects.filter(Q(user=user) | delegated_to(user, prefix=""), is_active=True) \
        .select_related("subsidiary__currency", "user").distinct().order_by("name", "subsidiary__name")


def can_edit(user, report: ExpenseReport) -> bool:
    """The employee or their expense delegate, while the report is a Draft (new or returned by the approver)."""
    return report.is_editable and acts_for(user, report.employee)


def can_delete(user, report: ExpenseReport) -> bool:
    """Drafts that were never submitted. Returned reports keep their approval history."""
    return report.status == S.DRAFT and not report.is_returned and acts_for(user, report.employee)


def can_sync(user, report: ExpenseReport) -> bool:
    return (user.has_perm("expenses.sync_expensereport") and report.status == S.APPROVED
            and report.sync_status not in (ExpenseReport.SyncStatus.DELETED, ExpenseReport.SyncStatus.NOT_NEEDED))


def can_reject(user, report: ExpenseReport) -> bool:
    """
    Pending reports: whoever may approve. Approved reports that have no NetSuite
    transaction (deleted in NetSuite, or never created): the approver of record,
    whoever may approve it now, or Finance. Paid reports: never.
    """
    if not user.is_authenticated or report.employee.user_id == user.id or report.entered_by_id == user.id:
        return False
    if report.status == S.PENDING_APPROVAL:
        return can_approve(user, report)
    if report.status == S.APPROVED and not report.ns_internal_id \
            and report.sync_status != ExpenseReport.SyncStatus.NOT_NEEDED:
        return (report.approved_by_id == user.id or bool(approval_role(user, report))
                or user.pk in get_chart().finance_ids)
    return False


def reports_to_reject(user):
    """Approved reports whose NetSuite transaction was deleted and that `user` may send back."""
    qs = ExpenseReport.objects.filter(status=S.APPROVED, sync_status=ExpenseReport.SyncStatus.DELETED) \
        .exclude(employee__user=user).select_related("employee__supervisor__user", "approved_by")
    return [r for r in qs if can_reject(user, r)]


def submit(report: ExpenseReport, user):
    if not acts_for(user, report.employee):
        raise PermissionDenied
    if not report.is_editable:
        raise ValidationError("Only Draft reports can be submitted.")
    if not report.lines.exists():
        raise ValidationError("Add at least one expense line before submitting.")
    if report.is_settlement:
        _check_settlement_lines(report)
    elif report.lines.filter(amount__lte=0).exists():
        raise ValidationError("Every expense line needs an amount greater than zero.")
    from .policy import check

    result = check(report)
    if result.errors:
        raise ValidationError(result.errors)
    report.apply_employee_segments()
    report.status = S.PENDING_APPROVAL
    report.submitted_at = timezone.now()
    report.rejection_reason = ""
    report.last_reminded_at = None
    rule = routing.match_rule(report)
    if not enabled("approvals"):      # Setup → Enable features: no approval routing
        report._change_reason = "Submitted; approved automatically (approval routing is turned off)"
        report.save()
        _approved(report, None)
        return
    report._change_reason = "Submitted for approval" + (f" (approval rule: {rule.name})" if rule else "")
    report.save()
    routing.build_chain(report, get_chart())   # configured rule's steps, or none -> default routing
    notify("submitted", report)


def approve(report: ExpenseReport, user):
    if not can_approve(user, report):
        raise PermissionDenied
    if report.status != S.PENDING_APPROVAL:
        raise ValidationError("Only reports pending approval can be approved.")
    step = routing.current_step(report)
    if step is not None:
        chart = get_chart()
        role = approval_role(user, report, chart)
        who = routing.approvers_for(step, report, chart)
        n, m = routing.position(report, step)
        step.status = step.StepStatus.APPROVED
        step.acted_by, step.acted_at = user, timezone.now()
        step.acted_on_behalf_of = chart.users.get(who.person) if role.startswith("Delegated") else None
        step._change_reason = f"Approved: {role}"
        step.save()
        if routing.current_step(report) is not None:          # more steps to go
            ExpenseReport.objects.filter(pk=report.pk).update(last_reminded_at=timezone.now())
            report._change_reason = f"Approved step {n} of {m} ({step.label}) – {role}"
            report.save(update_fields=["updated_at"])
            notify("submitted", report)                       # the next step's approvers
            return
    report.status = S.APPROVED
    report.sync_status = ExpenseReport.SyncStatus.NOT_SENT
    report.approved_by = user
    report.approved_on_behalf_of = None
    if step is not None:                       # rule-based chain: the last step records it
        report.approved_on_behalf_of = step.acted_on_behalf_of
    elif approval_role(user, report).startswith("Delegated"):
        fallback = routing.default_approvers(report, get_chart())
        report.approved_on_behalf_of = get_chart().users.get(fallback.ids[0]) if fallback.ids else None
    report.approved_at = timezone.now()
    report._change_reason = "Approved" + (" on behalf of " + display_name(report.approved_on_behalf_of)
                                          if report.approved_on_behalf_of else "")
    report.save()
    notify("approved", report)
    _send_to_netsuite(report)


def _approved(report: ExpenseReport, user):
    """Approval without an approver (approval routing turned off): approved at submission."""
    report.status = S.APPROVED
    report.sync_status = ExpenseReport.SyncStatus.NOT_SENT
    report.approved_by = user
    report.approved_on_behalf_of = None
    report.approved_at = timezone.now()
    report.save(update_fields=["status", "sync_status", "approved_by", "approved_on_behalf_of", "approved_at",
                               "updated_at"])
    notify("approved", report)
    _send_to_netsuite(report)


def _send_to_netsuite(report: ExpenseReport):
    from tenants.netsuite import ns_config

    if ns_config()["SYNC_ON_APPROVE"]:
        # In the background: the approver never waits for NetSuite. Failures are
        # recorded on the report and retried every 15 minutes.
        from .tasks import enqueue

        enqueue("expenses.tasks.push_report", report.pk)


def reject(report: ExpenseReport, user, reason: str):
    """
    Send a report back to the employee as Draft. Works while it is pending approval,
    and after approval as long as it has no NetSuite transaction (see can_reject).
    """
    if report.status not in (S.PENDING_APPROVAL, S.APPROVED):
        raise ValidationError("Only reports pending approval, or approved reports without a NetSuite "
                              "transaction, can be rejected.")
    if report.status == S.APPROVED and report.ns_internal_id:
        raise ValidationError("This report has a NetSuite transaction. It must be deleted in NetSuite first.")
    if not can_reject(user, report):
        raise PermissionDenied
    if not reason.strip():
        raise ValidationError("Please give a reason for the rejection.")
    was_approved = report.status == S.APPROVED
    report.status = S.DRAFT  # back to the employee, with the reason
    report.rejection_reason = reason.strip()
    if was_approved:  # start the approval and NetSuite cycle again
        report.approved_by = report.approved_on_behalf_of = report.approved_at = None
        report.sync_status = ExpenseReport.SyncStatus.NOT_SENT
        report.sync_attempts = 0
        report.last_sync_error = ""
    report._change_reason = "Returned to the employee" + (" after approval" if was_approved else "")
    report.save()
    notify("returned", report)


def mark_deleted_in_netsuite(report: ExpenseReport, *, ns_internal_id="", deleted_by="") -> bool:
    """
    NetSuite reports that the expense report transaction was deleted there.
    The internal ID is cleared and the report is not re-sent automatically: the
    approver rejects it, the employee corrects it, and after approval a new
    transaction is created (under a new external ID). Returns True if changed.
    """
    import uuid

    if report.status == S.PAID:
        raise ValidationError(f"{report.reference} is Paid; a paid expense report cannot be deleted in NetSuite.")
    if not report.ns_internal_id:
        return False  # already handled (or never created)
    if ns_internal_id and str(ns_internal_id) != report.ns_internal_id:
        raise ValidationError(
            f"{report.reference} is linked to NetSuite record {report.ns_internal_id}, not {ns_internal_id}.")
    old = report.ns_tran_id or report.ns_internal_id
    report.ns_internal_id = ""
    report.ns_tran_id = ""
    report.ns_status = "Deleted in NetSuite"
    report.sync_status = ExpenseReport.SyncStatus.DELETED
    report.ns_deleted_at = timezone.now()
    report.ns_deleted_by = (deleted_by or "")[:150]
    report.external_id = uuid.uuid4()  # the re-created transaction gets a fresh external ID
    report._change_reason = f"NetSuite: transaction {old} deleted" + (f" by {deleted_by}" if deleted_by else "")
    report.last_reminded_at = None  # reminders count from the deletion
    report.save()
    if report.status == S.APPROVED:
        notify("netsuite_deleted", report)
    return True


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
        report._change_reason = ("NetSuite: paid" if status == S.PAID else "NetSuite: payment reversed") \
            + (f" ({ns_status})" if ns_status else "")
        report.save()
        if status == S.PAID and not was_paid:
            notify("paid", report)
        elif status == S.APPROVED and was_paid:
            notify("payment_reversed", report)
    return changed


def send_approval_reminders(now=None) -> int:
    """Remind approvers about reports pending longer than APPROVAL_REMINDER_DAYS (at most once per interval)."""
    from datetime import timedelta

    now = now or timezone.now()
    cutoff = now - timedelta(days=settings.APPROVAL_REMINDER_DAYS)
    due = ExpenseReport.objects.filter(status=S.PENDING_APPROVAL, submitted_at__lte=cutoff).filter(
        Q(last_reminded_at__isnull=True) | Q(last_reminded_at__lte=cutoff))
    count = 0
    for report in due:
        notify("reminder", report)
        # bookkeeping only: .update() keeps it out of the audit trail
        ExpenseReport.objects.filter(pk=report.pk).update(last_reminded_at=now)
        count += 1
    # NetSuite transaction deleted but the report not rejected yet: remind the last approver
    deleted = ExpenseReport.objects.filter(
        status=S.APPROVED, sync_status=ExpenseReport.SyncStatus.DELETED, ns_deleted_at__lte=cutoff).filter(
        Q(last_reminded_at__isnull=True) | Q(last_reminded_at__lte=cutoff))
    for report in deleted:
        notify("netsuite_deleted", report, reminder=True)
        ExpenseReport.objects.filter(pk=report.pk).update(last_reminded_at=now)
        count += 1
    return count



# ---------------------------------------------------------------------------
# Cash Advance settlement
#
# A paid Cash Advance is settled by a settlement report: a copy of the advance
# whose lines are fixed (same category, date, currency and rate) and where the
# employee only enters the actual amount spent per line (zero allowed). The
# difference decides who pays whom (ExpenseReport.amount_due).
# ---------------------------------------------------------------------------
def can_create_settlement(user, report: ExpenseReport) -> bool:
    return (report.is_cash_advance and report.status == S.PAID and acts_for(user, report.employee)
            and getattr(report, "settlement", None) is None)


def create_settlement(advance: ExpenseReport, user) -> ExpenseReport:
    """Create the settlement draft for a paid Cash Advance, pre-filled from it. Idempotent."""
    from django.db import IntegrityError, transaction

    existing = ExpenseReport.objects.filter(settles=advance).first()
    if existing is not None:
        return existing
    if not acts_for(user, advance.employee):
        raise PermissionDenied
    if not advance.is_cash_advance:
        raise ValidationError("Only a Cash Advance can be settled.")
    if advance.status != S.PAID:
        raise ValidationError("A Cash Advance can be settled once it has been paid.")
    try:
        with transaction.atomic():
            settlement = ExpenseReport(
                employee=advance.employee, transaction_type=advance.transaction_type, is_settlement=True,
                entered_by=user,
                settles=advance, tran_date=timezone.localdate(),
                purpose=f"Settlement of {advance.reference}: {advance.purpose}"[:999],
                custom_values=dict(advance.custom_values))   # custom fields carry over
            settlement.apply_employee_segments()
            settlement._change_reason = f"Settlement created for {advance.reference}"
            settlement.save()
            for line in advance.lines.order_by("expense_date", "id"):
                settlement.lines.create(
                    advance_line=line, expense_date=line.expense_date, category_id=line.category_id,
                    currency_id=line.currency_id, exchange_rate=line.exchange_rate, memo=line.memo,
                    amount=line.amount, custom_values=dict(line.custom_values))  # starts at the advance amount; the employee enters the actual
    except IntegrityError:  # created concurrently (e.g. double click)
        return ExpenseReport.objects.get(settles=advance)
    return settlement


def _check_settlement_lines(report: ExpenseReport):
    advance = report.settles
    if advance is None or not advance.is_cash_advance:
        raise ValidationError("A settlement must refer to a Cash Advance.")
    if advance.employee_id != report.employee_id:
        raise ValidationError("A settlement must be for the same employee and subsidiary as its Cash Advance.")
    expected = set(advance.lines.values_list("pk", flat=True))
    actual = list(report.lines.values_list("advance_line_id", flat=True))
    if None in actual or len(actual) != len(set(actual)) or set(actual) != expected:
        raise ValidationError("A settlement must have exactly the lines of its Cash Advance; "
                              "lines cannot be added or removed (enter 0 if nothing was spent).")
    if report.lines.filter(amount__lt=0).exists():
        raise ValidationError("Actual amounts cannot be negative.")



def approval_chain(report, chart=None):
    """Rows describing a rule-based chain for display (empty for the default routing)."""
    steps = routing.steps_of(report)
    if not steps:
        return []
    chart = chart or get_chart()
    current = routing.current_step(report)
    rows = []
    for step in steps:
        who, bounced = "", []
        if step.status == step.StepStatus.PENDING:
            approvers = routing.approvers_for(step, report, chart)
            if current is not None and step.sequence == current.sequence:
                from tenants.models import EmailSuppression

                people = [chart.users[u] for u in approvers.primary if u in chart.users]
                blocked = EmailSuppression.blocked(p.email for p in people)
                bounced = [chart.name(p) for p in people if (p.email or "").lower() in blocked]
            who = "Finance" if approvers.finance_fallback and not approvers.last_resort else (
                str(step.group) if step.approver_type == "group" and not approvers.last_resort
                else ", ".join(chart.name(chart.users[u]) for u in approvers.primary[:3] if u in chart.users))
        rows.append({
            "sequence": step.sequence, "label": step.label, "status": step.status,
            "status_display": step.get_status_display(),
            "current": current is not None and step.sequence == current.sequence,
            "approver": who, "acted_by": chart.name(step.acted_by) if step.acted_by_id else "",
            "on_behalf_of": chart.name(step.acted_on_behalf_of) if step.acted_on_behalf_of_id else "",
            "acted_at": step.acted_at, "note": step.note, "rule": step.rule_name, "bounced": bounced,
        })
    return rows


# ---------------------------------------------------------------------------
# Comments (Communication)
# ---------------------------------------------------------------------------
def can_comment(user, report) -> bool:
    """Anyone who may open the report: the employee, their delegates, approvers, Finance
    (unless the account turned comments off in Setup → Enable features)."""
    return enabled("comments") and user.is_authenticated and visible_reports(user).filter(pk=report.pk).exists()


def mentionable(report, user=None):
    """People who can be tagged (@) in a comment: everyone involved in the report or able to see every
    report, kept only if they can open this one. Sorted by name; `user` (the writer) left out."""
    from django.contrib.auth import get_user_model

    from tenants.models import Membership, Restriction

    from .models import ApprovalGroup

    cached = getattr(report, "_mentionable", None)
    if cached is None:
        User = get_user_model()
        ids = set()
        employee = report.employee
        if employee.user_id:
            ids.add(employee.user_id)
        ids |= set(employee.expense_delegates.values_list("pk", flat=True))
        if report.entered_by_id:
            ids.add(report.entered_by_id)
        boss, seen = employee.supervisor, set()
        while boss is not None and boss.pk not in seen and len(seen) < 6:   # the supervisor chain
            seen.add(boss.pk)
            if boss.user_id:
                ids.add(boss.user_id)
            boss = boss.supervisor
        for step in report.approval_steps.all():
            ids |= {i for i in (step.user_id, step.acted_by_id) if i}
            if step.group_id:
                ids |= set(step.group.members.values_list("pk", flat=True))
        if report.approved_by_id:
            ids.add(report.approved_by_id)
        finance = ApprovalGroup.finance()
        if finance:
            ids |= set(finance.members.values_list("pk", flat=True))
        ids |= set(report.comments.exclude(author=None).values_list("author_id", flat=True))
        ids |= set(Membership.objects.filter(is_active=True).filter(
            Q(is_admin=True) | Q(roles__restriction=Restriction.NONE)).values_list("user_id", flat=True))
        members = set(Membership.objects.filter(is_active=True, user_id__in=ids).values_list("user_id", flat=True))
        people = [u for u in User.objects.filter(pk__in=members, is_active=True)
                  if visible_reports(u).filter(pk=report.pk).exists()]
        cached = sorted(people, key=lambda u: display_name(u).lower())
        report._mentionable = cached
    return [u for u in cached if user is None or u.pk != user.pk]


def add_comment(report, user, text, parent=None, mentions=()):
    """A comment, or a reply to one (`parent`). `mentions`: ids of people tagged with @Name in the text;
    they get their own e-mail (only people who can open the report can be tagged)."""
    from .models import ReportComment

    if not enabled("comments"):
        raise ValidationError(_("Comments are turned off for this account."))
    text = (text or "").strip()
    if not text:
        raise ValidationError(_("Write a comment first."))
    if len(text) > 4000:
        raise ValidationError(_("A comment can have at most 4,000 characters."))
    if not can_comment(user, report):
        raise PermissionDenied
    if parent is not None:
        if not isinstance(parent, ReportComment):
            parent = ReportComment.objects.filter(pk=parent, report=report).first()
        if parent is None or parent.report_id != report.pk:
            raise ValidationError(_("The comment you reply to is not on this report."))
        parent = parent.parent or parent                   # replies stay one level deep
    wanted = {int(m) for m in mentions if str(m).isdigit()}
    tagged = [u for u in mentionable(report, user) if u.pk in wanted and f"@{display_name(u)}" in text]
    comment = ReportComment.objects.create(report=report, author=user, text=text, parent=parent)
    if tagged:
        comment.mentions.set(tagged)
        notify("mention", report, comment_id=comment.pk, author_id=user.pk, mention_ids=[u.pk for u in tagged])
    notify("comment", report, comment_id=comment.pk, author_id=user.pk, exclude_ids=[u.pk for u in tagged])
    return comment


def comment_participants(report, author_id=None, exclude_ids=()):
    """Who hears about a new comment: the employee, the delegate who entered it, current approvers,
    whoever approved it, earlier commenters and people tagged before, minus the author (and `exclude_ids`,
    e.g. people tagged in this comment, who get their own e-mail)."""
    users = []
    if report.employee.user_id:
        users.append(report.employee.user)
    if report.entered_by_id:
        users.append(report.entered_by)
    if report.status == S.PENDING_APPROVAL:
        users += approval_recipients(report)
    if report.approved_by_id:
        users.append(report.approved_by)
    users += [c.author for c in report.comments.select_related("author") if c.author_id]
    from django.contrib.auth import get_user_model

    users += list(get_user_model().objects.filter(pk__in=report.comments.values("mentions")))
    seen, out = set(exclude_ids or ()), []
    for u in users:
        if u and u.is_active and u.pk != author_id and u.pk not in seen and u.email:
            seen.add(u.pk)
            out.append(u)
    return out


# ---------------------------------------------------------------------------
# Bulk approval
# ---------------------------------------------------------------------------
def decide_many(user, report_ids, action, reason=""):
    """Approve or reject several reports; each one is checked on its own. Returns
    [{"report", "ok", "error"}] in the order given (unknown ids are reported, not skipped)."""
    if action not in ("approve", "reject"):
        raise ValidationError("Choose approve or reject.")
    if action == "reject" and not (reason or "").strip():
        raise ValidationError("Please give a reason for the rejection.")
    awaiting = {r.pk: r for r in reports_awaiting(user).filter(pk__in=list(report_ids))}
    results = []
    for pk in dict.fromkeys(report_ids):
        report = awaiting.get(pk)
        if report is None:
            results.append({"report": None, "id": pk, "ok": False, "error": "Not waiting for your approval."})
            continue
        try:
            if action == "approve":
                approve(report, user)
            else:
                reject(report, user, reason)
            report.refresh_from_db()          # e.g. posted to NetSuite meanwhile: its current reference
            results.append({"report": report, "id": pk, "ok": True, "error": ""})
        except PermissionDenied:
            results.append({"report": report, "id": pk, "ok": False, "error": "You may not approve this report."})
        except ValidationError as exc:
            results.append({"report": report, "id": pk, "ok": False, "error": " ".join(exc.messages)})
    return results

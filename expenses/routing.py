"""
Configurable approval routing.

* match_rule(report): first active ApprovalRule (by priority) whose conditions match.
* build_chain(report): on submit, copies the matching rule's steps onto the report
  (ReportApprovalStep). No match -> no steps -> the built-in default routing in
  services.py (direct supervisor, escalating, then Finance) applies unchanged.
* Each step's approver is worked out when it is that step's turn, from the org chart:
  a supervisor step follows the current hierarchy (with escalation), a group step
  accepts any active member, and anything that cannot be resolved goes to Finance.
"""
from dataclasses import dataclass, field
from decimal import Decimal

from .models import ApprovalRule, ApproverType, ReportApprovalStep
from django.utils.translation import gettext

ST = ReportApprovalStep.StepStatus


def match_rule(report, total=None):
    total = report.total if total is None else total
    for rule in ApprovalRule.objects.filter(is_active=True).prefetch_related("steps").order_by("priority", "id"):
        if rule.matches(report, total):
            return rule
    return None


def build_chain(report, chart):
    """Replace the report's chain with the steps of the matching rule (or none: default routing)."""
    report.approval_steps.all().delete()
    total = report.total
    rule = match_rule(report, total)
    if rule is None:
        return []
    author = chart.author_of(report.employee_id)
    planned, previous_user = [], None
    for rs in sorted(rule.steps.all(), key=lambda s: (s.sequence, s.id)):
        step = ReportApprovalStep(report=report, rule=rule, rule_name=rule.name, approver_type=rs.approver_type,
                                  user_id=rs.user_id, supervisor_level=rs.supervisor_level, group_id=rs.group_id)
        if rs.min_amount is not None and total <= rs.min_amount:
            step.status, step.note = ST.SKIPPED, f"Only needed above {rs.min_amount:,.2f}"
        elif step.approver_type == ApproverType.PERSON and step.user_id == author:
            # nobody approves their own report: their supervisor approves instead
            step.approver_type, step.user_id, step.supervisor_level = ApproverType.SUPERVISOR, None, 1
            step.note = "The named approver submitted the report; their supervisor approves instead"
        if step.status == ST.PENDING:
            single = _single_approver(step, report, chart)
            if single is not None and single == previous_user:
                step.status = ST.SKIPPED
                step.note = "; ".join(filter(None, [step.note, "Same approver as the previous step"]))
            else:
                previous_user = single
        planned.append(step)
    if planned and all(s.status == ST.SKIPPED for s in planned):
        planned[0].status, planned[0].note = ST.PENDING, "At least one approval is always required"
    for n, step in enumerate(planned, start=1):
        step.sequence = n
    ReportApprovalStep.objects.bulk_create(planned)
    return planned


def _single_approver(step, report, chart):
    if step.approver_type == ApproverType.PERSON:
        return step.user_id
    if step.approver_type == ApproverType.SUPERVISOR:
        return chart.supervisor_at_level(report.employee_id, step.supervisor_level)[0]
    return None


def steps_of(report):
    cache = getattr(report, "_prefetched_objects_cache", {})
    if "approval_steps" in cache:
        return sorted(cache["approval_steps"], key=lambda s: s.sequence)
    return list(report.approval_steps.order_by("sequence"))


def current_step(report):
    return next((s for s in steps_of(report) if s.status == ST.PENDING), None)


def position(report, step):
    """(n, m): step n of m counting the steps that need an approval."""
    counted = [s for s in steps_of(report) if s.status != ST.SKIPPED]
    return (counted.index(step) + 1 if step in counted else 1), len(counted)


@dataclass
class StepApprovers:
    primary: list = field(default_factory=list)   # user ids who approve this step
    person: int | None = None                     # the single person behind it (for delegation), if any
    finance_fallback: bool = False                # nobody available: Finance approves
    escalated: bool = False
    last_resort: str = ""                         # nobody else may: "supervisor" (up the chain) or "admin"

    @property
    def label(self) -> str:
        """Why these people approve, when it is a fallback (for chains and the rule tester)."""
        if self.last_resort == "supervisor":
            return "Escalated: nobody else can approve"
        if self.last_resort == "admin":
            return "Account administrator: nobody else can approve"
        return "Finance: no approver available" if self.finance_fallback else ""


def approvers_for(step, report, chart) -> StepApprovers:
    # Nobody approves their own report, and an expense delegate never approves what they entered.
    excluded = {chart.author_of(report.employee_id), getattr(report, "entered_by_id", None)} - {None}
    kind = step.approver_type
    result = StepApprovers()
    if kind == ApproverType.PERSON:
        if step.user_id and chart.user_active(step.user_id) and step.user_id not in excluded:
            result.primary, result.person = [step.user_id], step.user_id
    elif kind == ApproverType.SUPERVISOR:
        uid, result.escalated = chart.supervisor_at_level(report.employee_id, step.supervisor_level)
        if uid and uid not in excluded:
            result.primary, result.person = [uid], uid
    elif kind == ApproverType.GROUP:
        result.primary = [u for u in chart.group_members.get(step.group_id, [])
                          if chart.user_active(u) and u not in excluded]
    if kind == ApproverType.FINANCE or not result.primary:
        result.primary = [u for u in chart.finance_ids if u not in excluded]
        result.finance_fallback = kind != ApproverType.FINANCE
        result.person = None
    if not result.primary:
        # E.g. the only Finance member entered this report as an expense delegate: never leave it
        # without an approver. The supervisor chain first, then the account administrators.
        result.primary, result.last_resort = chart.last_resort(report.employee_id, excluded)
        result.finance_fallback = False
        result.person = result.primary[0] if result.last_resort == "supervisor" else None
    return result


def role(user, report, chart) -> str:
    """Why `user` may approve the report's current step; '' if they may not."""
    step = current_step(report)
    if step is None or chart.author_of(report.employee_id) == user.pk or report.entered_by_id == user.pk:
        return ""
    n, m = position(report, step)
    suffix = " " + gettext("(step %(n)s of %(m)s)") % {"n": n, "m": m} if m > 1 else ""
    who = approvers_for(step, report, chart)
    if who.last_resort and user.pk in who.primary:
        return who.label + suffix
    if user.pk in who.primary and not who.finance_fallback:
        if step.approver_type == ApproverType.PERSON:
            label = gettext("Named approver")
        elif step.approver_type == ApproverType.SUPERVISOR:
            if who.escalated:
                label = gettext("Escalated: supervisor unavailable") if step.supervisor_level == 1 else \
                    gettext("Escalated: supervisor level %(n)s unavailable") % {"n": step.supervisor_level}
            else:
                label = gettext("Direct supervisor") if step.supervisor_level == 1 else \
                    gettext("Supervisor level %(n)s") % {"n": step.supervisor_level}
        elif step.approver_type == ApproverType.GROUP:
            label = gettext("%(group)s member") % {"group": step.group}
        else:
            label = gettext("Finance")
        return label + suffix
    if who.person and user.pk in chart.delegates.get(who.person, []):
        return gettext("Delegated by %(name)s") % {"name": chart.name(chart.users.get(who.person))} + suffix
    if who.finance_fallback and user.pk in who.primary:
        return gettext("Finance: no approver available") + suffix
    return ""


def recipients(report, chart):
    """Users to notify for the current step (approvers and their active delegates)."""
    step = current_step(report)
    if step is None:
        return []
    who = approvers_for(step, report, chart)
    excluded = {chart.author_of(report.employee_id), getattr(report, "entered_by_id", None)}
    ids = list(who.primary)
    if who.person:
        ids += [d for d in chart.delegates.get(who.person, []) if chart.user_active(d) and d not in excluded]
    return [chart.users[i] for i in dict.fromkeys(ids) if i in chart.users]


def preview(employee, transaction_type=None, is_settlement=False, total=Decimal("0"), chart=None, custom_values=None):
    """For the rule tester: which rule applies and who would approve, without saving anything."""
    from .models import ExpenseReport
    from .org import get_chart

    chart = chart or get_chart()
    report = ExpenseReport(employee=employee, transaction_type=transaction_type, is_settlement=is_settlement,
                           custom_values=custom_values or {})
    report.apply_employee_segments()
    rule = match_rule(report, total)
    if rule is None:
        fallback = default_approvers(report, chart)
        who = "Finance" if fallback.kind == "finance" else ", ".join(
            chart.name(chart.users[u]) for u in fallback.ids[:5] if u in chart.users) or "–"
        return None, [{"label": "Supervisor (default)", "approver": who, "status": "pending",
                       "note": fallback.note}]
    rows, previous = [], None
    for rs in sorted(rule.steps.all(), key=lambda s: (s.sequence, s.id)):
        step = ReportApprovalStep(approver_type=rs.approver_type, user_id=rs.user_id,
                                  supervisor_level=rs.supervisor_level, group_id=rs.group_id)
        step.user, step.group = rs.user, rs.group
        note, status = "", "pending"
        if rs.min_amount is not None and total <= rs.min_amount:
            status, note = "skipped", f"only needed above {rs.min_amount:,.2f}"
        elif rs.approver_type == ApproverType.PERSON and rs.user_id == chart.author_of(employee.pk):
            step.approver_type, step.user_id, step.user = ApproverType.SUPERVISOR, None, None
            note = "named approver is the employee: their supervisor approves"
        who = approvers_for(step, report, chart)
        single = who.person
        if status == "pending" and single is not None and single == previous:
            status, note = "skipped", "same approver as the previous step"
        elif status == "pending":
            previous = single
        names = ", ".join(chart.name(chart.users[u]) for u in who.primary[:5] if u in chart.users)
        if who.finance_fallback:
            note = (note + "; " if note else "") + "nobody available: goes to Finance"
        elif who.last_resort:
            note = (note + "; " if note else "") + who.label.lower()
        rows.append({"label": step.label, "approver": names or "–", "status": status, "note": note})
    return rule, rows


@dataclass
class DefaultApprovers:
    """Who approves a report no rule matched: kind is "supervisor", "finance" or "admin"."""
    kind: str
    ids: list
    escalated: bool = False

    @property
    def note(self) -> str:
        if self.kind == "finance":
            return "no supervisor available: goes to Finance"
        if self.kind == "admin":
            return "account administrator: nobody else can approve"
        return "escalated past unavailable supervisors" if self.escalated else ""


def default_approvers(report, chart) -> DefaultApprovers:
    """
    Default routing (no rule): the first available supervisor up the chain, then the Finance group,
    then the account administrators. The employee and the expense delegate who entered the report
    are never among them.
    """
    excluded = {chart.author_of(report.employee_id), getattr(report, "entered_by_id", None)} - {None}
    uid, escalated = chart.available_supervisor(report.employee_id, excluded)
    if uid is not None:
        return DefaultApprovers("supervisor", [uid], escalated)
    finance = [u for u in chart.finance_ids if u not in excluded]
    if finance:
        return DefaultApprovers("finance", finance)
    ids, kind = chart.last_resort(report.employee_id, excluded)
    return DefaultApprovers(kind or "admin", ids)

"""
In-memory view of the organisation for approval routing, visibility and names.

Building it costs a handful of queries (employees, users, Finance users, active
delegations). Inside a web or API request it is built once and reused
(OrgChartMiddleware); elsewhere (background jobs, tests, shell) every
get_chart() call builds a fresh one, so changes are always seen there.
"""
import contextvars
from dataclasses import dataclass, field

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone

_request_scope = contextvars.ContextVar("org_chart_scope", default=None)


@dataclass
class Emp:
    id: int
    supervisor_id: int | None
    user_id: int | None
    is_active: bool
    name: str


@dataclass
class OrgChart:
    employees: dict = field(default_factory=dict)          # employee id -> Emp
    children: dict = field(default_factory=dict)           # employee id -> [employee ids]
    by_user: dict = field(default_factory=dict)            # user id -> [employee ids]
    users: dict = field(default_factory=dict)              # user id -> User
    finance_ids: list = field(default_factory=list)        # active users with approve_any_expensereport
    delegates: dict = field(default_factory=dict)          # delegator user id -> [delegate user ids]
    delegators: dict = field(default_factory=dict)         # delegate user id -> [delegator user ids]
    group_members: dict = field(default_factory=dict)      # approval group id -> [user ids]

    @classmethod
    def build(cls):
        from django.contrib.auth.models import Permission

        from .models import ApprovalDelegation, ApprovalGroup, Employee

        chart = cls()
        for row in Employee.objects.values("id", "supervisor_id", "user_id", "is_active", "name"):
            emp = Emp(**row)
            chart.employees[emp.id] = emp
            if emp.supervisor_id:
                chart.children.setdefault(emp.supervisor_id, []).append(emp.id)
            if emp.user_id:
                chart.by_user.setdefault(emp.user_id, []).append(emp.id)

        perm = Permission.objects.filter(codename="approve_any_expensereport",
                                         content_type__app_label="expenses").first()
        User = get_user_model()
        finance = User.objects.filter(is_active=True).filter(
            Q(user_permissions=perm) | Q(groups__permissions=perm) | Q(is_superuser=True)).distinct() \
            if perm else User.objects.none()
        today = timezone.localdate()
        delegations = list(ApprovalDelegation.objects.filter(start_date__lte=today, end_date__gte=today)
                           .values_list("delegator_id", "delegate_id"))
        for group_id, user_id in ApprovalGroup.members.through.objects.values_list("approvalgroup_id", "user_id"):
            chart.group_members.setdefault(group_id, []).append(user_id)
        from .models import ApprovalRuleStep, ReportApprovalStep
        named = set(ApprovalRuleStep.objects.exclude(user=None).values_list("user_id", flat=True)) \
            | set(ReportApprovalStep.objects.filter(status="pending").exclude(user=None)
                  .values_list("user_id", flat=True))            # people named in approval rules / chains
        wanted = set(chart.by_user) | {u for pair in delegations for u in pair} \
            | {u for members in chart.group_members.values() for u in members} | named
        for user in User.objects.filter(Q(pk__in=wanted) | Q(pk__in=finance.values("pk"))):
            chart.users[user.pk] = user
        chart.finance_ids = sorted(finance.values_list("pk", flat=True))
        for delegator, delegate in delegations:
            chart.delegates.setdefault(delegator, []).append(delegate)
            chart.delegators.setdefault(delegate, []).append(delegator)
        return chart

    # --- people ----------------------------------------------------------------
    def user_active(self, user_id) -> bool:
        user = self.users.get(user_id)
        return bool(user and user.is_active)

    def name(self, user) -> str:
        """NetSuite employee name (active record first), else full name, else username."""
        if user is None:
            return ""
        records = [self.employees[e] for e in self.by_user.get(user.pk, [])]
        records.sort(key=lambda e: (not e.is_active, e.id))
        return (records[0].name if records else "") or user.get_full_name() or user.get_username()

    # --- hierarchy ---------------------------------------------------------------
    def subordinates(self, user_id) -> frozenset:
        own = set(self.by_user.get(user_id, []))
        seen, frontier = set(own), set(own)
        while frontier:
            nxt = {c for e in frontier for c in self.children.get(e, []) if c not in seen}
            seen |= nxt
            frontier = nxt
        return frozenset(seen - own)

    def author_of(self, employee_id):
        emp = self.employees.get(employee_id)
        return emp.user_id if emp else None

    def responsible_approver(self, employee_id):
        """(user id, escalated) of the first available supervisor up the chain, or (None, False)."""
        return self.supervisor_at_level(employee_id, 1)

    def supervisor_at_level(self, employee_id, level=1):
        """
        (user id, escalated) of the level-th available supervisor up the chain
        (1 = direct supervisor). Unavailable people (inactive in NetSuite, no or a
        disabled login, the employee themselves) are passed over, which counts as
        escalation. (None, False) if the chain ends first.
        """
        author = self.author_of(employee_id)
        emp = self.employees.get(employee_id)
        current = self.employees.get(emp.supervisor_id) if emp and emp.supervisor_id else None
        seen, escalated, found = set(), False, 0
        while current is not None and current.id not in seen:
            seen.add(current.id)
            if current.is_active and current.user_id and self.user_active(current.user_id) \
                    and current.user_id != author:
                found += 1
                if found == level:
                    return current.user_id, escalated
            else:
                escalated = True
            current = self.employees.get(current.supervisor_id) if current.supervisor_id else None
        return None, False


class OrgChartMiddleware:
    """Builds the org chart at most once per request (lazily, only when used)."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = _request_scope.set({})
        try:
            return self.get_response(request)
        finally:
            _request_scope.reset(token)


def get_chart() -> OrgChart:
    scope = _request_scope.get()
    if scope is None:
        return OrgChart.build()
    if "chart" not in scope:
        scope["chart"] = OrgChart.build()
    return scope["chart"]

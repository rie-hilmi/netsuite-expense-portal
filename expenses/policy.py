"""
Expense policy: one place for the rules, used by the web pages, the API and submit().

Errors block submission. Warnings are shown to the employee and the approver,
who decides.
"""
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from django.utils.formats import date_format, number_format
from django.utils.translation import gettext as _

from .models import AccountingPeriod, CategoryLimit, ExpenseLine, ExpenseReport
from .rates import base_currency_for, lookup


@dataclass
class PolicyResult:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def as_dict(self):
        return {"errors": self.errors, "warnings": self.warnings}


def _money(value: Decimal, currency) -> str:
    """1,234.50 USD (in the active language's number format)."""
    return f"{number_format(value, 2, force_grouping=True)} {currency or ''}".strip()


def _d(day) -> str:
    return date_format(day, "d M Y")


def period_for(day):
    return AccountingPeriod.objects.filter(start_date__lte=day, end_date__gte=day).first()


class _Context:
    """Reference data loaded once for a whole batch of reports."""

    def __init__(self, reports):
        self.today = timezone.localdate()
        self.limits = _load_limits()
        from . import custom_fields as cf
        from .models import CustomField
        self.header_fields = cf.definitions(CustomField.Scope.HEADER)
        self.line_fields = cf.definitions(CustomField.Scope.LINE)
        self.periods = list(AccountingPeriod.objects.all())
        self._rates = {}
        self.lines = {r.pk: _lines(r) for r in reports}
        self.duplicates = _duplicate_index(reports, self.lines)
        # Cash advance controls: the employees' other open advances, in one query
        advances = [r for r in reports if r.is_cash_advance and not r.is_settlement
                    and r.status in (ExpenseReport.Status.DRAFT, ExpenseReport.Status.PENDING_APPROVAL)]
        self.advance_policy = None
        self.open_advances = {}
        if advances:
            from .advances import open_advances
            from .models import AdvancePolicy

            self.advance_policy = AdvancePolicy.objects.first()
            if self.advance_policy and self.advance_policy.is_active:
                self.open_advances = open_advances({r.employee_id for r in advances})

        # Budgets (Setup → Budgets): only for reports that can still be submitted or approved
        self.budgets = None
        from tenants.features import enabled

        if enabled("budgets") and any(r.status in (ExpenseReport.Status.DRAFT, ExpenseReport.Status.PENDING_APPROVAL)
                                      for r in reports):
            from .budgets import Budgets

            self.budgets = Budgets()

    def period(self, day):
        return next((p for p in self.periods if p.start_date <= day <= p.end_date), None)

    def rate(self, currency, base, day):
        key = (currency.pk, base.pk, day)
        if key not in self._rates:
            self._rates[key] = lookup(currency, base, day)
        return self._rates[key]


@dataclass
class _Limit:
    max_amount: Decimal
    blocking: bool
    departments: frozenset
    classes: frozenset
    locations: frozenset
    scope: str
    conditions: dict = field(default_factory=dict)      # header custom field values (custom_fields.py)

    @property
    def specificity(self) -> int:
        return sum(1 for ids in (self.departments, self.classes, self.locations) if ids) + len(self.conditions)

    def matches(self, report) -> bool:
        from .custom_fields import conditions_match

        return all(not ids or value in ids for ids, value in (
            (self.departments, report.department_id),
            (self.classes, report.ns_class_id),
            (self.locations, report.location_id),
        )) and conditions_match(self.conditions, getattr(report, "custom_values", None))


def _load_limits():
    """{(category_id, currency_id): [_Limit, ...]} in three queries, whatever the number of limits."""
    limits = {}
    qs = CategoryLimit.objects.prefetch_related("departments", "classes", "locations")
    for l in qs:
        deps, classes, locs = list(l.departments.all()), list(l.classes.all()), list(l.locations.all())
        scope = "; ".join(", ".join(o.name for o in objs) for objs in (deps, classes, locs) if objs)
        if l.custom_conditions:
            from .custom_fields import describe_conditions

            scope = "; ".join(filter(None, [scope, describe_conditions(l.custom_conditions)]))
        limits.setdefault((l.category_id, l.currency_id), []).append(_Limit(
            l.max_amount, l.blocking, frozenset(o.pk for o in deps), frozenset(o.pk for o in classes),
            frozenset(o.pk for o in locs), scope, dict(l.custom_conditions or {})))
    return limits


def applicable_limit(candidates, report):
    """The most specific matching limit; on a tie, the lowest maximum."""
    matching = [l for l in candidates if l.matches(report)]
    if not matching:
        return None
    return min(matching, key=lambda l: (-l.specificity, l.max_amount))


def _lines(report):
    """Use lines prefetched by the caller (prefetch_related('lines__category', ...)) when available."""
    cache = getattr(report, "_prefetched_objects_cache", {})
    if "lines" in cache:
        return list(cache["lines"])
    return list(report.lines.select_related("category", "currency"))


def _person_key(report):
    return ("user", report.employee.user_id) if report.employee.user_id else ("employee", report.employee_id)


def _duplicate_index(reports, lines_by_report):
    """One query for all candidate duplicates of all lines in the batch."""
    keys = {(l.category_id, l.expense_date, l.amount, l.currency_id) for ls in lines_by_report.values() for l in ls}
    if not keys:
        return {}
    user_ids = {r.employee.user_id for r in reports if r.employee.user_id}
    employee_ids = {r.employee_id for r in reports if not r.employee.user_id}
    who = Q(report__employee__user_id__in=user_ids) | Q(report__employee_id__in=employee_ids)
    candidates = ExpenseLine.objects.filter(who).filter(
        expense_date__in={k[1] for k in keys}, category_id__in={k[0] for k in keys}
    ).select_related("report__employee").only(
        "id", "category_id", "expense_date", "amount", "currency_id", "report_id", "report__ns_tran_id",
        "advance_line_id",
        "report__employee__user_id", "report__employee_id")
    index = {}
    for c in candidates:
        r = c.report
        person = ("user", r.employee.user_id) if r.employee.user_id else ("employee", r.employee_id)
        index.setdefault((person, c.category_id, c.expense_date, c.amount, c.currency_id), []).append(c)
    return index


def check(report: ExpenseReport) -> PolicyResult:
    return check_many([report])[report.pk]


def check_many(reports) -> dict:
    """Policy results for several reports with a fixed number of queries (no per-report queries)."""
    reports = list(reports)
    ctx = _Context(reports)
    return {report.pk: _check(report, ctx) for report in reports}


def _check(report: ExpenseReport, ctx: _Context) -> PolicyResult:
    result = PolicyResult()
    today = ctx.today
    base = base_currency_for(report)
    lines = ctx.lines[report.pk]

    # --- report date ---------------------------------------------------------
    if report.tran_date > today:
        result.errors.append(_("The report date %(date)s is in the future.") % {"date": _d(report.tran_date)})
    period = ctx.period(report.tran_date)
    if period and not period.accepts_expense_reports:
        result.errors.append(
            _("The report date falls in %(period)s, which is closed for expense reports in NetSuite. "
              "Use a date in an open period, e.g. today.") % {"period": period.name})

    # --- lines -------------------------------------------------------------------
    max_age = settings.EXPENSE_MAX_AGE_DAYS
    # A Cash Advance is a plan (future dates are expected); a settlement keeps the advance's dates.
    check_dates = not (report.is_cash_advance or report.is_settlement)
    for n, line in enumerate(lines, start=1):
        label = _("Line %(n)s (%(category)s, %(date)s)") % {"n": n, "category": line.category, "date": _d(line.expense_date)}
        if check_dates and line.expense_date > today:
            result.errors.append(_("%(line)s: the expense date is in the future.") % {"line": label})
        elif check_dates and max_age and line.expense_date < today - timedelta(days=max_age):
            result.errors.append(_("%(line)s: expenses older than %(days)s days cannot be claimed.") % {"line": label, "days": max_age})
        if line.category.requires_receipt and not line.receipt and line.amount > 0 \
                and not line.allowance_rate_id \
                and not report.is_cash_advance:  # receipts come with the settlement, not the advance
            result.errors.append(_("%(line)s: a receipt is required.") % {"line": label})

        limit = None if line.allowance_rate_id else \
            applicable_limit(ctx.limits.get((line.category_id, base.pk if base else None), ()), report)
        if limit is not None and line.base_amount > limit.max_amount:
            scope = f" ({limit.scope})" if limit.scope else ""
            message = _("%(line)s: %(amount)s is over the %(category)s limit%(scope)s of %(limit)s.") % {
                "line": label, "amount": _money(line.base_amount, base), "category": line.category, "scope": scope,
                "limit": _money(limit.max_amount, base)}
            if limit.blocking:
                result.errors.append(message + " " + _("Reduce the amount to submit."))
            else:
                result.warnings.append(message)

        if base and line.currency_id != base.pk:
            ns = ctx.rate(line.currency, base, line.expense_date)
            if ns.rate and abs(line.exchange_rate - ns.rate) / ns.rate > Decimal(str(settings.EXPENSE_RATE_TOLERANCE)):
                result.warnings.append(
                    _("%(line)s: exchange rate %(rate)s differs from NetSuite's %(ns)s by more than %(pct)s.") % {
                        "line": label, "rate": f"{line.exchange_rate.normalize():f}", "ns": f"{ns.rate.normalize():f}",
                        "pct": f"{settings.EXPENSE_RATE_TOLERANCE:.0%}"})

    # --- budgets (Setup → Budgets) -------------------------------------------------------
    if ctx.budgets is not None and report.status in (ExpenseReport.Status.DRAFT, ExpenseReport.Status.PENDING_APPROVAL):
        from .budgets import problems as budget_problems

        errors, warnings = budget_problems(report, lines, base, ctx.budgets, _money)
        result.errors.extend(errors)
        result.warnings.extend(warnings)

    # --- cash advance controls (Setup → Cash advance policy) ---------------------------
    if ctx.advance_policy is not None and report.is_cash_advance and not report.is_settlement \
            and report.status in (ExpenseReport.Status.DRAFT, ExpenseReport.Status.PENDING_APPROVAL):
        from .advances import problems

        others = [a for a in ctx.open_advances.get(report.employee_id, []) if a.pk != report.pk]
        amount = sum((line.base_amount for line in lines), Decimal("0"))
        found = problems(report, ctx.advance_policy, others, amount, base, today, _money)
        # Before submitting they block (when the policy says so); approvers see them as information.
        if ctx.advance_policy.blocking and report.status == ExpenseReport.Status.DRAFT:
            result.errors.extend(found)
        else:
            result.warnings.extend(found)

    # --- custom fields required by the account (e.g. mandatory in NetSuite) ----------
    from . import custom_fields as cf
    for cf_field in cf.missing_required(ctx.header_fields, report.custom_values, report.transaction_type_id):
        result.errors.append(_("%(field)s is required.") % {"field": cf_field.label})
    for n, line in enumerate(lines, start=1):
        if report.is_settlement and line.amount == 0:
            continue
        for line_field in cf.missing_required(ctx.line_fields, line.custom_values, report.transaction_type_id):
            result.errors.append(_("Line %(n)s: %(field)s is required.") % {"n": n, "field": line_field.label})

    # --- settlement: returning the unspent advance --------------------------------
    if report.is_settlement and report.settles_id and report.amount_to_return > 0 \
            and not (report.return_payment_date and report.return_proof):
        missing = _(" and ").join(x for x, ok in ((_("the payment date"), report.return_payment_date),
                                                  (_("the transfer proof"), report.return_proof)) if not ok)
        result.warnings.append(
            _("%(amount)s of the advance is to be returned, but %(missing)s of the return is missing.") % {
                "amount": _money(report.amount_to_return, base), "missing": missing})

    # --- possible duplicates -----------------------------------------------------
    person = _person_key(report)
    for n, line in enumerate(lines, start=1):
        if line.amount == 0:
            continue
        same = [c for c in ctx.duplicates.get(
            (person, line.category_id, line.expense_date, line.amount, line.currency_id), [])
                if c.pk != line.pk and c.pk != line.advance_line_id          # a settlement copies its advance
                and not (report.is_cash_advance and c.report_id and c.advance_line_id == line.pk)]
        if same:
            other = min(same, key=lambda c: c.pk)
            where = _("this report") if other.report_id == report.pk else other.report.reference
            result.warnings.append(
                _("Line %(n)s: possible duplicate – the same %(category)s amount on %(date)s is already in "
                  "%(where)s.") % {"n": n, "category": line.category, "date": _d(line.expense_date), "where": where})
    return result

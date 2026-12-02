"""
Budgets (Setup → Budgets): checked before submitting, like category limits (policy.py), and shown on the
dashboard (budget against actual).

A budget applies to a report when the report is dated in the budget's year, its subsidiary currency is the
budget's currency, and its subsidiary / department / class / location are the budget's (or one of their
children). With a category, only the report's lines of that category count.
"""
from decimal import Decimal

from django.db.models import Q
from django.utils.formats import number_format
from django.utils.translation import gettext as _

from . import analytics
from .models import Budget, Department, Location, NsClass, Subsidiary

MODELS = {"subsidiary": Subsidiary, "department": Department, "ns_class": NsClass, "location": Location}


class Budgets:
    """The active budgets and their usage, loaded once per batch of reports (policy context)."""

    def __init__(self, year=None):
        qs = Budget.objects.filter(is_active=True).select_related("currency", "category")
        if year is not None:
            qs = qs.filter(year=year)
        self.items = list(qs)
        self._trees = {}
        self._used = {}

    def descendants(self, field, pk):
        key = (field, pk)
        if key not in self._trees:
            model = MODELS[field]
            parents = dict(model.objects.values_list("pk", "parent_id"))
            found, frontier = {pk}, {pk}
            while frontier:
                frontier = {child for child, parent in parents.items() if parent in frontier} - found
                found |= frontier
            self._trees[key] = found
        return self._trees[key]

    def applies(self, budget, report, currency_id) -> bool:
        if budget.year != report.tran_date.year or budget.currency_id != currency_id:
            return False
        for field in Budget.SEGMENTS:
            wanted = getattr(budget, field + "_id")
            if wanted is not None and getattr(report, field + "_id") not in self.descendants(field, wanted):
                return False
        return True

    def segment_filter(self, budget) -> Q:
        q = Q(report__subsidiary__currency_id=budget.currency_id)
        for field in Budget.SEGMENTS:
            wanted = getattr(budget, field + "_id")
            if wanted is not None:
                q &= Q(**{f"report__{field}_id__in": self.descendants(field, wanted)})
        if budget.category_id:
            q &= Q(category_id=budget.category_id)
        return q

    def used(self, budget, day, exclude_report=None) -> Decimal:
        """Spending against the budget in the period containing `day` (optionally without one report)."""
        start, end = analytics.period_bounds(budget.period, day)
        key = (budget.pk, start)
        if key not in self._used:
            lines = analytics.spending_lines().filter(self.segment_filter(budget),
                                                      report__tran_date__range=(start, end))
            by_report = {}
            for report_id, amount, rate in lines.values_list("report_id", "amount", "exchange_rate"):
                by_report[report_id] = by_report.get(report_id, Decimal("0")) + amount * rate
            self._used[key] = by_report
        by_report = self._used[key]
        return sum((v for k, v in by_report.items() if k != exclude_report), Decimal("0")).quantize(Decimal("0.01"))


def report_amount(budget, lines) -> Decimal:
    return sum((l.amount * l.exchange_rate for l in lines if not budget.category_id or l.category_id == budget.category_id),
               Decimal("0")).quantize(Decimal("0.01"))


def problems(report, lines, base, budgets: Budgets, money):
    """(errors, warnings) for submitting `report`."""
    errors, warnings = [], []
    if base is None or not budgets.items:
        return errors, warnings
    from .models import ExpenseReport

    for budget in budgets.items:
        if not budgets.applies(budget, report, base.pk):
            continue
        mine = report_amount(budget, lines)
        if mine <= 0:
            continue
        used = budgets.used(budget, report.tran_date, exclude_report=report.pk)
        if used + mine <= budget.amount:
            continue
        message = _("Budget %(name)s (%(period)s): %(used)s of %(amount)s is already used; this report adds "
                    "%(mine)s, %(over)s over budget.") % {
            "name": budget.name, "period": analytics.period_label(budget.period, report.tran_date),
            "used": money(used, base), "amount": money(budget.amount, base), "mine": money(mine, base),
            "over": money(used + mine - budget.amount, base)}
        if budget.blocking and report.status == ExpenseReport.Status.DRAFT:
            errors.append(message)
        else:
            warnings.append(message)
    return errors, warnings


def overview(year, reports=None):
    """Budget against actual for the dashboard: one row per active budget and its current period."""
    from django.utils import timezone

    today = timezone.localdate()
    day = today if today.year == year else today.replace(year=year, month=12, day=31)
    budgets = Budgets(year)
    rows = []
    for budget in budgets.items:
        used = budgets.used(budget, day)
        pct = int(used * 100 / budget.amount) if budget.amount else 0
        rows.append({"budget": budget, "period": analytics.period_label(budget.period, day), "used": used,
                     "left": budget.amount - used, "pct": pct, "over": used > budget.amount,
                     "amount_text": number_format(budget.amount, 2, force_grouping=True)})
    return rows

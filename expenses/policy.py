"""
Expense policy: one place for the rules, used by the web pages, the API and submit().

Errors block submission. Warnings are shown to the employee and the approver,
who decides.
"""
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.utils import timezone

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
    return f"{value:,.2f} {currency or ''}".strip()


def period_for(day):
    return AccountingPeriod.objects.filter(start_date__lte=day, end_date__gte=day).first()


def check(report: ExpenseReport) -> PolicyResult:
    result = PolicyResult()
    today = timezone.localdate()
    base = base_currency_for(report)
    lines = list(report.lines.select_related("category", "currency"))

    # --- report date ---------------------------------------------------------
    if report.tran_date > today:
        result.errors.append(f"The report date {report.tran_date:%d %b %Y} is in the future.")
    period = period_for(report.tran_date)
    if period and not period.accepts_expense_reports:
        result.errors.append(
            f"The report date falls in {period.name}, which is closed for expense reports in NetSuite. "
            "Use a date in an open period, e.g. today.")

    # --- lines -------------------------------------------------------------------
    max_age = settings.EXPENSE_MAX_AGE_DAYS
    limits = {(l.category_id, l.currency_id): l.max_amount for l in CategoryLimit.objects.all()}
    for n, line in enumerate(lines, start=1):
        label = f"Line {n} ({line.category}, {line.expense_date:%d %b %Y})"
        if line.expense_date > today:
            result.errors.append(f"{label}: the expense date is in the future.")
        elif max_age and line.expense_date < today - timedelta(days=max_age):
            result.errors.append(f"{label}: expenses older than {max_age} days cannot be claimed.")
        if line.category.requires_receipt and not line.receipt:
            result.errors.append(f"{label}: a receipt is required.")

        limit = limits.get((line.category_id, base.pk if base else None))
        if limit is not None and line.base_amount > limit:
            result.warnings.append(
                f"{label}: {_money(line.base_amount, base)} is over the {line.category} limit of "
                f"{_money(limit, base)}.")

        if base and line.currency_id != base.pk:
            ns = lookup(line.currency, base, line.expense_date)
            if ns.rate and abs(line.exchange_rate - ns.rate) / ns.rate > Decimal(str(settings.EXPENSE_RATE_TOLERANCE)):
                result.warnings.append(
                    f"{label}: exchange rate {line.exchange_rate.normalize():f} differs from NetSuite's "
                    f"{ns.rate.normalize():f} by more than {settings.EXPENSE_RATE_TOLERANCE:.0%}.")

    # --- possible duplicates -----------------------------------------------------
    for n, line in enumerate(lines, start=1):
        same = ExpenseLine.objects.filter(
            report__employee__user=report.employee.user_id, category_id=line.category_id,
            expense_date=line.expense_date, amount=line.amount, currency_id=line.currency_id,
        ).exclude(pk=line.pk).select_related("report")
        if report.employee.user_id is None:
            same = same.filter(report__employee=report.employee)
        other = same.first()
        if other is not None:
            where = "this report" if other.report_id == report.pk else other.report.reference
            result.warnings.append(
                f"Line {n}: possible duplicate – the same {line.category} amount on "
                f"{line.expense_date:%d %b %Y} is already in {where}.")
    return result

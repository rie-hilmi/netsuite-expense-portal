"""
Spending figures shared by the dashboard and budgets.

"Spending" = expense lines of reports that were submitted (Pending Approval, Approved or Paid), in the
subsidiary currency (amount × exchange rate). A Cash Advance counts until its settlement is submitted; from then
the settlement's actual amounts count instead, so nothing is counted twice.
"""
from datetime import date
from decimal import Decimal

from django.db.models import DecimalField, ExpressionWrapper, F, Q, Sum

from .models import ExpenseLine, ExpenseReport, ExpenseTransactionType  # noqa: F401 (ExpenseLine used by callers)

S = ExpenseReport.Status
SPENT = (S.PENDING_APPROVAL, S.APPROVED, S.PAID)
BASE = ExpressionWrapper(F("amount") * F("exchange_rate"), output_field=DecimalField(max_digits=20, decimal_places=6))


def counted_reports(reports=None):
    """Reports whose lines count as spending (a queryset of ExpenseReport)."""
    qs = reports if reports is not None else ExpenseReport.objects.all()
    settled_advance = Q(transaction_type__kind=ExpenseTransactionType.Kind.CASH_ADVANCE, is_settlement=False,
                        settlement__status__in=SPENT)
    return qs.filter(status__in=SPENT).exclude(settled_advance)


def spending_lines(reports=None):
    return ExpenseLine.objects.filter(report__in=counted_reports(reports).values("pk"))


def total(lines) -> Decimal:
    return (lines.aggregate(t=Sum(BASE))["t"] or Decimal("0")).quantize(Decimal("0.01"))


# --- periods ---------------------------------------------------------------------------------------------
def period_bounds(kind: str, day: date):
    """(first day, last day) of the month / quarter / year containing `day`."""
    from datetime import timedelta

    if kind == "year":
        return date(day.year, 1, 1), date(day.year, 12, 31)
    first_month = day.month if kind == "month" else 3 * ((day.month - 1) // 3) + 1
    last_month = first_month + (0 if kind == "month" else 2)
    following = date(day.year + last_month // 12, last_month % 12 + 1, 1)
    return date(day.year, first_month, 1), following - timedelta(days=1)


def period_label(kind: str, day: date) -> str:
    from django.utils.formats import date_format

    if kind == "year":
        return str(day.year)
    if kind == "quarter":
        return f"Q{(day.month - 1) // 3 + 1} {day.year}"
    return date_format(day, "M Y")

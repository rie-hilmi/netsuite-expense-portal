"""
Recurring reports: a monthly template (from an existing report) that creates a Draft by itself on a chosen day,
e.g. phone, internet or parking. The employee checks it, attaches receipts and submits as usual.
"""
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from .models import Currency, ExpenseCategory, ExpenseLine, ExpenseReport, RecurringReport


def next_occurrence(day_of_month: int, after: date) -> date:
    """The next date with that day of the month strictly after `after`."""
    candidate = after.replace(day=day_of_month)
    if candidate > after:
        return candidate
    month = after.month % 12 + 1
    return date(after.year + (after.month == 12), month, day_of_month)


def from_report(report, user, day_of_month=None) -> RecurringReport:
    day = day_of_month or min(report.tran_date.day, 28)
    lines = [{"category": l.category_id, "memo": l.memo, "amount": str(l.amount), "currency": l.currency_id,
              "custom_values": l.custom_values or {}}
             for l in report.lines.all() if not l.paid_by_company and not l.allowance_rate_id]
    return RecurringReport.objects.create(
        employee=report.employee, created_by=user, transaction_type=report.transaction_type, purpose=report.purpose,
        lines=lines, custom_values=report.custom_values or {}, day_of_month=day,
        next_date=next_occurrence(day, timezone.localdate()))


def create_draft(recurring: RecurringReport, on: date) -> ExpenseReport:
    from .rates import lookup

    with transaction.atomic():
        report = ExpenseReport(employee=recurring.employee, entered_by=recurring.created_by,
                               transaction_type=recurring.transaction_type, purpose=recurring.purpose,
                               custom_values=recurring.custom_values or {}, tran_date=on)
        report.apply_employee_segments()
        report.save()
        base = report.currency
        categories = ExpenseCategory.objects.in_bulk([l["category"] for l in recurring.lines])
        currencies = Currency.objects.in_bulk([l["currency"] for l in recurring.lines])
        for spec in recurring.lines:
            category, currency = categories.get(spec["category"]), currencies.get(spec["currency"])
            if category is None or currency is None:
                continue
            rate = lookup(currency, base, on).rate or Decimal("1")
            ExpenseLine.objects.create(report=report, category=category, memo=spec.get("memo", ""), expense_date=on,
                                       currency=currency, amount=Decimal(spec["amount"]), exchange_rate=rate,
                                       custom_values=spec.get("custom_values") or {})
        recurring.last_report = report
        recurring.next_date = next_occurrence(recurring.day_of_month, on)
        recurring.save(update_fields=["last_report", "next_date"])
    return report


def run_due(today=None) -> int:
    """Create the drafts that are due (daily job, per account). Catches up missed months one draft at a time."""
    from .notifications import notify

    today = today or timezone.localdate()
    created = 0
    for recurring in RecurringReport.objects.filter(is_active=True, next_date__lte=today,
                                                    employee__is_active=True).select_related("employee"):
        report = create_draft(recurring, recurring.next_date)
        notify("recurring_created", report)
        created += 1
    return created

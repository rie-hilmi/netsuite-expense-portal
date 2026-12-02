"""
Cash advance controls (Setup → Cash advance policy): limits on open advances per employee,
a settlement deadline, and settlement reminders.

"Open" advance: a Cash Advance (not a settlement) that is pending approval, approved or paid,
whose settlement is not approved or paid yet. "Overdue": paid more than `settle_within_days` ago
and still open.
"""
from datetime import timedelta
from decimal import Decimal

from django.db.models import DecimalField, ExpressionWrapper, F, Q, Sum
from django.utils import timezone
from django.utils.translation import gettext as _, ngettext

OPEN_STATUSES = ("pending_approval", "approved", "paid")
SETTLED = ("approved", "paid")


def open_advances(employee_ids, exclude_ids=()):
    """{employee id: [advance, …]} with `.amount` (subsidiary currency) on each, in one query."""
    from .models import ExpenseReport

    money = DecimalField(max_digits=20, decimal_places=2)
    qs = (ExpenseReport.objects
          .filter(employee_id__in=set(employee_ids), transaction_type__kind="cash_advance", is_settlement=False,
                  status__in=OPEN_STATUSES)
          .exclude(pk__in=list(exclude_ids))
          .filter(Q(settlement__isnull=True) | ~Q(settlement__status__in=SETTLED))
          .annotate(amount=Sum(ExpressionWrapper(F("lines__amount") * F("lines__exchange_rate"), output_field=money)))
          .order_by("paid_date", "pk"))
    result = {}
    for advance in qs:
        result.setdefault(advance.employee_id, []).append(advance)
    return result


def problems(report, policy, others, amount, base, today, money):
    """Messages for submitting `report` (a Cash Advance of `amount`), given the employee's other open ones."""
    if policy is None or not policy.is_active:
        return []
    out = []
    name = report.employee.name
    if policy.max_open and len(others) + 1 > policy.max_open:
        refs = ", ".join(a.reference for a in others[:5]) + ("…" if len(others) > 5 else "")
        out.append(ngettext("%(name)s already has %(n)d open Cash Advance (%(refs)s); the maximum is %(max)s. "
                            "Settle one first.",
                            "%(name)s already has %(n)d open Cash Advances (%(refs)s); the maximum is %(max)s. "
                            "Settle one first.", len(others))
                   % {"name": name, "n": len(others), "refs": refs, "max": policy.max_open})
    limit = (policy.max_outstanding or {}).get(base.symbol) if base else None
    if limit not in (None, ""):
        total = sum((a.amount or Decimal("0") for a in others), Decimal("0")) + amount
        if total > Decimal(str(limit)):
            out.append(_("Open Cash Advances of %(name)s would total %(total)s, over the maximum of %(max)s.")
                       % {"name": name, "total": money(total, base), "max": money(Decimal(str(limit)), base)})
    if policy.settle_within_days:
        for a in others:
            if a.status == "paid" and a.paid_date and (today - a.paid_date).days > policy.settle_within_days:
                out.append(_("%(ref)s was paid %(days)s days ago and is not settled yet (settle within "
                             "%(limit)s days).") % {"ref": a.reference, "days": (today - a.paid_date).days,
                                                    "limit": policy.settle_within_days})
    return out


def send_settlement_reminders(today=None) -> int:
    """Remind employees to settle paid advances at each 'remind after' day; returns how many were sent."""
    from .models import AdvancePolicy, ExpenseReport
    from .notifications import notify

    policy = AdvancePolicy.objects.first()
    days = policy.reminder_list if policy else []
    if not days:
        return 0
    today = today or timezone.localdate()
    due = (ExpenseReport.objects
           .filter(transaction_type__kind="cash_advance", is_settlement=False, status="paid",
                   paid_date__lte=today - timedelta(days=days[0]))
           .filter(Q(settlement__isnull=True) | Q(settlement__status="draft"))   # not handed in yet
           .select_related("employee__user"))
    sent = 0
    for advance in due:
        age = (today - advance.paid_date).days
        level = sum(1 for d in days if age >= d)
        if level <= advance.settlement_reminders_sent:
            continue
        last = level == len(days)
        notify("settlement_reminder", advance, days=age, cc_supervisor=last,
               overdue=bool(policy.settle_within_days and age > policy.settle_within_days))
        ExpenseReport.objects.filter(pk=advance.pk).update(settlement_reminders_sent=level)
        sent += 1
    return sent

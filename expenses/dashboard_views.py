"""
Dashboard (Expense → Dashboard): spending of the reports the user may see (their own, plus their team's or
everyone's, as their role allows), for one year and one currency.

* Spending by month, a breakdown (category, department, class, location, employee or a header custom list field),
  top spenders, budget against actual, and a few headline figures.
* Spending = submitted reports (analytics.py), in the subsidiary currency; one currency at a time.
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal

from django import forms
from django.contrib.auth.decorators import login_required
from django.db.models import Avg, Count, F, Sum
from django.shortcuts import render
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _, gettext_lazy

from tenants.features import enabled

from . import analytics, budgets, custom_fields as cf, services
from .models import Currency, CustomField, ExpenseReport

S = ExpenseReport.Status


def _breakdowns():
    from tenants.features import segment_on

    out = [("category", gettext_lazy("Category")), ("department", gettext_lazy("Department")),
           ("ns_class", gettext_lazy("Class")), ("location", gettext_lazy("Location")),
           ("employee", gettext_lazy("Employee"))]
    out = [(key, label) for key, label in out if segment_on(key)]     # segments turned off: no breakdown
    out += [(f"cf:{f.key}", f.label) for f in cf.definitions(CustomField.Scope.HEADER) if f.is_list]
    return out


class Filters(forms.Form):
    year = forms.TypedChoiceField(coerce=int, label=gettext_lazy("Year"))
    currency = forms.ModelChoiceField(Currency.objects.all(), label=gettext_lazy("Currency"), empty_label=None)
    by = forms.ChoiceField(label=gettext_lazy("Breakdown"))

    def __init__(self, data, years, currencies):
        super().__init__(data)
        self.fields["year"].choices = [(y, y) for y in years]
        self.fields["currency"].queryset = currencies
        self.fields["by"].choices = _breakdowns()
        for f in self.fields.values():
            f.widget.attrs.update({"class": "select w-auto", "data-autosubmit": ""})


def _bars(rows, limit=None):
    """[(label, amount)] -> [{label, amount, pct}] largest first; the rest folded into 'Other'."""
    rows = sorted(rows, key=lambda r: r[1], reverse=True)
    if limit and len(rows) > limit:
        rest = sum((a for _l, a in rows[limit - 1:]), Decimal("0"))
        rows = rows[:limit - 1] + [(_("Other"), rest)]
    top = max((a for _l, a in rows), default=Decimal("0")) or Decimal("1")
    return [{"label": label, "amount": amount.quantize(Decimal("0.01")), "pct": float(amount * 100 / top)}
            for label, amount in rows if amount]


@login_required
def dashboard(request):
    visible = services.visible_reports(request.user)
    counted = analytics.counted_reports(visible)
    today = timezone.localdate()
    years = sorted({d.year for d in counted.dates("tran_date", "year")} | {today.year}, reverse=True)
    currency_ids = list(counted.values("subsidiary__currency").annotate(n=Count("pk")).order_by("-n")
                        .values_list("subsidiary__currency", flat=True))
    currencies = Currency.objects.filter(pk__in=[c for c in currency_ids if c]) or Currency.objects.filter(
        pk__in=Currency.objects.filter(is_active=True).values("pk")[:1])
    default_currency = currency_ids[0] if currency_ids and currency_ids[0] else (currencies[0].pk if currencies else None)
    data = {"year": request.GET.get("year", today.year), "currency": request.GET.get("currency", default_currency),
            "by": request.GET.get("by", "category")}
    form = Filters(data, years, currencies)
    if not form.is_valid():
        data = {"year": today.year, "currency": default_currency, "by": "category"}
        form = Filters(data, years, currencies)
        form.is_valid()
    year, currency, by = form.cleaned_data["year"], form.cleaned_data["currency"], form.cleaned_data["by"]

    reports = counted.filter(tran_date__year=year, subsidiary__currency=currency)
    lines = analytics.spending_lines(reports)
    total = analytics.total(lines)

    # by month
    monthly = defaultdict(Decimal)
    for month, amount in (lines.values_list("report__tran_date__month").annotate(t=Sum(analytics.BASE))
                          .values_list("report__tran_date__month", "t")):
        monthly[month] = amount or Decimal("0")
    top_month = max(monthly.values(), default=Decimal("0")) or Decimal("1")
    months = [{"label": date_format(date(year, m, 1), "M"), "amount": monthly[m].quantize(Decimal("0.01")),
               "pct": float(monthly[m] * 100 / top_month), "future": date(year, m, 1) > today} for m in range(1, 13)]

    # breakdown
    if by.startswith("cf:"):
        key, per_label = by[3:], defaultdict(Decimal)
        totals = dict(lines.values_list("report").annotate(t=Sum(analytics.BASE)).values_list("report", "t"))
        for pk, values in reports.filter(pk__in=totals).values_list("pk", "custom_values"):
            value = (values or {}).get(key)
            label = (value.get("label") or value.get("id")) if isinstance(value, dict) else None
            per_label[label or _("(none)")] += totals[pk] or Decimal("0")
        breakdown = _bars(per_label.items(), limit=10)
    else:
        path = {"category": "category__name", "employee": "report__employee__name"}.get(by, f"report__{by}__name")
        rows = lines.values(path).annotate(t=Sum(analytics.BASE)).values_list(path, "t")
        breakdown = _bars([(label or _("(none)"), t or Decimal("0")) for label, t in rows], limit=10)

    spenders = _bars([(name, t or Decimal("0")) for name, t in lines.values("report__employee__name").annotate(
        t=Sum(analytics.BASE)).values_list("report__employee__name", "t")], limit=None)[:10]

    pending = visible.filter(status=S.PENDING_APPROVAL, subsidiary__currency=currency)
    approval_time = reports.filter(approved_at__isnull=False, submitted_at__isnull=False).aggregate(
        a=Avg(F("approved_at") - F("submitted_at")))["a"]
    context = {
        "form": form, "currency": currency, "year": year, "total": total, "months": months,
        "breakdown": breakdown, "breakdown_label": dict(_breakdowns()).get(by, by), "spenders": spenders,
        "report_count": reports.count(),
        "pending_total": analytics.total(analytics.ExpenseLine.objects.filter(report__in=pending.values("pk"))),
        "pending_count": pending.count(),
        "approval_days": round(approval_time.total_seconds() / 86400, 1) if approval_time else None,
        "budgets": [b for b in budgets.overview(year) if b["budget"].currency_id == currency.pk]
        if enabled("budgets") and (request.user.has_perm("expenses.view_budget") or services.has_team(request.user))
        else [],
        "scope_all": services.has_team(request.user),
    }
    return render(request, "expenses/dashboard.html", context)

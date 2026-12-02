"""Recurring reports (Expense → Recurring reports)."""
from datetime import timedelta

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _, gettext_lazy
from django.views.decorators.http import require_POST

from . import recurring, services
from .models import Currency, ExpenseCategory, ExpenseReport, RecurringReport


def _mine(user):
    return RecurringReport.objects.filter(employee__in=services.enterable_employees(user)).select_related(
        "employee", "transaction_type", "last_report")


class RecurringForm(forms.ModelForm):
    class Meta:
        model = RecurringReport
        fields = ["purpose", "day_of_month", "is_active"]
        labels = {"purpose": gettext_lazy("Purpose"), "day_of_month": gettext_lazy("Day of the month"),
                  "is_active": gettext_lazy("Active")}
        help_texts = {"day_of_month": gettext_lazy("1–28: the draft is created on this day every month.")}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        for f in self.fields.values():
            f.widget.attrs["class"] = "size-4 rounded border-slate-300" if isinstance(f.widget, forms.CheckboxInput) \
                else "input"


def _lines(obj):
    categories = ExpenseCategory.objects.in_bulk([l["category"] for l in obj.lines])
    currencies = Currency.objects.in_bulk([l["currency"] for l in obj.lines])
    return [{"category": categories.get(l["category"]), "memo": l.get("memo", ""), "amount": l["amount"],
             "currency": currencies.get(l["currency"])} for l in obj.lines]


@login_required
def recurring_list(request):
    items = list(_mine(request.user))
    return render(request, "expenses/recurring/list.html", {"items": items})


@login_required
def recurring_edit(request, pk):
    obj = get_object_or_404(_mine(request.user), pk=pk)
    if request.method == "POST" and request.POST.get("action") == "delete":
        obj.delete()
        messages.success(request, _("Recurring report deleted. Drafts already created stay."))
        return redirect("expenses:recurring_list")
    form = RecurringForm(request.POST or None, instance=obj)
    if request.method == "POST" and form.is_valid():
        changed = "day_of_month" in form.changed_data or ("is_active" in form.changed_data and obj.is_active)
        obj = form.save(commit=False)
        if changed:
            obj.next_date = recurring.next_occurrence(obj.day_of_month, timezone.localdate() - timedelta(days=1))
        obj.save()
        messages.success(request, _("Saved. The next draft is created on %(date)s.") % {
            "date": date_format(obj.next_date)})
        return redirect("expenses:recurring_list")
    return render(request, "expenses/recurring/edit.html", {"obj": obj, "form": form, "lines": _lines(obj)})


@login_required
@require_POST
def make_recurring(request, pk):
    report = get_object_or_404(services.visible_reports(request.user), pk=pk)
    if not services.acts_for(request.user, report.employee) or report.is_settlement or report.is_cash_advance:
        raise PermissionDenied
    obj = recurring.from_report(report, request.user)
    messages.success(request, _("%(ref)s now repeats every month: a draft is created on %(date)s.") % {
        "ref": report.reference, "date": date_format(obj.next_date)})
    return redirect("expenses:recurring_edit", pk=obj.pk)

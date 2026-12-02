"""Corporate card pages: statement import (Setup) and the employee's card transactions (Expense)."""
from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _, gettext_lazy

from . import cards
from .models import CardTransaction, Currency, ExpenseCategory, ExpenseReport


class ImportForm(forms.Form):
    file = forms.FileField(label="Statement (CSV)", help_text=(
        "First row: column names. Recognised: Date, Merchant (or Description), Amount, Currency, Card (number or "
        "last 4 digits), Reference (the bank's transaction ID, to skip duplicates)."))
    date_format = forms.ChoiceField(label="Date format", choices=[
        ("ymd", "2026-12-31"), ("dmy", "31/12/2026"), ("mdy", "12/31/2026")])
    currency = forms.ModelChoiceField(Currency.objects.all(), required=False, label="Currency",
                                      help_text="When the file has no Currency column.")

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.fields["currency"].queryset = Currency.objects.filter(is_active=True).order_by("symbol")
        for f in self.fields.values():
            f.widget.attrs["class"] = "select" if isinstance(f.widget, forms.Select) else "input"


@login_required
def card_import(request):
    if not request.user.has_perm("expenses.add_cardtransaction"):
        raise PermissionDenied
    form = ImportForm(request.POST or None, request.FILES or None)
    result = None
    if request.method == "POST" and form.is_valid():
        try:
            result = cards.import_statement(form.cleaned_data["file"], request.user,
                                            form.cleaned_data["date_format"], form.cleaned_data["currency"])
        except (ValidationError, UnicodeDecodeError) as exc:
            form.add_error("file", exc.messages if isinstance(exc, ValidationError)
                           else "The file must be a CSV file in UTF-8.")
    return render(request, "expenses/cards/import.html", {"form": form, "result": result})


class AddForm(forms.Form):
    category = forms.ModelChoiceField(ExpenseCategory.objects.all(), label=gettext_lazy("Category"),
                                      help_text=gettext_lazy("For every selected line; you can change it per line "
                                                             "on the report."))
    report = forms.ModelChoiceField(ExpenseReport.objects.all(), required=False, label=gettext_lazy("Add to"),
                                    empty_label=gettext_lazy("A new report"))
    purpose = forms.CharField(required=False, max_length=255, label=gettext_lazy("Purpose of the new report"))

    def __init__(self, *a, drafts=None, **kw):
        super().__init__(*a, **kw)
        self.fields["category"].queryset = ExpenseCategory.objects.filter(is_active=True).order_by("name")
        self.fields["report"].queryset = drafts if drafts is not None else ExpenseReport.objects.none()
        self.fields["report"].label_from_instance = lambda r: f"{r.reference} · {r.purpose[:40]} ({r.employee.name})"
        for f in self.fields.values():
            f.widget.attrs["class"] = "select" if isinstance(f.widget, forms.Select) else "input"


@login_required
def my_card_transactions(request):
    from . import services

    transactions = list(cards.open_for(request.user))
    drafts = ExpenseReport.objects.filter(
        employee__in=services.enterable_employees(request.user), status=ExpenseReport.Status.DRAFT,
        is_settlement=False).exclude(transaction_type__kind="cash_advance").select_related("employee").order_by("-pk")
    form = AddForm(request.POST or None, drafts=drafts)
    if request.method == "POST" and form.is_valid():
        chosen = [t for t in transactions if str(t.pk) in request.POST.getlist("transaction")]
        try:
            report = cards.add_to_report(request.user, chosen, form.cleaned_data["category"],
                                         form.cleaned_data["report"], form.cleaned_data["purpose"])
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            messages.success(request, _("%(n)s card transaction(s) added to %(ref)s. Attach the receipts and submit.")
                             % {"n": len(chosen), "ref": report.reference})
            return redirect("expenses:report_edit", pk=report.pk)
    recent = CardTransaction.objects.filter(employee__in=services.enterable_employees(request.user)).exclude(
        line=None).select_related("currency", "line__report").order_by("-transaction_date")[:10]
    return render(request, "expenses/cards/mine.html", {"transactions": transactions, "form": form,
                                                         "recent": recent})

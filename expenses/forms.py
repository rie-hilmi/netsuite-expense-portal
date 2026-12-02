from django import forms
from django.db.models import Q
from django.forms import inlineformset_factory
from django.utils.translation import gettext_lazy as _

from . import custom_fields as cf
from .models import (
    ApprovalDelegation, Currency, CustomField, ExpenseCategory, ExpenseLine, ExpenseReport, ExpenseTransactionType,
)


class CustomFieldsMixin:
    """Adds the account's custom fields (cf_<key>) to a model form; values go to instance.custom_values."""

    custom_scope = None

    def _add_custom_fields(self, fields=None):
        self.custom = cf.definitions(self.custom_scope) if fields is None else fields
        cf.add_fields(self, self.custom, stored=self.instance.custom_values)

    @property
    def custom_bound(self):
        """[(bound field, transaction type ids it applies to)] for the templates."""
        return [(self[cf.PREFIX + f.key], ",".join(str(i) for i in sorted(f.type_ids))) for f in self.custom]

    def _save_custom(self):
        self.instance.custom_values = cf.collect(self.cleaned_data, self.custom, self.instance.custom_values)


class StyledFieldsMixin:
    """Adds the Tailwind component classes defined in static/src/app.css."""

    def _style(self):
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs.setdefault("class", "size-4 rounded border-slate-300")
            elif isinstance(widget, (forms.RadioSelect, forms.CheckboxSelectMultiple)):
                widget.attrs.setdefault("class", "size-4 border-slate-300")
            elif isinstance(widget, forms.Select):
                widget.attrs.setdefault("class", "select")
            else:
                widget.attrs.setdefault("class", "input")


def _active(model):
    return model.objects.filter(is_active=True)


class ExpenseReportForm(CustomFieldsMixin, StyledFieldsMixin, forms.ModelForm):
    custom_scope = CustomField.Scope.HEADER

    class Meta:
        model = ExpenseReport
        fields = ["employee", "transaction_type", "tran_date", "purpose"]
        widgets = {
            "tran_date": forms.DateInput(attrs={"type": "date"}),
            "purpose": forms.TextInput(attrs={"placeholder": _("e.g. Customer visit Jakarta, 3–5 Nov")}),
        }

    def __init__(self, *args, employees=None, **kwargs):
        super().__init__(*args, **kwargs)
        # Expense delegates choose whom the report is for (new reports only); others never see the field.
        if employees is not None and employees.count() > 1:
            field = self.fields["employee"]
            field.queryset = employees
            field.empty_label = None
            field.label = "Employee"
            field.help_text = "You can enter reports for people who made you their expense delegate."
            field.label_from_instance = lambda e: (f"{e.name} – {e.subsidiary}" if e.subsidiary else e.name)
            field.required = False   # not sent: the report's current employee
        else:
            del self.fields["employee"]
        types = ExpenseTransactionType.available()
        if self.instance.transaction_type_id:   # a draft keeps its type even if that kind was turned off
            types = types | ExpenseTransactionType.objects.filter(pk=self.instance.transaction_type_id)
        types = types.order_by("pk")
        if types.exists():
            field = self.fields["transaction_type"]
            field.queryset = types
            field.required = False   # missing -> Reimbursement (see clean_transaction_type)
            field.empty_label = None
            if not self.instance.transaction_type_id:
                default = ExpenseTransactionType.default()
                field.initial = default.pk if default else None
        else:  # NetSuite has no transaction types (custom record not set up yet)
            del self.fields["transaction_type"]
        self._style()
        self._add_custom_fields()

    def clean_transaction_type(self):
        return self.cleaned_data.get("transaction_type") or ExpenseTransactionType.default()

    def clean_employee(self):
        return self.cleaned_data.get("employee") or self.instance.employee

    def clean(self):
        data = super().clean()
        tt = data.get("transaction_type") or self.instance.transaction_type or ExpenseTransactionType.default()
        cf.check_required(self, self.custom, tt.pk if tt else None)
        return data

    def save(self, commit=True):
        self._save_custom()
        return super().save(commit)


class ExpenseLineForm(CustomFieldsMixin, StyledFieldsMixin, forms.ModelForm):
    custom_scope = CustomField.Scope.LINE

    class Meta:
        model = ExpenseLine
        fields = ["expense_date", "category", "memo", "currency", "amount", "exchange_rate", "receipt",
                  "allowance_rate", "quantity"]
        widgets = {
            "expense_date": forms.DateInput(attrs={"type": "date"}),
            "amount": forms.NumberInput(attrs={"step": "0.01", "min": "0.01"}),
            "quantity": forms.NumberInput(attrs={"step": "0.01", "min": "0.01", "placeholder": _("km / days")}),
            "exchange_rate": forms.NumberInput(attrs={"step": "any", "min": "0"}),
            "receipt": forms.ClearableFileInput(attrs={"accept": "image/*,.pdf,.heic,.heif"}),
        }

    def __init__(self, *args, default_currency=None, custom_fields=None, transaction_type_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.transaction_type_id = transaction_type_id
        self.fields["category"].queryset = _active(ExpenseCategory)
        self.fields["currency"].queryset = _active(Currency)
        from .models import AllowanceRate

        rates = AllowanceRate.objects.filter(is_active=True).select_related("currency")
        if self.instance.allowance_rate_id:                  # keep a rate deactivated since
            rates = AllowanceRate.objects.filter(Q(is_active=True) | Q(pk=self.instance.allowance_rate_id))
        self.fields["allowance_rate"].queryset = rates.select_related("currency").order_by("kind", "name")
        self.fields["allowance_rate"].empty_label = "–"
        from tenants.features import enabled

        if not enabled("mileage_per_diem"):   # Setup → Enable features: plain amounts only
            del self.fields["allowance_rate"], self.fields["quantity"]
        for name in ("category", "currency", "amount"):     # taken from the rate on mileage / per diem lines
            self.fields[name].required = False
        if self.instance.pk and self.instance.paid_by_company:  # corporate card: fixed by the card transaction
            for name in ("expense_date", "currency", "amount", "allowance_rate", "quantity"):
                if name in self.fields:
                    self.fields[name].disabled = True
            self.fields["amount"].widget.attrs["title"] = _("Paid with a corporate card: the amount comes from the card statement")
        if default_currency and not self.instance.pk:
            self.fields["currency"].initial = default_currency.pk
        if self.instance.pk:  # show 1.08 rather than 1.08000000
            self.initial["exchange_rate"] = format(self.instance.exchange_rate.normalize(), "f")
        self._style()
        self._add_custom_fields(custom_fields)

    def clean(self):
        data = super().clean()
        rate, quantity = data.get("allowance_rate"), data.get("quantity")
        if rate:
            if not quantity or quantity <= 0:
                self.add_error("quantity", _("Enter the kilometres.") if rate.kind == "mileage" else _("Enter the days."))
            else:
                data["category"], data["currency"] = rate.category, rate.currency
                data["amount"] = rate.amount_for(quantity)
        else:
            data["quantity"] = None
            for name in ("category", "currency", "amount"):
                if data.get(name) in (None, "") and name not in self.errors:
                    self.add_error(name, _("This field is required."))
        cf.check_required(self, self.custom, self.transaction_type_id)
        return data

    def save(self, commit=True):
        self._save_custom()
        return super().save(commit)

    def clean_amount(self):
        amount = self.cleaned_data.get("amount")
        if amount is not None and amount <= 0:
            raise forms.ValidationError(_("Enter an amount greater than zero."))
        return amount

    def clean_receipt(self):
        return _clean_upload(self.cleaned_data.get("receipt"))


def _clean_upload(value):
    from django.core.files.uploadedfile import UploadedFile

    from .receipts import process_receipt

    if isinstance(value, UploadedFile):  # a new upload (not the file already stored)
        return process_receipt(value)
    return value


class SettlementForm(StyledFieldsMixin, forms.ModelForm):
    """Header of a Cash Advance settlement: the type and the advance are fixed."""

    class Meta:
        model = ExpenseReport
        fields = ["tran_date", "purpose", "return_payment_date", "return_proof"]
        widgets = {
            "tran_date": forms.DateInput(attrs={"type": "date"}),
            "return_payment_date": forms.DateInput(attrs={"type": "date"}),
            "return_proof": forms.ClearableFileInput(attrs={"accept": "image/*,.pdf,.heic,.heif"}),
        }
        labels = {"return_payment_date": _("Payment date of the return"), "return_proof": _("Transfer proof")}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style()

    def clean_return_proof(self):
        return _clean_upload(self.cleaned_data.get("return_proof"))


class SettlementLineForm(StyledFieldsMixin, forms.ModelForm):
    """A settlement line: only the actual amount (zero allowed) and the receipt can change."""

    class Meta:
        model = ExpenseLine
        fields = ["amount", "receipt"]
        widgets = {"amount": forms.NumberInput(attrs={"step": "0.01", "min": "0"})}
        labels = {"amount": _("Actual amount")}

    def __init__(self, *args, **kwargs):
        kwargs.pop("default_currency", None)
        super().__init__(*args, **kwargs)
        self._style()

    def clean_amount(self):
        amount = self.cleaned_data.get("amount")
        if amount is not None and amount < 0:
            raise forms.ValidationError(_("The actual amount cannot be negative."))
        return amount

    def clean_receipt(self):
        return _clean_upload(self.cleaned_data.get("receipt"))


class _FixedLinesFormSet(forms.BaseInlineFormSet):
    """Only edits the lines that exist; ignores any attempt to add or delete lines."""

    def get_queryset(self):
        return super().get_queryset().select_related("category", "currency", "advance_line").order_by(
            "expense_date", "id")

    def total_form_count(self):
        # Never more forms than existing lines, whatever the submitted management form claims.
        return min(super().total_form_count(), len(self.get_queryset()))

    def initial_form_count(self):
        return min(super().initial_form_count(), len(self.get_queryset()))


SettlementLineFormSet = inlineformset_factory(
    ExpenseReport, ExpenseLine, form=SettlementLineForm, formset=_FixedLinesFormSet,
    extra=0, can_delete=False, max_num=0, validate_max=False,
)


ExpenseLineFormSet = inlineformset_factory(
    ExpenseReport, ExpenseLine, form=ExpenseLineForm, extra=0, can_delete=True, min_num=0
)


class RejectForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 2, "class": "input", "placeholder": _("Reason for rejection")}))


class DelegationForm(StyledFieldsMixin, forms.ModelForm):
    class Meta:
        model = ApprovalDelegation
        fields = ["delegate", "start_date", "end_date", "reason"]
        widgets = {
            "start_date": forms.DateInput(attrs={"type": "date"}),
            "end_date": forms.DateInput(attrs={"type": "date"}),
            "reason": forms.TextInput(attrs={"placeholder": _("e.g. Annual leave")}),
        }
        labels = {"delegate": _("Who approves for you"), "start_date": _("Start date"), "end_date": _("End date"),
                  "reason": _("Reason")}

    def __init__(self, *args, delegator, **kwargs):
        super().__init__(*args, **kwargs)

        self.delegator = delegator
        from tenants.users import account_users

        from .models import Employee

        users = account_users().filter(pk__in=Employee.objects.filter(is_active=True).values("user_id")) \
            .exclude(pk=delegator.pk)
        self.fields["delegate"].queryset = users.order_by("first_name", "last_name", "email")
        from .services import display_name

        self.fields["delegate"].label_from_instance = lambda u: (
            f"{display_name(u)} ({u.email})" if u.email else display_name(u))
        self._style()

    def clean(self):
        from django.utils import timezone

        data = super().clean()
        start, end = data.get("start_date"), data.get("end_date")
        if start and end and end < start:
            self.add_error("end_date", _("The end date must be on or after the start date."))
        if end and end < timezone.localdate():
            self.add_error("end_date", _("The end date is in the past."))
        return data

    def save(self, commit=True):
        self.instance.delegator = self.delegator
        return super().save(commit)


class ReportSearchForm(forms.Form):
    """Search on the report lists: transaction number and/or a transaction date range."""

    number = forms.CharField(required=False, max_length=50, label=_("Transaction number"),
                             widget=forms.TextInput(attrs={"placeholder": _("Document number"),
                                                           "class": "input pl-9", "type": "search"}))
    date_from = forms.DateField(required=False, label=_("Date from"),
                                widget=forms.DateInput(attrs={"type": "date", "class": "input"}))
    date_to = forms.DateField(required=False, label=_("Date to"),
                              widget=forms.DateInput(attrs={"type": "date", "class": "input"}))

    def clean(self):
        data = super().clean()
        start, end = data.get("date_from"), data.get("date_to")
        if start and end and end < start:
            self.add_error("date_to", _("“Date to” must be on or after “Date from”."))
        return data

    @property
    def active(self):
        return self.is_valid() and any(self.cleaned_data.values())

    def apply(self, reports):
        """Filter a report queryset; invalid input filters nothing (the errors are shown)."""
        if not self.is_valid():
            return reports
        return search_reports(reports, **self.cleaned_data)


def search_reports(reports, number="", date_from=None, date_to=None):
    """
    number: the document number (partial match), the portal reference (ER-00012, er12 or 12) or the NetSuite transaction
    number / internal ID (partial match). Dates filter the report (transaction) date.
    """
    import re

    from django.db.models import Q

    number = (number or "").strip()
    if number:
        cond = Q(document_number__icontains=number) | Q(ns_tran_id__icontains=number) | Q(ns_internal_id=number)
        portal = re.fullmatch(r"(?:ER[-\s]?)?0*(\d{1,9})", number, re.IGNORECASE)
        if portal:
            cond |= Q(pk=int(portal.group(1)))
        reports = reports.filter(cond)
    if date_from:
        reports = reports.filter(tran_date__gte=date_from)
    if date_to:
        reports = reports.filter(tran_date__lte=date_to)
    return reports

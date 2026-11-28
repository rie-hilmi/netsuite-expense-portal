from django import forms
from django.conf import settings
from django.forms import inlineformset_factory

from .models import ApprovalDelegation, Currency, ExpenseCategory, ExpenseLine, ExpenseReport


class StyledFieldsMixin:
    """Adds the Tailwind component classes defined in static/src/app.css."""

    def _style(self):
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs.setdefault("class", "size-4 rounded border-slate-300")
            elif isinstance(widget, forms.Select):
                widget.attrs.setdefault("class", "select")
            else:
                widget.attrs.setdefault("class", "input")


def _active(model):
    return model.objects.filter(is_active=True)


class ExpenseReportForm(StyledFieldsMixin, forms.ModelForm):
    class Meta:
        model = ExpenseReport
        fields = ["tran_date", "purpose"]
        widgets = {
            "tran_date": forms.DateInput(attrs={"type": "date"}),
            "purpose": forms.TextInput(attrs={"placeholder": "e.g. Customer visit Jakarta, 3–5 Nov"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style()


class ExpenseLineForm(StyledFieldsMixin, forms.ModelForm):
    class Meta:
        model = ExpenseLine
        fields = ["expense_date", "category", "memo", "currency", "amount", "exchange_rate", "receipt"]
        widgets = {
            "expense_date": forms.DateInput(attrs={"type": "date"}),
            "amount": forms.NumberInput(attrs={"step": "0.01", "min": "0.01"}),
            "exchange_rate": forms.NumberInput(attrs={"step": "any", "min": "0"}),
            "receipt": forms.ClearableFileInput(attrs={"accept": "image/*,.pdf,.heic,.heif"}),
        }

    def __init__(self, *args, default_currency=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].queryset = _active(ExpenseCategory)
        self.fields["currency"].queryset = _active(Currency)
        if default_currency and not self.instance.pk:
            self.fields["currency"].initial = default_currency.pk
        if self.instance.pk:  # show 1.08 rather than 1.08000000
            self.initial["exchange_rate"] = format(self.instance.exchange_rate.normalize(), "f")
        self._style()

    def clean_receipt(self):
        from django.core.files.uploadedfile import UploadedFile

        from .receipts import process_receipt

        receipt = self.cleaned_data.get("receipt")
        if isinstance(receipt, UploadedFile):  # a new upload (not the file already stored)
            return process_receipt(receipt)
        return receipt


ExpenseLineFormSet = inlineformset_factory(
    ExpenseReport, ExpenseLine, form=ExpenseLineForm, extra=0, can_delete=True, min_num=0
)


class RejectForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 2, "class": "input", "placeholder": "Reason for rejection"}))


class DelegationForm(StyledFieldsMixin, forms.ModelForm):
    class Meta:
        model = ApprovalDelegation
        fields = ["delegate", "start_date", "end_date", "reason"]
        widgets = {
            "start_date": forms.DateInput(attrs={"type": "date"}),
            "end_date": forms.DateInput(attrs={"type": "date"}),
            "reason": forms.TextInput(attrs={"placeholder": "e.g. Annual leave"}),
        }
        labels = {"delegate": "Who approves for you"}

    def __init__(self, *args, delegator, **kwargs):
        super().__init__(*args, **kwargs)
        from django.contrib.auth import get_user_model

        self.delegator = delegator
        users = get_user_model().objects.filter(is_active=True, employees__is_active=True).exclude(pk=delegator.pk)
        self.fields["delegate"].queryset = users.distinct().order_by("first_name", "last_name", "username")
        from .services import display_name

        self.fields["delegate"].label_from_instance = lambda u: (
            f"{display_name(u)} ({u.email})" if u.email else display_name(u))
        self._style()

    def clean(self):
        from django.utils import timezone

        data = super().clean()
        start, end = data.get("start_date"), data.get("end_date")
        if start and end and end < start:
            self.add_error("end_date", "The end date must be on or after the start date.")
        if end and end < timezone.localdate():
            self.add_error("end_date", "The end date is in the past.")
        return data

    def save(self, commit=True):
        self.instance.delegator = self.delegator
        return super().save(commit)

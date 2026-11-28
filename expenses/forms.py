from django import forms
from django.conf import settings
from django.forms import inlineformset_factory

from .models import Currency, Department, ExpenseCategory, ExpenseLine, ExpenseReport, Location, NsClass


class BootstrapMixin:
    def _style(self):
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs.setdefault("class", "form-check-input")
            elif isinstance(widget, forms.Select):
                widget.attrs.setdefault("class", "form-select form-select-sm")
            else:
                widget.attrs.setdefault("class", "form-control form-control-sm")


def _active(model):
    return model.objects.filter(is_active=True)


class ExpenseReportForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = ExpenseReport
        fields = ["tran_date", "purpose", "department", "ns_class", "location"]
        widgets = {
            "tran_date": forms.DateInput(attrs={"type": "date"}),
            "purpose": forms.TextInput(attrs={"placeholder": "e.g. Customer visit Jakarta, 3–5 Nov"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["department"].queryset = _active(Department)
        self.fields["ns_class"].queryset = _active(NsClass)
        self.fields["location"].queryset = _active(Location)
        self._style()


class ExpenseLineForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = ExpenseLine
        fields = ["expense_date", "category", "memo", "currency", "amount", "exchange_rate",
                  "department", "ns_class", "location", "receipt"]
        widgets = {
            "expense_date": forms.DateInput(attrs={"type": "date"}),
            "amount": forms.NumberInput(attrs={"step": "0.01", "min": "0.01"}),
            "exchange_rate": forms.NumberInput(attrs={"step": "any", "min": "0"}),
            "receipt": forms.ClearableFileInput(attrs={"accept": ".pdf,.png,.jpg,.jpeg"}),
        }

    def __init__(self, *args, default_currency=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].queryset = _active(ExpenseCategory)
        self.fields["currency"].queryset = _active(Currency)
        self.fields["department"].queryset = _active(Department)
        self.fields["ns_class"].queryset = _active(NsClass)
        self.fields["location"].queryset = _active(Location)
        if default_currency and not self.instance.pk:
            self.fields["currency"].initial = default_currency.pk
        self._style()

    def clean_receipt(self):
        receipt = self.cleaned_data.get("receipt")
        limit = settings.MAX_RECEIPT_SIZE_MB * 1024 * 1024
        if receipt and hasattr(receipt, "size") and receipt.size > limit:
            raise forms.ValidationError(f"Receipt must be smaller than {settings.MAX_RECEIPT_SIZE_MB} MB.")
        return receipt


ExpenseLineFormSet = inlineformset_factory(
    ExpenseReport, ExpenseLine, form=ExpenseLineForm, extra=1, can_delete=True, min_num=0
)


class RejectForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 3, "class": "form-control"}))

from django import forms
from django.conf import settings
from django.forms import inlineformset_factory

from .models import Currency, ExpenseCategory, ExpenseLine, ExpenseReport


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
            "receipt": forms.ClearableFileInput(attrs={"accept": ".pdf,.png,.jpg,.jpeg"}),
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
        receipt = self.cleaned_data.get("receipt")
        limit = settings.MAX_RECEIPT_SIZE_MB * 1024 * 1024
        if receipt and hasattr(receipt, "size") and receipt.size > limit:
            raise forms.ValidationError(f"Receipt must be smaller than {settings.MAX_RECEIPT_SIZE_MB} MB.")
        return receipt


ExpenseLineFormSet = inlineformset_factory(
    ExpenseReport, ExpenseLine, form=ExpenseLineForm, extra=0, can_delete=True, min_num=0
)


class RejectForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 2, "class": "input", "placeholder": "Reason for rejection"}))

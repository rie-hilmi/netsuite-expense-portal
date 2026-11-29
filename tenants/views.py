from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from . import roles
from .logo import to_data_uri
from .middleware import set_choice
from .models import TIME_ZONES, Tenant


@login_required
@require_http_methods(["GET", "POST"])
def switch_role(request):
    """NetSuite-style 'Change role': every account and role this login may use."""
    choices = request.role_choices or roles.choices_for(request.user)
    if request.method == "POST":
        choice = roles.find(request.user, request.POST.get("choice", ""), choices)
        if choice is not None:
            set_choice(request, choice)
            return redirect("expenses:report_list")
    current = request.role_choice.key if request.role_choice else ""
    return render(request, "tenants/switch_role.html", {"choices": choices, "current": current})


@login_required
def no_access(request):
    return render(request, "tenants/no_access.html", status=403)


class AccountSettingsForm(forms.ModelForm):
    logo_upload = forms.ImageField(label="Logo", required=False,
                                   help_text="PNG, JPG or WebP. Shown next to the application logo; "
                                             "resized to at most 256 × 256 px.")
    remove_logo = forms.BooleanField(label="Remove the logo", required=False)

    class Meta:
        model = Tenant
        fields = ["name", "time_zone"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["time_zone"] = forms.ChoiceField(
            choices=[("", "Server default")] + TIME_ZONES, required=False, label="Time zone",
            help_text=Tenant._meta.get_field("time_zone").help_text)
        for name, field in self.fields.items():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs["class"] = "size-4 rounded border-slate-300"
            elif isinstance(field.widget, forms.Select):
                field.widget.attrs["class"] = "select"
            elif not isinstance(field.widget, forms.FileInput):
                field.widget.attrs["class"] = "input"

    def clean_logo_upload(self):
        upload = self.cleaned_data.get("logo_upload")
        return to_data_uri(upload) if upload else ""

    def save(self, commit=True):
        account = super().save(commit=False)
        if self.cleaned_data.get("remove_logo"):
            account.logo = ""
        elif self.cleaned_data.get("logo_upload"):
            account.logo = self.cleaned_data["logo_upload"]
        account.save()
        return account


@login_required
def account_settings(request):
    """Setup → Account settings (account administrators): name, logo and time zone."""
    from expenses.setup import is_account_admin

    if request.tenant is None or not is_account_admin(request.user):
        raise PermissionDenied
    form = AccountSettingsForm(request.POST or None, request.FILES or None, instance=request.tenant)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Account settings saved.")
        return redirect("tenants:account_settings")
    return render(request, "tenants/account_settings.html", {"form": form})

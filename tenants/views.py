from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.utils import timezone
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
            return redirect("expenses:dashboard")
    current = request.role_choice.key if request.role_choice else ""
    return render(request, "tenants/switch_role.html", {"choices": choices, "current": current})


@login_required
def no_access(request):
    return render(request, "tenants/no_access.html", status=403)


class AccountSettingsForm(forms.ModelForm):
    def clean_language(self):
        return self.cleaned_data.get("language") or self.instance.language or settings.LANGUAGE_CODE

    logo_upload = forms.ImageField(label="Logo", required=False,
                                   help_text="PNG, JPG or WebP. Shown next to the application logo; "
                                             "resized to at most 256 × 256 px.")
    remove_logo = forms.BooleanField(label="Remove the logo", required=False)

    class Meta:
        model = Tenant
        fields = ["name", "time_zone", "language", "require_two_factor", "min_password_length", "password_complexity",
                  "session_timeout_minutes"]
        help_texts = {
            "min_password_length": "For everyone in this account (at least 8). People in several accounts get "
                                   "the strictest rules among them.",
            "password_complexity": "New passwords need an upper-case letter, a lower-case letter and a digit.",
        }

    SECURITY = ("require_two_factor", "min_password_length", "password_complexity", "session_timeout_minutes")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["time_zone"] = forms.ChoiceField(
            choices=[("", "Server default")] + TIME_ZONES, required=False, label="Time zone",
            help_text=Tenant._meta.get_field("time_zone").help_text)
        self.fields["language"] = forms.ChoiceField(choices=settings.LANGUAGES, label="Default language",
                                                    required=False,     # not sent: keep the current value
                                                    help_text=Tenant._meta.get_field("language").help_text)
        self.fields["min_password_length"].required = False      # not sent: keep the current value
        for name, field in self.fields.items():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs["class"] = "size-4 rounded border-slate-300"
            elif isinstance(field.widget, forms.Select):
                field.widget.attrs["class"] = "select"
            elif not isinstance(field.widget, forms.FileInput):
                field.widget.attrs["class"] = "input"

    def clean_min_password_length(self):
        return self.cleaned_data.get("min_password_length") or self.instance.min_password_length or 8

    def clean_require_two_factor(self):
        value = self.cleaned_data.get("require_two_factor")
        user = getattr(self, "user", None)
        if value and user is not None:
            from .security import has_two_factor
            if not has_two_factor(user):
                raise forms.ValidationError("Set up two-factor authentication for yourself first "
                                            "(user menu → Security), so you are not locked out.")
        return value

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
    form.user = request.user
    from .models import Membership
    from .usage import compute, month_start

    tenant = request.tenant
    usage = compute(tenant, month_start(timezone.localdate()))
    plan_info = {"plan": tenant.plan, "trial_ends_on": tenant.trial_ends_on, "usage": usage,
                 "members": Membership.objects.filter(is_active=True).count(),
                 "trial_days": (tenant.trial_ends_on - timezone.localdate()).days if tenant.trial_ends_on else None}
    from .mail import bounced_in_account

    bounced = bounced_in_account()
    from .models import AccountExport

    if request.method == "POST" and request.POST.get("action") == "export":
        from .lifecycle import request_export

        if AccountExport.objects.filter(status=AccountExport.Status.PENDING).exists():
            messages.info(request, "An export is already being prepared.")
        else:
            request_export(tenant, request.user)
            messages.success(request, "The export is being prepared. Refresh this page in a few minutes to "
                                      "download it.")
        return redirect("tenants:account_settings")
    if request.method == "POST" and request.POST.get("action") == "clear_email":
        email = (request.POST.get("email") or "").lower()
        match = [b for b in bounced if b.email == email]     # only this account's people
        if match:
            match[0].delete()
            messages.success(request, f"{email} will receive e-mails again. If it bounces again it is "
                                      "suppressed again.")
        return redirect("tenants:account_settings")
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Account settings saved.")
        return redirect("tenants:account_settings")
    return render(request, "tenants/account_settings.html", {"form": form, "bounced": bounced,
                                                            "exports": AccountExport.objects.select_related("requested_by")[:5],
                                                            "export_days": settings.EXPORT_KEEP_DAYS, **plan_info})


@login_required
def export_download(request, pk):
    """Download an account data export (account administrators, until it expires)."""
    from django.http import FileResponse, Http404

    from expenses.setup import is_account_admin

    from .models import AccountExport

    if request.tenant is None or not is_account_admin(request.user):
        raise PermissionDenied
    export = AccountExport.objects.filter(pk=pk, status=AccountExport.Status.READY).first()
    if export is None or not export.file or (export.expires_at and export.expires_at < timezone.now()):
        raise Http404
    return FileResponse(export.file.open("rb"), as_attachment=True, filename=export.file.name.rsplit("/", 1)[-1])


class SsoForm(forms.ModelForm):
    client_secret = forms.CharField(label="Client secret", required=False, widget=forms.PasswordInput(render_value=False),
                                    help_text="Leave empty to keep the saved secret.")

    class Meta:
        from .models import SsoConfig

        model = SsoConfig
        fields = ["enabled", "provider", "issuer", "client_id", "client_secret", "email_domains", "enforce",
                  "create_logins"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs["class"] = "size-4 rounded border-slate-300"
            elif isinstance(field.widget, forms.Select):
                field.widget.attrs["class"] = "select"
            else:
                field.widget.attrs["class"] = "input"
        self.saved_secret = self.instance.client_secret if self.instance.pk else ""

    def clean_client_secret(self):
        return self.cleaned_data.get("client_secret") or self.saved_secret

    def clean(self):
        data = super().clean()
        if data.get("enabled"):
            from .sso import SsoError, discovery

            if data.get("provider") == "google" and not (data.get("email_domains") or "").strip():
                self.add_error("email_domains", "Google: enter your company's domain, so only its addresses "
                                                "are accepted.")
            if data.get("issuer"):
                try:
                    discovery(data["issuer"])
                except SsoError as exc:
                    self.add_error("issuer", str(exc))
        return data


@login_required
def sso_settings(request):
    """Setup → Account settings → Single sign-on (account administrators)."""
    from expenses.setup import is_account_admin

    from .models import SsoConfig
    from .sso import redirect_uri

    if request.tenant is None or not is_account_admin(request.user):
        raise PermissionDenied
    config = SsoConfig.objects.first()
    form = SsoForm(request.POST or None, instance=config)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Single sign-on saved." + (" People can now use 'Sign in with single sign-on'."
                                                            if form.instance.enabled else ""))
        return redirect("tenants:sso_settings")
    return render(request, "tenants/sso_settings.html", {"form": form, "redirect_uri": redirect_uri(),
                                                         "config": config})


def _in_use():
    """{feature key: what still uses it}, shown beside features so turning one off is an informed choice."""
    from expenses.models import CardTransaction, ExpenseReport, RecurringReport

    S = ExpenseReport.Status
    counts = {
        "approvals": (ExpenseReport.objects.filter(status=S.PENDING_APPROVAL).count(),
                      "report(s) pending approval: approvers can still decide them"),
        "cash_advance": (ExpenseReport.objects.filter(transaction_type__kind="cash_advance", is_settlement=False,
                                                      settlement=None).exclude(status=S.DRAFT).count(),
                         "open cash advance(s): they can still be settled"),
        "petty_cash": (ExpenseReport.objects.filter(transaction_type__kind="petty_cash", status=S.DRAFT).count(),
                       "petty cash draft(s): they keep their type"),
        "recurring_reports": (RecurringReport.objects.filter(is_active=True).count(),
                              "active recurring report(s): they stop creating drafts"),
        "corporate_cards": (CardTransaction.objects.filter(line=None, excluded=False).count(),
                            "card transaction(s) not on a report"),
    }
    return {key: f"{n} {text}" for key, (n, text) in counts.items() if n}


@login_required
def enable_features(request):
    """Setup → Enable features (account administrators): optional features, grouped like NetSuite's page."""
    from expenses.setup import is_account_admin

    from .features import FEATURES, GROUPS, enabled

    tenant = request.tenant
    if tenant is None or not is_account_admin(request.user):
        raise PermissionDenied
    if request.method == "POST":
        before = {key: enabled(key, tenant) for key in FEATURES}
        tenant.features = {key: f"feature_{key}" in request.POST for key in FEATURES}
        tenant._change_reason = "Enable features"
        tenant.save(update_fields=["features"])
        changed = [FEATURES[k].label + (" on" if tenant.features[k] else " off")
                   for k in FEATURES if tenant.features[k] != before[k]]
        messages.success(request, ("Saved: " + ", ".join(changed) + ".") if changed else "Nothing changed.")
        return redirect("tenants:enable_features")
    in_use = _in_use()
    groups = [{"key": key, "label": label, "help": help_text,
               "features": [{"feature": f, "on": bool((tenant.features or {}).get(f.key, f.default)),
                             "requires": FEATURES[f.requires].label if f.requires else "",
                             "in_use": in_use.get(f.key, "")} for f in items]}
              for key, label, help_text, items in GROUPS]
    return render(request, "tenants/enable_features.html", {"groups": groups})

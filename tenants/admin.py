"""
Django admin: the system owner's tool (superusers only, see `superuser_only` below).

Accounts are created and changed only here; account administrators manage
everything inside their own account from the portal's Setup pages.
"""
from django import forms
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password

from .context import tenant_context
from .models import TIME_ZONES, Membership, NetSuiteConnection, Tenant, TenantRole


def superuser_only(request):
    """The admin site is for the system owner: active superusers, not every 'staff' login."""
    return request.user.is_active and request.user.is_superuser


admin.site.has_permission = superuser_only
admin.site.site_header = "Expense Portal – system administration"
admin.site.site_title = "Expense Portal admin"


class TenantAdminForm(forms.ModelForm):
    """An account, and on creation its first administrator (who sets up the rest in the portal)."""

    time_zone = forms.ChoiceField(choices=[("", "Server default")] + TIME_ZONES, required=False,
                                  help_text=Tenant._meta.get_field("time_zone").help_text)
    admin_email = forms.EmailField(label="First administrator's e-mail", required=False,
                                   help_text="Their login is created if it does not exist yet; they then set up "
                                             "users, roles and the NetSuite connection in the portal.")
    admin_password = forms.CharField(label="Password for a new login", required=False,
                                     widget=forms.PasswordInput(render_value=False),
                                     help_text="Leave empty for an existing login, or to set it later.")

    class Meta:
        model = Tenant
        fields = ["name", "slug", "time_zone", "is_active"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["slug"].disabled = True     # used by commands and the API
            del self.fields["admin_email"], self.fields["admin_password"]
        else:
            self.fields["admin_email"].required = True

    def clean_admin_password(self):
        value = self.cleaned_data.get("admin_password")
        if value:
            validate_password(value)
        return value

    def add_first_admin(self, account):
        email = (self.cleaned_data.get("admin_email") or "").strip().lower()
        if not email:
            return
        User = get_user_model()
        login = User.objects.filter(email__iexact=email).first()
        if login is None:
            login = User(username=email, email=email)
            if self.cleaned_data.get("admin_password"):
                login.set_password(self.cleaned_data["admin_password"])
            else:
                login.set_unusable_password()
            login.save()
        with tenant_context(account):
            Membership.objects.get_or_create(user=login, defaults={"is_admin": True})


@admin.register(Tenant)
class TenantAdmin(admin.ModelAdmin):
    form = TenantAdminForm
    list_display = ("name", "slug", "time_zone", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("name", "slug")

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if not change:
            form.add_first_admin(obj)

    def has_delete_permission(self, request, obj=None):
        return False    # deactivate an account instead: its data and history stay


class AccountScopedAdmin(admin.ModelAdmin):
    """Shows the account you are working in (switch with 'Change role')."""


@admin.register(Membership)
class MembershipAdmin(AccountScopedAdmin):
    list_display = ("user", "is_admin", "is_active", "last_used_at")
    filter_horizontal = ("roles",)
    search_fields = ("user__email",)


@admin.register(TenantRole)
class TenantRoleAdmin(AccountScopedAdmin):
    list_display = ("name", "description")
    filter_horizontal = ("permissions",)


@admin.register(NetSuiteConnection)
class NetSuiteConnectionAdmin(admin.ModelAdmin):
    list_display = ("tenant", "auth_mode", "account_id", "updated_at")
    exclude = ("private_key", "consumer_key", "consumer_secret", "token_id", "token_secret", "inbound_token_hash")
    readonly_fields = ("inbound_token_hint",)

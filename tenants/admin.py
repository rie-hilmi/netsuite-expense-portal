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
from .models import TIME_ZONES, Membership, NetSuiteConnection, Plan, Tenant, TenantRole, UsageMonth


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
        fields = ["name", "slug", "time_zone", "is_active", "plan", "trial_ends_on"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["plan"].queryset = Plan.objects.filter(is_active=True) | Plan.objects.filter(
            pk=self.instance.plan_id or 0)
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


class UsageInline(admin.TabularInline):
    model = UsageMonth
    extra = 0
    can_delete = False
    max_num = 0
    ordering = ("-month",)
    fields = ("month", "active_users", "members", "reports_submitted", "reports_approved", "reports_posted",
              "plan_name", "estimated_bill", "currency")
    readonly_fields = fields
    verbose_name_plural = "Usage by month (updated daily)"


@admin.register(Tenant)
class TenantAdmin(admin.ModelAdmin):
    form = TenantAdminForm
    list_display = ("name", "slug", "plan", "trial_ends_on", "members_now", "active_users_this_month",
                    "bill_this_month", "is_active", "created_at")
    list_filter = ("is_active", "plan")
    search_fields = ("name", "slug")
    actions = ["update_usage"]

    def get_inlines(self, request, obj):
        return [UsageInline] if obj is not None else []     # a new account has no usage yet

    def get_fields(self, request, obj=None):
        fields = super().get_fields(request, obj)
        if obj is not None:   # the first administrator is only asked when the account is created
            fields = [f for f in fields if f not in ("admin_email", "admin_password")]
        return fields

    def _this_month(self, obj):
        from .usage import month_start
        from django.utils import timezone

        cache = getattr(self, "_usage_cache", None)
        if cache is None:
            cache = self._usage_cache = {u.tenant_id: u for u in UsageMonth.objects.filter(
                month=month_start(timezone.localdate()))}
        return cache.get(obj.pk)

    @admin.display(description="Members")
    def members_now(self, obj):
        return Membership.all_tenants.filter(tenant=obj, is_active=True).count()

    @admin.display(description="Active users (this month)")
    def active_users_this_month(self, obj):
        usage = self._this_month(obj)
        return usage.active_users if usage else "–"

    @admin.display(description="Estimated bill (this month)")
    def bill_this_month(self, obj):
        usage = self._this_month(obj)
        return f"{usage.estimated_bill:,.2f} {usage.currency}" if usage and usage.estimated_bill is not None else "–"

    def changelist_view(self, request, extra_context=None):
        self._usage_cache = None
        return super().changelist_view(request, extra_context)

    @admin.action(description="Update this month's usage now")
    def update_usage(self, request, queryset):
        from .usage import record

        for tenant in queryset:
            record(tenant)
        self.message_user(request, f"Usage updated for {queryset.count()} account(s).")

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



@admin.register(Plan)
class PlanAdmin(admin.ModelAdmin):
    list_display = ("name", "monthly_price", "currency", "included_users", "price_per_extra_user", "max_users",
                    "account_count", "is_active")
    list_filter = ("is_active",)

    @admin.display(description="Accounts")
    def account_count(self, obj):
        return obj.accounts.count()

    def has_delete_permission(self, request, obj=None):
        return obj is None or not obj.accounts.exists()


@admin.register(UsageMonth)
class UsageMonthAdmin(admin.ModelAdmin):
    """Billing view: every account's usage per month; select and export to CSV."""

    list_display = ("tenant", "month", "plan_name", "active_users", "members", "reports_submitted",
                    "reports_approved", "reports_posted", "estimated_bill", "currency", "updated_at")
    list_filter = ("month", "plan_name", "tenant")
    date_hierarchy = "month"
    actions = ["export_csv"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    @admin.action(description="Export the selected rows to CSV")
    def export_csv(self, request, queryset):
        import csv

        from django.http import HttpResponse

        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="usage.csv"'
        writer = csv.writer(response)
        writer.writerow(["Account", "Slug", "Month", "Plan", "Active users", "Members", "Reports submitted",
                         "Reports approved", "Posted to NetSuite", "Estimated bill", "Currency"])
        for u in queryset.select_related("tenant").order_by("month", "tenant__name"):
            writer.writerow([u.tenant.name, u.tenant.slug, u.month.strftime("%Y-%m"), u.plan_name, u.active_users,
                             u.members, u.reports_submitted, u.reports_approved, u.reports_posted,
                             u.estimated_bill if u.estimated_bill is not None else "", u.currency])
        return response

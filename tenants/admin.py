from django.contrib import admin

from .models import Membership, NetSuiteConnection, Tenant, TenantRole


@admin.register(Tenant)
class TenantAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "is_active", "created_at")
    search_fields = ("name", "slug")


class CompanyScopedAdmin(admin.ModelAdmin):
    """Shows the company you are working in (switch with 'Change role')."""


@admin.register(Membership)
class MembershipAdmin(CompanyScopedAdmin):
    list_display = ("user", "is_admin", "is_active", "last_used_at")
    filter_horizontal = ("roles",)
    search_fields = ("user__email",)


@admin.register(TenantRole)
class TenantRoleAdmin(CompanyScopedAdmin):
    list_display = ("name", "description")
    filter_horizontal = ("permissions",)


@admin.register(NetSuiteConnection)
class NetSuiteConnectionAdmin(admin.ModelAdmin):
    list_display = ("tenant", "auth_mode", "account_id", "updated_at")
    exclude = ("private_key", "consumer_key", "consumer_secret", "token_id", "token_secret", "inbound_token_hash")
    readonly_fields = ("inbound_token_hint",)

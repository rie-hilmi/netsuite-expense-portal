from django.contrib import admin
from simple_history.admin import SimpleHistoryAdmin

from .models import (
    AccountingPeriod, ApprovalDelegation, CategoryLimit, Currency, Department, Employee, ExpenseCategory, ExpenseLine, ExpenseReport, IntegrationLog, Location, NsClass,
    Subsidiary, SyncLog,
)


@admin.register(Subsidiary, Department, NsClass, Location)
class ReferenceAdmin(admin.ModelAdmin):
    list_display = ("name", "ns_id", "is_active", "last_synced")
    list_filter = ("is_active",)
    search_fields = ("name", "ns_id")


@admin.register(Currency)
class CurrencyAdmin(ReferenceAdmin):
    list_display = ("symbol", "name", "ns_id", "is_active")


class CategoryLimitInline(admin.TabularInline):
    model = CategoryLimit
    extra = 1
    verbose_name_plural = "limits per line (by subsidiary currency)"


@admin.register(ExpenseCategory)
class ExpenseCategoryAdmin(ReferenceAdmin):
    list_display = ("name", "ns_id", "requires_receipt", "is_active")
    list_editable = ("requires_receipt",)
    inlines = [CategoryLimitInline]


@admin.register(AccountingPeriod)
class AccountingPeriodAdmin(admin.ModelAdmin):
    list_display = ("name", "start_date", "end_date", "closed", "ap_locked", "all_locked", "last_synced")
    list_filter = ("closed", "ap_locked")


@admin.register(Employee)
class EmployeeAdmin(admin.ModelAdmin):
    list_display = ("name", "email", "ns_id", "user", "supervisor", "subsidiary", "is_active")
    list_filter = ("is_active", "subsidiary", "department")
    search_fields = ("name", "email", "entity_id", "ns_id")
    autocomplete_fields = ("user", "supervisor")


class ExpenseLineInline(admin.TabularInline):
    model = ExpenseLine
    extra = 0


class SyncLogInline(admin.TabularInline):
    model = SyncLog
    extra = 0
    readonly_fields = ("kind", "success", "message", "created_at")
    fields = readonly_fields
    can_delete = False


@admin.register(ExpenseReport)
class ExpenseReportAdmin(SimpleHistoryAdmin):
    list_display = ("id", "employee", "tran_date", "purpose", "status", "ns_tran_id", "sync_attempts")
    list_filter = ("status", "subsidiary")
    search_fields = ("purpose", "employee__name", "ns_tran_id", "ns_internal_id")
    readonly_fields = ("external_id", "ns_internal_id", "ns_tran_id", "synced_at", "last_sync_error", "sync_attempts")
    inlines = [ExpenseLineInline, SyncLogInline]
    actions = ["push_to_netsuite"]

    @admin.action(description="Push selected approved reports to NetSuite")
    def push_to_netsuite(self, request, queryset):
        from netsuite.exceptions import NetSuiteError
        from netsuite.sync import push_expense_report

        ok = failed = 0
        for report in queryset:
            try:
                push_expense_report(report)
                ok += 1
            except (NetSuiteError, ValueError):
                failed += 1
        self.message_user(request, f"{ok} pushed, {failed} failed or skipped.")


@admin.register(SyncLog)
class SyncLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "kind", "report", "success", "message")
    list_filter = ("kind", "success")
    readonly_fields = ("kind", "report", "success", "message", "request_payload", "created_at")


@admin.register(IntegrationLog)
class IntegrationLogAdmin(admin.ModelAdmin):
    """Read-only: the log is an audit trail."""

    list_display = ("created_at", "direction", "activity", "method", "short_endpoint", "record_type", "record_id",
                    "ns_record_id", "response_status", "success", "duration_ms")
    list_filter = ("direction", "success", "activity", "created_at")
    search_fields = ("endpoint", "record_id", "ns_record_id", "activity", "error")
    date_hierarchy = "created_at"
    list_select_related = ("report",)

    @admin.display(description="endpoint")
    def short_endpoint(self, obj):
        return obj.endpoint if len(obj.endpoint) < 80 else obj.endpoint[:77] + "…"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(ApprovalDelegation)
class ApprovalDelegationAdmin(SimpleHistoryAdmin):
    list_display = ("delegator", "delegate", "start_date", "end_date", "reason")
    list_filter = ("start_date", "end_date")
    search_fields = ("delegator__username", "delegator__email", "delegate__username", "delegate__email")
    autocomplete_fields = ("delegator", "delegate")

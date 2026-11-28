from django.contrib import admin

from .models import (
    Currency, Department, Employee, ExpenseCategory, ExpenseLine, ExpenseReport, Location, NsClass, Subsidiary,
    SyncLog,
)


@admin.register(Subsidiary, Department, NsClass, Location)
class ReferenceAdmin(admin.ModelAdmin):
    list_display = ("name", "ns_id", "is_active", "last_synced")
    list_filter = ("is_active",)
    search_fields = ("name", "ns_id")


@admin.register(Currency)
class CurrencyAdmin(ReferenceAdmin):
    list_display = ("symbol", "name", "ns_id", "is_active")


@admin.register(ExpenseCategory)
class ExpenseCategoryAdmin(ReferenceAdmin):
    list_display = ("name", "ns_id", "requires_receipt", "is_active")
    list_editable = ("requires_receipt",)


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
class ExpenseReportAdmin(admin.ModelAdmin):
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

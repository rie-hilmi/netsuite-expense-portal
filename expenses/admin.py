from django.contrib import admin
from django.db import models
from simple_history.admin import SimpleHistoryAdmin

from .models import (
    AccountingPeriod, ApprovalDelegation, ApprovalGroup, ApprovalRule, ApprovalRuleStep, ReportApprovalStep, CategoryLimit, Currency, Department, Employee, ExpenseCategory, ExpenseLine, ExpenseReport, IntegrationLog, Location, NsClass,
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


def limit_scope(obj):
    parts = [", ".join(o.name for o in objs.all()) or f"all {label}"
             for objs, label in ((obj.departments, "departments"), (obj.classes, "classes"),
                                 (obj.locations, "locations"))]
    return " · ".join(parts)


limit_scope.short_description = "applies to"


class CategoryLimitInline(admin.StackedInline):
    model = CategoryLimit
    extra = 0
    fields = (("currency", "max_amount", "blocking"), "departments", "classes", "locations")
    filter_horizontal = ("departments", "classes", "locations")
    verbose_name_plural = (
        "limits per line (by subsidiary currency). Empty department/class/location = all. "
        "When several match, the most specific wins; on a tie, the lowest")


@admin.register(CategoryLimit)
class CategoryLimitAdmin(SimpleHistoryAdmin):
    list_display = ("category", "currency", "max_amount", "blocking", "scope")
    list_filter = ("blocking", "category", "currency", "departments", "classes", "locations")
    list_editable = ("max_amount", "blocking")
    fields = ("category", ("currency", "max_amount", "blocking"), "departments", "classes", "locations")
    filter_horizontal = ("departments", "classes", "locations")
    search_fields = ("category__name",)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("category", "currency").prefetch_related(
            "departments", "classes", "locations")

    @admin.display(description="applies to")
    def scope(self, obj):
        return limit_scope(obj)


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


class ReportApprovalStepInline(admin.TabularInline):
    model = ReportApprovalStep
    extra = 0
    can_delete = False
    fields = ("sequence", "approver_type", "user", "supervisor_level", "group", "status", "note", "acted_by",
              "acted_on_behalf_of", "acted_at", "rule_name")
    readonly_fields = fields
    verbose_name_plural = "approval chain (from the matching rule when submitted)"

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(ExpenseReport)
class ExpenseReportAdmin(SimpleHistoryAdmin):
    list_display = ("id", "employee", "tran_date", "purpose", "status", "ns_tran_id", "sync_attempts")
    list_filter = ("status", "subsidiary")
    search_fields = ("purpose", "employee__name", "ns_tran_id", "ns_internal_id")
    readonly_fields = ("external_id", "ns_internal_id", "ns_tran_id", "synced_at", "last_sync_error", "sync_attempts")
    inlines = [ExpenseLineInline, ReportApprovalStepInline, SyncLogInline]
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



# ---------------------------------------------------------------------------
# Approval routing
# ---------------------------------------------------------------------------
from django.utils.html import format_html  # noqa: E402


class ApprovalRuleStepInline(admin.TabularInline):
    model = ApprovalRuleStep
    extra = 0
    min_num = 1
    fields = ("sequence", "approver_type", "user", "supervisor_level", "group", "min_amount")
    autocomplete_fields = ("user",)
    verbose_name_plural = "steps (approved one after another)"

    def get_formset(self, request, obj=None, **kwargs):
        # The admin does not pass validate_min on its own: a rule must have at least one step.
        return super().get_formset(request, obj, validate_min=True, **kwargs)


@admin.register(ApprovalRule)
class ApprovalRuleAdmin(SimpleHistoryAdmin):
    list_display = ("priority", "name", "is_active", "conditions", "chain", "warning")
    list_display_links = ("name",)
    list_editable = ("priority", "is_active")
    list_filter = ("is_active", "subsidiary", "transaction_type")
    search_fields = ("name", "description")
    inlines = [ApprovalRuleStepInline]
    fieldsets = (
        (None, {"fields": ("name", "priority", "is_active", "description")}),
        ("Applies to (leave empty for 'any')", {
            "fields": (("subsidiary", "department"), ("ns_class", "location"), ("transaction_type", "settlement"),
                       ("min_amount", "max_amount")),
            "description": "Rules are checked by priority, lowest number first; the first rule that matches is "
                           "used. If none matches: direct supervisor (escalating up the chain), then Finance."}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "subsidiary", "department", "ns_class", "location", "transaction_type").prefetch_related(
            "steps__user", "steps__group")

    @admin.display(description="applies to")
    def conditions(self, rule):
        return describe_conditions(rule)

    @admin.display(description="approval chain")
    def chain(self, rule):
        return " → ".join(step_text(s) for s in rule.steps.all()) or "–"

    @admin.display(description="")
    def warning(self, rule):
        shadow = shadowed_by(rule)
        if shadow:
            return format_html('<span style="color:#b45309">⚠ never used: rule "{}" (priority {}) catches '
                               'these reports first</span>', shadow.name, shadow.priority)
        return ""


def describe_conditions(rule) -> str:
    parts = [str(getattr(rule, f)) for f in ("subsidiary", "department", "ns_class", "location", "transaction_type")
             if getattr(rule, f + "_id")]
    if rule.settlement != rule.Settlement.ANY:
        parts.append(rule.get_settlement_display())
    if rule.min_amount is not None:
        parts.append(f"≥ {rule.min_amount:,.2f}")
    if rule.max_amount is not None:
        parts.append(f"≤ {rule.max_amount:,.2f}")
    if rule.custom_conditions:
        from .custom_fields import describe_conditions as describe_custom

        parts.append(describe_custom(rule.custom_conditions))
    return " · ".join(parts) or "all reports"


def step_text(step) -> str:
    text = str(step).split(". ", 1)[-1]
    return f"{text} (above {step.min_amount:,.2f})" if step.min_amount is not None else text


def shadowed_by(rule):
    """An earlier active rule that matches every report this one would, if any."""
    if not rule.is_active:
        return None
    earlier = ApprovalRule.objects.filter(is_active=True).exclude(pk=rule.pk).filter(
        models.Q(priority__lt=rule.priority) | models.Q(priority=rule.priority, id__lt=rule.pk))
    return next((other for other in earlier if other.covers(rule)), None)


@admin.register(ApprovalGroup)
class ApprovalGroupAdmin(SimpleHistoryAdmin):
    list_display = ("name", "description", "member_count")
    search_fields = ("name",)
    filter_horizontal = ("members",)

    @admin.display(description="members")
    def member_count(self, group):
        return group.members.count()


# ---------------------------------------------------------------------------
# Every account-owned record shows its account (read-only: it is set automatically
# from the account you are working in, and never changes).
# ---------------------------------------------------------------------------
def _show_account(model_admin):
    model = model_admin.model
    if "tenant" not in {f.name for f in model._meta.concrete_fields}:
        return
    model_admin.readonly_fields = ("tenant", *[f for f in model_admin.readonly_fields if f != "tenant"])
    if model_admin.fieldsets:
        model_admin.fieldsets = ((None, {"fields": ("tenant",)}), *model_admin.fieldsets)
    elif model_admin.fields:
        model_admin.fields = ("tenant", *model_admin.fields)
    if model_admin.list_display and "tenant" not in model_admin.list_display:
        model_admin.list_display = (*model_admin.list_display, "tenant")


for _model_admin in list(admin.site._registry.values()):
    _show_account(_model_admin)

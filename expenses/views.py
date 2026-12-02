from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from netsuite.exceptions import NetSuiteError
from netsuite.sync import pull_reference_data, push_expense_report

from tenants.features import enabled

from . import services
from .employee_context import set_active_employee
from .audit import history_for
from .policy import check as policy_check
from .policy import check_many as policy_check_many
from .forms import ExpenseLineFormSet, ExpenseReportForm, RejectForm, ReportSearchForm
from .models import ExpenseLine, ExpenseReport, IntegrationLog


PAGE_SIZE = 50


def _page(request, items):
    return Paginator(items, PAGE_SIZE).get_page(request.GET.get("page"))


def _employee_or_403(request):
    emp = request.employee
    if emp is None:
        raise PermissionDenied(
            "Your login is not linked to a NetSuite employee. Ask Finance to check your email address in NetSuite."
        )
    return emp


def _error_text(exc: ValidationError) -> str:
    return " ".join(exc.messages)


def _safe_next(request, fallback="expenses:report_list"):
    nxt = request.POST.get("next") or request.GET.get("next")
    if nxt and url_has_allowed_host_and_scheme(nxt, {request.get_host()}, request.is_secure()):
        return nxt
    return reverse(fallback)


@login_required
def select_employee(request):
    """Ask users linked to several NetSuite employee records which subsidiary to work in."""
    choices = request.employee_choices
    if request.method == "POST":
        chosen = next((e for e in choices if str(e.pk) == request.POST.get("employee")), None)
        if chosen is None:
            messages.error(request, _("Please choose one of your subsidiaries."))
        else:
            set_active_employee(request, chosen)
            messages.info(request, _("You are now working in %(name)s.") % {"name": chosen.context_label})
            return redirect(_safe_next(request))
    elif len(choices) <= 1:
        return redirect(_safe_next(request))

    S = ExpenseReport.Status
    rows = [
        {
            "employee": e,
            "drafts": e.expense_reports.filter(status=S.DRAFT).count(),
            "pending": e.expense_reports.filter(status=S.PENDING_APPROVAL).count(),
        }
        for e in choices
    ]
    return render(request, "expenses/select_employee.html", {
        "rows": rows, "next": request.GET.get("next") or request.POST.get("next", ""),
    })


@login_required
def report_list(request):
    from django.db.models import Q

    emp = request.employee
    # Own reports (active subsidiary) plus those of people who made the user their expense delegate
    mine = Q(employee=emp) if emp else Q(pk__in=[])
    reports = ExpenseReport.objects.filter(mine | services.delegated_to(request.user)).distinct().for_lists()
    delegators = services.enterable_employees(request.user).exclude(user=request.user)
    current_for = request.GET.get("for", "")
    if current_for.isdigit():   # one employee: yourself or someone you enter for
        reports = reports.filter(employee_id=int(current_for))
    status = request.GET.get("status")
    if status:
        reports = reports.filter(status=status)
    search = ReportSearchForm(request.GET)
    reports = search.apply(reports)
    page = _page(request, reports)
    from urllib.parse import urlencode
    return render(request, "expenses/report_list.html", {
        "search": search,
        "search_query": urlencode({k: v for k in ("number", "date_from", "date_to", "for") if (v := request.GET.get(k))}),
        "reports": page,
        "page_obj": page,
        "employee": emp,
        "delegators": list(delegators),
        "current_for": current_for,
        "statuses": ExpenseReport.Status.choices,
        "current_status": status,
    })


@login_required
def report_edit(request, pk=None):
    enterable = services.enterable_employees(request.user)
    if pk:
        report = get_object_or_404(services.visible_reports(request.user), pk=pk)
        if report.employee.user_id == request.user.id and request.employee is not None \
                and report.employee_id != request.employee.pk:
            raise Http404   # own report of another subsidiary: switch subsidiary first (as before)
        if not services.acts_for(request.user, report.employee):
            raise PermissionDenied
        if not report.is_editable:
            messages.warning(request, _("This report can no longer be edited."))
            return redirect("expenses:report_detail", pk=pk)
    else:
        emp = request.employee
        wanted = request.GET.get("for")
        if wanted and wanted.isdigit():   # "New report for …" (expense delegates)
            emp = enterable.filter(pk=int(wanted)).first() or emp
        if emp is None:
            emp = _employee_or_403(request) if not enterable.exists() else enterable.first()
        report = ExpenseReport(employee=emp, entered_by=request.user)
    emp = report.employee
    report.apply_employee_segments()
    if report.is_settlement:
        return _settlement_edit(request, report)

    from . import custom_fields as cf
    from .models import CustomField, ExpenseTransactionType

    from django.db.models import Q

    # New report: the current employee record, or someone who made the user their expense delegate
    choices = enterable.filter(Q(pk=emp.pk) | ~Q(user=request.user)) if report.pk is None else None
    form = ExpenseReportForm(request.POST or None, instance=report, employees=choices)
    line_fields = cf.definitions(CustomField.Scope.LINE)
    posted_type = request.POST.get("transaction_type") if request.method == "POST" else None
    type_id = int(posted_type) if posted_type and posted_type.isdigit() else (
        report.transaction_type_id or getattr(ExpenseTransactionType.default(), "pk", None))
    formset = ExpenseLineFormSet(
        request.POST or None, request.FILES or None, instance=report,
        form_kwargs={"default_currency": emp.currency, "custom_fields": line_fields, "transaction_type_id": type_id},
    )
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        with transaction.atomic():
            report = form.save(commit=False)
            report.apply_employee_segments()
            report.save()
            formset.instance = report
            formset.save()
        if "submit" in request.POST:
            try:
                services.submit(report, request.user)
                messages.success(request, _("%(ref)s submitted for approval.") % {"ref": report.reference})
            except ValidationError as exc:
                messages.error(request, _error_text(exc))
                return redirect("expenses:report_edit", pk=report.pk)
        else:
            messages.success(request, _("%(ref)s saved as draft.") % {"ref": report.reference})
        return redirect("expenses:report_detail", pk=report.pk)

    from .models import AllowanceRate

    return render(request, "expenses/report_form.html", {
        "form": form, "formset": formset, "report": report,
        "line_fields": [(f, ",".join(str(i) for i in sorted(f.type_ids))) for f in line_fields],
        "allowance_rates": {str(r.pk): {"rate": float(r.rate), "currency": r.currency_id, "category": r.category_id,
                                        "unit": r.unit} for r in AllowanceRate.objects.all()},
    })


def _settlement_edit(request, report):
    """Settlement of a Cash Advance: fixed lines, only actual amounts, receipts and return details change."""
    from .forms import SettlementForm, SettlementLineFormSet

    form = SettlementForm(request.POST or None, request.FILES or None, instance=report)
    formset = SettlementLineFormSet(request.POST or None, request.FILES or None, instance=report)
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        with transaction.atomic():
            report = form.save(commit=False)
            report.apply_employee_segments()
            report.save()
            formset.save()
        if "submit" in request.POST:
            try:
                services.submit(report, request.user)
                messages.success(request, _("%(ref)s submitted for approval.") % {"ref": report.reference})
            except ValidationError as exc:
                messages.error(request, _error_text(exc))
                return redirect("expenses:report_edit", pk=report.pk)
        else:
            messages.success(request, _("%(ref)s saved as draft.") % {"ref": report.reference})
        return redirect("expenses:report_detail", pk=report.pk)
    return render(request, "expenses/settlement_form.html", {
        "form": form, "formset": formset, "report": report, "advance": report.settles})


@login_required
@require_POST
def create_settlement(request, pk):
    advance = get_object_or_404(services.visible_reports(request.user), pk=pk)
    if not services.acts_for(request.user, advance.employee):
        raise PermissionDenied
    try:
        settlement = services.create_settlement(advance, request.user)
    except ValidationError as exc:
        messages.error(request, _error_text(exc))
        return redirect("expenses:report_detail", pk=pk)
    if settlement.employee.user_id == request.user.id and (
            request.employee is None or request.employee.pk != settlement.employee_id):
        set_active_employee(request, settlement.employee)  # the advance's subsidiary
    messages.info(request, _("Enter what you actually spent on each line (0 if nothing). "
                             "Lines cannot be added or removed."))
    return redirect("expenses:report_edit", pk=settlement.pk)


@login_required
def return_proof_download(request, pk):
    report = get_object_or_404(services.visible_reports(request.user), pk=pk)
    if not report.return_proof:
        raise Http404
    return FileResponse(report.return_proof.open("rb"), filename=report.return_proof_filename)


@login_required
def report_detail(request, pk):
    from django.db.models import Prefetch

    from .models import ExpenseLine

    report = get_object_or_404(   # lines prefetched: totals, amounts due and the policy check reuse them
        services.visible_reports(request.user).select_related("employee__subsidiary").prefetch_related(
            Prefetch("lines", queryset=ExpenseLine.objects.select_related(
                "category", "currency", "advance_line", "allowance_rate"))), pk=pk)
    is_own = report.employee.user_id == request.user.id
    is_active = request.employee is not None and report.employee_id == request.employee.pk
    from . import custom_fields as cf
    from .models import CustomField

    lines = list(report.lines.all())
    line_fields = [f for f in cf.definitions(CustomField.Scope.LINE, active_only=False)
                   if (f.is_active and f.applies_to(report.transaction_type_id))
                   or any(f.key in line.custom_values for line in lines)]
    for line in lines:
        line.custom_cells = [cf.display(f, line.custom_values.get(f.key)) for f in line_fields]
    header_fields = [f for f in cf.definitions(CustomField.Scope.HEADER, active_only=False)
                     if f.is_active or f.key in report.custom_values]
    return render(request, "expenses/report_detail.html", {
        "report": report,
        "is_own_active": (is_own and is_active) or (not is_own and services.acts_for(request.user, report.employee)),
        "is_own_other_subsidiary": is_own and not is_active,
        "lines": lines,
        "line_fields": line_fields,
        "header_custom": cf.rows(header_fields, report.custom_values, report.transaction_type_id),
        "can_approve": report.status == ExpenseReport.Status.PENDING_APPROVAL
                       and services.can_approve(request.user, report),
        "my_role": services.approval_role(request.user, report)
                   if report.status == ExpenseReport.Status.PENDING_APPROVAL else "",
        "pending_with": services.pending_with(report),
        "approval_chain": services.approval_chain(report),
        "can_reject_approved": report.status == ExpenseReport.Status.APPROVED
                               and services.can_reject(request.user, report),
        "history": history_for(report),
        "policy": policy_check(report) if report.status in (ExpenseReport.Status.DRAFT,
                                                              ExpenseReport.Status.PENDING_APPROVAL) else None,
        "can_sync_report": services.can_sync(request.user, report),
        "can_delete": services.can_delete(request.user, report),
        "can_sync": request.user.has_perm("expenses.sync_expensereport"),
        "integration_logs": report.integration_logs.all()[:25],
        "reject_form": RejectForm(),
        "can_create_settlement": services.can_create_settlement(request.user, report),
        "company_paid": report.company_paid_total,
        "reimbursable": report.reimbursable_total,
        "can_repeat": not report.is_settlement and not report.is_cash_advance and enabled("recurring_reports")
                      and services.acts_for(request.user, report.employee),
        "settlement": getattr(report, "settlement", None) if report.is_cash_advance else None,
        "comments": report.comments.filter(parent=None).select_related("author").prefetch_related(
            "mentions", "replies__author", "replies__mentions"),
        "comment_count": report.comments.count(),

    })


@login_required
@require_POST
def report_comment(request, pk):
    report = get_object_or_404(services.visible_reports(request.user), pk=pk)
    try:
        parent = request.POST.get("parent") or None
        if parent is not None and not parent.isdigit():
            raise ValidationError(_("The comment you reply to is not on this report."))
        services.add_comment(report, request.user, request.POST.get("text", ""), parent=parent and int(parent),
                             mentions=request.POST.getlist("mention"))
        messages.success(request, _("Comment added."))
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    return redirect(reverse("expenses:report_detail", args=[report.pk]) + "#comments")


@login_required
@require_POST
def report_submit(request, pk):
    report = get_object_or_404(ExpenseReport, pk=pk, employee=_employee_or_403(request))
    try:
        services.submit(report, request.user)
        messages.success(request, _("%(ref)s submitted for approval.") % {"ref": report.reference})
    except ValidationError as exc:
        messages.error(request, _error_text(exc))
    return redirect("expenses:report_detail", pk=pk)


@login_required
@require_POST
def report_delete(request, pk):
    report = get_object_or_404(ExpenseReport, pk=pk, employee=_employee_or_403(request))
    if not services.can_delete(request.user, report):
        messages.error(request, _("Only drafts that were never submitted can be deleted."))
        return redirect("expenses:report_detail", pk=pk)
    report.delete()
    messages.success(request, _("Draft deleted."))
    return redirect("expenses:report_list")


@login_required
def team_list(request):
    reports = services.team_reports(request.user).for_lists()
    status = request.GET.get("status")
    if status:
        reports = reports.filter(status=status)
    employee = request.GET.get("employee")
    if employee:
        reports = reports.filter(employee__user_id=employee)
    search = ReportSearchForm(request.GET)
    reports = search.apply(reports)
    from .models import Employee
    people = Employee.objects.filter(
        pk__in=services.team_reports(request.user).values("employee_id"), user__isnull=False).order_by("name")
    page = _page(request, reports)
    return render(request, "expenses/team_list.html", {
        "search": search,
        "reports": page,
        "page_obj": page,
        "statuses": ExpenseReport.Status.choices,
        "current_status": status,
        "people": list({e.user_id: e for e in people}.values()),   # one entry per person
        "current_employee": employee,
        "is_finance": services.is_finance(request.user),
    })


@login_required
def approval_list(request):
    search = ReportSearchForm(request.GET)
    page = _page(request, search.apply(services.reports_awaiting(request.user)).for_lists()
                 .order_by("submitted_at", "id"))
    reports = list(page)
    overdue_before = timezone.now() - timezone.timedelta(days=settings.APPROVAL_REMINDER_DAYS)
    policies = policy_check_many(reports)          # one batch, not one check per report
    for report in reports:
        report.my_role = services.approval_role(request.user, report)
        report.policy = policies[report.pk]
        report.overdue = bool(report.submitted_at and report.submitted_at <= overdue_before)
    return render(request, "expenses/approval_list.html", {
        "search": search,
        "reports": reports,
        "page_obj": page,
        "to_reject": services.reports_to_reject(request.user),
        "reminder_days": settings.APPROVAL_REMINDER_DAYS,
        "covering_for": services.active_delegations(delegate=request.user),
    })


@login_required
def delegations(request):
    """Out of office: let someone else approve while you are away."""
    from .forms import DelegationForm
    from .models import ApprovalDelegation

    form = DelegationForm(request.POST or None, delegator=request.user)
    if request.method == "POST":
        if "delete" in request.POST:
            ApprovalDelegation.objects.filter(pk=request.POST["delete"], delegator=request.user).delete()
            messages.success(request, _("Delegation removed."))
            return redirect("expenses:delegations")
        if form.is_valid():
            d = form.save()
            messages.success(request, _("%(name)s can approve for you from %(start)s to %(end)s.") % {
                "name": services.display_name(d.delegate), "start": date_format(d.start_date),
                "end": date_format(d.end_date)})
            return redirect("expenses:delegations")
    today = timezone.localdate()
    return render(request, "expenses/delegations.html", {
        "form": form,
        "given": ApprovalDelegation.objects.filter(delegator=request.user, end_date__gte=today).select_related("delegate"),
        "received": ApprovalDelegation.objects.filter(delegate=request.user, end_date__gte=today).select_related("delegator"),
        "today": today,
    })


@login_required
@require_POST
def report_approve(request, pk):
    report = get_object_or_404(services.visible_reports(request.user), pk=pk)
    try:
        services.approve(report, request.user)
    except ValidationError as exc:
        messages.error(request, _error_text(exc))
        return redirect("expenses:report_detail", pk=pk)
    report.refresh_from_db()
    if report.sync_status == ExpenseReport.SyncStatus.SENT:
        messages.success(request, _("Approved and posted to NetSuite as %(id)s.") % {"id": report.ns_tran_id or report.ns_internal_id})
    elif report.sync_status == ExpenseReport.SyncStatus.FAILED:
        messages.warning(request, _("Approved, but NetSuite sync failed: %(error)s") % {"error": report.last_sync_error})
    else:
        messages.success(request, _("Approved. The report will be posted to NetSuite shortly."))
    return redirect("expenses:approval_list")


@login_required
@require_POST
def report_reject(request, pk):
    report = get_object_or_404(services.visible_reports(request.user), pk=pk)
    form = RejectForm(request.POST)
    try:
        services.reject(report, request.user, form.data.get("reason", ""))
        messages.success(request, _("%(ref)s returned to the employee.") % {"ref": report.reference})
        return redirect("expenses:approval_list")
    except ValidationError as exc:
        messages.error(request, _error_text(exc))
        return redirect("expenses:report_detail", pk=pk)


@login_required
@permission_required("expenses.sync_expensereport", raise_exception=True)
@require_POST
def report_sync(request, pk):
    report = get_object_or_404(ExpenseReport, pk=pk)
    try:
        push_expense_report(report)
        messages.success(request, _("Posted to NetSuite as %(id)s.") % {"id": report.ns_tran_id or report.ns_internal_id})
    except (NetSuiteError, ValueError) as exc:
        messages.error(request, _("NetSuite sync failed: %(error)s") % {"error": exc})
    return redirect("expenses:report_detail", pk=pk)


@login_required
@permission_required("expenses.sync_expensereport", raise_exception=True)
def integration(request):
    if request.method == "POST":
        try:
            counts = pull_reference_data()
            messages.success(request, "Reference data refreshed: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
        except NetSuiteError as exc:
            messages.error(request, f"Refresh failed: {exc}")
        return redirect("expenses:integration")
    S = ExpenseReport.Status
    logs = IntegrationLog.objects.select_related("report")
    direction = request.GET.get("direction", "")
    if direction:
        logs = logs.filter(direction=direction)
    only_failed = request.GET.get("failed") == "1"
    if only_failed:
        logs = logs.filter(success=False)
    return render(request, "expenses/integration.html", {
        "failed": ExpenseReport.objects.filter(status=S.APPROVED, sync_status=ExpenseReport.SyncStatus.FAILED)
        .select_related("employee"),
        "queued": ExpenseReport.objects.filter(status=S.APPROVED, sync_status=ExpenseReport.SyncStatus.NOT_SENT)
        .select_related("employee"),
        "deleted": ExpenseReport.objects.filter(status=S.APPROVED, sync_status=ExpenseReport.SyncStatus.DELETED)
        .select_related("employee"),
        "logs": logs[:100],
        "directions": IntegrationLog.Direction.choices,
        "current_direction": direction,
        "only_failed": only_failed,
    })


@login_required
def exchange_rate(request):
    """JSON: NetSuite rate for ?currency=<id>&date=YYYY-MM-DD into the current subsidiary's currency."""
    from datetime import date as _date

    from django.http import JsonResponse

    from .models import Currency
    from .rates import lookup

    emp = request.employee
    wanted = request.GET.get("employee", "")
    if wanted.isdigit():   # the report's employee, e.g. when entering as their expense delegate
        emp = services.enterable_employees(request.user).filter(pk=int(wanted)).first() or emp
    try:
        currency = Currency.objects.get(pk=request.GET.get("currency"))
        on = _date.fromisoformat(request.GET.get("date", ""))
    except (Currency.DoesNotExist, ValueError, TypeError):
        return JsonResponse({"error": "currency and date (YYYY-MM-DD) are required"}, status=400)
    base = emp.currency if emp else None
    result = lookup(currency, base, on)
    return JsonResponse({
        "rate": format(result.rate.normalize(), "f") if result.rate is not None else None,  # never 1.7E+4
        "effective_date": result.effective_date.isoformat() if result.effective_date else None,
        "source": result.source,
        "base_currency": base.symbol if base else None,
    })


@login_required
def receipt_download(request, line_id):
    line = get_object_or_404(ExpenseLine.objects.select_related("report"), pk=line_id)
    if not services.visible_reports(request.user).filter(pk=line.report_id).exists() or not line.receipt:
        raise Http404
    return FileResponse(line.receipt.open("rb"), filename=line.receipt_filename)



@login_required
def approval_rules(request):
    """Approval rules in priority order, with a tester: which rule applies and who approves."""

    from django import forms as dj_forms

    from . import routing
    from .admin import describe_conditions, shadowed_by, step_text
    from .models import ApprovalGroup, ApprovalRule, Employee, ExpenseTransactionType

    from .setup import has_any_perm

    if not has_any_perm(request.user, ApprovalRule):
        raise PermissionDenied

    class TesterForm(dj_forms.Form):
        employee = dj_forms.ModelChoiceField(
            Employee.objects.filter(is_active=True).select_related("subsidiary").order_by("name"))
        transaction_type = dj_forms.ModelChoiceField(
            ExpenseTransactionType.objects.filter(is_active=True), required=False, empty_label="Reimbursement")
        is_settlement = dj_forms.BooleanField(required=False, label="Cash Advance settlement")
        amount = dj_forms.DecimalField(min_value=0, decimal_places=2, initial=0,
                                       help_text="In the employee's subsidiary currency")

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.fields["employee"].label_from_instance = lambda e: f"{e.name} – {e.subsidiary or 'no subsidiary'}"
            from . import custom_fields as cf

            for f in cf.condition_fields():      # rules can depend on header custom fields
                if f.is_list:
                    self.fields[cf.COND_PREFIX + f.key] = dj_forms.ChoiceField(
                        label=f.label, required=False,
                        choices=[("", "–")] + [(o.value, o.label) for o in cf.options(f)])
                elif f.field_type == cf.T.CHECKBOX:
                    self.fields[cf.COND_PREFIX + f.key] = dj_forms.BooleanField(label=f.label, required=False)
                else:
                    self.fields[cf.COND_PREFIX + f.key] = dj_forms.CharField(label=f.label, required=False)
            for f in self.fields.values():
                f.widget.attrs.setdefault("class", "size-4" if isinstance(f.widget, dj_forms.CheckboxInput)
                                          else ("select" if isinstance(f.widget, dj_forms.Select) else "input"))

    form = TesterForm(request.GET or None)
    result = None
    if form.is_bound and form.is_valid():
        data = form.cleaned_data
        from . import custom_fields as cf

        values = {}
        for name, value in data.items():
            if name.startswith(cf.COND_PREFIX) and value not in (None, ""):
                key = name[len(cf.COND_PREFIX):]
                values[key] = value if isinstance(value, bool) else {"id": value} if any(
                    f.key == key and f.is_list for f in cf.condition_fields()) else value
        rule, rows = routing.preview(data["employee"], data["transaction_type"] or ExpenseTransactionType.default(),
                                     data["is_settlement"], data["amount"], custom_values=values)
        result = {"rule": rule, "rows": rows}
    rules = list(ApprovalRule.objects.select_related("subsidiary", "department", "ns_class", "location",
                                                     "transaction_type").prefetch_related("steps__user", "steps__group"))
    for rule in rules:
        rule.summary = describe_conditions(rule)
        rule.chain = " → ".join(step_text(s) for s in rule.steps.all())
        rule.shadow = shadowed_by(rule)
    return render(request, "expenses/approval_rules.html", {
        "rules": rules, "form": form, "result": result,
        "finance_group": ApprovalGroup.finance(),
        "finance_members": ApprovalGroup.finance().members.filter(is_active=True).count()
        if ApprovalGroup.finance() else 0,
        "can_change": request.user.has_perm("expenses.change_approvalrule"),
        "can_add": request.user.has_perm("expenses.add_approvalrule"),
        "can_groups": has_any_perm(request.user, ApprovalGroup),
    })


@login_required
def setup_manager(request):
    """Setup manager: every Setup page this user may open, grouped (like NetSuite's Setup Manager)."""
    from .setup import is_account_admin, setup_overview

    onboarding = None
    if request.tenant is not None and is_account_admin(request.user):
        from .onboarding import progress

        onboarding = progress(request)
    groups = setup_overview(request, onboarding)
    if not groups:
        raise PermissionDenied
    return render(request, "expenses/setup/manager.html", {
        "groups": groups, "can_enable": request.tenant is not None and is_account_admin(request.user)})


@login_required
def getting_started(request):
    """Setup → Getting started (account administrators)."""
    from . import onboarding
    from .setup import is_account_admin

    if request.tenant is None or not is_account_admin(request.user):
        raise PermissionDenied
    if request.method == "POST" and request.POST.get("action") == "invite":
        result = onboarding.invite_employees(request.user)
        onboarding.forget_progress(request)
        if result["created"] or result["joined"]:
            messages.success(request, f"Invited {result['created'] + result['joined']} employee(s): "
                                      f"{result['created']} new login(s) got an e-mail to set a password; "
                                      f"{result['joined']} already had a login and can sign in with it.")
        elif not result["skipped"]:
            messages.info(request, "Every employee with an e-mail address already has a login.")
        if result["skipped"]:
            messages.warning(request, f"{result['skipped']} employee(s) were not invited. {result['limit']}")
        return redirect("expenses:getting_started")
    onboarding.forget_progress(request)
    steps = onboarding.steps(request.tenant)
    required = [s for s in steps if s.required]
    return render(request, "expenses/getting_started.html", {
        "steps": steps, "done": sum(1 for s in required if s.done), "total": len(required)})


@login_required
def comment_people(request, pk):
    """People who can be tagged (@) on this report, loaded by the comment box when someone types @."""
    from django.http import JsonResponse

    report = get_object_or_404(services.visible_reports(request.user), pk=pk)
    return JsonResponse([{"id": u.pk, "name": services.display_name(u), "email": u.email}
                         for u in services.mentionable(report, request.user)], safe=False)

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from netsuite.exceptions import NetSuiteError
from netsuite.sync import pull_reference_data, push_expense_report

from . import services
from .forms import ExpenseLineFormSet, ExpenseReportForm, RejectForm
from .models import ExpenseLine, ExpenseReport, SyncLog


def _employee_or_403(request):
    emp = getattr(request.user, "employee", None)
    if emp is None:
        raise PermissionDenied(
            "Your login is not linked to a NetSuite employee. Ask Finance to check your email address in NetSuite."
        )
    return emp


def _error_text(exc: ValidationError) -> str:
    return " ".join(exc.messages)


@login_required
def report_list(request):
    emp = getattr(request.user, "employee", None)
    reports = emp.expense_reports.prefetch_related("lines") if emp else ExpenseReport.objects.none()
    status = request.GET.get("status")
    if status:
        reports = reports.filter(status=status)
    return render(request, "expenses/report_list.html", {
        "reports": reports,
        "employee": emp,
        "statuses": ExpenseReport.Status.choices,
        "current_status": status,
    })


@login_required
def report_edit(request, pk=None):
    emp = _employee_or_403(request)
    if pk:
        report = get_object_or_404(ExpenseReport, pk=pk, employee=emp)
        if not report.is_editable:
            messages.warning(request, "This report can no longer be edited.")
            return redirect("expenses:report_detail", pk=pk)
    else:
        report = ExpenseReport(
            employee=emp, subsidiary=emp.subsidiary, department=emp.department,
            ns_class=emp.ns_class, location=emp.location,
        )

    form = ExpenseReportForm(request.POST or None, instance=report)
    formset = ExpenseLineFormSet(
        request.POST or None, request.FILES or None, instance=report,
        form_kwargs={"default_currency": emp.currency},
    )
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        with transaction.atomic():
            report = form.save()
            formset.instance = report
            formset.save()
        if "submit" in request.POST:
            try:
                services.submit(report, request.user)
                messages.success(request, f"{report.reference} submitted for approval.")
            except ValidationError as exc:
                messages.error(request, _error_text(exc))
                return redirect("expenses:report_edit", pk=report.pk)
        else:
            messages.success(request, f"{report.reference} saved as draft.")
        return redirect("expenses:report_detail", pk=report.pk)

    return render(request, "expenses/report_form.html", {"form": form, "formset": formset, "report": report})


@login_required
def report_detail(request, pk):
    report = get_object_or_404(services.visible_reports(request.user).select_related("employee"), pk=pk)
    return render(request, "expenses/report_detail.html", {
        "report": report,
        "lines": report.lines.select_related("category", "currency"),
        "can_approve": report.status == ExpenseReport.Status.SUBMITTED and services.can_approve(request.user, report),
        "can_sync": request.user.has_perm("expenses.sync_expensereport"),
        "sync_logs": report.sync_logs.all()[:10],
        "reject_form": RejectForm(),
    })


@login_required
@require_POST
def report_submit(request, pk):
    report = get_object_or_404(ExpenseReport, pk=pk, employee__user=request.user)
    try:
        services.submit(report, request.user)
        messages.success(request, f"{report.reference} submitted for approval.")
    except ValidationError as exc:
        messages.error(request, _error_text(exc))
    return redirect("expenses:report_detail", pk=pk)


@login_required
@require_POST
def report_delete(request, pk):
    report = get_object_or_404(ExpenseReport, pk=pk, employee__user=request.user)
    if report.status != ExpenseReport.Status.DRAFT:
        messages.error(request, "Only drafts can be deleted.")
        return redirect("expenses:report_detail", pk=pk)
    report.delete()
    messages.success(request, "Draft deleted.")
    return redirect("expenses:report_list")


@login_required
def approval_list(request):
    reports = services.reports_awaiting(request.user).select_related("employee").prefetch_related("lines")
    return render(request, "expenses/approval_list.html", {"reports": reports})


@login_required
@require_POST
def report_approve(request, pk):
    report = get_object_or_404(ExpenseReport, pk=pk)
    try:
        services.approve(report, request.user)
    except ValidationError as exc:
        messages.error(request, _error_text(exc))
        return redirect("expenses:report_detail", pk=pk)
    report.refresh_from_db()
    if report.status == ExpenseReport.Status.SYNCED:
        messages.success(request, f"Approved and posted to NetSuite as {report.ns_tran_id or report.ns_internal_id}.")
    elif report.status == ExpenseReport.Status.SYNC_FAILED:
        messages.warning(request, f"Approved, but NetSuite sync failed: {report.last_sync_error}")
    else:
        messages.success(request, "Approved. The report will be posted to NetSuite shortly.")
    return redirect("expenses:approval_list")


@login_required
@require_POST
def report_reject(request, pk):
    report = get_object_or_404(ExpenseReport, pk=pk)
    form = RejectForm(request.POST)
    try:
        services.reject(report, request.user, form.data.get("reason", ""))
        messages.success(request, f"{report.reference} returned to the employee.")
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
        messages.success(request, f"Posted to NetSuite as {report.ns_tran_id or report.ns_internal_id}.")
    except (NetSuiteError, ValueError) as exc:
        messages.error(request, f"NetSuite sync failed: {exc}")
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
    return render(request, "expenses/integration.html", {
        "failed": ExpenseReport.objects.filter(status=S.SYNC_FAILED).select_related("employee"),
        "queued": ExpenseReport.objects.filter(status=S.APPROVED).select_related("employee"),
        "logs": SyncLog.objects.select_related("report")[:50],
    })


@login_required
def receipt_download(request, line_id):
    line = get_object_or_404(ExpenseLine.objects.select_related("report"), pk=line_id)
    if not services.visible_reports(request.user).filter(pk=line.report_id).exists() or not line.receipt:
        raise Http404
    return FileResponse(line.receipt.open("rb"), filename=line.receipt.name.rsplit("/", 1)[-1])

"""
Data integration between the portal and NetSuite.

pull_reference_data()   NetSuite -> portal  (employees, categories, segments)
push_expense_report()   portal -> NetSuite  (approved expense reports)
"""
import base64
import logging
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from expenses.models import (
    Currency, Department, Employee, ExpenseCategory, ExpenseReport, Location, NsClass, Subsidiary, SyncLog,
)

from .client import get_client
from .exceptions import NetSuiteError

logger = logging.getLogger("netsuite")

# ---------------------------------------------------------------------------
# Pull reference data
# ---------------------------------------------------------------------------
SIMPLE_QUERIES = [
    # (model, SuiteQL, extra field mapping)
    (Currency, "SELECT id, name, symbol, isinactive FROM currency", {"symbol": "symbol"}),
    (Department, "SELECT id, name, isinactive FROM department", {}),
    (NsClass, "SELECT id, name, isinactive FROM classification", {}),
    (Location, "SELECT id, name, isinactive FROM location", {}),
    (ExpenseCategory, "SELECT id, name, description, isinactive FROM expensecategory", {"description": "description"}),
]
SUBSIDIARY_QUERY = "SELECT id, name, currency, isinactive FROM subsidiary"
EMPLOYEE_QUERY = (
    "SELECT id, entityid, firstname, lastname, email, subsidiary, department, class, location, "
    "supervisor, isinactive FROM employee"
)


def _fk(model, ns_id):
    if not ns_id:
        return None
    return model.objects.filter(ns_id=str(ns_id)).first()


def _upsert(model, row, **extra):
    obj, _ = model.objects.update_or_create(
        ns_id=str(row["id"]),
        defaults={
            "name": (row.get("name") or "")[:255],
            "is_active": row.get("isinactive") != "T",
            "last_synced": timezone.now(),
            **extra,
        },
    )
    return obj


def pull_reference_data(client=None, stdout=None) -> dict:
    client = client or get_client()
    counts = {}

    def log(msg):
        stdout.write(msg) if stdout else logger.info(msg)

    try:
        with transaction.atomic():
            for model, query, mapping in SIMPLE_QUERIES:
                n = 0
                for row in client.suiteql(query):
                    _upsert(model, row, **{f: (row.get(c) or "") for f, c in mapping.items()})
                    n += 1
                counts[str(model._meta.verbose_name_plural)] = n

            # Subsidiaries only exist in OneWorld accounts.
            try:
                n = 0
                for row in client.suiteql(SUBSIDIARY_QUERY):
                    _upsert(Subsidiary, row, currency=_fk(Currency, row.get("currency")))
                    n += 1
                counts["subsidiaries"] = n
            except NetSuiteError as exc:
                log(f"Skipping subsidiaries ({exc}) – probably not a OneWorld account.")

            rows = list(client.suiteql(EMPLOYEE_QUERY))
            for row in rows:
                full_name = " ".join(filter(None, [row.get("firstname"), row.get("lastname")])) or row.get("entityid")
                _upsert(
                    Employee,
                    {**row, "name": full_name},
                    entity_id=row.get("entityid") or "",
                    email=(row.get("email") or "").lower(),
                    subsidiary=_fk(Subsidiary, row.get("subsidiary")),
                    department=_fk(Department, row.get("department")),
                    ns_class=_fk(NsClass, row.get("class")),
                    location=_fk(Location, row.get("location")),
                )
            # Second pass: supervisors reference other employees.
            for row in rows:
                Employee.objects.filter(ns_id=str(row["id"])).update(supervisor=_fk(Employee, row.get("supervisor")))
            counts["employees"] = len(rows)
            counts["users linked"] = link_users_to_employees()
    except NetSuiteError as exc:
        SyncLog.objects.create(kind=SyncLog.Kind.PULL_REFERENCE, success=False, message=str(exc))
        raise

    SyncLog.objects.create(
        kind=SyncLog.Kind.PULL_REFERENCE, success=True, message=", ".join(f"{k}: {v}" for k, v in counts.items())
    )
    for k, v in counts.items():
        log(f"  {k}: {v}")
    return counts


def link_users_to_employees() -> int:
    """
    Attach portal logins to NetSuite employees with the same email address.

    Several employee records (one per subsidiary) may share an email; they are
    all linked to the same login. Records with a different email can be
    linked manually in the admin.
    """
    User = get_user_model()
    linked = 0
    for emp in Employee.objects.filter(user__isnull=True).exclude(email=""):
        user = User.objects.filter(email__iexact=emp.email).order_by("pk").first()
        if user:
            emp.user = user
            emp.save(update_fields=["user"])
            linked += 1
    return linked


# ---------------------------------------------------------------------------
# Push expense reports
# ---------------------------------------------------------------------------
def _ref(obj):
    return {"id": obj.ns_id} if obj else None


def _money(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01")))


def build_expense_report_payload(report: ExpenseReport) -> dict:
    """Map a portal ExpenseReport to the NetSuite REST `expenseReport` record."""
    emp = report.employee
    body = {
        "entity": _ref(emp),
        "tranDate": report.tran_date.isoformat(),
        "memo": report.purpose[:999],
        "subsidiary": _ref(report.subsidiary or emp.subsidiary),
        "department": _ref(report.department),
        "class": _ref(report.ns_class),
        "location": _ref(report.location),
        "expense": {"items": []},
    }
    if settings.NETSUITE["MARK_SUPERVISOR_APPROVED"]:
        body["supervisorApproval"] = True

    for line in report.lines.select_related("category", "currency"):
        item = {
            "expenseDate": line.expense_date.isoformat(),
            "category": _ref(line.category),
            "currency": _ref(line.currency),
            "foreignAmount": _money(line.amount),
            "exchangeRate": float(line.exchange_rate),
            "amount": _money(line.base_amount),
            "memo": line.memo[:999],
            # Segments always equal the header (which follows the employee record)
            "department": _ref(report.department),
            "class": _ref(report.ns_class),
            "location": _ref(report.location),
        }
        body["expense"]["items"].append({k: v for k, v in item.items() if v not in (None, "")})

    return {k: v for k, v in body.items() if v is not None}


def _upload_receipts(client, report: ExpenseReport):
    cfg = settings.NETSUITE
    if not (cfg["RECEIPT_RESTLET_SCRIPT_ID"] and cfg["RECEIPT_RESTLET_DEPLOY_ID"]):
        return 0
    uploaded = 0
    for line in report.lines.exclude(receipt="").filter(ns_receipt_file_id=""):
        with line.receipt.open("rb") as fh:
            contents = base64.b64encode(fh.read()).decode()
        result = client.call_restlet(
            cfg["RECEIPT_RESTLET_SCRIPT_ID"],
            cfg["RECEIPT_RESTLET_DEPLOY_ID"],
            {
                "expenseReportId": report.ns_internal_id,
                "fileName": f"{report.reference}_{line.pk}_{line.receipt.name.rsplit('/', 1)[-1]}",
                "contents": contents,
            },
        )
        line.ns_receipt_file_id = str(result.get("fileId", ""))
        line.save(update_fields=["ns_receipt_file_id"])
        uploaded += 1
    return uploaded


def push_expense_report(report: ExpenseReport, client=None) -> ExpenseReport:
    """Create/update the report in NetSuite. Idempotent thanks to upsert by external ID."""
    if report.status != ExpenseReport.Status.APPROVED:
        raise ValueError(f"{report.reference} is '{report.get_status_display()}'; only Approved reports can be "
                         "sent to NetSuite.")

    client = client or get_client()
    payload = build_expense_report_payload(report)
    report.sync_attempts += 1
    try:
        internal_id = client.upsert_record(
            "expenseReport", report.netsuite_external_id, payload, replace_sublists=["expense"]
        )
        record = client.get_record("expenseReport", internal_id, fields=["tranId"])
        report.ns_internal_id = str(internal_id)
        report.ns_tran_id = record.get("tranId", "") or ""
        report.sync_status = ExpenseReport.SyncStatus.SENT
        report.synced_at = timezone.now()
        report.last_sync_error = ""
        report.save()
        n_files = _upload_receipts(client, report)
        msg = f"Posted as {report.ns_tran_id or internal_id} (internal ID {internal_id}); {n_files} receipt(s) uploaded"
        SyncLog.objects.create(
            kind=SyncLog.Kind.PUSH_REPORT, report=report, success=True, message=msg, request_payload=payload
        )
        logger.info("Expense report %s: %s", report.pk, msg)
    except NetSuiteError as exc:
        if not report.ns_internal_id:  # a failed re-send keeps the record that already exists
            report.sync_status = ExpenseReport.SyncStatus.FAILED
        report.last_sync_error = str(exc)
        report.save()
        SyncLog.objects.create(
            kind=SyncLog.Kind.PUSH_REPORT, report=report, success=False, message=str(exc), request_payload=payload
        )
        logger.warning("Expense report %s failed to sync: %s", report.pk, exc)
        raise
    return report


def push_pending_reports(client=None, max_attempts=5):
    """Push every approved / previously failed report. Returns (ok, failed)."""
    client = client or get_client()
    ok = failed = 0
    qs = ExpenseReport.objects.filter(
        status=ExpenseReport.Status.APPROVED,
        sync_status__in=[ExpenseReport.SyncStatus.NOT_SENT, ExpenseReport.SyncStatus.FAILED],
        sync_attempts__lt=max_attempts,
    )
    for report in qs:
        try:
            push_expense_report(report, client=client)
            ok += 1
        except NetSuiteError:
            failed += 1
    return ok, failed

"""
Data integration between the portal and NetSuite.

pull_reference_data()   NetSuite -> portal  (employees, categories, segments)
push_expense_report()   portal -> NetSuite  (approved expense reports)
"""
import base64
import logging
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from tenants.netsuite import ns_config

from expenses.models import (
    AccountingPeriod, Currency, ExpenseTransactionType, CurrencyRate, Department, Employee, ExpenseCategory, ExpenseReport, Location, NsClass, Subsidiary,
    SyncLog,
)

from .client import get_client
from .exceptions import NetSuiteError
from .integration_log import activity

logger = logging.getLogger("netsuite")

# ---------------------------------------------------------------------------
# Pull reference data
# ---------------------------------------------------------------------------
SIMPLE_QUERIES = [
    # (model, SuiteQL, extra field mapping)
    (Currency, "SELECT id, name, symbol, isinactive FROM currency", {"symbol": "symbol"}),
    # Segments come with their parent ("Subdepartment of" …), used by role restrictions
    (Department, "SELECT id, name, parent, isinactive FROM department", {}),
    (NsClass, "SELECT id, name, parent, isinactive FROM classification", {}),
    (Location, "SELECT id, name, parent, tranprefix, isinactive FROM location", {}),
    (ExpenseCategory, "SELECT id, name, description, isinactive FROM expensecategory", {"description": "description"}),
]
SUBSIDIARY_QUERY = "SELECT id, name, parent, currency, tranprefix, isinactive FROM subsidiary"
# Subsidiaries and locations bring NetSuite's Transaction Prefix (the default of their
# Document number prefix). If an account's role cannot read it, they are pulled without it.
OPTIONAL_COLUMN = ", tranprefix"
# Rates are only needed for recent expense dates. Dates are formatted explicitly so the
# result does not depend on the integration user's date-format preference.
# Posting periods (months only). Verify field names in your account's Records Catalog.
PERIOD_QUERY = (
    "SELECT id, periodname, TO_CHAR(startdate, 'YYYY-MM-DD') AS startdate, "
    "TO_CHAR(enddate, 'YYYY-MM-DD') AS enddate, closed, aplocked, alllocked FROM accountingperiod "
    "WHERE isyear = 'F' AND isquarter = 'F' AND enddate >= TO_DATE('{since}', 'YYYY-MM-DD')"
)
RATE_QUERY = (
    "SELECT id, basecurrency, transactioncurrency, exchangerate, "
    "TO_CHAR(effectivedate, 'YYYY-MM-DD') AS effectivedate FROM currencyrate "
    "WHERE effectivedate >= TO_DATE('{since}', 'YYYY-MM-DD')"
)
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


def _fetch(client, label, query):
    """Run one SuiteQL query (network only) under its own log activity."""
    if OPTIONAL_COLUMN in query:
        try:
            with activity(f"Pull reference data: {label}", record_type=label):
                return list(client.suiteql(query))
        except NetSuiteError as exc:
            logger.warning("Pulling %s without the transaction prefix: %s", label, exc)
            query = query.replace(OPTIONAL_COLUMN, "")
    with activity(f"Pull reference data: {label}", record_type=label):
        return list(client.suiteql(query))


def _set_doc_prefixes(model, rows):
    """Store NetSuite's Transaction Prefix; it becomes the Document number prefix unless overridden in the portal."""
    for row in rows:
        if "tranprefix" not in row:
            continue
        ns_prefix = (row.get("tranprefix") or "")[:20]
        records = model.objects.filter(ns_id=str(row["id"]))
        records.update(ns_doc_number_prefix=ns_prefix)
        records.filter(doc_number_prefix_overridden=False).update(doc_number_prefix=ns_prefix)


def pull_reference_data(client=None, stdout=None) -> dict:
    """
    Fetch everything from NetSuite first, then write it in one transaction.
    Keeping network calls outside the transaction means their IntegrationLog
    rows survive even when the pull fails.
    """
    client = client or get_client()
    counts = {}

    def log(msg):
        stdout.write(msg) if stdout else logger.info(msg)

    try:
        fetched = [(model, mapping, _fetch(client, str(model._meta.verbose_name_plural), query))
                   for model, query, mapping in SIMPLE_QUERIES]
        try:  # subsidiaries only exist in OneWorld accounts
            subsidiaries = _fetch(client, "subsidiaries", SUBSIDIARY_QUERY)
        except NetSuiteError as exc:
            log(f"Skipping subsidiaries ({exc}) – probably not a OneWorld account.")
            subsidiaries = None
        employees = _fetch(client, "employees", EMPLOYEE_QUERY)
        since = timezone.localdate() - timedelta(days=settings.EXCHANGE_RATE_HISTORY_DAYS)
        try:  # only exists when Multiple Currencies is enabled
            rates = _fetch(client, "currency rates", RATE_QUERY.format(since=since.isoformat()))
        except NetSuiteError as exc:
            log(f"Skipping currency rates ({exc}).")
            rates = None
        cfg = ns_config()
        try:  # custom record 'Expense Transaction Type'
            types = _fetch(client, "transaction types",
                           f"SELECT id, name, isinactive, {cfg['TXN_TYPE_KIND_FIELD']} AS kind "
                           f"FROM {cfg['TXN_TYPE_RECORD']}")
        except NetSuiteError as exc:
            log(f"Skipping transaction types ({exc}).")
            types = None
        try:
            periods = _fetch(client, "accounting periods", PERIOD_QUERY.format(since=since.isoformat()))
        except NetSuiteError as exc:
            log(f"Skipping accounting periods ({exc}).")
            periods = None
    except NetSuiteError as exc:
        SyncLog.objects.create(kind=SyncLog.Kind.PULL_REFERENCE, success=False, message=str(exc))
        raise

    with transaction.atomic():
        for model, mapping, rows in fetched:
            for row in rows:
                _upsert(model, row, **{f: (row.get(c) or "") for f, c in mapping.items()})
            counts[str(model._meta.verbose_name_plural)] = len(rows)
            if model in (Department, NsClass, Location):   # parents once every row exists
                for row in rows:
                    model.objects.filter(ns_id=str(row["id"])).update(parent=_fk(model, row.get("parent")))
            if model is Location:
                _set_doc_prefixes(Location, rows)
        if subsidiaries is not None:
            for row in subsidiaries:
                _upsert(Subsidiary, row, currency=_fk(Currency, row.get("currency")))
            for row in subsidiaries:   # parents once every row exists
                Subsidiary.objects.filter(ns_id=str(row["id"])).update(parent=_fk(Subsidiary, row.get("parent")))
            _set_doc_prefixes(Subsidiary, subsidiaries)
            counts["subsidiaries"] = len(subsidiaries)
        for row in employees:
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
        for row in employees:
            Employee.objects.filter(ns_id=str(row["id"])).update(supervisor=_fk(Employee, row.get("supervisor")))
        counts["employees"] = len(employees)
        if rates is not None:
            counts["currency rates"] = _store_rates(rates)
        if types is not None:
            kinds = {k.value for k in ExpenseTransactionType.Kind}
            for row in types:
                kind = str(row.get("kind") or row.get(ns_config()["TXN_TYPE_KIND_FIELD"]) or "").strip().lower()
                if kind not in kinds:  # fall back to the name, e.g. "Cash Advance" -> cash_advance
                    kind = str(row.get("name") or "").strip().lower().replace(" ", "_")
                _upsert(ExpenseTransactionType, row,
                        kind=kind if kind in kinds else ExpenseTransactionType.Kind.REIMBURSEMENT)
            counts["transaction types"] = len(types)
        if periods is not None:
            for row in periods:
                _upsert(AccountingPeriod, {**row, "name": row.get("periodname") or "", "isinactive": "F"},
                        start_date=date.fromisoformat(row["startdate"][:10]),
                        end_date=date.fromisoformat(row["enddate"][:10]),
                        closed=row.get("closed") == "T", ap_locked=row.get("aplocked") == "T",
                        all_locked=row.get("alllocked") == "T")
            counts["accounting periods"] = len(periods)
        counts["users linked"] = link_users_to_employees()
        from expenses.custom_fields import refresh_all_options
        try:   # options of the account's 'List from NetSuite' custom fields
            options = refresh_all_options(client)
            if options:
                counts["custom field options"] = options
        except NetSuiteError as exc:
            log(f"Skipping custom field options ({exc}).")

    SyncLog.objects.create(
        kind=SyncLog.Kind.PULL_REFERENCE, success=True, message=", ".join(f"{k}: {v}" for k, v in counts.items())
    )
    for k, v in counts.items():
        log(f"  {k}: {v}")
    return counts


def _store_rates(rows) -> int:
    currencies = {c.ns_id: c for c in Currency.objects.all()}
    stored = 0
    for row in rows:
        base, currency = currencies.get(str(row.get("basecurrency"))), currencies.get(str(row.get("transactioncurrency")))
        if not (base and currency and row.get("exchangerate") and row.get("effectivedate")):
            continue
        CurrencyRate.objects.update_or_create(ns_id=str(row["id"]), defaults={
            "base_currency": base, "currency": currency, "rate": Decimal(str(row["exchangerate"])),
            "effective_date": date.fromisoformat(str(row["effectivedate"])[:10])})
        stored += 1
    return stored


def link_users_to_employees() -> int:
    """
    Attach portal logins to NetSuite employees with the same email address.

    Several employee records (one per subsidiary) may share an email; they are
    all linked to the same login. Only members of the active account are linked.
    Records with a different email can be linked in Setup → Employees.
    """
    from tenants.context import require_tenant

    User = get_user_model()
    tenant = require_tenant()
    members = User.objects.filter(memberships__tenant=tenant, memberships__is_active=True)  # never another account's
    linked = 0
    for emp in Employee.objects.filter(user__isnull=True).exclude(email=""):
        user = members.filter(email__iexact=emp.email).order_by("pk").first()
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
    from tenants.features import segment_on

    emp = report.employee
    # Segments the account has turned off (Setup → Enable features) are never sent
    segments = {"department": _ref(report.department) if segment_on("department") else None,
                "class": _ref(report.ns_class) if segment_on("ns_class") else None,
                "location": _ref(report.location) if segment_on("location") else None}
    body = {
        "entity": _ref(emp),
        "tranDate": report.tran_date.isoformat(),
        "memo": report.purpose[:999],
        "subsidiary": _ref(report.subsidiary or emp.subsidiary),
        **segments,
        "expense": {"items": []},
    }
    if ns_config()["MARK_SUPERVISOR_APPROVED"]:
        body["supervisorApproval"] = True
    if ns_config().get("SEND_DOCUMENT_NUMBER") and report.document_number:
        body["tranId"] = report.document_number

    # Transaction type and Cash Advance (custom body fields, see NETSUITE["FIELDS"])
    f = ns_config()["FIELDS"]
    if report.transaction_type_id:
        body[f["transaction_type"]] = _ref(report.transaction_type)
    body[f["is_settlement"]] = report.is_settlement
    if report.is_settlement and report.settles_id:
        advance = report.settles
        if advance.ns_internal_id:
            body[f["cash_advance"]] = {"id": advance.ns_internal_id}
        body[f["advance_amount"]] = _money(report.advance_total)
        body[f["amount_due"]] = _money(report.amount_due)   # negative: the employee returns the difference
        if report.return_payment_date:
            body[f["return_payment_date"]] = report.return_payment_date.isoformat()

    # The account's own custom fields (Setup → Custom fields), mapped to its NetSuite fields
    from expenses import custom_fields as cf
    from expenses.models import CustomField

    header_fields = cf.definitions(CustomField.Scope.HEADER, active_only=False)
    line_fields = cf.definitions(CustomField.Scope.LINE, active_only=False)
    body.update(cf.netsuite_values(header_fields, report.custom_values))

    for line in report.lines.select_related("category", "currency", "allowance_rate"):
        if report.is_settlement and line.amount == 0:
            continue  # nothing was spent on this planned expense
        item = {
            "expenseDate": line.expense_date.isoformat(),
            "category": _ref(line.category),
            "currency": _ref(line.currency),
            "foreignAmount": _money(line.amount),
            "exchangeRate": float(line.exchange_rate),
            "amount": _money(line.base_amount),
            "memo": line.memo[:999],
            # mileage / per diem: NetSuite's expense line quantity and rate (amount = quantity × rate)
            **({"quantity": float(line.quantity), "rate": float(line.allowance_rate.rate)}
               if line.allowance_rate_id and line.quantity else {}),
            # paid with a corporate card: not reimbursed to the employee
            **({"isNonReimbursable": True} if line.paid_by_company else {}),
            # Segments always equal the header (which follows the employee record)
            **segments,
            **cf.netsuite_values(line_fields, line.custom_values),
        }
        body["expense"]["items"].append({k: v for k, v in item.items() if v not in (None, "")})

    return {k: v for k, v in body.items() if v is not None}


def _upload_receipts(client, report: ExpenseReport):
    cfg = ns_config()
    if not (cfg["RECEIPT_RESTLET_SCRIPT_ID"] and cfg["RECEIPT_RESTLET_DEPLOY_ID"]):
        return 0
    uploaded = 0
    for line in report.lines.exclude(receipt="").filter(ns_receipt_file_id=""):
        with line.receipt.open("rb") as fh:
            contents = base64.b64encode(fh.read()).decode()
        with activity("Upload receipt", record_type="expense line", record_id=line.pk,
                      ns_record_id=report.ns_internal_id, report=report):
            result = client.call_restlet(
                cfg["RECEIPT_RESTLET_SCRIPT_ID"],
                cfg["RECEIPT_RESTLET_DEPLOY_ID"],
                {
                    "expenseReportId": report.ns_internal_id,
                    "fileName": f"{report.reference}_{line.pk}_{line.receipt_filename}",
                    "contents": contents,
                },
            )
        line.ns_receipt_file_id = str(result.get("fileId", ""))
        line._change_reason = "Receipt uploaded to NetSuite"
        line.save(update_fields=["ns_receipt_file_id"])
        uploaded += 1
    if report.return_proof and not report.ns_return_proof_file_id:  # settlement: proof of the returned advance
        with report.return_proof.open("rb") as fh:
            contents = base64.b64encode(fh.read()).decode()
        with activity("Upload advance return proof", record_type="expense report", record_id=report.pk,
                      ns_record_id=report.ns_internal_id, report=report):
            result = client.call_restlet(cfg["RECEIPT_RESTLET_SCRIPT_ID"], cfg["RECEIPT_RESTLET_DEPLOY_ID"], {
                "expenseReportId": report.ns_internal_id,
                "fileName": f"{report.reference}_return_{report.return_proof_filename}",
                "contents": contents,
            })
        ExpenseReport.objects.filter(pk=report.pk).update(ns_return_proof_file_id=str(result.get("fileId", "")))
        uploaded += 1
    return uploaded


def _link_settlement_on_advance(client, settlement: ExpenseReport):
    """Point the Cash Advance in NetSuite to its settlement. A failure is logged, not fatal."""
    advance = settlement.settles
    if not (advance and advance.ns_internal_id and settlement.ns_internal_id):
        return
    field = ns_config()["FIELDS"]["settlement"]
    try:
        with activity("Link settlement on cash advance", record_type="expense report", record_id=advance.pk,
                      ns_record_id=advance.ns_internal_id, report=advance):
            client.patch_record("expenseReport", advance.ns_internal_id, {field: {"id": settlement.ns_internal_id}})
    except NetSuiteError as exc:
        SyncLog.objects.create(kind=SyncLog.Kind.PUSH_REPORT, report=settlement, success=False,
                               message=f"Settlement posted, but linking it on {advance.reference} failed: {exc}")


# Fields a push writes. Saving only these means a status change made meanwhile is kept.
PUSH_FIELDS = ["ns_internal_id", "ns_tran_id", "sync_status", "synced_at", "last_sync_error", "sync_attempts",
               "updated_at"]


def push_expense_report(report: ExpenseReport, client=None) -> ExpenseReport:
    """Create/update the report in NetSuite. Idempotent thanks to upsert by external ID."""
    if report.status != ExpenseReport.Status.APPROVED:
        raise ValueError(f"{report.reference} is '{report.get_status_display()}'; only Approved reports can be "
                         "sent to NetSuite.")
    if report.sync_status == ExpenseReport.SyncStatus.DELETED:
        raise ValueError(f"The NetSuite transaction for {report.reference} was deleted in NetSuite. "
                         "Reject the report so the employee can correct it; it is re-created after approval.")

    client = client or get_client()
    if report.is_settlement and not report.lines.exclude(amount=0).exists():
        # Every actual amount is zero: the whole advance is returned; NetSuite gets no expense report.
        report.sync_status = ExpenseReport.SyncStatus.NOT_NEEDED
        report.last_sync_error = ""
        report._change_reason = "Nothing to post: no actual spending, the full advance is returned"
        report.save(update_fields=PUSH_FIELDS)
        SyncLog.objects.create(kind=SyncLog.Kind.PUSH_REPORT, report=report, success=True,
                               message="Nothing posted: all actual amounts are zero")
        return report
    payload = build_expense_report_payload(report)
    report.sync_attempts += 1
    try:
        with activity("Push expense report", record_type="expense report", record_id=report.pk,
                      ns_record_id=report.ns_internal_id, report=report):
            internal_id = client.upsert_record(
                "expenseReport", report.netsuite_external_id, payload, replace_sublists=["expense"]
            )
        if not str(internal_id or "").isdigit():
            # No internal ID back from NetSuite = the transaction was not created.
            raise NetSuiteError("NetSuite did not return an internal ID; the transaction is treated as not created.")
        with activity("Read expense report number", record_type="expense report", record_id=report.pk,
                      ns_record_id=internal_id, report=report):
            record = client.get_record("expenseReport", internal_id, fields=["tranId"])
        report.ns_internal_id = str(internal_id)
        report.ns_tran_id = record.get("tranId", "") or ""
        report.sync_status = ExpenseReport.SyncStatus.SENT
        report.synced_at = timezone.now()
        report.last_sync_error = ""
        report._change_reason = f"Posted to NetSuite as {report.ns_tran_id or internal_id}"
        report.save(update_fields=PUSH_FIELDS)
        n_files = _upload_receipts(client, report)
        if report.is_settlement:
            _link_settlement_on_advance(client, report)
        msg = f"Posted as {report.ns_tran_id or internal_id} (internal ID {internal_id}); {n_files} receipt(s) uploaded"
        SyncLog.objects.create(
            kind=SyncLog.Kind.PUSH_REPORT, report=report, success=True, message=msg, request_payload=payload
        )
        logger.info("Expense report %s: %s", report.pk, msg)
    except NetSuiteError as exc:
        if not report.ns_internal_id:  # a failed re-send keeps the record that already exists
            report.sync_status = ExpenseReport.SyncStatus.FAILED
        report.last_sync_error = str(exc)
        report._change_reason = "NetSuite push failed"
        report.save(update_fields=PUSH_FIELDS)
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

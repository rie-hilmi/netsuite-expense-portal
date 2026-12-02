"""
An account's data when a customer leaves: export everything, then (system owner only) delete it permanently.

Export (`request_export` → background `build_export`): a zip with
* one CSV per record type (every account-owned table), secrets left out;
* `users.csv`: the account's logins (e-mail and name, never passwords or 2FA secrets);
* every receipt and return proof, under `receipts/<report number>/`;
* README.txt describing the files.
Account administrators start it on Account settings and download it there for EXPORT_KEEP_DAYS; the system
owner can start it from the Django admin. Expired files are deleted by a daily job.

Deletion (`delete_account`, Django admin → Accounts → "Delete permanently", account must be inactive first):
every account-owned row and its audit history, the NetSuite connection, usage, exports and stored files, and the
logins that belong to no other account. It cannot be undone.
"""
import csv
import io
import json
import logging
import tempfile
import zipfile
from datetime import timedelta

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files import File
from django.core.files.storage import default_storage
from django.db import models, transaction
from django.db.models.deletion import ProtectedError
from django.utils import timezone

from .context import tenant_context
from .crypto import EncryptedTextField
from .scoping import TenantOwned, TenantScoped

logger = logging.getLogger("tenants.lifecycle")


def account_models():
    """Every model whose rows belong to an account (TenantOwned or TenantScoped)."""
    return [m for m in apps.get_models()
            if issubclass(m, (TenantOwned, TenantScoped)) and not m._meta.abstract and not m._meta.proxy]


def rows_of(model, tenant):
    path = getattr(model, "TENANT_PATH", "tenant") or "tenant"
    return model.all_tenants.filter(**{f"{path}_id": tenant.pk})


def _columns(model):
    return [f for f in model._meta.concrete_fields if not isinstance(f, EncryptedTextField)]


def _value(obj, field):
    value = getattr(obj, field.attname)
    if isinstance(field, models.FileField):
        return value.name if value else ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return "" if value is None else value


def _write_csv(zf, name, header, rows):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(rows)
    zf.writestr(name, buffer.getvalue().encode("utf-8-sig"))     # BOM: Excel opens UTF-8 correctly


README = """ClaimBucket data export for {name} ({slug})
Created {created} UTC.

* One CSV file per record type (UTF-8). Columns are the database fields; "<name>_id" columns refer to the
  "id" column of the related file (e.g. expense_expenseline.csv report_id -> expense_expensereport.csv id).
  Secrets (NetSuite keys, tokens) are not included.
* users.csv: the people with access to the account (e-mail and name).
* receipts/<report number>/: every receipt and return proof, named <line id>-<original name>.
"""


def write_export(tenant, target) -> int:
    """Write the zip for this account to a binary file object. Returns the number of files included."""
    count = 0
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("README.txt", README.format(name=tenant.name, slug=tenant.slug,
                                                created=timezone.now().strftime("%Y-%m-%d %H:%M")))
        for model in account_models():
            cols = _columns(model)
            rows = ([_value(o, f) for f in cols] for o in rows_of(model, tenant).order_by("pk").iterator())
            _write_csv(zf, f"{model._meta.app_label}_{model._meta.model_name}.csv", [f.attname for f in cols], rows)
        Membership = apps.get_model("tenants", "Membership")
        user_ids = rows_of(Membership, tenant).values_list("user_id", flat=True)
        users = get_user_model().objects.filter(pk__in=user_ids).order_by("pk")
        _write_csv(zf, "users.csv", ["id", "email", "first_name", "last_name", "last_login", "date_joined"],
                   ([u.pk, u.email, u.first_name, u.last_name, u.last_login or "", u.date_joined] for u in users))
        for number, name, stored in _stored_files(tenant):
            try:
                with default_storage.open(stored, "rb") as fh:
                    zf.writestr(f"receipts/{number}/{name}", fh.read())
                count += 1
            except (FileNotFoundError, OSError):
                logger.warning("Export of %s: file %s is missing", tenant.slug, stored)
    return count


def _stored_files(tenant):
    """(report number, file name in the zip, storage name) of every receipt and return proof."""
    ExpenseReport = apps.get_model("expenses", "ExpenseReport")
    ExpenseLine = apps.get_model("expenses", "ExpenseLine")
    for line in rows_of(ExpenseLine, tenant).exclude(receipt="").select_related("report").iterator():
        number = line.report.reference
        number = number.replace("/", "-")
        yield number, f"{line.pk}-{line.receipt.name.rsplit('/', 1)[-1]}", line.receipt.name
    for report in rows_of(ExpenseReport, tenant).exclude(return_proof="").iterator():
        number = report.reference
        number = number.replace("/", "-")
        yield number, f"return-proof-{report.return_proof.name.rsplit('/', 1)[-1]}", report.return_proof.name


def request_export(tenant, user=None):
    """Create the export record and build it in the background."""
    from expenses.tasks import enqueue

    from .context import no_tenant
    from .models import AccountExport

    with tenant_context(tenant):
        export = AccountExport.objects.create(requested_by=user)
    with no_tenant():           # platform job: also works for an inactive account (before its deletion)
        enqueue("tenants.lifecycle.build_export", export.pk)
    return export


def build_export(export_id):
    from .models import AccountExport

    export = AccountExport.all_tenants.select_related("tenant").filter(pk=export_id).first()
    if export is None:
        return "gone"
    try:
        with tempfile.TemporaryFile() as tmp:
            files = write_export(export.tenant, tmp)
            tmp.seek(0)
            stamp = timezone.now().strftime("%Y%m%d-%H%M%S")
            export.file.save(f"{export.tenant.slug}-{stamp}.zip", File(tmp), save=False)
            export.size = export.file.size
        export.status = AccountExport.Status.READY
        export.expires_at = timezone.now() + timedelta(days=settings.EXPORT_KEEP_DAYS)
        result = f"export ready ({files} files)"
    except Exception as exc:  # noqa: BLE001 - recorded on the export, shown to the administrator
        logger.exception("Export %s failed", export_id)
        export.status, export.error = AccountExport.Status.FAILED, f"{type(exc).__name__}: {exc}"[:2000]
        result = "export failed"
    export.finished_at = timezone.now()
    export.save()
    return result


def purge_exports():
    """Daily: delete export files past their expiry date."""
    from .models import AccountExport

    removed = 0
    for export in AccountExport.all_tenants.filter(expires_at__lt=timezone.now()):
        if export.file:
            export.file.delete(save=False)
        export.delete()
        removed += 1
    return removed


# --- permanent deletion ---------------------------------------------------------------------------------
def deletion_summary(tenant) -> dict:
    """What a deletion would remove (shown on the confirmation page)."""
    out = {m._meta.verbose_name_plural: rows_of(m, tenant).count() for m in account_models()}
    out = {k: v for k, v in out.items() if v}
    out["logins deleted (no other account)"] = len(_logins_only_here(tenant))
    out["stored files"] = sum(1 for _ in _stored_files(tenant))
    return out


def _logins_only_here(tenant):
    Membership = apps.get_model("tenants", "Membership")
    here = set(Membership.all_tenants.filter(tenant=tenant).values_list("user_id", flat=True))
    elsewhere = set(Membership.all_tenants.filter(user_id__in=here).exclude(tenant=tenant)
                    .values_list("user_id", flat=True))
    keep = set(get_user_model().objects.filter(pk__in=here).filter(
        models.Q(is_superuser=True) | models.Q(is_staff=True)).values_list("pk", flat=True))
    return here - elsewhere - keep


def delete_account(tenant_id):
    """Permanently delete an (inactive) account and everything in it."""
    from .models import AccountExport, LoginAttempt, Tenant

    tenant = Tenant.objects.filter(pk=tenant_id).first()
    if tenant is None:
        return "already gone"
    if tenant.is_active:
        raise ValueError("Deactivate the account before deleting it.")
    files = [stored for _, _, stored in _stored_files(tenant)]
    files += [e.file.name for e in AccountExport.all_tenants.filter(tenant=tenant) if e.file]
    users = _logins_only_here(tenant)
    emails = list(get_user_model().objects.filter(pk__in=users).values_list("email", flat=True))
    slug = tenant.slug
    with transaction.atomic():
        ExpenseReport = apps.get_model("expenses", "ExpenseReport")
        rows_of(ExpenseReport, tenant).update(settles=None)            # self-reference (PROTECT)
        pending = {m: list(rows_of(m, tenant).values_list("pk", flat=True)) for m in account_models()}
        remaining = [m for m in pending if pending[m]]
        for _ in range(len(remaining) + 1):                             # delete in dependency order
            if not remaining:
                break
            left = []
            for model in remaining:
                try:
                    with transaction.atomic():
                        model.all_tenants.filter(pk__in=pending[model]).delete()
                except ProtectedError:
                    left.append(model)
            if len(left) == len(remaining):
                raise RuntimeError(f"Could not delete: {', '.join(m.__name__ for m in left)}")
            remaining = left
        for model, pks in pending.items():         # audit history last: the deletions above add history rows
            history = getattr(model, "history", None)
            if history is not None and pks:
                history.model.objects.filter(id__in=pks).delete()
        get_user_model().objects.filter(pk__in=users).delete()
        LoginAttempt.objects.filter(email__in=[e.lower() for e in emails if e]).delete()
        from .models import NetSuiteConnection

        NetSuiteConnection.history.model.objects.filter(tenant_id=tenant.pk).delete()
        tenant_pk = tenant.pk
        tenant.delete()                                                 # connection, usage, exports cascade
        type(tenant).history.model.objects.filter(id=tenant_pk).delete()   # incl. the deletion just recorded
    transaction.on_commit(lambda: _delete_files(files))
    logger.warning("Account %s deleted permanently (%s logins, %s files)", slug, len(users), len(files))
    return f"account {slug} deleted"


def _delete_files(names):
    for name in names:
        try:
            default_storage.delete(name)
        except Exception:  # noqa: BLE001 - a missing file is fine
            logger.warning("Could not delete stored file %s", name)

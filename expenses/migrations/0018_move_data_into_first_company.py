"""
Single-company installation → multi-company.

Existing data (if any) moves into a first company:
* every company-owned row, including the change history, gets that company;
* every login becomes a member; superusers become its administrators;
* Django groups become company roles (same permissions), and users keep them;
* the NetSuite settings from .env become the company's NetSuite connection
  (secrets encrypted; the private key file is read into the database);
* the NetSuite inbound key from .env is kept (only its hash is stored).

A new, empty database is left alone: companies are created with
`python manage.py create_company` or `load_demo_data`.

Logins become e-mail based: a unique index on the lower-cased e-mail is added
when the existing e-mails allow it (otherwise the portal still refuses duplicates).
"""
import hashlib
import os
from pathlib import Path

from django.conf import settings
from django.db import migrations

DIRECT = ["Subsidiary", "Department", "NsClass", "Location", "Currency", "ExpenseCategory", "ExpenseTransactionType",
          "Employee", "AccountingPeriod", "CurrencyRate", "ExpenseReport", "SyncLog", "IntegrationLog",
          "ApprovalDelegation", "CategoryLimit", "ApprovalGroup", "ApprovalRule"]
HISTORICAL = ["HistoricalExpenseReport", "HistoricalApprovalDelegation", "HistoricalCategoryLimit",
              "HistoricalApprovalGroup", "HistoricalApprovalRule"]

EMAIL_INDEX = "auth_user_email_lower_unique"


def has_data(apps):
    """Anything worth keeping? (The empty Finance group made by migration 0016 does not count.)"""
    User = apps.get_model("auth", "User")
    return User.objects.exists() or any(apps.get_model("expenses", m).objects.exists()
                                        for m in DIRECT if m != "ApprovalGroup")


def forwards(apps, schema_editor):
    if not has_data(apps):
        # New database: each company gets its own Finance group when it is created.
        apps.get_model("expenses", "ApprovalGroup").objects.filter(tenant__isnull=True).delete()
        apps.get_model("expenses", "HistoricalApprovalGroup").objects.filter(tenant__isnull=True).delete()
        return
    Tenant = apps.get_model("tenants", "Tenant")
    Connection = apps.get_model("tenants", "NetSuiteConnection")
    Membership = apps.get_model("tenants", "Membership")
    TenantRole = apps.get_model("tenants", "TenantRole")
    User = apps.get_model("auth", "User")
    Group = apps.get_model("auth", "Group")

    tenant = Tenant.objects.create(name=os.environ.get("FIRST_COMPANY_NAME", "My company"), slug="default")
    for name in DIRECT + HISTORICAL:
        apps.get_model("expenses", name).objects.filter(tenant__isnull=True).update(tenant=tenant)

    cfg = settings.NETSUITE
    key = ""
    if cfg.get("PRIVATE_KEY_PATH"):
        try:
            key = Path(cfg["PRIVATE_KEY_PATH"]).read_text()
        except OSError:
            key = ""
    token = cfg.get("INBOUND_TOKEN", "")
    Connection.objects.create(
        tenant=tenant, auth_mode=cfg.get("AUTH_MODE", "mock"), account_id=cfg.get("ACCOUNT_ID", ""),
        client_id=cfg.get("CLIENT_ID", ""), certificate_id=cfg.get("CERTIFICATE_ID", ""), private_key=key,
        jwt_algorithm=cfg.get("JWT_ALGORITHM", "PS256"),
        consumer_key=cfg.get("CONSUMER_KEY", ""), consumer_secret=cfg.get("CONSUMER_SECRET", ""),
        token_id=cfg.get("TOKEN_ID", ""), token_secret=cfg.get("TOKEN_SECRET", ""),
        sync_on_approve=cfg.get("SYNC_ON_APPROVE", True), mark_supervisor_approved=cfg.get("MARK_SUPERVISOR_APPROVED", True),
        external_id_prefix=cfg.get("EXTERNAL_ID_PREFIX", "EXPPORTAL-"),
        receipt_restlet_script_id=cfg.get("RECEIPT_RESTLET_SCRIPT_ID", "") or "",
        receipt_restlet_deploy_id=cfg.get("RECEIPT_RESTLET_DEPLOY_ID", "") or "",
        timeout=cfg.get("TIMEOUT", 60),
        inbound_token_hash=hashlib.sha256(token.encode()).hexdigest() if token else "",
        inbound_token_hint=token[-4:] if token else "",
    )

    roles = {}
    for group in Group.objects.prefetch_related("permissions"):
        role = TenantRole.objects.create(tenant=tenant, name=group.name[:100])
        role.permissions.set(group.permissions.all())
        roles[group.pk] = role
    for user in User.objects.prefetch_related("groups", "user_permissions"):
        membership = Membership.objects.create(tenant=tenant, user=user, is_admin=user.is_superuser)
        membership.roles.set([roles[g.pk] for g in user.groups.all()])
        direct = list(user.user_permissions.all())
        if direct:   # permissions given to one person directly become a personal role
            role = TenantRole.objects.create(tenant=tenant, name=f"Personal: {(user.email or user.username)}"[:100])
            role.permissions.set(direct)
            membership.roles.add(role)


def backwards(apps, schema_editor):
    pass  # the columns are dropped by the previous migration


def add_email_index(apps, schema_editor):
    from django.db.models import Count
    from django.db.models.functions import Lower

    User = apps.get_model("auth", "User")
    dupes = (User.objects.exclude(email="").annotate(e=Lower("email")).values("e")
             .annotate(n=Count("id")).filter(n__gt=1).exists())
    if not dupes:
        schema_editor.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {EMAIL_INDEX} ON auth_user (LOWER(email)) WHERE email <> ''")


def drop_email_index(apps, schema_editor):
    schema_editor.execute(f"DROP INDEX IF EXISTS {EMAIL_INDEX}")


class Migration(migrations.Migration):
    dependencies = [
        ("expenses", "0017_tenant_columns"),
        ("tenants", "0001_initial"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
        migrations.RunPython(add_email_index, drop_email_index),
    ]

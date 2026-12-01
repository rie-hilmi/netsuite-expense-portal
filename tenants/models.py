"""
Accounts (tenants), who belongs to them, their roles and their NetSuite connection.

A login (auth.User) is global; a Membership gives it access to one account, with
that account's roles. Permissions are always evaluated for the active account
(see backends.py), so a role in one account grants nothing in another.
"""
import hashlib
import secrets
import zoneinfo

from django.conf import settings
from django.contrib.auth.models import Permission
from django.core.validators import RegexValidator
from django.db import models

from .crypto import EncryptedTextField
from .scoping import TenantManager, TenantOwned


TIME_ZONES = [(tz, tz) for tz in sorted(zoneinfo.available_timezones()) if "/" in tz and not tz.startswith("Etc/")]


class Tenant(models.Model):
    name = models.CharField(max_length=150)
    slug = models.SlugField(max_length=50, unique=True,
                            help_text="Short code used by commands (--account) and in the API, e.g. 'acme'.")
    is_active = models.BooleanField(default=True, help_text="Inactive accounts cannot log in or sync.")
    time_zone = models.CharField(
        max_length=64, blank=True,   # choices only on the form: the list differs between servers
        help_text="Dates and times for this account (e.g. Asia/Jakarta). Empty: the server's DJANGO_TIME_ZONE.")
    logo = models.TextField(blank=True, editable=False,
                            help_text="Small PNG shown next to the application logo (stored as a data URI).")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "account"
        verbose_name_plural = "accounts"

    def __str__(self):
        return self.name

    @property
    def badge(self) -> str:
        """NetSuite-style tag for the account switcher: 'Demo' (simulated) or 'SB' (sandbox)."""
        conn = getattr(self, "_netsuite_cache", None) or NetSuiteConnection.objects.filter(tenant=self).first()
        if conn is None or conn.auth_mode == NetSuiteConnection.AuthMode.MOCK:
            return "Demo"
        return "SB" if "_SB" in conn.account_id.upper() or "-SB" in conn.account_id.upper() else ""

    @property
    def netsuite(self):
        """The account's NetSuite connection (created with the account)."""
        conn = getattr(self, "_netsuite_cache", None)
        if conn is None:
            conn, _ = NetSuiteConnection.objects.get_or_create(tenant=self)
            self._netsuite_cache = conn
        return conn


class Restriction(models.TextChoices):
    """
    Which of other people's expense reports a role sees (NetSuite: Role → Restrictions).
    Own reports, reports entered as an expense delegate and reports to approve are always visible.
    """

    NONE = "none", "None"
    OWN_AND_UNASSIGNED = "own_unassigned", "Own and unassigned"
    OWN_AND_SEGMENT_SUBORDINATES = "segment_subordinates", "Own and segment's subordinates"
    OWN_AND_EMPLOYEE_SUBORDINATES = "employee_subordinates", "Own and employee's subordinates"


SEGMENT_RESTRICTIONS = {Restriction.OWN_AND_UNASSIGNED, Restriction.OWN_AND_SEGMENT_SUBORDINATES}


class TenantRole(TenantOwned):
    """A named set of permissions within one account (e.g. 'Finance', 'Approver admin')."""

    name = models.CharField(max_length=100)
    description = models.CharField(max_length=255, blank=True)
    permissions = models.ManyToManyField(Permission, blank=True, related_name="+")
    restriction = models.CharField(
        max_length=24, choices=Restriction.choices, default=Restriction.OWN_AND_EMPLOYEE_SUBORDINATES,
        help_text="Which of other people's expense reports this role sees.")
    restrict_department = models.BooleanField("department", default=True)
    restrict_class = models.BooleanField("class", default=False)
    restrict_location = models.BooleanField("location", default=False)

    @property
    def restricted_segments(self):
        """For the segment options: which segments the report must match (all of them)."""
        return [name for name, on in (("department", self.restrict_department), ("ns_class", self.restrict_class),
                                      ("location", self.restrict_location)) if on]

    class Meta:
        ordering = ["name"]
        verbose_name = "role"
        constraints = [models.UniqueConstraint(fields=["tenant", "name"], name="unique_role_name_per_tenant")]

    def __str__(self):
        return self.name


class Membership(TenantOwned):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="memberships")
    is_admin = models.BooleanField(
        "account administrator", default=False,
        help_text="Every permission in this account, including users, roles and the NetSuite connection.")
    roles = models.ManyToManyField(TenantRole, blank=True, related_name="memberships")
    is_active = models.BooleanField(default=True, help_text="Inactive members cannot open this account.")
    created_at = models.DateTimeField(auto_now_add=True)
    # The role last worked in here (the default next time, like NetSuite's default role)
    last_role_key = models.CharField(max_length=20, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["user__email"]
        constraints = [models.UniqueConstraint(fields=["tenant", "user"], name="unique_membership")]

    def __str__(self):
        return f"{self.user} @ {self.tenant_id}"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class NetSuiteConnection(models.Model):
    """How the portal talks to one account's NetSuite. Secrets are stored encrypted."""

    class AuthMode(models.TextChoices):
        MOCK = "mock", "Demo (no NetSuite, simulated)"
        OAUTH2 = "oauth2", "OAuth 2.0 machine-to-machine (recommended)"
        TBA = "tba", "Token-based authentication"

    tenant = models.OneToOneField(Tenant, on_delete=models.CASCADE, related_name="netsuite_connection",
                                  verbose_name="account")
    auth_mode = models.CharField(max_length=10, choices=AuthMode.choices, default=AuthMode.MOCK)
    account_id = models.CharField(
        "account ID", max_length=40, blank=True,
        validators=[RegexValidator(r"^[0-9A-Za-z_-]*$", "Letters, digits, _ and - only, e.g. 1234567_SB1.")],
        help_text="Setup → Account → Account Information, e.g. 1234567 or 1234567_SB1.")
    # OAuth 2.0 M2M
    client_id = models.CharField("client ID", max_length=200, blank=True)
    certificate_id = models.CharField("certificate ID", max_length=200, blank=True)
    private_key = EncryptedTextField("private key (PEM)", blank=True)
    jwt_algorithm = models.CharField("signing algorithm", max_length=10, default="PS256",
                                     choices=[("PS256", "PS256 (RSA-PSS)"), ("ES256", "ES256 (EC)"),
                                              ("RS256", "RS256 (legacy)")])
    # TBA
    consumer_key = EncryptedTextField(blank=True)
    consumer_secret = EncryptedTextField(blank=True)
    token_id = EncryptedTextField("token ID", blank=True)
    token_secret = EncryptedTextField(blank=True)
    # Behaviour
    sync_on_approve = models.BooleanField("post to NetSuite on approval", default=True)
    mark_supervisor_approved = models.BooleanField(default=True)
    send_document_number = models.BooleanField(
        "send the document number to NetSuite", default=False,
        help_text="Posts the portal's document number (Setup → Document numbering) as the expense report's "
                  "Transaction Number. NetSuite must allow it: Setup → Company → Auto-Generated Numbers → "
                  "Expense Report → Allow Override.")
    external_id_prefix = models.CharField(max_length=30, default="EXPPORTAL-")
    receipt_restlet_script_id = models.CharField("receipt RESTlet script ID", max_length=100, blank=True)
    receipt_restlet_deploy_id = models.CharField("receipt RESTlet deployment ID", max_length=100, blank=True)
    timeout = models.PositiveSmallIntegerField("timeout (seconds)", default=60)
    # NetSuite → portal: the key NetSuite sends; only its hash is stored
    inbound_token_hash = models.CharField(max_length=64, blank=True, db_index=True)
    inbound_token_hint = models.CharField(max_length=8, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "NetSuite connection"

    def __str__(self):
        return f"{self.tenant}: {self.get_auth_mode_display()}"

    def new_inbound_token(self) -> str:
        """Create (or replace) the key NetSuite uses to call the portal. Returned once, never stored in clear."""
        token = secrets.token_urlsafe(48)
        self.inbound_token_hash = hash_token(token)
        self.inbound_token_hint = token[-4:]
        self.save(update_fields=["inbound_token_hash", "inbound_token_hint", "updated_at"])
        return token

    @classmethod
    def for_inbound_token(cls, token: str):
        if not token:
            return None
        return cls.objects.select_related("tenant").filter(
            inbound_token_hash=hash_token(token), tenant__is_active=True).first()

    def as_config(self) -> dict:
        """settings.NETSUITE (product-wide constants) overlaid with this account's values."""
        return {
            **settings.NETSUITE,
            "AUTH_MODE": self.auth_mode, "ACCOUNT_ID": self.account_id,
            "CLIENT_ID": self.client_id, "CERTIFICATE_ID": self.certificate_id, "PRIVATE_KEY": self.private_key,
            "PRIVATE_KEY_PATH": "", "JWT_ALGORITHM": self.jwt_algorithm,
            "CONSUMER_KEY": self.consumer_key, "CONSUMER_SECRET": self.consumer_secret,
            "TOKEN_ID": self.token_id, "TOKEN_SECRET": self.token_secret,
            "TIMEOUT": self.timeout, "SYNC_ON_APPROVE": self.sync_on_approve,
            "MARK_SUPERVISOR_APPROVED": self.mark_supervisor_approved,
            "SEND_DOCUMENT_NUMBER": self.send_document_number,
            "EXTERNAL_ID_PREFIX": self.external_id_prefix,
            "RECEIPT_RESTLET_SCRIPT_ID": self.receipt_restlet_script_id,
            "RECEIPT_RESTLET_DEPLOY_ID": self.receipt_restlet_deploy_id,
            "CACHE_KEY": (self.tenant_id, self.updated_at.isoformat() if self.updated_at else ""),
        }


__all__ = ["Tenant", "TenantRole", "Membership", "NetSuiteConnection", "TenantManager", "hash_token"]

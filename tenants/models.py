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
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models

from .audit import audit_trail
from .crypto import EncryptedTextField
from .scoping import TenantManager, TenantOwned


TIME_ZONES = [(tz, tz) for tz in sorted(zoneinfo.available_timezones()) if "/" in tz and not tz.startswith("Etc/")]


class Plan(models.Model):
    """A subscription plan (system owner, Django admin). Usage is recorded per account in UsageMonth."""

    name = models.CharField(max_length=80, unique=True)
    description = models.CharField(max_length=255, blank=True)
    currency = models.CharField(max_length=3, default="USD")
    monthly_price = models.DecimalField(max_digits=12, decimal_places=2, default=0,
                                        help_text="Includes the users below.")
    included_users = models.PositiveIntegerField(default=10, help_text="Active users included in the price.")
    price_per_extra_user = models.DecimalField(max_digits=10, decimal_places=2, default=0,
                                               help_text="Per active user above the included number, per month.")
    max_users = models.PositiveIntegerField(null=True, blank=True,
                                            help_text="Hard limit on the account's users (members). Empty: no limit.")
    is_active = models.BooleanField(default=True, help_text="Inactive plans cannot be given to accounts.")

    class Meta:
        ordering = ["monthly_price", "name"]

    def __str__(self):
        return self.name

    def bill(self, active_users):
        from decimal import Decimal

        extra = max(0, active_users - self.included_users)
        return (self.monthly_price + extra * self.price_per_extra_user).quantize(Decimal("0.01"))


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
    # Subscription (system owner)
    language = models.CharField("default language", max_length=10, default="en", help_text=(
        "For people who have not chosen a language, and for e-mails to them."))
    plan = models.ForeignKey(Plan, null=True, blank=True, on_delete=models.PROTECT, related_name="accounts")
    trial_ends_on = models.DateField(null=True, blank=True, help_text="Empty: not on trial.")
    # Security (Account settings → Security)
    require_two_factor = models.BooleanField(
        "require two-factor authentication", default=False,
        help_text="Everyone working in this account must use an authenticator app code at login.")
    min_password_length = models.PositiveSmallIntegerField(
        "minimum password length", default=8, validators=[MinValueValidator(8), MaxValueValidator(64)])
    password_complexity = models.BooleanField(
        "require upper and lower case and a digit", default=False)
    session_timeout_minutes = models.PositiveSmallIntegerField(
        "log out after (minutes of inactivity)", null=True, blank=True,
        validators=[MinValueValidator(5), MaxValueValidator(24 * 60)], help_text="Empty: the server default.")
    # Setup → Enable features: {feature key: bool}; a missing key uses the feature's default (see features.py)
    features = models.JSONField(default=dict, blank=True, help_text="Optional features turned on or off.")

    history = audit_trail(excluded_fields=["logo"])   # account settings: security policy, plan, language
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


    history = audit_trail(m2m_fields=["permissions"])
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


    history = audit_trail(m2m_fields=["roles"])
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


    history = audit_trail(excluded_fields=["private_key", "consumer_key", "consumer_secret", "token_id",
                                          "token_secret", "inbound_token_hash"])   # never keep secrets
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


class TwoFactor(models.Model):
    """A login's authenticator app (TOTP, see tenants/security.py). One per login, for every account."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="two_factor")
    secret = EncryptedTextField()
    confirmed_at = models.DateTimeField(null=True, blank=True, help_text="Empty: set up but not confirmed yet.")
    last_step = models.BigIntegerField(default=0, help_text="Last 30-second step used (a code works once).")
    recovery_codes = models.JSONField(default=list, blank=True, help_text="Hashes of the unused recovery codes.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "two-factor authentication"

    def __str__(self):
        return f"2FA for {self.user}"

    @property
    def active(self) -> bool:
        return self.confirmed_at is not None


class UsageMonth(models.Model):
    """Usage of one account in one month (recorded daily by tenants.usage.record); the basis for billing."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="usage", verbose_name="account")
    month = models.DateField(help_text="First day of the month.")
    active_users = models.PositiveIntegerField(default=0, help_text="People who worked in the account this month.")
    members = models.PositiveIntegerField(default=0, help_text="Active members at the end of the month (so far).")
    reports_created = models.PositiveIntegerField(default=0)
    reports_submitted = models.PositiveIntegerField(default=0)
    reports_approved = models.PositiveIntegerField(default=0)
    reports_posted = models.PositiveIntegerField("posted to NetSuite", default=0)
    plan_name = models.CharField(max_length=80, blank=True)
    estimated_bill = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=3, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-month", "tenant__name"]
        verbose_name = "usage (month)"
        verbose_name_plural = "usage by month"
        constraints = [models.UniqueConstraint(fields=["tenant", "month"], name="unique_usage_month")]

    def __str__(self):
        return f"{self.tenant} {self.month:%Y-%m}"


class UserSettings(models.Model):
    """A login's personal settings, for every account (language)."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="settings")
    language = models.CharField(max_length=10, blank=True, help_text="Empty: the account's default language.")

    class Meta:
        verbose_name = "user settings"
        verbose_name_plural = "user settings"

    def __str__(self):
        return f"Settings of {self.user}"


class LoginAttempt(models.Model):
    """One sign-in attempt (web, admin, API or the 2FA code step). Used for the lockout (tenants/lockout.py)
    and shown to the system owner in the admin. Kept for LOGIN_ATTEMPT_RETENTION_DAYS."""

    class Stage(models.TextChoices):
        PASSWORD = "password", "Password"
        CODE = "code", "Two-factor code"
        SSO = "sso", "Single sign-on"

    email = models.CharField(max_length=254, db_index=True, help_text="What was typed (lower case).")
    ip = models.GenericIPAddressField(null=True, blank=True)
    successful = models.BooleanField(default=False)
    stage = models.CharField(max_length=10, choices=Stage.choices, default=Stage.PASSWORD)
    locked_out = models.BooleanField(default=False, help_text="Refused because of the lockout.")
    user_agent = models.CharField(max_length=200, blank=True)
    at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-at"]
        indexes = [models.Index(fields=["email", "at"]), models.Index(fields=["ip", "at"])]

    def __str__(self):
        return f"{self.email} {'ok' if self.successful else 'failed'} {self.at:%Y-%m-%d %H:%M}"


class EmailSuppression(models.Model):
    """An address that hard-bounced or complained: ClaimBucket stops e-mailing it (tenants/mail.py)."""

    class Reason(models.TextChoices):
        BOUNCE = "bounce", "Bounced"
        COMPLAINT = "complaint", "Marked as spam"
        MANUAL = "manual", "Added by hand"

    email = models.EmailField(unique=True)
    reason = models.CharField(max_length=10, choices=Reason.choices, default=Reason.BOUNCE)
    detail = models.CharField(max_length=500, blank=True, help_text="What the mail provider said.")
    provider = models.CharField(max_length=30, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]
        verbose_name = "e-mail suppression"

    def __str__(self):
        return f"{self.email} ({self.get_reason_display()})"

    def save(self, *args, **kwargs):
        self.email = (self.email or "").strip().lower()
        super().save(*args, **kwargs)

    @classmethod
    def blocked(cls, addresses) -> set[str]:
        wanted = {a.strip().lower() for a in addresses if a}
        if not wanted:
            return set()
        return set(cls.objects.filter(email__in=wanted).values_list("email", flat=True))


class Heartbeat(models.Model):
    """Platform bookkeeping for monitoring (tenants/monitoring.py): the worker's last heartbeat, and when each
    alert was last sent (so an ongoing problem is e-mailed once an hour, not every check)."""

    name = models.CharField(max_length=100, unique=True)
    at = models.DateTimeField()
    detail = models.TextField(blank=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "system status"
        verbose_name_plural = "system status"

    def __str__(self):
        return self.name


class SsoConfig(TenantOwned):
    """Single sign-on for one account (OpenID Connect: Microsoft Entra ID, Google Workspace, Okta, Keycloak…).
    See tenants/sso.py."""

    class Provider(models.TextChoices):
        ENTRA = "entra", "Microsoft Entra ID"
        GOOGLE = "google", "Google Workspace"
        OKTA = "okta", "Okta"
        OTHER = "other", "Other OpenID Connect provider"

    enabled = models.BooleanField(default=False)
    provider = models.CharField(max_length=10, choices=Provider.choices, default=Provider.ENTRA)
    issuer = models.URLField("issuer URL", max_length=300, help_text=(
        "Microsoft: https://login.microsoftonline.com/<directory (tenant) ID>/v2.0 · Google: "
        "https://accounts.google.com · Okta: https://<your-org>.okta.com"))
    client_id = models.CharField("client ID", max_length=255)
    client_secret = EncryptedTextField(blank=True)
    email_domains = models.CharField(max_length=500, blank=True, help_text=(
        "Comma-separated, e.g. acme.com, acme.co.id. People with these addresses are sent to this sign-in. "
        "Google: required, so only your company's addresses are accepted."))
    enforce = models.BooleanField("require single sign-on", default=False, help_text=(
        "People must sign in through your provider to work in this account. Account administrators can still "
        "use their password (so a provider outage cannot lock everyone out)."))
    create_logins = models.BooleanField("create logins for employees", default=True, help_text=(
        "An active employee who signs in through your provider for the first time gets a login automatically."))
    updated_at = models.DateTimeField(auto_now=True)


    history = audit_trail(excluded_fields=["client_secret"])
    class Meta(TenantOwned.Meta):
        verbose_name = "single sign-on"
        constraints = [models.UniqueConstraint(fields=["tenant"], name="one_sso_per_account")]

    def __str__(self):
        return f"SSO for {self.tenant_id} ({self.get_provider_display()})"

    @property
    def domains(self) -> list[str]:
        return [d.strip().lower().lstrip("@") for d in self.email_domains.split(",") if d.strip()]


def export_upload_to(instance, filename):
    return f"exports/{instance.tenant_id}/{filename}"


class AccountExport(TenantOwned):
    """A zip with all of an account's data (CSV per record type + receipts), built in the background
    (tenants/lifecycle.py) and downloadable by account administrators for EXPORT_KEEP_DAYS."""

    class Status(models.TextChoices):
        PENDING = "pending", "Being prepared"
        READY = "ready", "Ready"
        FAILED = "failed", "Failed"

    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="+")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    file = models.FileField(upload_to=export_upload_to, blank=True)
    size = models.BigIntegerField(default=0)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    class Meta(TenantOwned.Meta):
        ordering = ["-created_at"]

    def __str__(self):
        return f"Export {self.created_at:%Y-%m-%d %H:%M} ({self.get_status_display()})"


__all__ = ["UserSettings", "SsoConfig", "AccountExport", "Heartbeat", "LoginAttempt", "EmailSuppression", "Plan", "UsageMonth", "TwoFactor", "Tenant", "TenantRole", "Membership", "NetSuiteConnection", "TenantManager", "hash_token"]

import uuid
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.validators import FileExtensionValidator, MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.utils.translation import gettext_lazy as _
from django.db.models import F, Sum
from django.utils import timezone

from .local_formats import DATE_FORMATS, NUMBER_FORMAT_CHOICES
from tenants.audit import audit_trail, history_user  # noqa: F401 (history_user: used by migrations)
from tenants.scoping import TenantManager, TenantOwned, TenantQuerySet, TenantScoped


# ---------------------------------------------------------------------------
# Reference data mirrored from NetSuite (read-only in the portal)
# ---------------------------------------------------------------------------
class NetSuiteRecord(TenantOwned):
    """A record mirrored from the account's NetSuite (internal IDs are unique per account)."""

    ns_id = models.CharField("NetSuite internal ID", max_length=32)
    name = models.CharField(max_length=255)
    is_active = models.BooleanField(default=True)
    last_synced = models.DateTimeField(null=True, blank=True)

    class Meta(TenantOwned.Meta):
        abstract = True
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["tenant", "ns_id"], name="%(app_label)s_%(class)s_ns_id")]

    def __str__(self):
        return self.name


DOC_PREFIX_HELP = "Used by {%s} in Setup → Document numbering."


class NetSuiteDocPrefix(models.Model):
    """A document number prefix that comes from NetSuite (Transaction Prefix) and can be overridden."""

    ns_doc_number_prefix = models.CharField("NetSuite transaction prefix", max_length=20, blank=True,
                                            editable=False)
    doc_number_prefix_overridden = models.BooleanField(default=False, editable=False)

    class Meta:
        abstract = True

    def set_doc_number_prefix(self, value):
        """Save a value entered in the portal: equal to NetSuite's means 'follow NetSuite' again."""
        self.doc_number_prefix = value
        self.doc_number_prefix_overridden = value != self.ns_doc_number_prefix


def tree_order(model, objects):
    """
    `objects` (records of a model with a `parent`) in NetSuite's hierarchy order: each parent followed
    by its children, by name. Sets `tree_depth` on each (0 = top level), using the whole tree, so a
    filtered list keeps its indentation.
    """
    rows = {pk: (parent_id, name) for pk, parent_id, name in model.objects.values_list("pk", "parent_id", "name")}

    def path(pk):
        names, seen = [], set()
        while pk in rows and pk not in seen:     # cycles in bad data stop the walk
            seen.add(pk)
            parent_id, name = rows[pk]
            names.append((name.lower(), pk))
            pk = parent_id
        return names[::-1]

    keyed = []
    for obj in objects:
        p = path(obj.pk) or [(obj.name.lower(), obj.pk)]
        obj.tree_depth = len(p) - 1
        keyed.append((p, obj))
    return [obj for _, obj in sorted(keyed, key=lambda item: item[0])]


class Subsidiary(NetSuiteRecord, NetSuiteDocPrefix):
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="children",
                               help_text="The parent subsidiary in NetSuite.")
    currency = models.ForeignKey("Currency", null=True, blank=True, on_delete=models.SET_NULL)
    doc_number_prefix = models.CharField("document number prefix", max_length=20, blank=True,
                                         help_text=DOC_PREFIX_HELP % "subsidiary")
    # Portal settings (not from NetSuite): how dates and amounts are shown (local_formats.py)
    date_format = models.CharField(max_length=20, blank=True, choices=DATE_FORMATS,
                                   help_text="Empty: the person's language decides.")
    number_format = models.CharField("amount format", max_length=12, blank=True, choices=NUMBER_FORMAT_CHOICES,
                                     help_text="Empty: the person's language decides.")

    class Meta(NetSuiteRecord.Meta):
        verbose_name_plural = "subsidiaries"


class Segment(NetSuiteRecord):
    """Department, class or location: a tree (NetSuite's 'Subdepartment of' / parent), used by role restrictions."""

    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="children",
                               help_text="The parent in NetSuite (e.g. Sales East is under Sales).")
    doc_number_prefix = models.CharField("document number prefix", max_length=20, blank=True,
                                         help_text="Used in Setup → Document numbering.")

    class Meta(NetSuiteRecord.Meta):
        abstract = True

    @classmethod
    def with_descendants(cls, ids) -> set:
        """The given segments and every segment below them (one query, cycles tolerated)."""
        children = {}
        for pk, parent_id in cls.objects.values_list("pk", "parent_id"):
            children.setdefault(parent_id, []).append(pk)
        seen, frontier = set(ids), set(ids)
        while frontier:
            frontier = {c for p in frontier for c in children.get(p, []) if c not in seen}
            seen |= frontier
        return seen


class Department(Segment):
    pass


class NsClass(Segment):
    class Meta(Segment.Meta):
        verbose_name = "class"
        verbose_name_plural = "classes"


class Location(Segment, NetSuiteDocPrefix):
    pass


class Currency(NetSuiteRecord):
    symbol = models.CharField(max_length=8)

    class Meta(NetSuiteRecord.Meta):
        verbose_name_plural = "currencies"

    def __str__(self):
        return self.symbol


class ExpenseCategory(NetSuiteRecord):
    description = models.CharField(max_length=255, blank=True)
    requires_receipt = models.BooleanField(
        default=True, help_text="Portal-side rule: lines in this category must have a receipt attached."
    )

    class Meta(NetSuiteRecord.Meta):
        verbose_name_plural = "expense categories"


class ExpenseTransactionType(NetSuiteRecord):
    """
    NetSuite custom record 'Expense Transaction Type' (customrecord_exp_txn_type).
    `kind` tells the portal how a type behaves, whatever it is called in NetSuite.
    """

    class Kind(models.TextChoices):
        REIMBURSEMENT = "reimbursement", _("Reimbursement")
        PETTY_CASH = "petty_cash", _("Petty Cash")
        CASH_ADVANCE = "cash_advance", _("Cash Advance")

    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.REIMBURSEMENT)

    @classmethod
    def default(cls):
        return cls.objects.filter(is_active=True, kind=cls.Kind.REIMBURSEMENT).order_by("pk").first()

    @classmethod
    def available(cls):
        """Active types whose kind the account has not turned off (Setup → Enable features)."""
        from tenants.features import disabled_kinds

        return cls.objects.filter(is_active=True).exclude(kind__in=disabled_kinds())


class Employee(NetSuiteRecord):
    """
    A NetSuite employee record, linked to a portal login by email.

    NetSuite ties an employee to exactly one subsidiary, so a person who claims
    expenses in several subsidiaries has one employee record per subsidiary.
    All of those records point to the same portal user, and the user chooses
    which one (i.e. which subsidiary) to work in after logging in.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="employees"
    )
    entity_id = models.CharField(max_length=100, blank=True)
    email = models.EmailField(blank=True, db_index=True)
    subsidiary = models.ForeignKey(Subsidiary, null=True, blank=True, on_delete=models.SET_NULL)
    department = models.ForeignKey(Department, null=True, blank=True, on_delete=models.SET_NULL)
    ns_class = models.ForeignKey(NsClass, null=True, blank=True, on_delete=models.SET_NULL, verbose_name="class")
    location = models.ForeignKey(Location, null=True, blank=True, on_delete=models.SET_NULL)
    supervisor = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="direct_reports"
    )
    expense_delegates = models.ManyToManyField(
        settings.AUTH_USER_MODEL, blank=True, related_name="expense_delegations",
        help_text="People who can enter, edit and submit expense reports for this employee (e.g. an "
                  "assistant). The reports stay this employee's: their approvers, their reimbursement.")

    @property
    def currency(self):
        return self.subsidiary.currency if self.subsidiary else None

    @property
    def context_label(self):
        """How the record is shown in the subsidiary picker / navbar."""
        return str(self.subsidiary) if self.subsidiary else self.name


# ---------------------------------------------------------------------------
# Transactions entered in the portal
# ---------------------------------------------------------------------------
class ExpenseReportQuerySet(TenantQuerySet):
    def for_lists(self):
        """Everything list pages, the API and policy checks read, loaded in a fixed number of queries."""
        return self.select_related(
            "employee__user", "entered_by", "employee__supervisor", "employee__subsidiary__currency", "subsidiary__currency",
            "department", "ns_class", "location", "approved_by", "approved_on_behalf_of", "transaction_type",
            "settles", "settlement",
        ).prefetch_related(
            models.Prefetch("lines", queryset=ExpenseLine.objects.select_related("category", "currency")
                            .order_by("expense_date", "id")),
            "settles__lines",   # a settlement's advance total
            models.Prefetch("approval_steps", queryset=ReportApprovalStep.objects.select_related(
                "group", "user", "acted_by").order_by("sequence")),
        )


class ExpenseReport(TenantOwned):
    objects = TenantManager.from_queryset(ExpenseReportQuerySet)()
    all_tenants = models.Manager.from_queryset(ExpenseReportQuerySet)()

    class Status(models.TextChoices):
        """Document status, as shown to users (mirrors the NetSuite lifecycle)."""

        DRAFT = "draft", _("Draft")                                # being entered, or returned by the approver
        PENDING_APPROVAL = "pending_approval", _("Pending Approval")
        APPROVED = "approved", _("Approved")                      # approved in the portal, posted (or queued) to NetSuite
        PAID = "paid", _("Paid")                                  # set by NetSuite when the employee is reimbursed

    class SyncStatus(models.TextChoices):
        """Technical state of the push to NetSuite, separate from the document status."""

        NOT_SENT = "not_sent", _("Not sent")
        SENT = "sent", _("Posted to NetSuite")
        FAILED = "failed", _("Sync failed")
        DELETED = "deleted", _("Deleted in NetSuite")   # not re-sent; the approver rejects it
        NOT_NEEDED = "not_needed", _("Nothing to post")  # settlement where every actual amount is zero

    EDITABLE_STATUSES = {Status.DRAFT}

    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="expense_reports")
    tran_date = models.DateField("date", default=timezone.localdate)
    purpose = models.CharField("purpose / memo", max_length=999)
    subsidiary = models.ForeignKey(Subsidiary, null=True, blank=True, on_delete=models.PROTECT)
    department = models.ForeignKey(Department, null=True, blank=True, on_delete=models.PROTECT)
    ns_class = models.ForeignKey(NsClass, null=True, blank=True, on_delete=models.PROTECT, verbose_name="class")
    location = models.ForeignKey(Location, null=True, blank=True, on_delete=models.PROTECT)
    transaction_type = models.ForeignKey(ExpenseTransactionType, null=True, blank=True, on_delete=models.PROTECT,
                                         help_text="Reimbursement, Petty Cash or Cash Advance (NetSuite custom record)")

    # Cash Advance settlement: a settlement reports the actual spending of a paid Cash Advance.
    is_settlement = models.BooleanField("Cash Advance settlement", default=False)
    settles = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="settlement",
        verbose_name="Cash Advance", help_text="The Cash Advance this settlement reports on.")
    return_payment_date = models.DateField(
        null=True, blank=True, help_text="When the employee returned the unspent advance (actual < advance).")
    return_proof = models.FileField(upload_to="returns/%Y/%m/", blank=True,
                                    validators=[FileExtensionValidator(settings.ALLOWED_RECEIPT_EXTENSIONS)],
                                    help_text="Proof of the transfer returning the unspent advance.")
    ns_return_proof_file_id = models.CharField(max_length=32, blank=True)

    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT, db_index=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    entered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
        help_text="Who created the report: the employee, or one of their expense delegates.")
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
        help_text="Set when a delegate approved for the responsible approver.")
    last_reminded_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True, help_text="Set when the approver returns the report to Draft.")

    # Payment (reported by NetSuite)
    paid_date = models.DateField(null=True, blank=True)
    payment_reference = models.CharField(max_length=64, blank=True, help_text="NetSuite payment document number")
    ns_status = models.CharField("NetSuite status", max_length=64, blank=True,
                                 help_text="Last status text reported by NetSuite, e.g. 'Paid In Full'")

    # Integration fields
    sync_status = models.CharField(max_length=10, choices=SyncStatus.choices, default=SyncStatus.NOT_SENT,
                                   db_index=True)
    external_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    ns_internal_id = models.CharField("NetSuite internal ID", max_length=32, blank=True)
    ns_tran_id = models.CharField("NetSuite document #", max_length=64, blank=True)
    document_number = models.CharField(
        max_length=64, blank=True, db_index=True,
        help_text="From Setup → Document numbering, given when the report is first saved.")
    sync_attempts = models.PositiveIntegerField(default=0)
    last_sync_error = models.TextField(blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)
    ns_deleted_at = models.DateTimeField("deleted in NetSuite at", null=True, blank=True)
    ns_deleted_by = models.CharField("deleted in NetSuite by", max_length=150, blank=True)

    custom_values = models.JSONField(default=dict, blank=True,
                                     help_text="Values of the account's custom header fields, by key.")
    settlement_reminders_sent = models.PositiveSmallIntegerField(
        default=0, help_text="Cash Advance: how many settlement reminders were sent (Setup → Cash advance policy).")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    history = audit_trail(excluded_fields=["updated_at", "last_reminded_at", "settlement_reminders_sent"])

    class Meta:
        ordering = ["-tran_date", "-id"]
        permissions = [
            ("sync_expensereport", "Can push expense reports to NetSuite"),
        ]
        constraints = [models.UniqueConstraint(fields=["tenant", "document_number"],
                                               condition=~models.Q(document_number=""),
                                               name="unique_document_number")]

    def save(self, *args, **kwargs):
        if kwargs.get("update_fields") is None and self.employee_id:
            from .numbering import assign

            assign(self)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"ER-{self.pk} {self.employee} {self.tran_date}"

    def apply_employee_segments(self):
        """
        Subsidiary, department, class and location always follow the employee
        record; users cannot change them. Called whenever an editable report is
        saved or submitted, so changes synced from NetSuite are picked up.
        """
        from tenants.features import segment_on

        emp = self.employee
        self.subsidiary = emp.subsidiary
        # segments turned off in Setup → Enable features stay empty
        self.department = emp.department if segment_on("department") else None
        self.ns_class = emp.ns_class if segment_on("ns_class") else None
        self.location = emp.location if segment_on("location") else None

    @property
    def entered_on_behalf(self) -> bool:
        """Created by an expense delegate rather than the employee."""
        return bool(self.entered_by_id) and self.entered_by_id != self.employee.user_id

    @property
    def reference(self):
        return self.document_number or self.ns_tran_id or f"ER-{self.pk:05d}"

    @property
    def netsuite_external_id(self):
        from tenants.netsuite import ns_config

        return f"{ns_config()['EXTERNAL_ID_PREFIX']}{self.external_id}"

    @property
    def is_editable(self):
        return self.status in self.EDITABLE_STATUSES

    @property
    def is_returned(self) -> bool:
        """A draft that an approver sent back (NetSuite: 'Rejected by Supervisor')."""
        return self.status == self.Status.DRAFT and bool(self.rejection_reason)

    @property
    def total(self) -> Decimal:
        """Sum of the lines in the subsidiary currency. Uses prefetched lines when available (lists)."""
        cache = getattr(self, "_prefetched_objects_cache", {})
        if "lines" in cache:
            result = sum((line.amount * line.exchange_rate for line in cache["lines"]), Decimal("0"))
        else:
            result = self.lines.aggregate(t=Sum(F("amount") * F("exchange_rate")))["t"]
        return (result or Decimal("0")).quantize(Decimal("0.01"))

    @property
    def currency(self):
        sub = self.subsidiary or self.employee.subsidiary
        return sub.currency if sub else None

    # --- transaction type and Cash Advance ------------------------------------
    @property
    def kind(self) -> str:
        return self.transaction_type.kind if self.transaction_type_id else ExpenseTransactionType.Kind.REIMBURSEMENT

    @property
    def type_label(self) -> str:
        label = self.transaction_type.name if self.transaction_type_id else "Reimbursement"
        return f"{label} Settlement" if self.is_settlement else label

    @property
    def is_cash_advance(self) -> bool:
        """The advance itself (not its settlement)."""
        return self.kind == ExpenseTransactionType.Kind.CASH_ADVANCE and not self.is_settlement

    @property
    def advance_total(self) -> Decimal:
        if not (self.is_settlement and self.settles_id):
            return Decimal("0.00")
        cached = getattr(self, "_advance_total", None)          # the advance doesn't change while a page is built
        if cached is None or cached[0] != self.settles_id:
            cached = self._advance_total = (self.settles_id, self.settles.total)
        return cached[1]

    @property
    def amount_due(self) -> Decimal:
        """
        What the company owes the employee. For a settlement: actual - advance;
        negative means the employee returns that much to the company.
        """
        return self.total - self.advance_total if self.is_settlement else self.reimbursable_total

    @property
    def company_paid_total(self) -> Decimal:
        """Lines paid with a corporate card (not reimbursed)."""
        cache = getattr(self, "_prefetched_objects_cache", {})
        lines = cache["lines"] if "lines" in cache else self.lines.filter(paid_by_company=True)
        return sum((l.amount * l.exchange_rate for l in lines if l.paid_by_company), Decimal("0")).quantize(
            Decimal("0.01"))

    @property
    def reimbursable_total(self) -> Decimal:
        return self.total - self.company_paid_total

    @property
    def amount_to_return(self) -> Decimal:
        return -self.amount_due if self.is_settlement and self.amount_due < 0 else Decimal("0.00")

    @property
    def settlement_state(self) -> str:
        """For a Cash Advance: 'awaiting_payment', 'not_settled', 'in_progress' or 'settled'."""
        if not self.is_cash_advance:
            return ""
        settlement = getattr(self, "settlement", None)
        if settlement is None:
            return "not_settled" if self.status == self.Status.PAID else "awaiting_payment"
        if settlement.status in (self.Status.APPROVED, self.Status.PAID):
            return "settled"
        return "in_progress"

    @property
    def return_proof_filename(self) -> str:
        return self.return_proof.name.rsplit("/", 1)[-1] if self.return_proof else ""


def receipt_upload_to(instance, filename):
    return f"receipts/{instance.report.external_id}/{uuid.uuid4().hex[:8]}_{filename}"


class ExpenseLine(TenantScoped):
    TENANT_PATH = "report__tenant"

    report = models.ForeignKey(ExpenseReport, on_delete=models.CASCADE, related_name="lines")
    expense_date = models.DateField(default=timezone.localdate)
    category = models.ForeignKey(ExpenseCategory, on_delete=models.PROTECT)
    amount = models.DecimalField(
        # 0 is allowed only on settlement lines (actual spending of zero); forms and the API enforce > 0 elsewhere
        "amount (foreign)", max_digits=14, decimal_places=2, validators=[MinValueValidator(Decimal("0"))]
    )
    currency = models.ForeignKey(Currency, on_delete=models.PROTECT)
    exchange_rate = models.DecimalField(
        max_digits=18, decimal_places=8, default=Decimal("1"), validators=[MinValueValidator(Decimal("0.00000001"))]
    )
    memo = models.CharField(max_length=999, blank=True)
    # Department / class / location are not stored per line: every line uses the
    # report header values, which come from the employee record.
    receipt = models.FileField(
        upload_to=receipt_upload_to,
        blank=True,
        validators=[FileExtensionValidator(settings.ALLOWED_RECEIPT_EXTENSIONS)],
    )
    ns_receipt_file_id = models.CharField(max_length=32, blank=True)
    allowance_rate = models.ForeignKey(
        "AllowanceRate", null=True, blank=True, on_delete=models.PROTECT, related_name="lines",
        verbose_name="mileage / per diem", help_text="Amount = quantity × rate; no receipt needed.")
    quantity = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True,
                                   help_text="Kilometres or days, for mileage and per diem lines.")
    advance_line = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="settlement_line",
        help_text="On a settlement: the Cash Advance line this line reports the actual spending for.")
    custom_values = models.JSONField(default=dict, blank=True,
                                     help_text="Values of the account's custom line fields, by key.")
    paid_by_company = models.BooleanField(
        "corporate card", default=False, editable=False,
        help_text="Paid with a corporate card: not reimbursed to the employee (NetSuite: Non-reimbursable).")

    history = audit_trail()

    class Meta:
        ordering = ["expense_date", "id"]

    def save(self, *args, **kwargs):
        """Mileage / per diem lines: category, currency and amount always come from the rate.
        Corporate card lines: date, currency and amount always come from the card transaction."""
        card = self.card_transaction_or_none()
        self.paid_by_company = card is not None
        if card is not None:
            self.expense_date, self.currency_id, self.amount = card.transaction_date, card.currency_id, card.amount
            self.allowance_rate_id, self.quantity = None, None
        if self.allowance_rate_id and self.quantity:
            rate = self.allowance_rate
            self.category_id, self.currency_id = rate.category_id, rate.currency_id
            self.amount = rate.amount_for(self.quantity)
        elif not self.allowance_rate_id:
            self.quantity = None
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.category} {self.amount} {self.currency}"

    def card_transaction_or_none(self):
        if not self.pk:
            return getattr(self, "_pending_card", None)
        try:
            return self.card_transaction
        except ObjectDoesNotExist:
            return None

    @property
    def receipt_filename(self) -> str:
        """Original file name, without the storage folder and random prefix."""
        if not self.receipt:
            return ""
        return self.receipt.name.rsplit("/", 1)[-1].split("_", 1)[-1]

    @property
    def base_amount(self) -> Decimal:
        return (self.amount * self.exchange_rate).quantize(Decimal("0.01"))


class SyncLog(TenantOwned):
    class Kind(models.TextChoices):
        PUSH_REPORT = "push_report", "Push expense report"
        PULL_REFERENCE = "pull_reference", "Pull reference data"
        STATUS_FROM_NETSUITE = "status_update", "Status update from NetSuite"

    kind = models.CharField(max_length=20, choices=Kind.choices)
    report = models.ForeignKey(ExpenseReport, null=True, blank=True, on_delete=models.CASCADE, related_name="sync_logs")
    success = models.BooleanField(default=False)
    message = models.TextField(blank=True)
    request_payload = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.get_kind_display()} {'OK' if self.success else 'FAILED'} {self.created_at:%Y-%m-%d %H:%M}"


class IntegrationLog(TenantOwned):
    """
    One row per HTTP call between the portal and NetSuite, in either direction:
    when, which activity, which endpoint, which record, what was sent and what
    came back. Written outside business transactions so failures are kept too.
    Calls that could not be tied to a account (e.g. a wrong inbound key) have no
    tenant and are only visible to platform operators.
    """

    TENANT_REQUIRED = False
    tenant = models.ForeignKey("tenants.Tenant", null=True, blank=True, on_delete=models.CASCADE,
                               related_name="+", editable=False, verbose_name="account")

    class Direction(models.TextChoices):
        OUTBOUND = "outbound", "Portal → NetSuite"
        INBOUND = "inbound", "NetSuite → Portal"

    created_at = models.DateTimeField("date/time", auto_now_add=True, db_index=True)
    direction = models.CharField(max_length=8, choices=Direction.choices, db_index=True)
    activity = models.CharField(max_length=100, db_index=True, help_text="e.g. 'Push expense report'")
    method = models.CharField(max_length=8)
    endpoint = models.CharField(max_length=500)
    record_type = models.CharField(max_length=50, blank=True)
    record_id = models.CharField("portal record ID", max_length=64, blank=True, db_index=True)
    ns_record_id = models.CharField("NetSuite record ID", max_length=64, blank=True, db_index=True)
    report = models.ForeignKey(ExpenseReport, null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="integration_logs")
    request_payload = models.JSONField(null=True, blank=True)
    response_status = models.PositiveSmallIntegerField(null=True, blank=True)
    response_body = models.TextField(blank=True)
    success = models.BooleanField(default=False, db_index=True)
    error = models.TextField(blank=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["direction", "-created_at"])]

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M:%S} {self.get_direction_display()} {self.activity}"


class ApprovalDelegation(TenantOwned):
    """While `delegator` is away, `delegate` may approve the reports waiting for them."""

    delegator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="delegations_given")
    delegate = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="delegations_received")
    start_date = models.DateField()
    end_date = models.DateField()
    reason = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    history = audit_trail()

    class Meta:
        ordering = ["-start_date"]
        constraints = [
            models.CheckConstraint(condition=models.Q(end_date__gte=models.F("start_date")),
                                   name="delegation_end_after_start"),
            models.CheckConstraint(condition=~models.Q(delegator=models.F("delegate")),
                                   name="delegation_not_to_self"),
        ]

    def __str__(self):
        return f"{self.delegator} → {self.delegate} ({self.start_date} – {self.end_date})"

    @property
    def is_active(self):
        return self.start_date <= timezone.localdate() <= self.end_date


class CurrencyRate(TenantOwned):
    """NetSuite currency exchange rate: 1 `currency` = `rate` `base_currency`, from `effective_date`."""

    ns_id = models.CharField("NetSuite internal ID", max_length=32)
    base_currency = models.ForeignKey(Currency, on_delete=models.CASCADE, related_name="+")
    currency = models.ForeignKey(Currency, on_delete=models.CASCADE, related_name="+")
    rate = models.DecimalField(max_digits=24, decimal_places=12)
    effective_date = models.DateField(db_index=True)
    last_synced = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-effective_date"]
        indexes = [models.Index(fields=["base_currency", "currency", "-effective_date"])]
        constraints = [models.UniqueConstraint(fields=["tenant", "ns_id"], name="expenses_currencyrate_ns_id")]

    def __str__(self):
        return f"1 {self.currency} = {self.rate} {self.base_currency} ({self.effective_date})"


class CategoryLimit(TenantOwned):
    """
    Portal policy: maximum per expense line for a category, in a subsidiary currency.

    A limit can be narrowed to departments, classes and locations (empty = all).
    When several limits match a line, the most specific one wins (restricted on
    the most of department / class / location); on a tie the lowest maximum applies.
    """

    category = models.ForeignKey(ExpenseCategory, on_delete=models.CASCADE, related_name="limits")
    currency = models.ForeignKey(Currency, on_delete=models.CASCADE, related_name="+",
                                 help_text="Applies to subsidiaries whose currency this is.")
    max_amount = models.DecimalField(max_digits=14, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])
    departments = models.ManyToManyField(Department, blank=True, related_name="+",
                                         help_text="Leave empty for all departments.")
    classes = models.ManyToManyField(NsClass, blank=True, related_name="+",
                                     help_text="Leave empty for all classes.")
    locations = models.ManyToManyField(Location, blank=True, related_name="+",
                                       help_text="Leave empty for all locations.")
    blocking = models.BooleanField("block submission", default=False,
                                   help_text="Ticked: a line over the limit stops the report from being "
                                             "submitted. Unticked: warning only, the approver decides.")
    custom_conditions = models.JSONField(default=dict, blank=True, help_text=(
        "Header custom field values the report must have, {field key: [values]} (empty = any)."))

    history = audit_trail(m2m_fields=["departments", "classes", "locations"])

    class Meta:
        ordering = ["category__name", "currency__symbol", "max_amount"]

    def __str__(self):
        return f"{self.category}: max {self.max_amount} {self.currency}"


class AccountingPeriod(NetSuiteRecord):
    """NetSuite posting period (months), pulled so closed periods can be caught before submitting."""

    start_date = models.DateField(db_index=True)
    end_date = models.DateField(db_index=True)
    closed = models.BooleanField(default=False)
    ap_locked = models.BooleanField("A/P locked", default=False)
    all_locked = models.BooleanField(default=False)

    class Meta(NetSuiteRecord.Meta):
        ordering = ["start_date"]

    @property
    def accepts_expense_reports(self) -> bool:
        return not (self.closed or self.ap_locked or self.all_locked)


class IdempotencyKey(models.Model):
    """
    Remembers the response to an API request sent with an `Idempotency-Key` header,
    so a retried request (e.g. a phone on a flaky connection) is answered from here
    instead of being executed twice.
    """

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    key = models.CharField(max_length=255)
    method = models.CharField(max_length=8)
    path = models.CharField(max_length=500)
    fingerprint = models.CharField(max_length=64, help_text="Hash of method, path and JSON body")
    completed = models.BooleanField(default=False)
    response_status = models.PositiveSmallIntegerField(null=True, blank=True)
    response_body = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "key"], name="unique_idempotency_key_per_user")]

    def __str__(self):
        return f"{self.user_id}:{self.key} {self.method} {self.path}"


# ---------------------------------------------------------------------------
# Configurable approval routing (managed by admins in the portal)
# ---------------------------------------------------------------------------
class ApprovalGroup(TenantOwned):
    """A pool of approvers: any one active member can approve a group step."""

    name = models.CharField(max_length=100)
    description = models.CharField(max_length=255, blank=True)
    members = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="approval_groups")
    is_finance = models.BooleanField(
        "Finance group", default=False,
        help_text="Approves 'Finance' steps, and every report whose approver is not available (no supervisor, "
                  "an inactive person, an empty group). Only one group can have this.")

    history = audit_trail(m2m_fields=[members])

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["tenant", "name"], name="unique_approval_group_name")]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.is_finance:   # only one Finance group: ticking it on one group moves it there
            ApprovalGroup.objects.filter(is_finance=True).exclude(pk=self.pk).update(is_finance=False)

    @classmethod
    def finance(cls):
        return cls.objects.filter(is_finance=True).first()


class ApproverType(models.TextChoices):
    PERSON = "person", "Specific person"
    SUPERVISOR = "supervisor", "Employee's supervisor"
    GROUP = "group", "Approval group (any one member)"
    FINANCE = "finance", "Finance group"


class ApprovalRule(TenantOwned):
    """
    Who approves which reports. Rules are tried in priority order (lowest number
    first) and the first one whose conditions all match is used. Empty conditions
    match anything. When no rule matches, the built-in default applies: the direct
    supervisor (escalating up the chain), then Finance.
    """

    class Settlement(models.TextChoices):
        ANY = "any", "Any"
        ONLY = "only", "Settlements only"
        EXCLUDE = "exclude", "Not settlements"

    name = models.CharField(max_length=150)
    priority = models.PositiveIntegerField(default=100, db_index=True,
                                           help_text="Lower numbers are checked first.")
    is_active = models.BooleanField(default=True)
    description = models.TextField(blank=True)
    subsidiary = models.ForeignKey(Subsidiary, null=True, blank=True, on_delete=models.PROTECT)
    department = models.ForeignKey(Department, null=True, blank=True, on_delete=models.PROTECT)
    ns_class = models.ForeignKey(NsClass, null=True, blank=True, on_delete=models.PROTECT, verbose_name="class")
    location = models.ForeignKey(Location, null=True, blank=True, on_delete=models.PROTECT)
    transaction_type = models.ForeignKey(ExpenseTransactionType, null=True, blank=True, on_delete=models.PROTECT)
    settlement = models.CharField(max_length=8, choices=Settlement.choices, default=Settlement.ANY)
    min_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True,
                                     help_text="Applies when the report total is at least this "
                                               "(in the report's subsidiary currency).")
    max_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True,
                                     help_text="Applies when the report total is at most this.")
    custom_conditions = models.JSONField(default=dict, blank=True, help_text=(
        "Header custom field values the report must have, {field key: [values]} (empty = any)."))

    history = audit_trail()

    class Meta:
        ordering = ["priority", "id"]

    def __str__(self):
        return f"{self.priority}. {self.name}"

    CONDITION_FIELDS = ("subsidiary_id", "department_id", "ns_class_id", "location_id", "transaction_type_id")

    def matches(self, report, total) -> bool:
        for field in self.CONDITION_FIELDS:
            wanted = getattr(self, field)
            if wanted is not None and getattr(report, field) != wanted:
                return False
        if self.custom_conditions:
            from .custom_fields import conditions_match

            if not conditions_match(self.custom_conditions, getattr(report, "custom_values", None)):
                return False
        if self.settlement == self.Settlement.ONLY and not report.is_settlement:
            return False
        if self.settlement == self.Settlement.EXCLUDE and report.is_settlement:
            return False
        if self.min_amount is not None and total < self.min_amount:
            return False
        if self.max_amount is not None and total > self.max_amount:
            return False
        return True

    def covers(self, other) -> bool:
        """True if every report `other` matches is also matched by this rule."""
        for field in self.CONDITION_FIELDS:
            mine = getattr(self, field)
            if mine is not None and mine != getattr(other, field):
                return False
        if self.settlement != self.Settlement.ANY and self.settlement != other.settlement:
            return False
        from .custom_fields import conditions_cover

        if not conditions_cover(self.custom_conditions, other.custom_conditions):
            return False
        if self.min_amount is not None and (other.min_amount is None or other.min_amount < self.min_amount):
            return False
        if self.max_amount is not None and (other.max_amount is None or other.max_amount > self.max_amount):
            return False
        return True


class ApprovalRuleStep(TenantScoped):
    TENANT_PATH = "rule__tenant"

    rule = models.ForeignKey(ApprovalRule, on_delete=models.CASCADE, related_name="steps")
    sequence = models.PositiveSmallIntegerField(default=1)
    approver_type = models.CharField(max_length=10, choices=ApproverType.choices, default=ApproverType.SUPERVISOR)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                             related_name="+", help_text="For 'Specific person'.")
    supervisor_level = models.PositiveSmallIntegerField(
        default=1, help_text="For 'Employee's supervisor': 1 = direct supervisor, 2 = their supervisor, …")
    group = models.ForeignKey(ApprovalGroup, null=True, blank=True, on_delete=models.PROTECT, related_name="+",
                              help_text="For 'Approval group'.")
    min_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True,
                                     help_text="Only needed when the report total is above this amount.")

    history = audit_trail()

    class Meta:
        ordering = ["rule", "sequence", "id"]

    def __str__(self):
        return f"{self.sequence}. {step_label(self)}"

    def clean(self):
        from django.core.exceptions import ValidationError

        if self.approver_type == ApproverType.PERSON and not self.user_id:
            raise ValidationError({"user": "Choose the person."})
        if self.approver_type == ApproverType.GROUP and not self.group_id:
            raise ValidationError({"group": "Choose the approval group."})
        if self.approver_type == ApproverType.SUPERVISOR and self.supervisor_level < 1:
            raise ValidationError({"supervisor_level": "Use 1 or more."})


def step_label(step) -> str:
    """Readable description of a (rule or report) step."""
    kind = step.approver_type
    if kind == ApproverType.PERSON:
        return str(step.user.get_full_name() or step.user) if step.user_id else "Person"
    if kind == ApproverType.SUPERVISOR:
        return "Supervisor" if step.supervisor_level == 1 else f"Supervisor level {step.supervisor_level}"
    if kind == ApproverType.GROUP:
        return str(step.group) if step.group_id else "Group"
    return "Finance"


class ReportApprovalStep(TenantScoped):
    """
    The approval chain of one submitted report, copied from the matching rule when
    it is submitted. Later rule changes do not affect it. Who exactly approves a
    supervisor or group step is worked out when it is that step's turn.
    """

    class StepStatus(models.TextChoices):
        PENDING = "pending", _("Waiting")
        APPROVED = "approved", _("Approved")
        SKIPPED = "skipped", _("Skipped")

    TENANT_PATH = "report__tenant"

    report = models.ForeignKey(ExpenseReport, on_delete=models.CASCADE, related_name="approval_steps")
    sequence = models.PositiveSmallIntegerField()
    rule = models.ForeignKey(ApprovalRule, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    rule_name = models.CharField(max_length=150, blank=True)
    approver_type = models.CharField(max_length=10, choices=ApproverType.choices)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                             related_name="+")
    supervisor_level = models.PositiveSmallIntegerField(default=1)
    group = models.ForeignKey(ApprovalGroup, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    status = models.CharField(max_length=10, choices=StepStatus.choices, default=StepStatus.PENDING)
    note = models.CharField(max_length=200, blank=True, help_text="Why a step was skipped or changed.")
    acted_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="+")
    acted_on_behalf_of = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                           on_delete=models.SET_NULL, related_name="+")
    acted_at = models.DateTimeField(null=True, blank=True)

    history = audit_trail()

    class Meta:
        ordering = ["report", "sequence"]
        constraints = [models.UniqueConstraint(fields=["report", "sequence"], name="unique_report_step")]

    def __str__(self):
        return f"{self.report_id} step {self.sequence}: {step_label(self)} ({self.status})"

    @property
    def label(self):
        return step_label(self)


# ---------------------------------------------------------------------------
# Custom fields: defined per account, mapped to the account's NetSuite fields
# ---------------------------------------------------------------------------
class CustomField(TenantOwned):
    """
    A field an account adds to its expense reports (header) or expense lines (a
    sublist column), sent to a NetSuite custom field it chooses (custbody_… / custcol_…).
    Values live in ExpenseReport.custom_values / ExpenseLine.custom_values, keyed by `key`.
    """

    class Scope(models.TextChoices):
        HEADER = "header", "Header (once per report)"
        LINE = "line", "Line (a column in the expense sublist)"

    class Type(models.TextChoices):
        TEXT = "text", "Text"
        NUMBER = "number", "Number"
        DATE = "date", "Date"
        CHECKBOX = "checkbox", "Checkbox"
        LIST = "list", "List (options typed here)"
        NETSUITE_LIST = "ns_list", "List from NetSuite (custom list or record)"

    LIST_TYPES = {Type.LIST, Type.NETSUITE_LIST}

    scope = models.CharField(max_length=6, choices=Scope.choices, default=Scope.HEADER)
    label = models.CharField(max_length=100)
    key = models.SlugField(max_length=50, help_text="Internal name, e.g. project_code. Cannot change later.")
    field_type = models.CharField("type", max_length=10, choices=Type.choices, default=Type.TEXT)
    ns_field = models.CharField(
        "NetSuite field", max_length=100, blank=True,
        validators=[RegexValidator(r"^(custbody|custcol)[a-z0-9_]*$",
                                   "A NetSuite custom field ID: custbody_… (header) or custcol_… (line).")],
        help_text="Where the value goes in NetSuite. Empty: kept in the portal only.")
    ns_list = models.CharField(
        "NetSuite list or record", max_length=100, blank=True,
        validators=[RegexValidator(r"^(customlist|customrecord)[a-z0-9_]*$",
                                   "A custom list (customlist_…) or custom record (customrecord_…) ID.")],
        help_text="For 'List from NetSuite': where the options come from (refreshed with the reference data).")
    required = models.BooleanField(default=False, help_text="Tick when the field is mandatory in NetSuite.")
    default = models.CharField("default value", max_length=255, blank=True)
    help_text = models.CharField(max_length=255, blank=True)
    order = models.PositiveSmallIntegerField(default=10)
    transaction_types = models.ManyToManyField(
        ExpenseTransactionType, blank=True, related_name="+",
        help_text="Only for these transaction types. Empty: all of them.")
    is_active = models.BooleanField(default=True, help_text="Inactive fields are hidden; existing values are kept.")

    history = audit_trail(m2m_fields=["transaction_types"])

    class Meta:
        ordering = ["scope", "order", "label"]
        constraints = [models.UniqueConstraint(fields=["tenant", "scope", "key"], name="unique_custom_field_key")]

    def __str__(self):
        return self.label

    @property
    def is_list(self) -> bool:
        return self.field_type in self.LIST_TYPES

    def applies_to(self, transaction_type_id) -> bool:
        ids = self.type_ids
        return not ids or transaction_type_id in ids

    @property
    def type_ids(self) -> set:
        cache = getattr(self, "_prefetched_objects_cache", {})
        if "transaction_types" in cache:
            return {t.pk for t in cache["transaction_types"]}
        return set(self.transaction_types.values_list("pk", flat=True))

    def is_used(self) -> bool:
        lookup = {"custom_values__has_key": self.key}
        if self.scope == self.Scope.HEADER:
            return ExpenseReport.objects.filter(**lookup).exists()
        return ExpenseLine.objects.filter(**lookup).exists()


class CustomFieldOption(TenantScoped):
    """A choice of a list field: typed in the portal, or pulled from a NetSuite custom list/record."""

    TENANT_PATH = "field__tenant"

    field = models.ForeignKey(CustomField, on_delete=models.CASCADE, related_name="options")
    value = models.CharField(max_length=100, help_text="Sent to NetSuite (the internal ID for NetSuite lists).")
    label = models.CharField(max_length=255)
    is_active = models.BooleanField(default=True)
    order = models.PositiveSmallIntegerField(default=0)


    history = audit_trail()
    class Meta:
        ordering = ["order", "label"]
        constraints = [models.UniqueConstraint(fields=["field", "value"], name="unique_custom_field_option")]

    def __str__(self):
        return self.label


# ---------------------------------------------------------------------------
# Document numbering (Setup → Document numbering)
# ---------------------------------------------------------------------------
class DocumentNumbering(TenantOwned):
    """Prefix, suffix and minimum digits of one document type's numbers (see numbering.py)."""

    class DocumentType(models.TextChoices):
        CASH_ADVANCE = "cash_advance", "Cash Advance"
        REIMBURSEMENT = "reimbursement", "Reimbursement"
        PETTY_CASH = "petty_cash", "Petty Cash"
        SETTLEMENT = "settlement", "Settlement"

    document_type = models.CharField(max_length=20, choices=DocumentType.choices)
    enabled = models.BooleanField(
        "use this numbering", default=False,
        help_text="Unticked: reports of this type keep the portal reference (ER-00012).")
    prefix = models.CharField(max_length=60, blank=True)
    suffix = models.CharField(max_length=60, blank=True)
    min_digits = models.PositiveSmallIntegerField(
        "minimum digits", default=5, validators=[MinValueValidator(1), MaxValueValidator(10)])

    history = audit_trail()

    class Meta:
        ordering = ["document_type"]
        verbose_name = "document numbering"
        verbose_name_plural = "document numbering"
        constraints = [models.UniqueConstraint(fields=["tenant", "document_type"],
                                               name="unique_document_numbering")]

    def __str__(self):
        return self.get_document_type_display()

    @classmethod
    def ensure_all(cls):
        """One row per document type, like NetSuite's Auto-Generated Numbers (new rows are not in use)."""
        from tenants.context import require_tenant

        tenant = require_tenant()
        existing = set(cls.objects.values_list("document_type", flat=True))
        cls.objects.bulk_create([cls(tenant=tenant, document_type=t)
                                 for t in cls.DocumentType.values if t not in existing])

    def clean(self):
        from .numbering import template_errors

        errors = {name: template_errors(getattr(self, name)) for name in ("prefix", "suffix")}
        errors = {k: v for k, v in errors.items() if v}
        if errors:
            raise ValidationError(errors)


class DocumentNumberSequence(TenantOwned):
    """The last number used for one rendered prefix/suffix and period (internal)."""

    key = models.CharField(max_length=255)
    last_number = models.PositiveIntegerField(default=0)

    class Meta:
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=["tenant", "key"], name="unique_document_sequence")]


# ---------------------------------------------------------------------------
# Saved searches (like NetSuite's: criteria, results, summary, audience)
# ---------------------------------------------------------------------------
class SavedSearch(TenantOwned):
    """A search definition; the engine is expenses/searches.py."""

    class SearchType(models.TextChoices):
        REPORT = "report", _("Expense report")
        LINE = "line", _("Expense report line")

    class Audience(models.TextChoices):
        PRIVATE = "private", _("Only me")
        ROLES = "roles", _("Selected roles")
        EVERYONE = "everyone", _("Everyone in the account")

    name = models.CharField(max_length=120)
    search_type = models.CharField("search type", max_length=10, choices=SearchType.choices,
                                   default=SearchType.REPORT)
    description = models.CharField(max_length=255, blank=True)
    criteria = models.JSONField(default=list, blank=True, help_text="[{field, op, value}], all must match.")
    columns = models.JSONField(default=list, blank=True, help_text="[{field, label, summary}] in order.")
    sort = models.JSONField(default=list, blank=True, help_text="[{field, desc}]")
    audience = models.CharField(max_length=10, choices=Audience.choices, default=Audience.PRIVATE)
    roles = models.ManyToManyField("tenants.TenantRole", blank=True, related_name="+",
                                   help_text="Who may run it when the audience is 'Selected roles'.")
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name="+")
    show_in_menu = models.BooleanField(
        default=False, help_text="List it in the left menu under Searches for everyone who may run it.")
    ready_made_key = models.SlugField(max_length=40, blank=True, editable=False,
                                      help_text="Set on the searches every account starts with.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    history = audit_trail(excluded_fields=["updated_at"])

    class Meta:
        ordering = ["name"]
        verbose_name = "saved search"
        verbose_name_plural = "saved searches"
        constraints = [models.UniqueConstraint(fields=["tenant", "name"], name="unique_saved_search_name")]

    def __str__(self):
        return self.name

    @property
    def is_summary(self) -> bool:
        return any(c.get("summary") for c in self.columns)


# ---------------------------------------------------------------------------
# Cash advance policy (Setup → Cash advance policy; one per account)
# ---------------------------------------------------------------------------
class AdvancePolicy(TenantOwned):
    """Limits on open Cash Advances and settlement reminders. Empty settings are switched off."""

    max_open = models.PositiveSmallIntegerField(
        "maximum open advances", null=True, blank=True,
        help_text="Per employee: advances submitted, approved or paid and not yet settled. Empty: no limit.")
    max_outstanding = models.JSONField(
        "maximum outstanding amount", default=dict, blank=True,
        help_text="Per employee, by currency symbol, e.g. {\"USD\": \"3000\"}. Missing: no limit.")
    settle_within_days = models.PositiveSmallIntegerField(
        "settle within (days)", null=True, blank=True,
        help_text="A paid advance not settled after this many days is overdue; no new advance while one is. "
                  "Empty: no deadline.")
    blocking = models.BooleanField(
        "block submission", default=True,
        help_text="Ticked: a new advance over these limits cannot be submitted. Unticked: warning only.")
    reminder_days = models.CharField(
        "remind after (days)", max_length=60, blank=True,
        help_text="Days after payment to remind the employee to settle, e.g. 30, 60, 90. The last reminder also "
                  "goes to their supervisor. Empty: no reminders.")

    history = audit_trail()

    class Meta:
        verbose_name = "cash advance policy"
        verbose_name_plural = "cash advance policy"
        constraints = [models.UniqueConstraint(fields=["tenant"], name="one_advance_policy_per_account")]

    def __str__(self):
        return "Cash advance policy"

    @classmethod
    def current(cls):
        """The account's policy (created on first use, everything off)."""
        from tenants.context import require_tenant

        return cls.objects.first() or cls.objects.create(tenant=require_tenant())

    @property
    def reminder_list(self) -> list[int]:
        return sorted({int(x) for x in self.reminder_days.replace(";", ",").split(",") if x.strip().isdigit()
                       and int(x) > 0})

    @property
    def is_active(self) -> bool:
        return bool(self.max_open or self.max_outstanding or self.settle_within_days)


class ReportComment(TenantScoped):
    """A message on a report (NetSuite's Communication subtab). Comments are kept as written."""

    TENANT_PATH = "report__tenant"

    report = models.ForeignKey(ExpenseReport, on_delete=models.CASCADE, related_name="comments")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    text = models.TextField(max_length=4000)
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.CASCADE, related_name="replies",
                               help_text="The comment this replies to (replies are one level deep).")
    mentions = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="+",
                                      help_text="People tagged with @ (they get an e-mail).")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"Comment on {self.report.reference}"


# ---------------------------------------------------------------------------
# Mileage and per diem rates (Setup → Mileage and per diem)
# ---------------------------------------------------------------------------
class AllowanceRate(TenantOwned):
    """A rate per kilometre (mileage) or per day (per diem); lines using it need no receipt."""

    class Kind(models.TextChoices):
        MILEAGE = "mileage", "Mileage"
        PER_DIEM = "per_diem", "Per diem"

    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.MILEAGE)
    name = models.CharField(max_length=80, help_text="e.g. Car, Motorcycle, Per diem – Singapore")
    currency = models.ForeignKey(Currency, on_delete=models.PROTECT)
    rate = models.DecimalField(max_digits=14, decimal_places=4, validators=[MinValueValidator(Decimal("0.0001"))],
                               help_text="Per kilometre (mileage) or per day (per diem).")
    category = models.ForeignKey(ExpenseCategory, on_delete=models.PROTECT,
                                 help_text="The NetSuite expense category the line is posted to.")
    is_active = models.BooleanField(default=True)

    history = audit_trail()

    class Meta:
        ordering = ["kind", "name"]
        verbose_name = "mileage / per diem rate"
        verbose_name_plural = "mileage and per diem rates"
        constraints = [models.UniqueConstraint(fields=["tenant", "kind", "name"], name="unique_allowance_rate")]

    def __str__(self):
        return f"{self.name} ({self.rate.normalize():f} {self.currency.symbol}/{self.unit})"

    @property
    def unit(self) -> str:
        return "km" if self.kind == self.Kind.MILEAGE else "day"

    def amount_for(self, quantity) -> Decimal:
        return (Decimal(quantity) * self.rate).quantize(Decimal("0.01"))


# ---------------------------------------------------------------------------
# Budgets (Setup → Budgets): spending per period against an amount
# ---------------------------------------------------------------------------
class Budget(TenantOwned):
    """
    An amount per month, quarter or year for part of the company: any combination of subsidiary, department,
    class, location (each including its children) and expense category; empty = all. Spending counts reports
    from submission on (expenses/analytics.py), in the subsidiary currency.
    """

    class Period(models.TextChoices):
        MONTH = "month", _("Month")
        QUARTER = "quarter", _("Quarter")
        YEAR = "year", _("Year")

    name = models.CharField(max_length=150)
    is_active = models.BooleanField(default=True)
    year = models.PositiveSmallIntegerField(help_text="The budget applies to reports dated in this year.")
    period = models.CharField(max_length=8, choices=Period.choices, default=Period.MONTH,
                              help_text="The amount is available each month, each quarter, or once for the year.")
    amount = models.DecimalField(max_digits=16, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])
    currency = models.ForeignKey(Currency, on_delete=models.PROTECT, related_name="+",
                                 help_text="Only reports of subsidiaries in this currency count.")
    subsidiary = models.ForeignKey(Subsidiary, null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    department = models.ForeignKey(Department, null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    ns_class = models.ForeignKey(NsClass, null=True, blank=True, on_delete=models.CASCADE, related_name="+",
                                 verbose_name="class")
    location = models.ForeignKey(Location, null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    category = models.ForeignKey(ExpenseCategory, null=True, blank=True, on_delete=models.CASCADE, related_name="+",
                                 help_text="Empty: every category.")
    blocking = models.BooleanField("block submission", default=False, help_text=(
        "Ticked: a report that would exceed the budget cannot be submitted. Unticked: warning only, the "
        "approver decides."))

    history = audit_trail()

    class Meta:
        ordering = ["-year", "name"]

    def __str__(self):
        return f"{self.name} ({self.year})"

    SEGMENTS = ("subsidiary", "department", "ns_class", "location")


# ---------------------------------------------------------------------------
# Corporate cards: imported card transactions that employees add to reports
# ---------------------------------------------------------------------------
class CorporateCard(TenantOwned):
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="corporate_cards")
    name = models.CharField(max_length=100, blank=True, help_text="e.g. Company Visa")
    last4 = models.CharField("last 4 digits", max_length=4, validators=[RegexValidator(r"^\d{4}$")],
                             help_text="Used to match imported transactions to the card holder.")
    is_active = models.BooleanField(default=True)

    history = audit_trail()

    class Meta:
        ordering = ["employee__name", "last4"]
        constraints = [models.UniqueConstraint(fields=["tenant", "last4"], name="unique_card_last4")]

    def __str__(self):
        return f"{self.name or 'Card'} ••{self.last4}"


class CardTransaction(TenantOwned):
    """A charge on a corporate card, imported from the card statement (Setup → Card transactions)."""

    card = models.ForeignKey(CorporateCard, null=True, blank=True, on_delete=models.SET_NULL, related_name="transactions")
    employee = models.ForeignKey(Employee, null=True, blank=True, on_delete=models.SET_NULL, related_name="card_transactions",
                                 help_text="The card holder (empty until the card is known).")
    transaction_date = models.DateField()
    merchant = models.CharField(max_length=255)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.ForeignKey(Currency, on_delete=models.PROTECT, related_name="+")
    reference = models.CharField(max_length=100, blank=True, help_text="The bank's transaction ID (avoids duplicates).")
    line = models.OneToOneField(ExpenseLine, null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="card_transaction")
    excluded = models.BooleanField(default=False, help_text="Not an expense to report (e.g. a refund or payment).")
    imported_at = models.DateTimeField(auto_now_add=True)
    imported_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")


    history = audit_trail()
    class Meta:
        ordering = ["-transaction_date", "-pk"]
        constraints = [models.UniqueConstraint(fields=["tenant", "reference"], condition=~models.Q(reference=""),
                                               name="unique_card_transaction_reference")]

    def __str__(self):
        return f"{self.transaction_date} {self.merchant} {self.amount} {self.currency}"

    @property
    def status(self) -> str:
        if self.excluded:
            return "excluded"
        return "on_report" if self.line_id else "open"


# ---------------------------------------------------------------------------
# Recurring reports: a monthly template that creates a draft by itself
# ---------------------------------------------------------------------------
class RecurringReport(TenantOwned):
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="recurring_reports")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    transaction_type = models.ForeignKey(ExpenseTransactionType, null=True, blank=True, on_delete=models.SET_NULL)
    purpose = models.CharField(max_length=255)
    lines = models.JSONField(default=list, help_text="[{category, memo, amount, currency, custom_values}]")
    custom_values = models.JSONField(default=dict, blank=True)
    day_of_month = models.PositiveSmallIntegerField(default=1, validators=[MinValueValidator(1), MaxValueValidator(28)])
    next_date = models.DateField(help_text="When the next draft is created.")
    is_active = models.BooleanField(default=True)
    last_report = models.ForeignKey(ExpenseReport, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    history = audit_trail()

    class Meta:
        ordering = ["employee__name", "purpose"]

    def __str__(self):
        return f"{self.purpose} (monthly, day {self.day_of_month})"


class DeletedRecord(models.Model):
    """No table: carries the 'View deleted records' permission (Setup → Deleted records), which roles can grant
    like any other. The records themselves are the audit history (expenses/deleted_records.py)."""

    class Meta:
        managed = False
        default_permissions = ("view",)
        verbose_name = "deleted record"

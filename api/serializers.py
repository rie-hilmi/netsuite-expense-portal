from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction
from django.urls import reverse
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from expenses import services
from tenants.features import enabled
from expenses.models import (
    AllowanceRate,
    ApprovalDelegation, Currency, ExpenseTransactionType, Employee, ExpenseCategory, ExpenseLine, ExpenseReport, IntegrationLog, SyncLog,
)


# ---------------------------------------------------------------------------
# Reference data
# ---------------------------------------------------------------------------
class RefSerializer(serializers.Serializer):
    """Compact reference to a record mirrored from NetSuite."""

    id = serializers.IntegerField()
    ns_id = serializers.CharField(help_text="NetSuite internal ID")
    name = serializers.CharField()


class CurrencySerializer(serializers.ModelSerializer):
    class Meta:
        model = Currency
        fields = ["id", "ns_id", "symbol", "name"]


class TransactionTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model = ExpenseTransactionType
        fields = ["id", "ns_id", "name", "kind"]


class ExpenseCategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = ExpenseCategory
        fields = ["id", "ns_id", "name", "description", "requires_receipt"]


class EmployeeSerializer(serializers.ModelSerializer):
    """One NetSuite employee record = one subsidiary the user can file expenses in."""

    subsidiary = RefSerializer(allow_null=True)
    currency = CurrencySerializer(allow_null=True)
    department = RefSerializer(allow_null=True)
    ns_class = RefSerializer(allow_null=True)
    location = RefSerializer(allow_null=True)
    supervisor_name = serializers.CharField(source="supervisor.name", default=None, allow_null=True)

    class Meta:
        model = Employee
        fields = ["id", "ns_id", "name", "entity_id", "email", "subsidiary", "currency",
                  "department", "ns_class", "location", "supervisor_name"]


class MeSerializer(serializers.ModelSerializer):
    employees = serializers.SerializerMethodField(
        help_text="The user's NetSuite employee records (one per subsidiary). Pass one of these ids as "
                  "`employee` when creating a report.")
    can_enter_for = serializers.SerializerMethodField(
        help_text="Employee records of people who made this user their expense delegate: pass one as "
                  "`employee` to create a report for them.")
    is_finance = serializers.SerializerMethodField()
    has_team = serializers.SerializerMethodField()
    approval_count = serializers.SerializerMethodField()
    account = serializers.SerializerMethodField(help_text="The account this call ran in.")
    role = serializers.SerializerMethodField(help_text="The role this call ran in.")
    roles = serializers.SerializerMethodField(
        help_text="Every account and role this login may use. Send a `key` as the X-Role header to switch.")
    features = serializers.SerializerMethodField(
        help_text="Optional features of the account (Setup → Enable features), e.g. {\"cash_advance\": true}. "
                  "Hide what is off: its endpoints answer 404.")

    class Meta:
        model = get_user_model()
        fields = ["id", "email", "first_name", "last_name", "account", "role", "roles", "employees", "can_enter_for",
                  "is_finance", "has_team", "approval_count", "features"]

    def get_features(self, user) -> dict[str, bool]:
        from tenants.features import all_flags

        return all_flags(getattr(self._request(), "tenant", None))

    def _request(self):
        request = self.context.get("request")
        return getattr(request, "_request", request)

    def get_account(self, user) -> dict:
        tenant = getattr(self._request(), "tenant", None)
        return {"id": tenant.pk, "slug": tenant.slug, "name": tenant.name} if tenant else {}

    def get_role(self, user) -> dict:
        choice = getattr(self._request(), "role_choice", None)
        return {"key": choice.key, "name": choice.role_name} if choice else {}

    def get_roles(self, user) -> list:
        from tenants import roles as tenant_roles

        choices = getattr(self._request(), "role_choices", None) or tenant_roles.choices_for(user)
        return [{"key": c.key, "account": c.tenant.name, "account_slug": c.tenant.slug, "role": c.role_name}
                for c in choices]

    @extend_schema_field(EmployeeSerializer(many=True))
    def get_can_enter_for(self, user):
        """Employee records of people who made this user their expense delegate (pass as `employee`)."""
        qs = services.enterable_employees(user).exclude(user=user).select_related(
            "subsidiary__currency", "department", "ns_class", "location", "supervisor")
        return EmployeeSerializer(qs, many=True).data

    @extend_schema_field(EmployeeSerializer(many=True))
    def get_employees(self, user):
        qs = user.employees.filter(is_active=True).select_related(
            "subsidiary__currency", "department", "ns_class", "location", "supervisor")
        return EmployeeSerializer(qs, many=True).data

    def get_is_finance(self, user) -> bool:
        return services.is_finance(user)

    def get_has_team(self, user) -> bool:
        return services.has_team(user)

    def get_approval_count(self, user) -> int:
        return services.reports_awaiting(user).count()


# ---------------------------------------------------------------------------
# Expense reports
# ---------------------------------------------------------------------------
class ReceiptSerializer(serializers.Serializer):
    filename = serializers.CharField()
    url = serializers.CharField(help_text="Authenticated download URL")
    netsuite_file_id = serializers.CharField(allow_blank=True)


def fill_exchange_rate(report, data: dict, index=None):
    """Use NetSuite's rate when the client did not send one; refuse to guess when there is none."""
    from expenses.rates import base_currency_for, lookup

    if data.get("exchange_rate") is not None:
        return
    result = lookup(data["currency"], base_currency_for(report), data["expense_date"])
    if result.rate is None:
        msg = (f"No NetSuite exchange rate for {data['currency']} on {data['expense_date']}; "
               "send exchange_rate.")
        raise serializers.ValidationError({"lines": {index: {"exchange_rate": [msg]}}} if index is not None
                                          else {"exchange_rate": [msg]})
    data["exchange_rate"] = result.rate


class ExchangeRateSerializer(serializers.Serializer):
    rate = serializers.DecimalField(max_digits=24, decimal_places=8, allow_null=True)
    base_currency = serializers.CharField(allow_null=True)
    effective_date = serializers.DateField(allow_null=True)
    source = serializers.CharField(help_text="'netsuite', 'netsuite (inverse)', 'same currency' or '' if none")


CUSTOM_FIELDS_HELP = ("The account's custom fields, by key (GET /custom-fields/). Lists take the option id. "
                      "On update, only the keys sent change; null clears a value. Required fields are "
                      "checked when the report is submitted.")


def custom_fields_field():
    return serializers.JSONField(source="custom_values", required=False, help_text=CUSTOM_FIELDS_HELP)


def validate_custom(serializer, attrs, scope):
    """Check `custom_fields` against the account's definitions (unknown keys, types, list options)."""
    from expenses import custom_fields as cf

    if "custom_values" not in attrs:
        return attrs
    previous = getattr(serializer.instance, "custom_values", None) or {}
    values, errors = cf.validate(cf.definitions(scope), attrs["custom_values"], None, previous, partial=True)
    if errors:
        raise serializers.ValidationError({"custom_fields": errors})
    attrs["custom_values"] = values
    return attrs


class ExpenseLineSerializer(serializers.ModelSerializer):
    # Writable so that nested `lines` on a report update can address existing lines.
    id = serializers.IntegerField(required=False, help_text="Omit for a new line.")
    custom_fields = custom_fields_field()
    category = serializers.PrimaryKeyRelatedField(queryset=ExpenseCategory.objects.filter(is_active=True),
                                                  required=False, help_text="Not needed with allowance_rate")
    currency = serializers.PrimaryKeyRelatedField(queryset=Currency.objects.filter(is_active=True),
                                                  required=False, help_text="Not needed with allowance_rate")
    allowance_rate = serializers.PrimaryKeyRelatedField(
        queryset=AllowanceRate.objects.filter(is_active=True),
        required=False, allow_null=True,
        help_text="Mileage / per diem rate (GET /allowance-rates/): amount = quantity × rate, no receipt needed")
    quantity = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True,
                                        min_value=Decimal("0.01"), help_text="Kilometres or days, with allowance_rate")
    category_name = serializers.CharField(source="category.name", read_only=True)
    currency_symbol = serializers.CharField(source="currency.symbol", read_only=True)
    base_amount = serializers.DecimalField(max_digits=16, decimal_places=2, read_only=True,
                                           help_text="amount × exchange_rate, in the subsidiary currency")
    exchange_rate = serializers.DecimalField(
        max_digits=18, decimal_places=8, required=False, allow_null=True, min_value=Decimal("0.00000001"),
        help_text="Omit to use NetSuite's rate for the currency and expense date (1 for the subsidiary currency).")
    receipt = serializers.SerializerMethodField()
    advance_amount = serializers.DecimalField(source="advance_line.amount", max_digits=14, decimal_places=2,
                                              read_only=True, default=None,
                                              help_text="Settlement lines: the amount on the Cash Advance")

    class Meta:
        model = ExpenseLine
        fields = ["id", "expense_date", "category", "category_name", "memo", "currency", "currency_symbol",
                  "allowance_rate", "quantity",
                  "amount", "advance_amount", "exchange_rate", "base_amount", "receipt", "custom_fields",
                  "paid_by_company"]
        read_only_fields = ["paid_by_company"]
        extra_kwargs = {"memo": {"required": False}, "amount": {"required": False}}

    def validate(self, attrs):
        rate = attrs.get("allowance_rate", getattr(self.instance, "allowance_rate", None) if self.partial else None)
        if attrs.get("allowance_rate") and not enabled("mileage_per_diem"):
            raise serializers.ValidationError({"allowance_rate": "Mileage and per diem are turned off for this "
                                                                 "account."})
        if rate:
            quantity = attrs.get("quantity", getattr(self.instance, "quantity", None))
            if not quantity:
                raise serializers.ValidationError({"quantity": "Enter the kilometres or days."})
            attrs.update(category=rate.category, currency=rate.currency, amount=rate.amount_for(quantity))
        elif not self.partial or "allowance_rate" in attrs:
            attrs["quantity"] = None
            missing = {name: "This field is required." for name in ("category", "currency", "amount")
                       if attrs.get(name) is None and getattr(self.instance, name, None) in (None, "")}
            if missing:
                raise serializers.ValidationError(missing)
        return validate_custom(self, attrs, "line")

    @extend_schema_field(ReceiptSerializer(allow_null=True))
    def get_receipt(self, line):
        if not line.receipt:
            return None
        path = reverse("api:line-receipt", args=[line.report_id, line.pk])
        request = self.context.get("request")
        return {
            "filename": line.receipt_filename,
            "url": request.build_absolute_uri(path) if request else path,
            "netsuite_file_id": line.ns_receipt_file_id,
        }


class PolicySerializer(serializers.Serializer):
    errors = serializers.ListField(child=serializers.CharField())
    warnings = serializers.ListField(child=serializers.CharField())


class ApprovalStepSerializer(serializers.Serializer):
    sequence = serializers.IntegerField()
    label = serializers.CharField()
    status = serializers.CharField(help_text="pending, approved or skipped")
    current = serializers.BooleanField()
    approver = serializers.CharField(help_text="Who approves this step now (pending steps)")
    acted_by = serializers.CharField()
    on_behalf_of = serializers.CharField()
    acted_at = serializers.DateTimeField(allow_null=True)
    note = serializers.CharField()
    rule = serializers.CharField()


class PermissionsSerializer(serializers.Serializer):
    can_create_settlement = serializers.BooleanField()
    can_reject = serializers.BooleanField()
    can_edit = serializers.BooleanField()
    can_submit = serializers.BooleanField()
    can_delete = serializers.BooleanField()
    can_approve = serializers.BooleanField()
    can_sync = serializers.BooleanField()


class ExpenseReportSerializer(serializers.ModelSerializer):
    employee = serializers.PrimaryKeyRelatedField(
        queryset=Employee.objects.none(), required=False,
        help_text="Employee record (subsidiary) to file under. Required on create when the user has "
                  "more than one; ignored on update.")
    employee_name = serializers.CharField(source="employee.name", read_only=True)
    entered_by = serializers.SerializerMethodField(
        help_text="Who entered the report when it was not the employee (an expense delegate), else null.")
    custom_fields = custom_fields_field()
    subsidiary = RefSerializer(read_only=True, allow_null=True)
    department = RefSerializer(read_only=True, allow_null=True)
    ns_class = RefSerializer(read_only=True, allow_null=True)
    location = RefSerializer(read_only=True, allow_null=True)
    currency = CurrencySerializer(read_only=True, allow_null=True)
    transaction_type = serializers.PrimaryKeyRelatedField(
        queryset=ExpenseTransactionType.objects.filter(is_active=True), required=False, allow_null=True,
        help_text="Reimbursement (default), Petty Cash or Cash Advance; see GET /transaction-types/. "
                  "Fixed on settlements.")
    type_label = serializers.CharField(read_only=True)
    kind = serializers.CharField(read_only=True, help_text="reimbursement, petty_cash or cash_advance")
    is_settlement = serializers.BooleanField(read_only=True)
    settles = serializers.PrimaryKeyRelatedField(read_only=True, help_text="Settlement: the Cash Advance it settles")
    settlement = serializers.SerializerMethodField(help_text="Cash Advance: its settlement report id, if any")
    settlement_state = serializers.CharField(
        read_only=True, help_text="Cash Advance: awaiting_payment, not_settled, in_progress or settled")
    advance_total = serializers.DecimalField(max_digits=16, decimal_places=2, read_only=True)
    amount_due = serializers.DecimalField(
        max_digits=16, decimal_places=2, read_only=True,
        help_text="What is reimbursed to the employee. Settlement: actual - advance (negative = to be returned); "
                  "other reports: the total minus lines paid with a corporate card.")
    amount_to_return = serializers.DecimalField(max_digits=16, decimal_places=2, read_only=True)
    return_proof = serializers.SerializerMethodField()
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    sync_status_display = serializers.CharField(source="get_sync_status_display", read_only=True)
    is_returned = serializers.BooleanField(read_only=True,
                                           help_text="Draft that the approver sent back; see rejection_reason")
    reference = serializers.CharField(read_only=True)
    total = serializers.DecimalField(max_digits=16, decimal_places=2, read_only=True)
    approved_by = serializers.CharField(source="approved_by.get_username", read_only=True, default=None)
    approved_on_behalf_of = serializers.CharField(source="approved_on_behalf_of.get_username", read_only=True,
                                                  default=None)
    pending_with = serializers.SerializerMethodField(help_text="Who the report is waiting for (pending only)")
    approval_chain = serializers.SerializerMethodField(
        help_text="Steps from the matching approval rule (empty when the default routing applies)")
    my_approval_role = serializers.SerializerMethodField(
        help_text="Why the current user may approve: 'Direct supervisor', 'Escalated: …', 'Delegated by …', "
                  "'Finance'; empty if they may not")
    lines = ExpenseLineSerializer(many=True, required=False,
                                  help_text="On update, the list replaces the report's lines: lines with an "
                                            "`id` are updated, lines without are created, others are deleted. "
                                            "Omit the field to leave lines unchanged.")
    permissions = serializers.SerializerMethodField()
    policy = serializers.SerializerMethodField(
        help_text="Policy check: `errors` block submission, `warnings` are shown to the approver. "
                  "Only for Draft and Pending Approval reports.")

    class Meta:
        model = ExpenseReport
        fields = [
            "id", "reference", "document_number", "employee", "employee_name", "entered_by", "transaction_type", "type_label", "kind",
            "is_settlement", "settles", "settlement", "settlement_state", "advance_total", "amount_due",
            "amount_to_return", "return_payment_date", "return_proof", "tran_date", "purpose",
            "subsidiary", "department", "ns_class", "location", "currency",
            "status", "status_display", "is_returned", "total", "submitted_at", "pending_with", "approval_chain",
            "my_approval_role",
            "approved_by", "approved_on_behalf_of", "approved_at",
            "rejection_reason", "paid_date", "payment_reference",
            "sync_status", "sync_status_display", "ns_internal_id", "ns_tran_id", "ns_status",
            "ns_deleted_at", "ns_deleted_by",
            "last_sync_error", "synced_at",
            "custom_fields", "lines", "permissions", "policy", "created_at", "updated_at",
        ]
        read_only_fields = ["document_number", "status", "submitted_at", "approved_at", "rejection_reason", "paid_date",
                            "is_settlement", "settles",
                            "payment_reference", "sync_status", "ns_internal_id", "ns_tran_id", "ns_status",
                            "ns_deleted_at", "ns_deleted_by",
                            "last_sync_error", "synced_at", "created_at", "updated_at"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get("request")
        if request is not None and request.user.is_authenticated:
            # their own records, plus those of people who made them their expense delegate
            self.fields["employee"].queryset = services.enterable_employees(request.user)

    def get_settlement(self, report) -> int | None:
        settlement = getattr(report, "settlement", None) if report.is_cash_advance else None
        return settlement.pk if settlement else None

    @extend_schema_field(ReceiptSerializer(allow_null=True))
    def get_return_proof(self, report):
        if not report.return_proof:
            return None
        path = reverse("api:report-return-proof", args=[report.pk])
        request = self.context.get("request")
        return {"filename": report.return_proof_filename,
                "url": request.build_absolute_uri(path) if request else path,
                "netsuite_file_id": report.ns_return_proof_file_id}

    @extend_schema_field(PolicySerializer(allow_null=True))
    def get_policy(self, report):
        from expenses.policy import check
        if report.status not in (ExpenseReport.Status.DRAFT, ExpenseReport.Status.PENDING_APPROVAL):
            return None
        return check(report).as_dict()

    @extend_schema_field(ApprovalStepSerializer(many=True))
    def get_approval_chain(self, report):
        return ApprovalStepSerializer(services.approval_chain(report), many=True).data

    def get_pending_with(self, report) -> list[str]:
        return services.pending_with(report)

    def get_my_approval_role(self, report) -> str:
        if report.status != ExpenseReport.Status.PENDING_APPROVAL:
            return ""
        return services.approval_role(self.context["request"].user, report)

    @extend_schema_field(PermissionsSerializer)
    def get_permissions(self, report):
        user = self.context["request"].user
        return {
            "can_create_settlement": services.can_create_settlement(user, report),
            "can_edit": services.can_edit(user, report),
            "can_submit": services.can_edit(user, report),
            "can_delete": services.can_delete(user, report),
            "can_approve": report.status == ExpenseReport.Status.PENDING_APPROVAL
                           and services.can_approve(user, report),
            "can_reject": services.can_reject(user, report),
            "can_sync": services.can_sync(user, report),
        }

    def get_entered_by(self, report) -> dict | None:
        if not report.entered_on_behalf:
            return None
        return {"id": report.entered_by_id, "name": services.display_name(report.entered_by)}

    def validate(self, attrs):
        validate_custom(self, attrs, "header")
        instance = self.instance
        if instance is not None and instance.is_settlement:
            if "lines" in attrs:
                raise serializers.ValidationError({"lines": "Settlement lines are fixed. Change actual amounts with "
                                                            "PATCH /reports/{id}/lines/{line_id}/ {\"amount\": …}."})
            attrs.pop("transaction_type", None)          # a settlement keeps the advance's type
        elif "return_payment_date" in attrs:
            attrs.pop("return_payment_date")              # only meaningful on settlements
        if instance is None or not instance.is_settlement:
            for n, line in enumerate(attrs.get("lines") or []):
                if line.get("amount") is not None and line["amount"] <= 0:
                    raise serializers.ValidationError({"lines": {n: {"amount": ["Must be greater than zero."]}}})
            if "transaction_type" in attrs and attrs["transaction_type"] is None:
                attrs["transaction_type"] = ExpenseTransactionType.default()
            chosen = attrs.get("transaction_type")
            if chosen is not None and (instance is None or chosen.pk != instance.transaction_type_id) \
                    and not ExpenseTransactionType.available().filter(pk=chosen.pk).exists():
                raise serializers.ValidationError(
                    {"transaction_type": "This transaction type is turned off for this account."})
        if self.instance is None and "employee" not in attrs:
            request = self.context.get("request")
            choices = list(self.fields["employee"].queryset.filter(user=request.user)[:2]) if request else []
            if len(choices) != 1:
                raise serializers.ValidationError(
                    {"employee": "Choose the employee record (subsidiary) to file this report under."})
            attrs["employee"] = choices[0]
        if self.instance is not None:
            attrs.pop("employee", None)  # a report never moves between subsidiaries
        return attrs

    def validate_lines(self, lines):
        ids = [line["id"] for line in lines if line.get("id")]
        if len(ids) != len(set(ids)):
            raise serializers.ValidationError("Duplicate line ids.")
        if self.instance is not None:
            unknown = set(ids) - set(self.instance.lines.values_list("id", flat=True))
            if unknown:
                raise serializers.ValidationError(f"Lines {sorted(unknown)} do not belong to this report.")
        elif ids:
            raise serializers.ValidationError("New reports cannot reference existing line ids.")
        return lines

    @transaction.atomic
    def create(self, validated_data):
        lines = validated_data.pop("lines", [])
        validated_data.setdefault("transaction_type", ExpenseTransactionType.default())
        report = ExpenseReport(**validated_data)
        request = self.context.get("request")
        if request is not None:
            report.entered_by = request.user
        report.apply_employee_segments()
        report.save()
        for index, line in enumerate(lines):
            line.pop("id", None)
            fill_exchange_rate(report, line, index=index)
            ExpenseLine.objects.create(report=report, **line)
        return report

    @transaction.atomic
    def update(self, report, validated_data):
        lines = validated_data.pop("lines", None)
        for field, value in validated_data.items():
            setattr(report, field, value)
        report.apply_employee_segments()
        report.save()
        if lines is not None:
            keep = []
            for index, data in enumerate(lines):
                line_id = data.pop("id", None)
                if line_id:
                    line = report.lines.get(pk=line_id)
                    if data.get("exchange_rate") is None:
                        data.pop("exchange_rate", None)   # keep the line's current rate
                    for field, value in data.items():
                        setattr(line, field, value)
                    line.save()
                else:
                    fill_exchange_rate(report, data, index=index)
                    line = ExpenseLine.objects.create(report=report, **data)
                keep.append(line.pk)
            for line in report.lines.exclude(pk__in=keep):
                line.receipt.delete(save=False)
                line.delete()
        return report


class ExpenseReportListSerializer(ExpenseReportSerializer):
    """Lighter representation for lists (no lines)."""

    line_count = serializers.IntegerField(source="lines.count", read_only=True)

    class Meta(ExpenseReportSerializer.Meta):
        fields = [f for f in ExpenseReportSerializer.Meta.fields if f not in ("lines", "policy")] + ["line_count"]


class RejectSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=2000)


class ReceiptUploadSerializer(serializers.Serializer):
    file = serializers.FileField(help_text="PDF, JPG, PNG, HEIC/HEIF or WebP. Photos are converted to JPEG, "
                                           "resized to 2000 px and stripped of metadata (incl. GPS).")

    def validate_file(self, f):
        from django.core.exceptions import ValidationError as DjangoValidationError

        from expenses.receipts import process_receipt
        try:
            return process_receipt(f)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages)


class SyncLogSerializer(serializers.ModelSerializer):
    report_reference = serializers.CharField(source="report.reference", default=None, read_only=True)

    class Meta:
        model = SyncLog
        fields = ["id", "kind", "report", "report_reference", "success", "message", "created_at"]


class IntegrationLogSerializer(serializers.ModelSerializer):
    class Meta:
        model = IntegrationLog
        fields = ["id", "created_at", "direction", "activity", "method", "endpoint", "record_type", "record_id",
                  "ns_record_id", "report", "request_payload", "response_status", "response_body", "success",
                  "error", "duration_ms"]


class LogoutSerializer(serializers.Serializer):
    refresh = serializers.CharField()


class SsoTokenSerializer(serializers.Serializer):
    code = serializers.CharField(help_text="The one-time code ClaimBucket sent to the app's redirect URI")
    code_verifier = serializers.CharField(help_text="The PKCE verifier whose S256 hash was sent as code_challenge")


class TokenPairSerializer(serializers.Serializer):
    access = serializers.CharField(read_only=True)
    refresh = serializers.CharField(read_only=True)


# ---------------------------------------------------------------------------
# Inbound from NetSuite
# ---------------------------------------------------------------------------
class NetSuiteStatusUpdateSerializer(serializers.Serializer):
    """Payment status pushed by NetSuite (see netsuite_scripts/customscript_exp_portal_payment_ue.js)."""

    ns_internal_id = serializers.CharField(required=False, allow_blank=True, allow_null=True,
                                           help_text="Internal ID of the NetSuite expense report")
    external_id = serializers.CharField(required=False, allow_blank=True, allow_null=True,
                                        help_text="External ID set by the portal (EXPPORTAL-<uuid>)")
    status = serializers.ChoiceField(
        choices=[ExpenseReport.Status.PAID, ExpenseReport.Status.APPROVED],
        help_text="'paid' when the employee has been reimbursed; 'approved' when that payment was voided "
                  "or deleted")
    paid_date = serializers.DateField(required=False, allow_null=True, help_text="Required when status is 'paid'")
    payment_reference = serializers.CharField(required=False, allow_blank=True, max_length=64,
                                              help_text="Payment document number, e.g. the bill payment's tranid")
    ns_status = serializers.CharField(required=False, allow_blank=True, max_length=64,
                                      help_text="NetSuite status text, e.g. 'Paid In Full'")

    def validate(self, attrs):
        if not attrs.get("ns_internal_id") and not attrs.get("external_id"):
            raise serializers.ValidationError("Send ns_internal_id or external_id.")
        if attrs["status"] == ExpenseReport.Status.PAID and not attrs.get("paid_date"):
            raise serializers.ValidationError({"paid_date": "Required when status is 'paid'."})
        return attrs


class NetSuiteDeletionSerializer(serializers.Serializer):
    ns_internal_id = serializers.CharField(required=False, allow_blank=True, allow_null=True,
                                           help_text="Internal ID of the deleted NetSuite expense report")
    external_id = serializers.CharField(required=False, allow_blank=True, allow_null=True,
                                        help_text="External ID set by the portal (EXPPORTAL-<uuid>)")
    deleted_by = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=150,
                                       help_text="Name of the NetSuite user who deleted it")

    def validate(self, attrs):
        if not attrs.get("ns_internal_id") and not attrs.get("external_id"):
            raise serializers.ValidationError("Send ns_internal_id or external_id.")
        return attrs


class NetSuiteStatusResultSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    reference = serializers.CharField()
    status = serializers.CharField()
    changed = serializers.BooleanField()


class DelegationSerializer(serializers.ModelSerializer):
    delegator = serializers.CharField(source="delegator.get_username", read_only=True)
    delegate_name = serializers.SerializerMethodField()
    is_active = serializers.BooleanField(read_only=True)

    class Meta:
        model = ApprovalDelegation
        fields = ["id", "delegator", "delegate", "delegate_name", "start_date", "end_date", "reason", "is_active"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get("request")
        if request is not None and request.user.is_authenticated:
            from expenses.models import Employee
            from tenants.users import account_users

            self.fields["delegate"].queryset = account_users().filter(
                pk__in=Employee.objects.filter(is_active=True).values("user_id")).exclude(pk=request.user.pk)

    def get_delegate_name(self, obj) -> str:
        return services.display_name(obj.delegate)

    def validate(self, attrs):
        from django.utils import timezone
        if attrs["end_date"] < attrs["start_date"]:
            raise serializers.ValidationError({"end_date": "Must be on or after start_date."})
        if attrs["end_date"] < timezone.localdate():
            raise serializers.ValidationError({"end_date": "Is in the past."})
        return attrs


class HistoryChangeSerializer(serializers.Serializer):
    field = serializers.CharField()
    old = serializers.CharField()
    new = serializers.CharField()


class HistoryEntrySerializer(serializers.Serializer):
    when = serializers.DateTimeField()
    user = serializers.SerializerMethodField(help_text="Who made the change; null for NetSuite and background jobs")
    what = serializers.CharField()
    action = serializers.CharField(help_text="created, changed or deleted")
    reason = serializers.CharField()
    changes = HistoryChangeSerializer(many=True)

    def get_user(self, entry) -> str | None:
        return services.display_name(entry["user"]) if entry["user"] else None


class CustomFieldOptionSerializer(serializers.Serializer):
    id = serializers.CharField()
    label = serializers.CharField()


class CustomFieldDefinitionSerializer(serializers.Serializer):
    """How the mobile app draws one custom field."""

    key = serializers.CharField()
    label = serializers.CharField()
    scope = serializers.ChoiceField(choices=["header", "line"])
    type = serializers.ChoiceField(choices=["text", "number", "date", "checkbox", "list", "ns_list"])
    required = serializers.BooleanField(help_text="Checked when the report is submitted.")
    default = serializers.JSONField(allow_null=True)
    help_text = serializers.CharField(allow_blank=True)
    order = serializers.IntegerField()
    transaction_types = serializers.ListField(child=serializers.IntegerField(),
                                              help_text="Only for these transaction types; empty = all.")
    options = CustomFieldOptionSerializer(many=True)


# --- Saved searches ---------------------------------------------------------------
class SavedSearchSerializer(serializers.ModelSerializer):
    is_summary = serializers.BooleanField(read_only=True)

    class Meta:
        from expenses.models import SavedSearch

        model = SavedSearch
        fields = ["id", "name", "search_type", "description", "audience", "is_summary", "show_in_menu"]
        read_only_fields = fields


class SearchColumnSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()
    kind = serializers.CharField(help_text="text, number, money, date, days, list, tree, bool or computed")
    summary = serializers.CharField(help_text="'' for a plain column, or group / count / sum / min / max / avg")


class SearchRowSerializer(serializers.Serializer):
    report_id = serializers.IntegerField(allow_null=True, help_text="The report to open (null in summaries)")
    values = serializers.ListField(child=serializers.JSONField(), help_text="One value per column")


class SearchResultSerializer(serializers.Serializer):
    columns = SearchColumnSerializer(many=True)
    rows = SearchRowSerializer(many=True)
    total = serializers.ListField(child=serializers.JSONField(), allow_null=True,
                                  help_text="Summary searches: the total row")
    count = serializers.IntegerField(help_text="Rows (or groups) in all pages")
    page = serializers.IntegerField()
    pages = serializers.IntegerField()
    truncated = serializers.BooleanField(help_text="Summary limited to the first 20,000 records")


class ReportCommentSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    author = serializers.SerializerMethodField()
    author_id = serializers.IntegerField(read_only=True, allow_null=True)
    text = serializers.CharField(max_length=4000, help_text="Tag people by writing @ and their name exactly as "
                                                            "GET …/comments/people/ returns it")
    parent = serializers.IntegerField(source="parent_id", required=False, allow_null=True,
                                      help_text="Reply to this comment (replies are one level deep)")
    mentions = serializers.ListField(child=serializers.IntegerField(), required=False, write_only=True,
                                     help_text="Ids of the people tagged in the text (from …/comments/people/); "
                                               "returned as the people actually tagged")
    created_at = serializers.DateTimeField(read_only=True)

    def to_representation(self, comment):
        data = super().to_representation(comment)
        data["mentions"] = [u.pk for u in comment.mentions.all()]
        return data

    def get_author(self, comment) -> str:
        a = comment.author
        return (a.get_full_name() or a.email) if a else ""


class MentionPersonSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField(help_text="Write it after @ in the comment text")
    email = serializers.CharField()


class BulkDecisionSerializer(serializers.Serializer):
    ids = serializers.ListField(child=serializers.IntegerField(), min_length=1, max_length=200,
                                help_text="Report ids from GET /reports/?scope=approvals")
    reason = serializers.CharField(required=False, allow_blank=True, help_text="Required to reject")


class BulkResultSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    reference = serializers.CharField(allow_null=True)
    ok = serializers.BooleanField()
    error = serializers.CharField(allow_blank=True)


class AllowanceRateSerializer(serializers.ModelSerializer):
    unit = serializers.CharField(read_only=True, help_text="km or day")
    currency_symbol = serializers.CharField(source="currency.symbol", read_only=True)

    class Meta:
        from expenses.models import AllowanceRate

        model = AllowanceRate
        fields = ["id", "kind", "name", "rate", "unit", "currency", "currency_symbol", "category"]


from rest_framework_simplejwt.serializers import TokenObtainPairSerializer  # noqa: E402


class LoginSerializer(TokenObtainPairSerializer):
    """E-mail and password, plus `otp` (authenticator or recovery code) when the login has two-factor on."""

    otp = serializers.CharField(required=False, allow_blank=True, write_only=True,
                                help_text="6-digit authenticator code or a recovery code (two-factor logins)")

    def validate(self, attrs):
        from tenants import lockout, security

        request = self.context.get("request")
        typed = attrs.get(self.username_field, "")
        minutes = lockout.locked_minutes(typed, lockout.client_ip(request))
        if minutes:
            lockout.record(request, typed, False, locked_out=True)
            raise serializers.ValidationError({"detail": lockout.message(minutes)})
        data = super().validate(attrs)
        email = self.user.email or self.user.get_username()
        if security.has_two_factor(self.user):
            code = self.initial_data.get("otp", "")
            if not code:
                raise serializers.ValidationError({"otp": "This login uses two-factor authentication: send otp."})
            if not security.verify(self.user, code):
                lockout.record(request, email, False, stage="code")
                raise serializers.ValidationError({"otp": "The code is not right."})
        lockout.record(request, email, True)
        return data


class CardTransactionSerializer(serializers.ModelSerializer):
    currency_symbol = serializers.CharField(source="currency.symbol", read_only=True)
    card = serializers.CharField(source="card.__str__", read_only=True, default="")
    employee_name = serializers.CharField(source="employee.name", read_only=True, default="")
    report = serializers.SerializerMethodField(help_text="The report the charge is on, if any")

    class Meta:
        from expenses.models import CardTransaction

        model = CardTransaction
        fields = ["id", "transaction_date", "merchant", "amount", "currency", "currency_symbol", "card", "employee",
                  "employee_name", "report"]

    def get_report(self, obj) -> int | None:
        return obj.line.report_id if obj.line_id else None


class AddCardTransactionsSerializer(serializers.Serializer):
    transactions = serializers.ListField(child=serializers.IntegerField(), help_text="IDs of open card transactions")
    category = serializers.IntegerField(help_text="Expense category for the new lines")
    report = serializers.IntegerField(required=False, allow_null=True,
                                      help_text="A draft report of the card holder; empty: create a new report")
    purpose = serializers.CharField(required=False, allow_blank=True, help_text="Purpose of a new report")

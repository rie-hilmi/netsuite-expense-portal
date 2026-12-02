"""
REST API views. Every rule is delegated to expenses.services, the same module
the web portal uses, so the mobile app and the web behave identically.
"""
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema, extend_schema_view
from api.authentication import InAccount
from rest_framework import exceptions, mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.generics import ListAPIView, RetrieveAPIView
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from expenses import services
from tenants.features import enabled
from expenses.models import (
    Currency, ExpenseCategory, ExpenseLine, ExpenseReport, ExpenseTransactionType, IntegrationLog, SyncLog,
)
from netsuite.exceptions import NetSuiteError
from netsuite.sync import pull_reference_data, push_expense_report

from . import serializers as s
from .idempotency import IdempotencyMixin


def run_service(fn, *args, **kwargs):
    """Translate the workflow's Django exceptions into API errors."""
    try:
        return fn(*args, **kwargs)
    except DjangoValidationError as exc:
        raise exceptions.ValidationError({"detail": exc.messages})
    except DjangoPermissionDenied:
        raise exceptions.PermissionDenied()



class FeatureGate:
    """API views of an optional feature: 404 while the account has it turned off (Setup → Enable features)."""

    feature = ""

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)     # authenticates and activates the account first
        if self.feature and not enabled(self.feature):
            raise exceptions.NotFound("This feature is turned off for this account.")


class CanSync(InAccount):
    def has_permission(self, request, view):
        return super().has_permission(request, view) and request.user.has_perm("expenses.sync_expensereport")


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------
@extend_schema(tags=["auth"], summary="Log in: exchange username and password for access + refresh tokens")
class LoginView(TokenObtainPairView):
    serializer_class = s.LoginSerializer
    throttle_scope = "auth"

    def get_throttles(self):
        from rest_framework.throttling import ScopedRateThrottle
        return [ScopedRateThrottle()]


@extend_schema(tags=["auth"], summary="Single sign-on for the app: exchange the one-time code for tokens",
               description=(
                   "1. Open `/accounts/sso/?email=<work e-mail>&app_redirect=<registered URI>&code_challenge="
                   "<base64url SHA-256 of a random verifier>` in the system browser.\n"
                   "2. After signing in with the company's provider, the browser opens `<app_redirect>?code=…`.\n"
                   "3. Post the code and the verifier here within 2 minutes. The tokens work like password tokens "
                   "and are accepted by accounts that require single sign-on."),
               request=s.SsoTokenSerializer, responses={200: s.TokenPairSerializer})
class SsoTokenView(APIView):
    authentication_classes = []
    permission_classes = []
    throttle_scope = "auth"

    def get_throttles(self):
        from rest_framework.throttling import ScopedRateThrottle
        return [ScopedRateThrottle()]

    def post(self, request):
        from tenants.sso import SsoError, redeem_app_code

        ser = s.SsoTokenSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            user, tenant_id = redeem_app_code(ser.validated_data["code"], ser.validated_data["code_verifier"])
        except SsoError as exc:
            raise exceptions.ValidationError({"code": str(exc)})
        refresh = RefreshToken.for_user(user)
        refresh["sso_tenant"] = tenant_id
        return Response({"access": str(refresh.access_token), "refresh": str(refresh)})


@extend_schema(tags=["auth"], summary="Get a new access token (the refresh token is rotated)")
class RefreshView(TokenRefreshView):
    throttle_scope = "auth"

    def get_throttles(self):
        from rest_framework.throttling import ScopedRateThrottle
        return [ScopedRateThrottle()]


@extend_schema(tags=["auth"], summary="Log out: revoke the refresh token", request=s.LogoutSerializer,
               responses={205: OpenApiResponse(description="Token revoked")})
class LogoutView(APIView):
    def post(self, request):
        ser = s.LogoutSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            token = RefreshToken(ser.validated_data["refresh"])
            if str(token.get("user_id")) != str(request.user.pk):
                raise exceptions.PermissionDenied("Token belongs to another user.")
            token.blacklist()
        except TokenError as exc:
            raise exceptions.ValidationError({"refresh": str(exc)})
        return Response(status=status.HTTP_205_RESET_CONTENT)


@extend_schema(tags=["me"], summary="Current user, their subsidiaries (employee records) and roles")
class MeView(RetrieveAPIView):
    serializer_class = s.MeSerializer

    def get_object(self):
        return self.request.user


# ---------------------------------------------------------------------------
# Reference data
# ---------------------------------------------------------------------------
@extend_schema(tags=["reference data"], summary="Active expense categories")
class ExpenseCategoryList(ListAPIView):
    serializer_class = s.ExpenseCategorySerializer
    queryset = ExpenseCategory.objects.filter(is_active=True)
    pagination_class = None


@extend_schema(
    tags=["reference data"],
    summary="NetSuite exchange rate for a currency and date into an employee record's subsidiary currency",
    parameters=[OpenApiParameter("currency", int, required=True), OpenApiParameter("date", OpenApiTypes.DATE, required=True),
                OpenApiParameter("employee", int, description="Employee record (subsidiary); optional if the user has one")],
    responses=s.ExchangeRateSerializer)
class ExchangeRateView(APIView):
    def get(self, request):
        from datetime import date as _date

        from expenses.rates import lookup
        params = request.query_params
        try:
            currency = Currency.objects.get(pk=params.get("currency"))
            on = _date.fromisoformat(params.get("date", ""))
        except (Currency.DoesNotExist, ValueError, TypeError):
            raise exceptions.ValidationError({"detail": ["currency (id) and date (YYYY-MM-DD) are required."]})
        employees = request.user.employees.filter(is_active=True).select_related("subsidiary__currency")
        if params.get("employee"):
            employees = employees.filter(pk=params["employee"])
        employee = employees.first() if employees.count() == 1 or params.get("employee") else None
        if employee is None:
            raise exceptions.ValidationError({"employee": ["Pass one of your employee record ids."]})
        base = employee.currency
        result = lookup(currency, base, on)
        return Response(s.ExchangeRateSerializer({
            "rate": result.rate, "base_currency": base.symbol if base else None,
            "effective_date": result.effective_date, "source": result.source}).data)


@extend_schema(tags=["reference data"], summary="Expense transaction types (NetSuite custom record)")
class TransactionTypeList(ListAPIView):
    serializer_class = s.TransactionTypeSerializer
    queryset = ExpenseTransactionType.objects.none()
    pagination_class = None

    def get_queryset(self):
        return ExpenseTransactionType.available().order_by("pk")   # without kinds turned off


@extend_schema(tags=["reference data"], summary="Active currencies")
@extend_schema(tags=["reference data"], summary="The account's custom fields (header and line)",
               responses=s.CustomFieldDefinitionSerializer(many=True))
class CustomFieldList(APIView):
    def get(self, request):
        from expenses import custom_fields as cf
        from expenses.models import CustomField

        fields = cf.definitions(CustomField.Scope.HEADER) + cf.definitions(CustomField.Scope.LINE)
        return Response([cf.schema(f) for f in fields])


class CurrencyList(ListAPIView):
    serializer_class = s.CurrencySerializer
    queryset = Currency.objects.filter(is_active=True)
    pagination_class = None


# ---------------------------------------------------------------------------
# Expense reports
# ---------------------------------------------------------------------------
SCOPE_PARAM = OpenApiParameter(
    "scope", str, enum=["mine", "team", "approvals"], default="mine",
    description="mine: your own reports · team: everyone below you in the NetSuite supervisor hierarchy "
                "(everyone for Finance), drafts excluded · approvals: reports waiting for your approval")


@extend_schema_view(
    list=extend_schema(summary="List expense reports", parameters=[
        SCOPE_PARAM,
        OpenApiParameter("status", str, enum=[c[0] for c in ExpenseReport.Status.choices]),
        OpenApiParameter("employee", int, description="scope=mine: only this employee record (subsidiary)"),
        OpenApiParameter("number", str, description="Transaction number: portal reference (ER-00012) or "
                                                    "NetSuite transaction number / internal ID (partial match)"),
        OpenApiParameter("date_from", OpenApiTypes.DATE, description="Transaction date on or after (YYYY-MM-DD)"),
        OpenApiParameter("date_to", OpenApiTypes.DATE, description="Transaction date on or before (YYYY-MM-DD)"),
    ]),
    retrieve=extend_schema(summary="Get a report with its lines"),
    create=extend_schema(summary="Create a draft report (optionally with lines)"),
    update=extend_schema(summary="Replace a draft/rejected report"),
    partial_update=extend_schema(summary="Update a draft/rejected report"),
    destroy=extend_schema(summary="Delete a draft"),
)
@extend_schema(tags=["expense reports"])
class ExpenseReportViewSet(IdempotencyMixin, viewsets.ModelViewSet):
    serializer_class = s.ExpenseReportSerializer

    def get_queryset(self):
        user = self.request.user
        if self.action == "list":
            scope = self.request.query_params.get("scope", "mine")
            if scope == "team":
                qs = services.team_reports(user)
            elif scope == "approvals":
                qs = services.reports_awaiting(user)
            elif scope == "mine":
                from django.db.models import Q

                # own reports, and those of people who made the user their expense delegate
                qs = ExpenseReport.objects.filter(Q(employee__user=user) | services.delegated_to(user)).distinct()
                if employee := self.request.query_params.get("employee"):
                    qs = qs.filter(employee_id=employee)
            else:
                raise exceptions.ValidationError({"scope": "Use mine, team or approvals."})
            if report_status := self.request.query_params.get("status"):
                qs = qs.filter(status=report_status)
            from expenses.forms import ReportSearchForm
            search = ReportSearchForm(self.request.query_params)
            if not search.is_valid():
                raise exceptions.ValidationError(search.errors)
            qs = search.apply(qs)
        else:
            qs = services.visible_reports(user)
        return qs.for_lists()

    def get_serializer_class(self):
        return s.ExpenseReportListSerializer if self.action == "list" else s.ExpenseReportSerializer

    def _respond(self, report, code=status.HTTP_200_OK):
        report = self.get_queryset().get(pk=report.pk) if self.action != "list" else report
        return Response(s.ExpenseReportSerializer(report, context=self.get_serializer_context()).data, status=code)

    def perform_update(self, serializer):
        if not services.can_edit(self.request.user, serializer.instance):
            raise exceptions.PermissionDenied("Only the author can edit a draft or rejected report.")
        serializer.save()

    def perform_destroy(self, report):
        if not services.can_delete(self.request.user, report):
            raise exceptions.PermissionDenied("Only the author can delete, and only drafts.")
        for line in report.lines.all():
            line.receipt.delete(save=False)
        report.delete()

    @extend_schema(summary="Submit for approval", request=None, responses=s.ExpenseReportSerializer)
    @action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        report = self.get_object()
        run_service(services.submit, report, request.user)
        return self._respond(report)

    @extend_schema(summary="Approve (direct supervisor or Finance). Posts to NetSuite when enabled.",
                   request=None, responses=s.ExpenseReportSerializer)
    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        report = self.get_object()
        run_service(services.approve, report, request.user)
        return self._respond(report)

    @extend_schema(summary="Reject with a reason", request=s.RejectSerializer, responses=s.ExpenseReportSerializer)
    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        report = self.get_object()
        ser = s.RejectSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        run_service(services.reject, report, request.user, ser.validated_data["reason"])
        return self._respond(report)

    def _decide_many(self, request, action):
        ser = s.BulkDecisionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        results = run_service(services.decide_many, request.user, ser.validated_data["ids"], action,
                              ser.validated_data.get("reason", ""))
        return Response([{"id": r["id"], "reference": r["report"].reference if r["report"] else None,
                          "ok": r["ok"], "error": r["error"]} for r in results])

    @extend_schema(summary="Approve several reports; each one is checked on its own",
                   request=s.BulkDecisionSerializer, responses=s.BulkResultSerializer(many=True))
    @action(detail=False, methods=["post"], url_path="bulk-approve")
    def bulk_approve(self, request):
        return self._decide_many(request, "approve")

    @extend_schema(summary="Reject several reports with one reason", request=s.BulkDecisionSerializer,
                   responses=s.BulkResultSerializer(many=True))
    @action(detail=False, methods=["post"], url_path="bulk-reject")
    def bulk_reject(self, request):
        return self._decide_many(request, "reject")

    @extend_schema(methods=["GET"], summary="Comments on the report (Communication)",
                   responses=s.ReportCommentSerializer(many=True))
    @extend_schema(methods=["POST"], summary="Add a comment; everyone involved in the report gets an e-mail",
                   request=s.ReportCommentSerializer, responses={201: s.ReportCommentSerializer})
    @action(detail=True, methods=["get", "post"])
    def comments(self, request, pk=None):
        if not enabled("comments"):
            raise exceptions.NotFound("Comments are turned off for this account.")
        report = self.get_object()
        if request.method == "POST":
            ser = s.ReportCommentSerializer(data=request.data)
            ser.is_valid(raise_exception=True)
            comment = run_service(services.add_comment, report, request.user, ser.validated_data["text"],
                                  parent=ser.validated_data.get("parent_id"),
                                  mentions=ser.validated_data.get("mentions") or ())
            return Response(s.ReportCommentSerializer(comment).data, status=status.HTTP_201_CREATED)
        return Response(s.ReportCommentSerializer(report.comments.select_related("author").prefetch_related(
            "mentions"), many=True).data)

    @extend_schema(summary="People who can be tagged (@) in a comment on this report",
                   responses=s.MentionPersonSerializer(many=True))
    @action(detail=True, methods=["get"], url_path="comments/people")
    def comment_people(self, request, pk=None):
        if not enabled("comments"):
            raise exceptions.NotFound("Comments are turned off for this account.")
        report = self.get_object()
        return Response([{"id": u.pk, "name": services.display_name(u), "email": u.email}
                         for u in services.mentionable(report, request.user)])

    @extend_schema(summary="Create the settlement of a paid Cash Advance (pre-filled draft; idempotent)",
                   request=None, responses={201: s.ExpenseReportSerializer})
    @action(detail=True, methods=["post"], url_path="create-settlement")
    def create_settlement(self, request, pk=None):
        advance = self.get_object()
        settlement = run_service(services.create_settlement, advance, request.user)
        return self._respond(settlement, status.HTTP_201_CREATED)

    @extend_schema(methods=["GET"], summary="Download the proof of the returned advance (settlement)",
                   responses={(200, "application/octet-stream"): OpenApiTypes.BINARY})
    @extend_schema(methods=["POST"], summary="Upload the proof of the returned advance (settlement draft; "
                                             "multipart field `file`)",
                   request={"multipart/form-data": s.ReceiptUploadSerializer}, responses=s.ExpenseReportSerializer)
    @extend_schema(methods=["DELETE"], summary="Remove the return proof", request=None, responses={204: None})
    @action(detail=True, methods=["get", "post", "delete"], url_path="return-proof",
            parser_classes=[MultiPartParser, FormParser, JSONParser])
    def return_proof(self, request, pk=None):
        report = self.get_object()
        if request.method == "GET":
            if not report.return_proof:
                raise Http404
            return FileResponse(report.return_proof.open("rb"), filename=report.return_proof_filename)
        if not (report.is_settlement and services.can_edit(request.user, report)):
            raise exceptions.PermissionDenied("Only the author can change the return proof of a settlement draft.")
        if request.method == "DELETE":
            report.return_proof.delete(save=False)
            report.return_proof = ""
            report.save()
            return Response(status=status.HTTP_204_NO_CONTENT)
        ser = s.ReceiptUploadSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        if report.return_proof:
            report.return_proof.delete(save=False)
        report.return_proof = ser.validated_data["file"]
        report.ns_return_proof_file_id = ""
        report.save()
        return self._respond(report)

    @extend_schema(summary="Audit trail: who changed what and when", responses=s.HistoryEntrySerializer(many=True))
    @action(detail=True, methods=["get"])
    def history(self, request, pk=None):
        from expenses.audit import history_for
        return Response(s.HistoryEntrySerializer(history_for(self.get_object()), many=True).data)

    @extend_schema(summary="Send (or re-send) an approved report to NetSuite – Finance only",
                   request=None, responses=s.ExpenseReportSerializer)
    @action(detail=True, methods=["post"], permission_classes=[CanSync])
    def sync(self, request, pk=None):
        report = self.get_object()
        try:
            push_expense_report(report)
        except ValueError as exc:
            raise exceptions.ValidationError({"detail": [str(exc)]})
        except NetSuiteError as exc:
            return Response({"detail": f"NetSuite sync failed: {exc}"}, status=status.HTTP_502_BAD_GATEWAY)
        return self._respond(report)


@extend_schema_view(
    list=extend_schema(summary="List a report's lines"),
    create=extend_schema(summary="Add a line"),
    retrieve=extend_schema(summary="Get a line"),
    update=extend_schema(summary="Replace a line"),
    partial_update=extend_schema(summary="Update a line"),
    destroy=extend_schema(summary="Remove a line"),
)
@extend_schema(tags=["expense lines"], parameters=[OpenApiParameter("report_pk", int, OpenApiParameter.PATH)])
class ExpenseLineViewSet(IdempotencyMixin, viewsets.ModelViewSet):
    serializer_class = s.ExpenseLineSerializer
    pagination_class = None

    def get_report(self):
        if not hasattr(self, "_report"):
            self._report = get_object_or_404(services.visible_reports(self.request.user), pk=self.kwargs["report_pk"])
        return self._report

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):  # OpenAPI schema generation
            return ExpenseLine.objects.none()
        return self.get_report().lines.select_related("category", "currency")

    def _check_editable(self):
        if not services.can_edit(self.request.user, self.get_report()):
            raise exceptions.PermissionDenied("Only the author can change lines of a draft or rejected report.")

    def perform_create(self, serializer):
        self._check_editable()
        if self.get_report().is_settlement:
            raise exceptions.PermissionDenied("Settlement lines are fixed: lines cannot be added.")
        serializer.validated_data.pop("id", None)
        if serializer.validated_data.get("amount", 1) <= 0:
            raise exceptions.ValidationError({"amount": ["Must be greater than zero."]})
        s.fill_exchange_rate(self.get_report(), serializer.validated_data)
        serializer.save(report=self.get_report())

    def perform_update(self, serializer):
        self._check_editable()
        data = serializer.validated_data
        data.pop("id", None)
        if data.get("exchange_rate", 0) is None:
            data.pop("exchange_rate")
        if self.get_report().is_settlement:
            line = serializer.instance
            changed = [k for k, v in data.items() if k != "amount" and getattr(line, k) != v]
            if changed:
                raise exceptions.ValidationError(
                    {k: ["Fixed on settlement lines; only the actual amount can change."] for k in changed})
            if data.get("amount", 0) < 0:
                raise exceptions.ValidationError({"amount": ["Cannot be negative."]})
        elif "amount" in data and data["amount"] <= 0:
            raise exceptions.ValidationError({"amount": ["Must be greater than zero."]})
        serializer.save()

    def perform_destroy(self, line):
        self._check_editable()
        if self.get_report().is_settlement:
            raise exceptions.PermissionDenied("Settlement lines are fixed: enter 0 instead of removing a line.")
        line.receipt.delete(save=False)
        line.delete()

    @extend_schema(
        methods=["GET"], summary="Download the receipt",
        responses={(200, "application/octet-stream"): OpenApiTypes.BINARY})
    @extend_schema(methods=["POST"], summary="Upload or replace the receipt (multipart/form-data, field `file`)",
                   request={"multipart/form-data": s.ReceiptUploadSerializer}, responses=s.ExpenseLineSerializer)
    @extend_schema(methods=["DELETE"], summary="Remove the receipt", request=None, responses={204: None})
    @action(detail=True, methods=["get", "post", "delete"], parser_classes=[MultiPartParser, FormParser, JSONParser])
    def receipt(self, request, report_pk=None, pk=None):
        line = self.get_object()
        if request.method == "GET":
            if not line.receipt:
                raise Http404
            return FileResponse(line.receipt.open("rb"), filename=line.receipt_filename)
        self._check_editable()
        if request.method == "DELETE":
            line.receipt.delete(save=False)
            line.receipt = ""
            line.ns_receipt_file_id = ""
            line.save()
            return Response(status=status.HTTP_204_NO_CONTENT)
        ser = s.ReceiptUploadSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        if line.receipt:
            line.receipt.delete(save=False)
        line.receipt = ser.validated_data["file"]
        line.ns_receipt_file_id = ""
        line.save()
        return Response(self.get_serializer(line).data, status=status.HTTP_201_CREATED)


@extend_schema(tags=["delegations"], summary="Out of office: who may approve for you while you are away")
class DelegationViewSet(FeatureGate, IdempotencyMixin, mixins.ListModelMixin, mixins.CreateModelMixin,
                        mixins.DestroyModelMixin,
                        viewsets.GenericViewSet):
    feature = "approvals"
    serializer_class = s.DelegationSerializer
    pagination_class = None

    def get_queryset(self):
        from django.db.models import Q
        from django.utils import timezone

        from expenses.models import ApprovalDelegation
        if getattr(self, "swagger_fake_view", False):  # OpenAPI schema generation
            return ApprovalDelegation.objects.none()
        user = self.request.user
        qs = ApprovalDelegation.objects.filter(end_date__gte=timezone.localdate()).select_related(
            "delegator", "delegate")
        if self.action == "destroy":
            return qs.filter(delegator=user)  # only your own
        return qs.filter(Q(delegator=user) | Q(delegate=user))

    def perform_create(self, serializer):
        serializer.save(delegator=self.request.user)


# ---------------------------------------------------------------------------
# Integration (Finance)
# ---------------------------------------------------------------------------
@extend_schema(tags=["integration"], summary="NetSuite integration activity – Finance only")
class SyncLogViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    serializer_class = s.SyncLogSerializer
    permission_classes = [CanSync]
    queryset = SyncLog.objects.select_related("report")


@extend_schema_view(list=extend_schema(parameters=[
    OpenApiParameter("direction", str, enum=["outbound", "inbound"]),
    OpenApiParameter("report", int, description="Only calls about this expense report"),
    OpenApiParameter("record_id", str), OpenApiParameter("ns_record_id", str),
    OpenApiParameter("success", bool), OpenApiParameter("activity", str),
]))
@extend_schema(tags=["integration"], summary="Every call between the portal and NetSuite (payload, endpoint, "
                                             "record IDs) – Finance only")
class IntegrationLogViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = s.IntegrationLogSerializer
    permission_classes = [CanSync]

    def get_queryset(self):
        qs = IntegrationLog.objects.all()
        params = self.request.query_params
        for name in ("direction", "report", "record_id", "ns_record_id", "activity"):
            if params.get(name):
                qs = qs.filter(**{name: params[name]})
        if params.get("success") in ("true", "false"):
            qs = qs.filter(success=params["success"] == "true")
        return qs


@extend_schema(tags=["integration"], summary="Pull reference data from NetSuite now – Finance only",
               request=None, responses={200: OpenApiResponse(description="Counts per record type")})
class RefreshReferenceDataView(APIView):
    permission_classes = [CanSync]

    def post(self, request):
        try:
            return Response({"counts": pull_reference_data()})
        except NetSuiteError as exc:
            return Response({"detail": f"Refresh failed: {exc}"}, status=status.HTTP_502_BAD_GATEWAY)


@extend_schema_view(
    list=extend_schema(tags=["saved searches"], summary="Saved searches you may run"),
    retrieve=extend_schema(tags=["saved searches"], summary="One saved search"),
)
class SavedSearchViewSet(FeatureGate, viewsets.ReadOnlyModelViewSet):
    feature = "saved_searches"
    from expenses.models import SavedSearch

    queryset = SavedSearch.objects.all()      # for the schema; get_queryset limits it to what you may run
    serializer_class = s.SavedSearchSerializer
    pagination_class = None

    def get_queryset(self):
        from expenses import searches

        return searches.available(self.request.user)

    @extend_schema(tags=["saved searches"], summary="Run a saved search",
                   parameters=[OpenApiParameter("page", int, description="Page of 50 rows (plain searches)")],
                   responses=s.SearchResultSerializer)
    @action(detail=True, methods=["get"])
    def results(self, request, pk=None):
        import datetime
        from decimal import Decimal

        from expenses import searches

        search = self.get_object()
        result = searches.run(search, request.user, page=request.query_params.get("page") or 1)

        def plain(v):
            if isinstance(v, Decimal):
                return str(v)
            if isinstance(v, (datetime.date, datetime.datetime)):
                return v.isoformat()
            return v

        page = result.page
        return Response({
            "columns": [{"key": c.key, "label": c.label, "kind": c.kind, "summary": c.summary} for c in result.columns],
            "rows": [{"report_id": r["pk"], "values": [plain(v) for v in r["values"]]} for r in result.rows],
            "total": [plain(v) for v in result.total] if result.total else None,
            "count": result.count, "page": page.number if page else 1,
            "pages": page.paginator.num_pages if page else 1, "truncated": result.truncated,
        })



@extend_schema(tags=["reference data"], summary="Active mileage and per diem rates")
class AllowanceRateList(FeatureGate, ListAPIView):
    feature = "mileage_per_diem"
    serializer_class = s.AllowanceRateSerializer
    pagination_class = None

    def get_queryset(self):
        from expenses.models import AllowanceRate

        return AllowanceRate.objects.filter(is_active=True).select_related("currency")


@extend_schema(tags=["cards"])
class CardTransactionViewSet(FeatureGate, viewsets.GenericViewSet, mixins.ListModelMixin):
    """Corporate card charges of the user (and of people they enter for) not yet on a report."""

    feature = "corporate_cards"

    serializer_class = s.CardTransactionSerializer

    def get_queryset(self):
        from expenses import cards

        return cards.open_for(self.request.user)

    @extend_schema(summary="Add card transactions to a draft report (or a new one)",
                   request=s.AddCardTransactionsSerializer, responses={201: s.ExpenseReportSerializer})
    @action(detail=False, methods=["post"], url_path="add-to-report")
    def add_to_report(self, request):
        from django.core.exceptions import ValidationError as DjangoValidationError

        from expenses import cards
        from expenses.models import ExpenseCategory, ExpenseReport

        ser = s.AddCardTransactionsSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        chosen = list(self.get_queryset().filter(pk__in=data["transactions"]))
        if len(chosen) != len(set(data["transactions"])):
            raise exceptions.ValidationError({"transactions": "Some transactions are not yours or already used."})
        category = ExpenseCategory.objects.filter(pk=data["category"], is_active=True).first()
        if category is None:
            raise exceptions.ValidationError({"category": "Unknown category."})
        report = None
        if data.get("report"):
            report = services.visible_reports(request.user).filter(pk=data["report"]).first()
            if report is None:
                raise exceptions.ValidationError({"report": "Unknown report."})
        try:
            report = cards.add_to_report(request.user, chosen, category, report, data.get("purpose", ""))
        except DjangoValidationError as exc:
            raise exceptions.ValidationError({"transactions": exc.messages})
        report = ExpenseReport.objects.get(pk=report.pk)
        return Response(s.ExpenseReportSerializer(report, context={"request": request}).data, status=201)

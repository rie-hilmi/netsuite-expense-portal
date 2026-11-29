"""
Endpoint NetSuite calls to report payment status (Approved -> Paid, and back
when a payment is voided). Authenticated with a shared API key, not a user.
"""
import json
import time
import uuid

from django.conf import settings
from django.db import transaction
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import exceptions, status
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from expenses import services
from expenses.models import ExpenseReport, SyncLog
from netsuite.integration_log import activity, record_call

from . import serializers as s
from .views import run_service

KEYWORD = "Api-Key"


class NetSuiteService:
    """The caller identity for requests authenticated with the NetSuite API key."""

    is_authenticated = True
    is_anonymous = False
    pk = id = None
    username = "netsuite"

    def __str__(self):
        return "NetSuite"


class NetSuiteApiKeyAuthentication(BaseAuthentication):
    """
    `Authorization: Api-Key <key>`. Each account has its own key (Setup → NetSuite
    connection); the key identifies the account, which is then activated for the call.
    Only a hash of each key is stored.
    """

    def authenticate(self, request):
        auth = get_authorization_header(request).split()
        if not auth or auth[0].decode().lower() != KEYWORD.lower():
            return None
        if len(auth) != 2:
            raise exceptions.AuthenticationFailed("Invalid Api-Key header.")
        from tenants.context import activate
        from tenants.models import NetSuiteConnection

        try:
            token = auth[1].decode()
        except UnicodeDecodeError:
            raise exceptions.AuthenticationFailed("Invalid API key.")
        connection = NetSuiteConnection.for_inbound_token(token)   # looked up by hash (no timing leak on the key)
        if connection is None:
            raise exceptions.AuthenticationFailed("Invalid API key.")
        from tenants.context import activate_time_zone

        activate(connection.tenant)   # reset by TenantMiddleware at the end of the request
        activate_time_zone(connection.tenant)
        return NetSuiteService(), None

    def authenticate_header(self, request):
        return KEYWORD


class NetSuiteApiKeyScheme(OpenApiAuthenticationExtension):
    target_class = "api.netsuite_inbound.NetSuiteApiKeyAuthentication"
    name = "NetSuiteApiKey"

    def get_security_definition(self, auto_schema):
        return {"type": "apiKey", "in": "header", "name": "Authorization",
                "description": "Api-Key <the account's inbound key, from Setup → NetSuite connection>"}


class IsNetSuite(BasePermission):
    def has_permission(self, request, view):
        return isinstance(request.user, NetSuiteService)


def find_report(ns_internal_id: str, external_id: str):
    if ns_internal_id:
        report = ExpenseReport.objects.filter(ns_internal_id=ns_internal_id).first()
        if report:
            return report
    from tenants.context import require_tenant
    from tenants.netsuite import ns_config

    prefix = ns_config()["EXTERNAL_ID_PREFIX"]
    history = ExpenseReport.history.filter(tenant=require_tenant())   # history is not scoped automatically
    if external_id and external_id.startswith(prefix):
        try:
            ext = uuid.UUID(external_id[len(prefix):])
        except ValueError:
            return None
        report = ExpenseReport.objects.filter(external_id=ext).first()
        if report is None:  # the external ID may have been rotated after an earlier deletion
            past = history.filter(external_id=ext).order_by("-history_date").first()
            report = ExpenseReport.objects.filter(pk=past.id).first() if past else None
        return report
    if ns_internal_id:  # matched a NetSuite record that is no longer linked (e.g. already deleted)
        past = history.filter(ns_internal_id=ns_internal_id).order_by("-history_date").first()
        return ExpenseReport.objects.filter(pk=past.id).first() if past else None
    return None


class NetSuiteInboundView(APIView):
    """Base for endpoints NetSuite calls: API-key auth, throttling, and an IntegrationLog row per call."""

    authentication_classes = [NetSuiteApiKeyAuthentication]
    permission_classes = [IsNetSuite]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "netsuite"
    log_activity = "Call from NetSuite"

    def initial(self, request, *args, **kwargs):
        self._started = time.monotonic()
        self._report = None
        super().initial(request, *args, **kwargs)

    def finalize_response(self, request, response, *args, **kwargs):
        """Log every inbound call, including rejected ones (bad key, bad payload, conflicts)."""
        response = super().finalize_response(request, response, *args, **kwargs)
        try:
            payload = request.data if isinstance(request.data, (dict, list)) else None
        except Exception:  # unparsable body
            payload = None
        ns_id = str(payload.get("ns_internal_id") or "") if isinstance(payload, dict) else ""
        with activity(self.log_activity, record_type="expense report",
                      record_id=self._report.pk if getattr(self, "_report", None) else "",
                      ns_record_id=ns_id, report=getattr(self, "_report", None)):
            record_call(
                direction="inbound", method=request.method, endpoint=request.build_absolute_uri(),
                payload=payload, response_status=response.status_code,
                response_body=json.dumps(response.data, default=str) if getattr(response, "data", None) is not None else "",
                success=response.status_code < 300,
                error="" if response.status_code < 300 else str(getattr(response, "data", ""))[:2000],
                duration_ms=int((time.monotonic() - getattr(self, "_started", time.monotonic())) * 1000),
            )
        return response


@extend_schema(
    tags=["netsuite (inbound)"],
    summary="NetSuite reports an expense report's payment status",
    description="Called by NetSuite (User Event script on Bill Payment) when an expense report created by "
                "the portal is paid, or when that payment is voided/deleted. Idempotent: sending the same "
                "update again returns `changed: false`. Authenticate with `Authorization: Api-Key <token>`.",
    request=s.NetSuiteStatusUpdateSerializer,
    responses={
        200: s.NetSuiteStatusResultSerializer,
        400: OpenApiResponse(description="Invalid payload"),
        401: OpenApiResponse(description="Missing or wrong API key"),
        404: OpenApiResponse(description="No portal report for that NetSuite record"),
        409: OpenApiResponse(description="Report is not Approved/Paid in the portal"),
    },
)
class ExpenseReportStatusFromNetSuite(NetSuiteInboundView):
    log_activity = "Payment status from NetSuite"

    def post(self, request):
        ser = s.NetSuiteStatusUpdateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        with transaction.atomic():
            report = find_report(data.get("ns_internal_id") or "", data.get("external_id") or "")
            if report is None:
                raise exceptions.NotFound("No portal expense report matches that NetSuite record.")
            report = ExpenseReport.objects.select_for_update().get(pk=report.pk)
            self._report = report
            try:
                changed = run_service(
                    lambda: services.apply_netsuite_status(
                        report, data["status"], paid_date=data.get("paid_date"),
                        payment_reference=data.get("payment_reference") or "", ns_status=data.get("ns_status") or ""))
            except exceptions.ValidationError as exc:
                SyncLog.objects.create(kind=SyncLog.Kind.STATUS_FROM_NETSUITE, report=report, success=False,
                                       message=f"Rejected: {exc.detail}", request_payload=request.data)
                return Response(exc.detail, status=status.HTTP_409_CONFLICT)
            if changed:
                msg = (f"NetSuite: paid on {report.paid_date} ({report.payment_reference or 'no ref'})"
                       if report.status == ExpenseReport.Status.PAID else "NetSuite: payment reversed, back to Approved")
                SyncLog.objects.create(kind=SyncLog.Kind.STATUS_FROM_NETSUITE, report=report, success=True,
                                       message=msg, request_payload=request.data)
        return Response({"id": report.pk, "reference": report.reference, "status": report.status,
                         "changed": changed})


@extend_schema(
    tags=["netsuite (inbound)"],
    summary="NetSuite reports that an expense report transaction was deleted",
    description="Called by NetSuite (User Event script on Expense Report, on delete) for transactions created "
                "by the portal. The portal clears the NetSuite internal ID, does not re-send the report, and asks "
                "the approver to reject it; after correction and approval a new transaction is created. "
                "Idempotent. Authenticate with `Authorization: Api-Key <token>`.",
    request=s.NetSuiteDeletionSerializer,
    responses={
        200: s.NetSuiteStatusResultSerializer,
        401: OpenApiResponse(description="Missing or wrong API key"),
        404: OpenApiResponse(description="No portal report for that NetSuite record"),
        409: OpenApiResponse(description="Report is Paid, or linked to a different NetSuite record"),
    },
)
class ExpenseReportDeletedInNetSuite(NetSuiteInboundView):
    log_activity = "Transaction deleted in NetSuite"

    def post(self, request):
        ser = s.NetSuiteDeletionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        with transaction.atomic():
            report = find_report(data.get("ns_internal_id") or "", data.get("external_id") or "")
            if report is None:
                raise exceptions.NotFound("No portal expense report matches that NetSuite record.")
            report = ExpenseReport.objects.select_for_update().get(pk=report.pk)
            self._report = report
            try:
                changed = run_service(lambda: services.mark_deleted_in_netsuite(
                    report, ns_internal_id=data.get("ns_internal_id") or "", deleted_by=data.get("deleted_by") or ""))
            except exceptions.ValidationError as exc:
                return Response(exc.detail, status=status.HTTP_409_CONFLICT)
            if changed:
                SyncLog.objects.create(kind=SyncLog.Kind.STATUS_FROM_NETSUITE, report=report, success=True,
                                       message=f"NetSuite: transaction deleted by {report.ns_deleted_by or 'unknown'}",
                                       request_payload=request.data)
        return Response({"id": report.pk, "reference": report.reference, "status": report.status,
                         "changed": changed})

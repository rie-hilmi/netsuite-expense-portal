"""
Endpoint NetSuite calls to report payment status (Approved -> Paid, and back
when a payment is voided). Authenticated with a shared API key, not a user.
"""
import hmac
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
    """`Authorization: Api-Key <NETSUITE_INBOUND_TOKEN>`, compared in constant time."""

    def authenticate(self, request):
        auth = get_authorization_header(request).split()
        if not auth or auth[0].decode().lower() != KEYWORD.lower():
            return None
        if len(auth) != 2:
            raise exceptions.AuthenticationFailed("Invalid Api-Key header.")
        expected = settings.NETSUITE.get("INBOUND_TOKEN", "")
        if not expected:
            raise exceptions.AuthenticationFailed("Inbound NetSuite integration is not configured.")
        if not hmac.compare_digest(auth[1], expected.encode()):
            raise exceptions.AuthenticationFailed("Invalid API key.")
        return NetSuiteService(), None

    def authenticate_header(self, request):
        return KEYWORD


class NetSuiteApiKeyScheme(OpenApiAuthenticationExtension):
    target_class = "api.netsuite_inbound.NetSuiteApiKeyAuthentication"
    name = "NetSuiteApiKey"

    def get_security_definition(self, auto_schema):
        return {"type": "apiKey", "in": "header", "name": "Authorization",
                "description": "Api-Key <NETSUITE_INBOUND_TOKEN>"}


class IsNetSuite(BasePermission):
    def has_permission(self, request, view):
        return isinstance(request.user, NetSuiteService)


def find_report(ns_internal_id: str, external_id: str):
    if ns_internal_id:
        report = ExpenseReport.objects.filter(ns_internal_id=ns_internal_id).first()
        if report:
            return report
    prefix = settings.NETSUITE["EXTERNAL_ID_PREFIX"]
    if external_id and external_id.startswith(prefix):
        try:
            return ExpenseReport.objects.filter(external_id=uuid.UUID(external_id[len(prefix):])).first()
        except ValueError:
            return None
    return None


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
class ExpenseReportStatusFromNetSuite(APIView):
    authentication_classes = [NetSuiteApiKeyAuthentication]
    permission_classes = [IsNetSuite]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "netsuite"

    def post(self, request):
        ser = s.NetSuiteStatusUpdateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        with transaction.atomic():
            report = find_report(data.get("ns_internal_id") or "", data.get("external_id") or "")
            if report is None:
                raise exceptions.NotFound("No portal expense report matches that NetSuite record.")
            report = ExpenseReport.objects.select_for_update().get(pk=report.pk)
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

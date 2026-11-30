from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient

from expenses.models import Currency, Employee, ExpenseCategory, ExpenseLine, ExpenseReport
from netsuite import client as ns_client
from netsuite.client import MockNetSuiteClient
from netsuite.sync import pull_reference_data
from expenses.models import ApprovalGroup  # noqa: E402
from tenants.testing import TenantTestCase, grant_permissions, restrict  # noqa: F401

User = get_user_model()
API = "/api/v1"


@__import__("django.test").test.override_settings(EXPENSE_MAX_AGE_DAYS=0)  # fixed dates in payloads
class APIBase(TenantTestCase):
    """Hierarchy: alex (manager) <- sam (2 subsidiaries) <- rina (staff); eve is outside."""

    def setUp(self):
        cache.clear()  # reset throttling counters
        ns_client.reset_clients()
        self.alex = User.objects.create_user("alex", "manager@example.com", "pw")
        self.sam = User.objects.create_user("sam", "employee@example.com", "pw")
        self.rina = User.objects.create_user("rina", "staff@example.com", "pw")
        self.eve = User.objects.create_user("eve", "eve@example.com", "pw")
        pull_reference_data(client=MockNetSuiteClient())
        self.sam_parent = Employee.objects.get(user=self.sam, subsidiary__ns_id="1")
        self.sam_id = Employee.objects.get(user=self.sam, subsidiary__ns_id="2")
        self.rina_emp = Employee.objects.get(user=self.rina)
        self.usd = Currency.objects.get(symbol="USD")
        self.meals = ExpenseCategory.objects.get(name="Meals")
        self.meals.requires_receipt = False
        self.meals.save()
        self.lodging = ExpenseCategory.objects.get(name="Lodging")  # requires a receipt

    def client_for(self, user):
        c = APIClient()
        c.force_authenticate(user)
        return c

    def report_payload(self, **extra):
        return {
            "employee": self.sam_parent.pk, "tran_date": "2026-11-20", "purpose": "Client visit",
            "lines": [
                {"expense_date": "2026-11-19", "category": self.meals.pk, "currency": self.usd.pk,
                 "amount": "100.00", "memo": "Dinner"},
                {"expense_date": "2026-11-19", "category": self.meals.pk,
                 "currency": Currency.objects.get(symbol="EUR").pk, "amount": "50", "exchange_rate": "1.1"},
            ],
            **extra,
        }

    def create_report(self, user=None, **extra):
        resp = self.client_for(user or self.sam).post(f"{API}/reports/", self.report_payload(**extra), format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        return resp.data


class AuthTests(APIBase):
    def test_jwt_login_refresh_logout(self):
        c = APIClient()
        self.assertEqual(c.get(f"{API}/me/").status_code, 401)
        self.assertEqual(c.post(f"{API}/auth/token/", {"username": "sam", "password": "bad"}).status_code, 401)
        tokens = c.post(f"{API}/auth/token/", {"username": "sam", "password": "pw"}).data
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
        me = c.get(f"{API}/me/").data
        self.assertEqual(me["email"], "employee@example.com")
        self.assertEqual({e["subsidiary"]["name"] for e in me["employees"]}, {"Parent Company", "Indonesia Operations"})
        self.assertTrue(me["has_team"])

        refreshed = c.post(f"{API}/auth/token/refresh/", {"refresh": tokens["refresh"]}).data
        self.assertIn("access", refreshed)
        # old refresh token is rotated out
        self.assertEqual(c.post(f"{API}/auth/token/refresh/", {"refresh": tokens["refresh"]}).status_code, 401)

        self.assertEqual(c.post(f"{API}/auth/logout/", {"refresh": refreshed["refresh"]}).status_code, 205)
        self.assertEqual(c.post(f"{API}/auth/token/refresh/", {"refresh": refreshed["refresh"]}).status_code, 401)

    def test_login_is_throttled(self):
        c = APIClient()
        codes = [c.post(f"{API}/auth/token/", {"username": "sam", "password": "bad"}).status_code for _ in range(11)]
        self.assertEqual(codes[-1], 429)

    def test_reference_data(self):
        c = self.client_for(self.sam)
        self.assertIn("Meals", [x["name"] for x in c.get(f"{API}/expense-categories/").data])
        self.assertIn("USD", [x["symbol"] for x in c.get(f"{API}/currencies/").data])


class ReportWorkflowTests(APIBase):
    def test_create_with_lines_segments_follow_employee(self):
        data = self.create_report(department=999, subsidiary=999)
        report = ExpenseReport.objects.get(pk=data["id"])
        self.assertEqual(report.status, "draft")
        self.assertEqual(report.department, self.sam_parent.department)
        self.assertEqual(data["subsidiary"]["name"], "Parent Company")
        self.assertEqual(data["total"], "155.00")
        self.assertEqual(len(data["lines"]), 2)
        self.assertTrue(data["permissions"]["can_edit"])

    def test_employee_required_when_user_has_several_and_must_be_own(self):
        c = self.client_for(self.sam)
        payload = self.report_payload()
        del payload["employee"]
        self.assertIn("employee", c.post(f"{API}/reports/", payload, format="json").data)
        payload["employee"] = self.rina_emp.pk  # someone else's record
        self.assertIn("employee", c.post(f"{API}/reports/", payload, format="json").data)
        # single-record users don't need to pass it
        rina_payload = self.report_payload()
        del rina_payload["employee"]
        resp = self.client_for(self.rina).post(f"{API}/reports/", rina_payload, format="json")
        self.assertEqual(resp.data["employee"], self.rina_emp.pk)

    def test_update_replaces_lines(self):
        data = self.create_report()
        keep, drop = data["lines"]
        c = self.client_for(self.sam)
        resp = c.patch(f"{API}/reports/{data['id']}/", {"purpose": "Updated", "lines": [
            {**keep, "amount": "120.00"},
            {"expense_date": "2026-11-21", "category": self.meals.pk, "currency": self.usd.pk, "amount": "5"},
        ]}, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["purpose"], "Updated")
        self.assertEqual(sorted(line["amount"] for line in resp.data["lines"]), ["120.00", "5.00"])
        self.assertFalse(ExpenseLine.objects.filter(pk=drop["id"]).exists())
        # line ids of another report are rejected
        other = self.create_report()
        resp = c.patch(f"{API}/reports/{data['id']}/", {"lines": [other["lines"][0]]}, format="json")
        self.assertEqual(resp.status_code, 400)

    def test_receipt_upload_download_and_submit_rule(self):
        data = self.create_report()
        c = self.client_for(self.sam)
        line_id = data["lines"][0]["id"]
        c.patch(f"{API}/reports/{data['id']}/lines/{line_id}/", {"category": self.lodging.pk}, format="json")
        resp = c.post(f"{API}/reports/{data['id']}/submit/")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("receipt is required", str(resp.data))

        url = f"{API}/reports/{data['id']}/lines/{line_id}/receipt/"
        self.assertEqual(c.post(url, {"file": SimpleUploadedFile("x.exe", b"MZ")}, format="multipart").status_code, 400)
        resp = c.post(url, {"file": SimpleUploadedFile("hotel.pdf", b"%PDF-1.4")}, format="multipart")
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["receipt"]["filename"], "hotel.pdf")
        download = c.get(url)
        self.assertEqual(download.status_code, 200)
        self.assertEqual(b"".join(download.streaming_content), b"%PDF-1.4")
        self.assertEqual(c.post(f"{API}/reports/{data['id']}/submit/").data["status"], "pending_approval")
        ExpenseLine.objects.get(pk=line_id).receipt.delete()

    def test_full_flow_submit_approve_posts_to_netsuite(self):
        data = self.create_report()
        sam, alex = self.client_for(self.sam), self.client_for(self.alex)
        self.assertEqual(sam.post(f"{API}/reports/{data['id']}/submit/").data["status"], "pending_approval")
        # submitted reports are locked for the author
        self.assertEqual(sam.patch(f"{API}/reports/{data['id']}/", {"purpose": "x"}, format="json").status_code, 403)
        self.assertEqual(sam.post(f"{API}/reports/{data['id']}/approve/").status_code, 403)  # not self
        queue = alex.get(f"{API}/reports/", {"scope": "approvals"}).data
        self.assertEqual([r["id"] for r in queue["results"]], [data["id"]])
        self.assertTrue(queue["results"][0]["permissions"]["can_approve"])
        resp = alex.post(f"{API}/reports/{data['id']}/approve/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["status"], "approved")
        self.assertEqual(resp.data["sync_status"], "sent")
        self.assertTrue(resp.data["ns_tran_id"])

    def test_reject_needs_reason_then_resubmit(self):
        data = self.create_report()
        sam, alex = self.client_for(self.sam), self.client_for(self.alex)
        sam.post(f"{API}/reports/{data['id']}/submit/")
        self.assertEqual(alex.post(f"{API}/reports/{data['id']}/reject/", {}).status_code, 400)
        resp = alex.post(f"{API}/reports/{data['id']}/reject/", {"reason": "Missing attendees"})
        self.assertEqual(resp.data["status"], "draft")
        self.assertTrue(resp.data["is_returned"])
        self.assertEqual(resp.data["rejection_reason"], "Missing attendees")
        self.assertTrue(sam.get(f"{API}/reports/{data['id']}/").data["permissions"]["can_edit"])
        self.assertEqual(sam.post(f"{API}/reports/{data['id']}/submit/").data["status"], "pending_approval")

    def test_delete_only_drafts(self):
        data = self.create_report()
        c = self.client_for(self.sam)
        c.post(f"{API}/reports/{data['id']}/submit/")
        self.assertEqual(c.delete(f"{API}/reports/{data['id']}/").status_code, 403)
        draft = self.create_report()
        self.assertEqual(c.delete(f"{API}/reports/{draft['id']}/").status_code, 204)


class VisibilityTests(APIBase):
    def submitted(self, user, employee):
        payload = self.report_payload(employee=employee.pk)
        data = self.client_for(user).post(f"{API}/reports/", payload, format="json").data
        self.client_for(user).post(f"{API}/reports/{data['id']}/submit/")
        return data["id"]

    def test_hierarchy_scopes(self):
        rina_report = self.submitted(self.rina, self.rina_emp)
        sam_draft = self.create_report()["id"]
        alex = self.client_for(self.alex)
        team = [r["id"] for r in alex.get(f"{API}/reports/", {"scope": "team"}).data["results"]]
        self.assertIn(rina_report, team)          # two levels down
        self.assertNotIn(sam_draft, team)          # drafts stay private
        self.assertEqual(alex.get(f"{API}/reports/{rina_report}/").status_code, 200)
        self.assertFalse(alex.get(f"{API}/reports/{rina_report}/").data["permissions"]["can_approve"])
        self.assertEqual(alex.post(f"{API}/reports/{rina_report}/approve/").status_code, 403)

        for user in (self.eve,):
            c = self.client_for(user)
            self.assertEqual(c.get(f"{API}/reports/{rina_report}/").status_code, 404)
            self.assertEqual(c.post(f"{API}/reports/{rina_report}/approve/").status_code, 404)
            self.assertEqual(c.get(f"{API}/reports/{rina_report}/lines/").status_code, 404)
            self.assertEqual(c.get(f"{API}/reports/", {"scope": "team"}).data["count"], 0)
        # nobody sees upwards
        self.assertEqual(self.client_for(self.rina).get(f"{API}/reports/{sam_draft}/").status_code, 404)

    def test_mine_scope_filters_by_subsidiary(self):
        parent = self.create_report()["id"]
        indo = self.create_report(employee=self.sam_id.pk)["id"]
        c = self.client_for(self.sam)
        self.assertEqual({r["id"] for r in c.get(f"{API}/reports/").data["results"]}, {parent, indo})
        only = c.get(f"{API}/reports/", {"employee": self.sam_id.pk}).data["results"]
        self.assertEqual([r["id"] for r in only], [indo])
        self.assertEqual(only[0]["currency"]["symbol"], "IDR")

    def test_supervisor_cannot_edit_team_report_lines(self):
        rina_report = self.submitted(self.rina, self.rina_emp)
        sam = self.client_for(self.sam)
        line = sam.get(f"{API}/reports/{rina_report}/lines/").data[0]
        self.assertEqual(sam.patch(f"{API}/reports/{rina_report}/lines/{line['id']}/", {"memo": "x"},
                                   format="json").status_code, 403)

    def test_finance_endpoints(self):
        c = self.client_for(self.eve)
        self.assertEqual(c.get(f"{API}/integration/sync-logs/").status_code, 403)
        grant_permissions(self.eve, Permission.objects.get(codename="sync_expensereport"))
        restrict(self.eve, "none")   # Finance role: sees every report
        c = self.client_for(User.objects.get(pk=self.eve.pk))
        self.assertEqual(c.get(f"{API}/integration/sync-logs/").status_code, 200)
        self.assertIn("employees", c.post(f"{API}/integration/refresh-reference-data/").data["counts"])
        report = self.submitted(self.sam, self.sam_parent)
        self.assertEqual(c.post(f"{API}/reports/{report}/sync/").status_code, 400)  # not approved yet
        ExpenseReport.objects.filter(pk=report).update(status="approved")
        self.assertEqual(c.post(f"{API}/reports/{report}/sync/").data["sync_status"], "sent")


class DocsTests(TenantTestCase):
    def test_schema_and_docs_available(self):
        c = APIClient()
        self.assertEqual(c.get(f"{API}/schema/").status_code, 200)
        self.assertEqual(c.get(f"{API}/docs/").status_code, 200)


from django.test import override_settings  # noqa: E402

TOKEN = "test-inbound-token-0123456789"


class NetSuiteInboundTests(APIBase):
    netsuite = {"inbound_token": TOKEN}

    URL = f"{API}/netsuite/expense-report-status/"

    def approved_report(self):
        data = self.create_report()
        self.client_for(self.sam).post(f"{API}/reports/{data['id']}/submit/")
        self.client_for(self.alex).post(f"{API}/reports/{data['id']}/approve/")  # posts to mock NetSuite
        return ExpenseReport.objects.get(pk=data["id"])

    def ns(self, token=TOKEN):
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Api-Key {token}")
        return c

    def test_authentication(self):
        report = self.approved_report()
        body = {"ns_internal_id": report.ns_internal_id, "status": "paid", "paid_date": "2026-12-01"}
        self.assertEqual(APIClient().post(self.URL, body, format="json").status_code, 401)
        self.assertEqual(self.ns("wrong").post(self.URL, body, format="json").status_code, 401)
        # a logged-in portal user (even Finance) cannot call it
        self.assertEqual(self.client_for(self.alex).post(self.URL, body, format="json").status_code, 403)
        # the API key does not open any other endpoint
        self.assertEqual(self.ns().get(f"{API}/reports/").status_code, 401)
        self.set_netsuite(inbound_token="")          # no key configured: everything refused
        self.assertEqual(self.ns().post(self.URL, body, format="json").status_code, 401)

    def test_paid_then_reversed_idempotent(self):
        report = self.approved_report()
        body = {"ns_internal_id": report.ns_internal_id, "external_id": report.netsuite_external_id,
                "status": "paid", "paid_date": "2026-12-01", "payment_reference": "BILLPMT-42",
                "ns_status": "Paid In Full"}
        resp = self.ns().post(self.URL, body, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual((resp.data["status"], resp.data["changed"]), ("paid", True))
        report.refresh_from_db()
        self.assertEqual((report.status, str(report.paid_date), report.payment_reference, report.ns_status),
                         ("paid", "2026-12-01", "BILLPMT-42", "Paid In Full"))
        # same message again: no change, no duplicate log
        self.assertFalse(self.ns().post(self.URL, body, format="json").data["changed"])
        self.assertEqual(report.sync_logs.filter(kind="status_update").count(), 1)
        # employee sees it through the API
        detail = self.client_for(self.sam).get(f"{API}/reports/{report.pk}/").data
        self.assertEqual((detail["status"], detail["status_display"], detail["payment_reference"]),
                         ("paid", "Paid", "BILLPMT-42"))
        # payment voided in NetSuite -> back to Approved
        resp = self.ns().post(self.URL, {"ns_internal_id": None, "external_id": report.netsuite_external_id,
                                         "status": "approved",
                                         "ns_status": "Approved by Accounting"}, format="json")
        self.assertEqual(resp.data["status"], "approved")
        report.refresh_from_db()
        self.assertIsNone(report.paid_date)
        self.assertEqual(report.payment_reference, "")

    def test_validation_and_conflicts(self):
        report = self.approved_report()
        c = self.ns()
        self.assertEqual(c.post(self.URL, {"status": "paid", "paid_date": "2026-12-01"}, format="json").status_code, 400)
        self.assertEqual(c.post(self.URL, {"ns_internal_id": report.ns_internal_id, "status": "paid"},
                                format="json").status_code, 400)  # paid_date missing
        self.assertEqual(c.post(self.URL, {"ns_internal_id": report.ns_internal_id, "status": "draft"},
                                format="json").status_code, 400)  # NetSuite may only set paid/approved
        self.assertEqual(c.post(self.URL, {"ns_internal_id": "999999", "status": "approved"},
                                format="json").status_code, 404)
        self.assertEqual(c.post(self.URL, {"external_id": "EXPPORTAL-not-a-uuid", "status": "approved"},
                                format="json").status_code, 404)
        pending = self.create_report()
        self.client_for(self.sam).post(f"{API}/reports/{pending['id']}/submit/")
        pending = ExpenseReport.objects.get(pk=pending["id"])
        resp = c.post(self.URL, {"external_id": pending.netsuite_external_id, "status": "paid",
                                 "paid_date": "2026-12-01"}, format="json")
        self.assertEqual(resp.status_code, 409)
        pending.refresh_from_db()
        self.assertEqual(pending.status, "pending_approval")

    def test_paid_report_is_locked(self):
        report = self.approved_report()
        self.ns().post(self.URL, {"ns_internal_id": report.ns_internal_id, "status": "paid",
                                  "paid_date": "2026-12-01"}, format="json")
        sam = self.client_for(self.sam)
        perms = sam.get(f"{API}/reports/{report.pk}/").data["permissions"]
        self.assertFalse(any(perms.values()))
        self.assertEqual(sam.patch(f"{API}/reports/{report.pk}/", {"purpose": "x"}, format="json").status_code, 403)
        finance = User.objects.create_user("fin", "fin@example.com", "pw")
        grant_permissions(finance, Permission.objects.get(codename="sync_expensereport"))
        restrict(finance, "none")   # Finance role: sees every report
        resp = self.client_for(User.objects.get(pk=finance.pk)).post(f"{API}/reports/{report.pk}/sync/")
        self.assertEqual(resp.status_code, 400)  # paid reports are not re-sent


from expenses.models import IntegrationLog  # noqa: E402


class IntegrationLogTests(APIBase):
    netsuite = {"inbound_token": TOKEN, "receipt_restlet_script_id": "10", "receipt_restlet_deploy_id": "1"}
    URL = NetSuiteInboundTests.URL
    approved_report = NetSuiteInboundTests.approved_report

    def test_push_logs_every_call_with_endpoint_payload_and_ids(self):
        IntegrationLog.objects.all().delete()
        data = self.create_report()
        line_id = data["lines"][0]["id"]
        self.client_for(self.sam).post(f"{API}/reports/{data['id']}/lines/{line_id}/receipt/",
                                       {"file": SimpleUploadedFile("taxi.pdf", b"%PDF-1.4 receipt")}, format="multipart")
        self.client_for(self.sam).post(f"{API}/reports/{data['id']}/submit/")
        self.client_for(self.alex).post(f"{API}/reports/{data['id']}/approve/")
        report = ExpenseReport.objects.get(pk=data["id"])
        logs = list(IntegrationLog.objects.filter(report=report).order_by("id"))
        self.assertEqual([l.activity for l in logs],
                         ["Push expense report", "Read expense report number", "Upload receipt"])
        push, read, upload = logs
        self.assertTrue(all(l.direction == "outbound" and l.success and l.created_at for l in logs))
        self.assertEqual((push.method, push.record_type, push.record_id, push.ns_record_id),
                         ("PUT", "expense report", str(report.pk), report.ns_internal_id))
        self.assertIn(f"/record/v1/expenseReport/eid:{report.netsuite_external_id}", push.endpoint)
        self.assertEqual(push.request_payload["entity"], {"id": self.sam_parent.ns_id})
        self.assertEqual(read.method, "GET")
        # receipt content is never stored, only its size
        self.assertEqual(upload.record_type, "expense line")
        self.assertEqual(upload.record_id, str(line_id))
        self.assertRegex(upload.request_payload["contents"], r"^<\d+ characters omitted>$")
        ExpenseLine.objects.get(pk=line_id).receipt.delete()

    def test_failed_call_is_logged(self):
        from unittest import mock
        from netsuite.exceptions import NetSuiteError
        from netsuite.sync import pull_reference_data as pull
        client = MockNetSuiteClient()
        IntegrationLog.objects.all().delete()
        real = client.suiteql

        def flaky(query):
            if "FROM employee" in query:
                from netsuite.integration_log import record_call
                record_call(direction="outbound", method="POST", endpoint="mock://suiteql", payload={"q": query},
                            response_status=500, response_body="boom", error="HTTP 500")
                raise NetSuiteError("HTTP 500")
            return real(query)
        with mock.patch.object(client, "suiteql", side_effect=flaky):
            with self.assertRaises(NetSuiteError):
                pull(client=client)
        failed = IntegrationLog.objects.get(success=False)
        self.assertEqual(failed.activity, "Pull reference data: employees")
        self.assertEqual(failed.response_status, 500)
        # the successful calls before it are kept too (network calls run outside the DB transaction)
        self.assertEqual(IntegrationLog.objects.filter(success=True, activity__startswith="Pull").count(), 6)

    def test_inbound_calls_are_logged_including_rejections(self):
        report = self.approved_report()
        IntegrationLog.objects.all().delete()
        body = {"ns_internal_id": report.ns_internal_id, "status": "paid", "paid_date": "2026-12-01",
                "payment_reference": "BILLPMT-1"}
        bad = APIClient()
        bad.credentials(HTTP_AUTHORIZATION="Api-Key wrong")
        bad.post(self.URL, body, format="json")
        good = APIClient()
        good.credentials(HTTP_AUTHORIZATION=f"Api-Key {TOKEN}")
        good.post(self.URL, body, format="json")
        # payment deleted in NetSuite -> back to Approved
        good.post(self.URL, {"ns_internal_id": report.ns_internal_id, "status": "approved",
                             "ns_status": "Approved by Accounting"}, format="json")
        # a call with a wrong key cannot be tied to a account: logged without one (platform view only)
        logs = list(IntegrationLog.all_tenants.filter(direction="inbound").order_by("id"))
        self.assertEqual([(l.response_status, l.success) for l in logs], [(401, False), (200, True), (200, True)])
        self.assertEqual([l.tenant_id for l in logs], [None, self.tenant.pk, self.tenant.pk])
        self.assertEqual(IntegrationLog.objects.filter(direction="inbound").count(), 2)
        self.assertTrue(all(l.activity == "Payment status from NetSuite" and l.method == "POST" for l in logs))
        self.assertTrue(logs[1].endpoint.endswith("/api/v1/netsuite/expense-report-status/"))
        self.assertEqual((logs[1].record_id, logs[1].ns_record_id), (str(report.pk), report.ns_internal_id))
        self.assertEqual(logs[1].request_payload["payment_reference"], "BILLPMT-1")
        self.assertEqual(logs[1].report_id, report.pk)
        self.assertIn('"changed": true', logs[1].response_body)
        report.refresh_from_db()
        self.assertEqual((report.status, report.paid_date, report.payment_reference), ("approved", None, ""))

    def test_log_api_is_finance_only(self):
        self.approved_report()
        self.assertEqual(self.client_for(self.alex).get(f"{API}/integration/logs/").status_code, 403)
        fin = User.objects.create_user("fin2", "fin2@example.com", "pw")
        grant_permissions(fin, Permission.objects.get(codename="sync_expensereport"))
        restrict(fin, "none")   # Finance role: sees every report
        c = self.client_for(User.objects.get(pk=fin.pk))
        data = c.get(f"{API}/integration/logs/", {"direction": "outbound", "activity": "Push expense report"}).data
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["record_type"], "expense report")

    def test_purge_command(self):
        from datetime import timedelta
        from django.core.management import call_command
        from django.utils import timezone
        self.approved_report()
        IntegrationLog.objects.filter(activity="Push expense report").update(
            created_at=timezone.now() - timedelta(days=400))
        call_command("purge_integration_logs", "--days", "180", stdout=open("/dev/null", "w"))
        self.assertFalse(IntegrationLog.objects.filter(activity="Push expense report").exists())
        self.assertTrue(IntegrationLog.objects.exists())


class DelegationAPITests(APIBase):
    def test_delegations_and_pending_with(self):
        from datetime import date, timedelta
        alex = self.client_for(self.alex)
        today = date.today()
        resp = alex.post(f"{API}/delegations/", {"delegate": self.sam.pk, "start_date": str(today),
                                                 "end_date": str(today + timedelta(days=3))}, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["delegator"], "alex")
        self.assertTrue(resp.data["is_active"])
        self.assertEqual(alex.post(f"{API}/delegations/", {"delegate": self.alex.pk, "start_date": str(today),
                                                           "end_date": str(today)}, format="json").status_code, 400)
        self.assertEqual(len(self.client_for(self.sam).get(f"{API}/delegations/").data), 1)  # sam sees it too
        self.assertEqual(self.client_for(self.sam).delete(f"{API}/delegations/{resp.data['id']}/").status_code, 404)
        # Rina's report waits for Sam; Sam's own report waits for Alex (and Sam can't approve his own)
        data = self.create_report()
        self.client_for(self.sam).post(f"{API}/reports/{data['id']}/submit/")
        detail = self.client_for(self.sam).get(f"{API}/reports/{data['id']}/").data
        self.assertEqual(detail["pending_with"], ["Alex Manager"])
        self.assertEqual(detail["my_approval_role"], "")
        self.assertEqual(alex.get(f"{API}/reports/{data['id']}/").data["my_approval_role"], "Direct supervisor")
        self.assertEqual(alex.delete(f"{API}/delegations/{resp.data['id']}/").status_code, 204)


class ExchangeRateTests(APIBase):
    """Mock NetSuite rates into USD: EUR 1.08 from 2026-01-01, 1.095 from 2026-11-01. Into IDR: USD 15820."""

    def eur(self):
        return Currency.objects.get(symbol="EUR")

    def test_lookup_rules(self):
        from datetime import date
        from expenses.rates import lookup
        usd, eur, idr = self.usd, self.eur(), Currency.objects.get(symbol="IDR")
        self.assertEqual(str(lookup(eur, usd, date(2026, 6, 1)).rate), "1.08000000")
        self.assertEqual(str(lookup(eur, usd, date(2026, 11, 20)).rate), "1.09500000")   # latest on/before
        self.assertEqual(lookup(usd, usd, date(2026, 11, 20)).source, "same currency")
        self.assertIsNone(lookup(eur, usd, date(2025, 6, 1)).rate)                       # before history
        # only the inverse direction exists (IDR base -> no USD base row for... use EUR->IDR direct)
        self.assertEqual(str(lookup(eur, idr, date(2026, 11, 20)).rate), "17310.00000000")

    def test_api_fills_rate_from_netsuite(self):
        payload = self.report_payload()
        payload["lines"][1].pop("exchange_rate")                       # EUR line, no rate sent
        payload["lines"][1]["expense_date"] = "2026-11-20"
        data = self.client_for(self.sam).post(f"{API}/reports/", payload, format="json").data
        self.assertEqual(data["lines"][1]["exchange_rate"], "1.09500000")
        self.assertEqual(data["lines"][0]["exchange_rate"], "1.00000000")   # USD in a USD subsidiary
        # editing other fields keeps the stored rate
        line = data["lines"][1]
        resp = self.client_for(self.sam).patch(f"{API}/reports/{data['id']}/lines/{line['id']}/",
                                               {"memo": "Taxi"}, format="json")
        self.assertEqual(resp.data["exchange_rate"], "1.09500000")

    def test_api_refuses_to_guess(self):
        payload = self.report_payload()
        payload["lines"][1].pop("exchange_rate")
        payload["lines"][1]["expense_date"] = "2025-03-01"              # no NetSuite rate that early
        resp = self.client_for(self.sam).post(f"{API}/reports/", payload, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("No NetSuite exchange rate", str(resp.data))
        self.assertFalse(ExpenseReport.objects.filter(purpose="Client visit").exists())  # nothing half-saved

    def test_exchange_rate_endpoints(self):
        c = self.client_for(self.sam)
        resp = c.get(f"{API}/exchange-rates/", {"currency": self.eur().pk, "date": "2026-11-20",
                                                "employee": self.sam_parent.pk})
        self.assertEqual((resp.data["rate"], resp.data["base_currency"], resp.data["source"]),
                         ("1.09500000", "USD", "netsuite"))
        resp = c.get(f"{API}/exchange-rates/", {"currency": self.usd.pk, "date": "2026-11-20",
                                                "employee": self.sam_id.pk})
        self.assertEqual((resp.data["rate"], resp.data["base_currency"]), ("15820.00000000", "IDR"))
        self.assertEqual(c.get(f"{API}/exchange-rates/", {"currency": self.usd.pk, "date": "2026-11-20"}).status_code,
                         400)  # two subsidiaries: must say which
        self.assertEqual(c.get(f"{API}/exchange-rates/", {"currency": self.usd.pk, "date": "2026-11-20",
                                                          "employee": self.rina_emp.pk}).status_code, 400)  # not theirs
        # web endpoint used by the expense grid
        from django.test import Client
        web = Client()
        web.force_login(self.sam)
        web.post("/subsidiary/", {"employee": self.sam_id.pk})
        data = web.get("/exchange-rate/", {"currency": self.eur().pk, "date": "2026-11-20"}).json()
        self.assertEqual((data["rate"], data["base_currency"]), ("17310", "IDR"))


class PolicyAPITests(APIBase):
    def test_policy_in_detail_and_submit_errors(self):
        from datetime import date, timedelta
        payload = self.report_payload()
        payload["lines"][0]["expense_date"] = str(date.today() + timedelta(days=2))
        data = self.client_for(self.sam).post(f"{API}/reports/", payload, format="json").data
        self.assertEqual(len(data["policy"]["errors"]), 1)
        resp = self.client_for(self.sam).post(f"{API}/reports/{data['id']}/submit/")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("in the future", str(resp.data))
        listing = self.client_for(self.sam).get(f"{API}/reports/").data["results"][0]
        self.assertNotIn("policy", listing)                     # detail only


class ReceiptUploadAPITests(APIBase):
    def test_heic_from_phone(self):
        import io

        import pillow_heif  # noqa: F401
        from PIL import Image
        data = self.create_report()
        buf = io.BytesIO()
        Image.new("RGB", (2400, 1800), (10, 120, 200)).save(buf, "HEIF")
        url = f"{API}/reports/{data['id']}/lines/{data['lines'][0]['id']}/receipt/"
        resp = self.client_for(self.sam).post(url, {"file": SimpleUploadedFile("IMG_7781.HEIC", buf.getvalue())},
                                              format="multipart")
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["receipt"]["filename"], "IMG_7781.jpg")
        stored = ExpenseLine.objects.get(pk=data["lines"][0]["id"]).receipt
        self.assertEqual(Image.open(stored.open("rb")).size, (2000, 1500))
        stored.delete()
        resp = self.client_for(self.sam).post(url, {"file": SimpleUploadedFile("x.jpg", b"not an image")},
                                              format="multipart")
        self.assertEqual(resp.status_code, 400)


class AuditTrailTests(APIBase):
    netsuite = {"inbound_token": TOKEN}

    def jwt_client(self, username):
        c = APIClient()
        token = c.post(f"{API}/auth/token/", {"username": username, "password": "pw"}).data["access"]
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        return c

    def test_who_changed_what_and_why(self):
        sam = self.jwt_client("sam")                                  # real JWT, as the mobile app
        data = sam.post(f"{API}/reports/", self.report_payload(), format="json").data
        rid, keep, drop = data["id"], data["lines"][0], data["lines"][1]
        sam.patch(f"{API}/reports/{rid}/", {"purpose": "Client visit Jakarta", "lines": [
            {**keep, "amount": "120.00"}]}, format="json")             # edit + delete a line
        sam.post(f"{API}/reports/{rid}/submit/")
        self.jwt_client("alex").post(f"{API}/reports/{rid}/approve/")
        report = ExpenseReport.objects.get(pk=rid)
        ns = APIClient()
        ns.credentials(HTTP_AUTHORIZATION=f"Api-Key {TOKEN}")
        ns.post(f"{API}/netsuite/expense-report-status/", {"ns_internal_id": report.ns_internal_id,
                "status": "paid", "paid_date": "2026-12-05", "ns_status": "Paid In Full"}, format="json")

        history = sam.get(f"{API}/reports/{rid}/history/").data
        by_reason = {h["reason"]: h for h in history if h["reason"]}
        self.assertEqual(by_reason["Submitted for approval"]["user"], "Sam Employee")
        self.assertEqual(by_reason["Approved"]["user"], "Alex Manager")
        self.assertIn("Posted to NetSuite as EXP", " ".join(by_reason))
        paid = by_reason["NetSuite: paid (Paid In Full)"]
        self.assertIsNone(paid["user"])                               # NetSuite, not a person
        self.assertIn({"field": "Status", "old": "Approved", "new": "Paid"}, paid["changes"])

        purpose = next(h for h in history if any(c["field"] == "Purpose / memo" for c in h["changes"]))
        self.assertEqual(purpose["user"], "Sam Employee")
        self.assertIn({"field": "Purpose / memo", "old": "Client visit", "new": "Client visit Jakarta"},
                      purpose["changes"])
        amount = next(h for h in history if any(c["field"] == "Amount (foreign)" for c in h["changes"]))
        self.assertIn({"field": "Amount (foreign)", "old": "100.00", "new": "120.00"}, amount["changes"])
        deleted = [h for h in history if h["action"] == "deleted"]
        self.assertEqual(len(deleted), 1)
        self.assertIn("50.00 EUR", deleted[0]["what"])
        self.assertEqual(deleted[0]["user"], "Sam Employee")

        # same visibility rules as the report
        self.assertEqual(self.client_for(self.eve).get(f"{API}/reports/{rid}/history/").status_code, 404)

    def test_history_on_report_page(self):
        data = self.create_report()
        self.client_for(self.sam).patch(f"{API}/reports/{data['id']}/", {"purpose": "Changed"}, format="json")
        from django.test import Client
        web = Client()
        web.force_login(self.sam)
        web.post("/subsidiary/", {"employee": self.sam_parent.pk})
        resp = web.get(f"/reports/{data['id']}/")
        self.assertContains(resp, "History (")
        self.assertContains(resp, "Purpose / memo:")


class IdempotencyTests(APIBase):
    def post(self, client, url, data=None, key="k-1", **kw):
        return client.post(url, data, HTTP_IDEMPOTENCY_KEY=key, **kw)

    def test_retried_create_runs_once(self):
        sam = self.client_for(self.sam)
        first = self.post(sam, f"{API}/reports/", self.report_payload(), format="json")
        second = self.post(sam, f"{API}/reports/", self.report_payload(), format="json")
        self.assertEqual(first.status_code, 201)
        self.assertEqual((second.status_code, second.data["id"]), (201, first.data["id"]))
        self.assertEqual(second["Idempotent-Replayed"], "true")
        self.assertNotIn("Idempotent-Replayed", first)
        self.assertEqual(ExpenseReport.objects.count(), 1)
        # key order in JSON doesn't matter
        payload = dict(reversed(list(self.report_payload().items())))
        self.assertEqual(self.post(sam, f"{API}/reports/", payload, format="json").data["id"], first.data["id"])

    def test_retried_action_returns_original_answer(self):
        sam = self.client_for(self.sam)
        rid = self.create_report()["id"]
        first = self.post(sam, f"{API}/reports/{rid}/submit/", key="submit-1")
        again = self.post(sam, f"{API}/reports/{rid}/submit/", key="submit-1")
        self.assertEqual((first.status_code, again.status_code), (200, 200))   # not "only Draft reports…"
        self.assertEqual(again.data["status"], "pending_approval")
        fresh = self.post(sam, f"{API}/reports/{rid}/submit/", key="submit-2")  # a genuinely new attempt
        self.assertEqual(fresh.status_code, 400)

    def test_key_reused_for_different_request(self):
        sam = self.client_for(self.sam)
        self.post(sam, f"{API}/reports/", self.report_payload(), format="json")
        resp = self.post(sam, f"{API}/reports/", self.report_payload(purpose="Other"), format="json")
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(ExpenseReport.objects.count(), 1)

    def test_in_flight_and_other_users(self):
        import hashlib
        import json

        from expenses.models import IdempotencyKey
        body = json.dumps(self.report_payload(), sort_keys=True, separators=(",", ":"))
        fingerprint = hashlib.sha256(f"POST {API}/reports/".encode() + body.encode()).hexdigest()
        IdempotencyKey.objects.create(user=self.sam, key="busy", method="POST", path=f"{API}/reports/",
                                      fingerprint=fingerprint)          # first attempt still running
        sam = self.client_for(self.sam)
        self.assertEqual(self.post(sam, f"{API}/reports/", self.report_payload(), format="json",
                                   key="busy").status_code, 409)
        self.assertEqual(ExpenseReport.objects.count(), 0)
        # the same key from another user is a different key
        rina_payload = self.report_payload(employee=self.rina_emp.pk)
        self.assertEqual(self.post(self.client_for(self.rina), f"{API}/reports/", rina_payload, format="json",
                                   key="busy").status_code, 201)

    def test_errors_4xx_replayed_5xx_retryable(self):
        from unittest import mock
        from netsuite.exceptions import NetSuiteError
        from expenses.models import IdempotencyKey
        sam = self.client_for(self.sam)
        bad = self.report_payload(purpose="")
        self.assertEqual(self.post(sam, f"{API}/reports/", bad, format="json", key="v").status_code, 400)
        replay = self.post(sam, f"{API}/reports/", bad, format="json", key="v")
        self.assertEqual((replay.status_code, replay["Idempotent-Replayed"]), (400, "true"))

        fin = User.objects.create_user("fin", "fin@example.com", "pw")
        grant_permissions(fin, Permission.objects.get(codename="sync_expensereport"))
        restrict(fin, "none")   # Finance role: sees every report
        fin_client = self.client_for(User.objects.get(pk=fin.pk))
        rid = self.create_report()["id"]
        ExpenseReport.objects.filter(pk=rid).update(status="approved")
        with mock.patch("api.views.push_expense_report", side_effect=NetSuiteError("down")):
            self.assertEqual(self.post(fin_client, f"{API}/reports/{rid}/sync/", key="s").status_code, 502)
        self.assertFalse(IdempotencyKey.objects.filter(key="s").exists())   # not stored
        self.assertEqual(self.post(fin_client, f"{API}/reports/{rid}/sync/", key="s").data["sync_status"], "sent")

    def test_upload_retry_and_expiry_and_validation(self):
        from datetime import timedelta
        from django.utils import timezone
        from expenses.models import IdempotencyKey
        sam = self.client_for(self.sam)
        data = self.create_report()
        url = f"{API}/reports/{data['id']}/lines/{data['lines'][0]['id']}/receipt/"
        first = self.post(sam, url, {"file": SimpleUploadedFile("a.pdf", b"%PDF-1.4 a")}, format="multipart", key="u")
        again = self.post(sam, url, {"file": SimpleUploadedFile("a.pdf", b"%PDF-1.4 a")}, format="multipart", key="u")
        self.assertEqual((first.status_code, again.status_code, again["Idempotent-Replayed"]), (201, 201, "true"))
        self.assertEqual(again.data["receipt"]["filename"], first.data["receipt"]["filename"])
        ExpenseLine.objects.get(pk=data["lines"][0]["id"]).receipt.delete()

        IdempotencyKey.objects.filter(key="u").update(created_at=timezone.now() - timedelta(hours=25))
        third = self.post(sam, url, {"file": SimpleUploadedFile("b.pdf", b"%PDF-1.4 b")}, format="multipart", key="u")
        self.assertNotIn("Idempotent-Replayed", third)                      # expired: runs again
        ExpenseLine.objects.get(pk=data["lines"][0]["id"]).receipt.delete()

        self.assertEqual(self.post(sam, f"{API}/reports/", self.report_payload(), format="json",
                                   key="x" * 300).status_code, 400)
        self.assertEqual(sam.post(f"{API}/reports/", self.report_payload(), format="json").status_code, 201)  # header optional


class NetSuiteDeletionTests(APIBase):
    netsuite = {"inbound_token": TOKEN}

    DELETED_URL = f"{API}/netsuite/expense-report-deleted/"

    def ns(self):
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Api-Key {TOKEN}")
        return c

    def approved_report(self):
        return NetSuiteInboundTests.approved_report(self)

    def test_no_internal_id_means_not_created(self):
        from unittest import mock
        from netsuite.exceptions import NetSuiteError
        from netsuite.sync import push_expense_report
        data = self.create_report()
        report = ExpenseReport.objects.get(pk=data["id"])
        ExpenseReport.objects.filter(pk=report.pk).update(status="approved")
        report.refresh_from_db()
        client = MockNetSuiteClient()
        with mock.patch.object(client, "upsert_record", return_value=""):
            with self.assertRaisesMessage(NetSuiteError, "did not return an internal ID"):
                push_expense_report(report, client=client)
        report.refresh_from_db()
        self.assertEqual((report.ns_internal_id, report.sync_status), ("", "failed"))
        # approved without a NetSuite transaction -> the approver may reject it
        perms = self.client_for(self.alex).get(f"{API}/reports/{report.pk}/").data["permissions"]
        self.assertTrue(perms["can_reject"])

    def test_full_cycle_delete_reject_fix_reapprove(self):
        from django.core import mail
        report = self.approved_report()
        first_ns_id, first_ext = report.ns_internal_id, report.external_id
        self.assertTrue(first_ns_id)
        alex, sam = self.client_for(self.alex), self.client_for(self.sam)
        # while it has a NetSuite transaction it cannot be rejected
        self.assertEqual(alex.post(f"{API}/reports/{report.pk}/reject/", {"reason": "x"}).status_code, 400)

        # 1. deleted in NetSuite -> portal clears the internal ID and tells the last approver
        resp = self.ns().post(self.DELETED_URL, {"ns_internal_id": first_ns_id,
                              "external_id": f"EXPPORTAL-{first_ext}", "deleted_by": "Fiona Finance (42)"},
                              format="json")
        self.assertEqual((resp.status_code, resp.data["changed"]), (200, True))
        report.refresh_from_db()
        self.assertEqual((report.status, report.ns_internal_id, report.ns_tran_id, report.sync_status),
                         ("approved", "", "", "deleted"))
        self.assertEqual(report.ns_deleted_by, "Fiona Finance (42)")
        self.assertNotEqual(report.external_id, first_ext)               # new external ID for the new transaction
        email = mail.outbox[-1]
        self.assertEqual(email.to, ["manager@example.com"])                # the last approver
        self.assertIn("was deleted", email.subject)
        # repeated notice (by the old or the current ID): nothing changes
        self.assertFalse(self.ns().post(self.DELETED_URL, {"external_id": f"EXPPORTAL-{first_ext}"},
                                        format="json").data["changed"])
        self.assertFalse(self.ns().post(self.DELETED_URL, {"ns_internal_id": first_ns_id},
                                        format="json").data["changed"])

        # 2. not re-sent automatically, not even by Finance
        from expenses import tasks
        tasks.retry_failed_pushes()
        report.refresh_from_db()
        self.assertEqual(report.ns_internal_id, "")
        detail = alex.get(f"{API}/reports/{report.pk}/").data
        self.assertTrue(detail["permissions"]["can_reject"])
        self.assertFalse(detail["permissions"]["can_sync"])
        self.assertFalse(sam.get(f"{API}/reports/{report.pk}/").data["permissions"]["can_reject"])  # not the author

        # 3. the approver rejects -> back to the employee
        resp = alex.post(f"{API}/reports/{report.pk}/reject/", {"reason": "Split the hotel and the meals"})
        self.assertEqual(resp.status_code, 200, resp.data)
        report.refresh_from_db()
        self.assertEqual((report.status, report.approved_by, report.sync_status), ("draft", None, "not_sent"))
        self.assertTrue(report.is_returned)
        self.assertEqual(mail.outbox[-1].to, ["employee@example.com"])

        # 4. the employee corrects and resubmits; after approval a NEW transaction is created
        line = report.lines.first()
        sam.patch(f"{API}/reports/{report.pk}/lines/{line.pk}/", {"amount": "90.00"}, format="json")
        self.assertEqual(sam.post(f"{API}/reports/{report.pk}/submit/").status_code, 200)
        resp = alex.post(f"{API}/reports/{report.pk}/approve/")
        self.assertEqual(resp.data["sync_status"], "sent")
        self.assertTrue(resp.data["ns_internal_id"])
        self.assertNotEqual(resp.data["ns_internal_id"], first_ns_id)
        reasons = [h["reason"] for h in alex.get(f"{API}/reports/{report.pk}/history/").data]
        self.assertTrue(any(r.startswith("NetSuite: transaction") and "deleted by Fiona" in r for r in reasons))
        self.assertIn("Returned to the employee after approval", reasons)

    def test_conflicts(self):
        report = self.approved_report()
        c = self.ns()
        self.assertEqual(c.post(self.DELETED_URL, {"ns_internal_id": "424242"}, format="json").status_code, 404)
        self.assertEqual(c.post(self.DELETED_URL, {"external_id": f"EXPPORTAL-{report.external_id}",
                                                   "ns_internal_id": "999"}, format="json").status_code, 409)
        c.post(f"{API}/netsuite/expense-report-status/", {"ns_internal_id": report.ns_internal_id,
               "status": "paid", "paid_date": "2026-12-05"}, format="json")
        resp = c.post(self.DELETED_URL, {"ns_internal_id": report.ns_internal_id}, format="json")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(self.client_for(self.alex).post(f"{API}/reports/{report.pk}/reject/",
                                                         {"reason": "x"}).status_code, 400)   # paid: never
        self.assertEqual(APIClient().post(self.DELETED_URL, {"ns_internal_id": "1"}, format="json").status_code, 401)
        logs = IntegrationLog.objects.filter(activity="Transaction deleted in NetSuite").count()
        self.assertGreaterEqual(logs, 3)

    def test_reminders_to_last_approver(self):
        from datetime import timedelta

        from django.core import mail
        from django.utils import timezone

        from expenses import services
        report = self.approved_report()
        self.ns().post(self.DELETED_URL, {"ns_internal_id": report.ns_internal_id}, format="json")
        self.assertEqual(services.send_approval_reminders(), 0)            # not yet
        ExpenseReport.objects.filter(pk=report.pk).update(ns_deleted_at=timezone.now() - timedelta(days=4))
        self.assertEqual(services.send_approval_reminders(), 1)
        self.assertEqual(mail.outbox[-1].to, ["manager@example.com"])
        self.assertTrue(mail.outbox[-1].subject.startswith("Reminder: Action needed"))
        self.assertEqual(services.send_approval_reminders(), 0)            # not again the same day
        # last approver gone -> whoever may approve now (here: Finance, as nobody is above Alex)
        self.alex.is_active = False
        self.alex.save()
        fin = User.objects.create_user("fin", "finance@example.com", "pw")
        ApprovalGroup.finance().members.add(fin)
        self.assertEqual(services.send_approval_reminders(now=timezone.now() + timedelta(days=3, minutes=1)), 1)
        self.assertEqual(mail.outbox[-1].to, ["finance@example.com"])

    def test_push_never_overwrites_a_rejection(self):
        from netsuite.sync import push_expense_report
        data = self.create_report()
        ExpenseReport.objects.filter(pk=data["id"]).update(status="approved")
        stale = ExpenseReport.objects.get(pk=data["id"])                   # loaded by the worker
        ExpenseReport.objects.filter(pk=data["id"]).update(status="draft")  # rejected meanwhile
        push_expense_report(stale, client=MockNetSuiteClient())
        self.assertEqual(ExpenseReport.objects.get(pk=data["id"]).status, "draft")

    def test_web_pages(self):
        report = self.approved_report()
        self.ns().post(self.DELETED_URL, {"ns_internal_id": report.ns_internal_id, "deleted_by": "Fiona"},
                       format="json")
        from django.test import Client
        web = Client()
        web.force_login(self.alex)
        self.assertContains(web.get("/approvals/"), "Needs action: NetSuite transaction deleted")
        page = web.get(f"/reports/{report.pk}/")
        self.assertContains(page, "The NetSuite transaction was deleted")
        self.assertContains(page, "Return to the employee")
        resp = web.post(f"/reports/{report.pk}/reject/", {"reason": "Please fix the dates"})
        self.assertEqual(resp.status_code, 302)
        report.refresh_from_db()
        self.assertEqual(report.status, "draft")

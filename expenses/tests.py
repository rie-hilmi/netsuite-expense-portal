from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from netsuite import client as ns_client
from netsuite.client import MockNetSuiteClient
from netsuite.exceptions import NetSuiteError
from netsuite.sync import build_expense_report_payload, pull_reference_data, push_expense_report

from . import services
from .models import Currency, Employee, ExpenseCategory, ExpenseReport, SyncLog
from tenants.testing import TenantTestCase, grant_permissions, with_netsuite  # noqa: F401

from .models import ApprovalGroup  # noqa: E402

User = get_user_model()


@override_settings(EXPENSE_MAX_AGE_DAYS=0)  # tests use fixed dates; the age rule has its own tests
class BaseCase(TenantTestCase):
    def setUp(self):
        ns_client.reset_clients()
        self.emp_user = User.objects.create_user("sam", "employee@example.com", "pw")
        self.mgr_user = User.objects.create_user("alex", "manager@example.com", "pw")
        self.other_user = User.objects.create_user("eve", "eve@example.com", "pw")
        pull_reference_data(client=MockNetSuiteClient())
        self.employee = Employee.objects.get(user=self.emp_user, subsidiary__ns_id="1")
        self.employee_id_sub = Employee.objects.get(user=self.emp_user, subsidiary__ns_id="2")
        self.usd = Currency.objects.get(symbol="USD")
        self.eur = Currency.objects.get(symbol="EUR")
        self.meals = ExpenseCategory.objects.get(name="Meals")
        self.meals.requires_receipt = False
        self.meals.save()

    def make_report(self, **kw):
        report = ExpenseReport.objects.create(
            employee=self.employee, purpose="Client visit", subsidiary=self.employee.subsidiary,
            department=self.employee.department, **kw
        )
        report.lines.create(category=self.meals, amount=Decimal("100.00"), currency=self.usd, memo="Dinner")
        report.lines.create(category=self.meals, amount=Decimal("50.00"), currency=self.eur,
                            exchange_rate=Decimal("1.1"), memo="Lunch")
        return report


class ReferenceSyncTests(BaseCase):
    def test_reference_data_and_user_linking(self):
        self.assertEqual(self.employee.supervisor.user, self.mgr_user)
        self.assertEqual(self.employee.currency, self.usd)
        self.assertFalse(self.other_user.employees.exists())
        # One login, one NetSuite employee record per subsidiary
        self.assertEqual(self.emp_user.employees.count(), 2)
        self.assertEqual(self.employee_id_sub.currency.symbol, "IDR")
        self.assertTrue(SyncLog.objects.filter(kind="pull_reference", success=True).exists())


class WorkflowTests(BaseCase):
    def test_total_uses_exchange_rate(self):
        self.assertEqual(self.make_report().total, Decimal("155.00"))

    def test_submit_requires_lines_and_receipts(self):
        empty = ExpenseReport.objects.create(employee=self.employee, purpose="x")
        with self.assertRaises(ValidationError):
            services.submit(empty, self.emp_user)
        lodging = ExpenseCategory.objects.get(name="Lodging")  # requires receipt
        empty.lines.create(category=lodging, amount=Decimal("10"), currency=self.usd)
        with self.assertRaisesMessage(ValidationError, "receipt is required"):
            services.submit(empty, self.emp_user)

    @with_netsuite(sync_on_approve=False)
    def test_only_supervisor_can_approve_and_not_self(self):
        report = self.make_report()
        services.submit(report, self.emp_user)
        self.assertFalse(services.can_approve(self.emp_user, report))
        self.assertFalse(services.can_approve(self.other_user, report))
        with self.assertRaises(PermissionDenied):
            services.approve(report, self.other_user)
        services.approve(report, self.mgr_user)
        self.assertEqual(report.status, ExpenseReport.Status.APPROVED)

    def test_finance_cannot_override_the_supervisor(self):
        """Approving follows the rules: Finance only steps in when nobody else is available."""
        from .models import ApprovalGroup
        ApprovalGroup.finance().members.add(self.other_user)
        grant_permissions(self.other_user, Permission.objects.get(codename="view_all_expensereport"))
        self.other_user = User.objects.get(pk=self.other_user.pk)
        report = self.make_report()
        services.submit(report, self.emp_user)
        self.assertNotIn(report, services.reports_awaiting(self.other_user))
        self.assertFalse(services.can_approve(self.other_user, report))
        with self.assertRaises(PermissionDenied):
            services.approve(report, self.other_user)
        self.assertIn(report, services.team_reports(self.other_user))      # still sees it
        self.assertIn(report, services.visible_reports(self.other_user))
        self.mgr_user.is_active = False                                     # supervisor gone: Finance
        self.mgr_user.save()
        self.assertIn(report, services.reports_awaiting(self.other_user))

    def test_reject_requires_reason_and_allows_resubmit(self):
        report = self.make_report()
        services.submit(report, self.emp_user)
        with self.assertRaises(ValidationError):
            services.reject(report, self.mgr_user, "  ")
        services.reject(report, self.mgr_user, "Missing attendees")
        self.assertTrue(report.is_editable)
        self.assertEqual(report.status, ExpenseReport.Status.DRAFT)
        self.assertTrue(report.is_returned)
        services.submit(report, self.emp_user)
        self.assertEqual(report.status, ExpenseReport.Status.PENDING_APPROVAL)

    def test_approve_pushes_to_netsuite(self):
        report = self.make_report()
        services.submit(report, self.emp_user)
        services.approve(report, self.mgr_user)
        report.refresh_from_db()
        self.assertEqual(report.status, ExpenseReport.Status.APPROVED)
        self.assertEqual(report.sync_status, ExpenseReport.SyncStatus.SENT)
        self.assertTrue(report.ns_internal_id)
        self.assertTrue(report.ns_tran_id.startswith("EXP"))


class PushTests(BaseCase):
    def approved(self):
        report = self.make_report()
        report.status = ExpenseReport.Status.APPROVED
        report.save()
        return report

    def test_payload_mapping(self):
        payload = build_expense_report_payload(self.approved())
        self.assertEqual(payload["entity"], {"id": self.employee.ns_id})
        self.assertTrue(payload["supervisorApproval"])
        items = payload["expense"]["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[1]["currency"], {"id": self.eur.ns_id})
        self.assertEqual(items[1]["foreignAmount"], 50.0)
        self.assertEqual(items[1]["amount"], 55.0)
        self.assertEqual(items[0]["department"], {"id": self.employee.department.ns_id})

    def test_push_is_idempotent(self):
        client = MockNetSuiteClient()
        report = push_expense_report(self.approved(), client=client)
        first_id = report.ns_internal_id
        push_expense_report(report, client=client)
        self.assertEqual(report.ns_internal_id, first_id)
        self.assertEqual(len(client.records), 1)

    def test_push_failure_is_recorded(self):
        client = MockNetSuiteClient()
        report = self.approved()
        with mock.patch.object(client, "upsert_record", side_effect=NetSuiteError("Invalid category")):
            with self.assertRaises(NetSuiteError):
                push_expense_report(report, client=client)
        report.refresh_from_db()
        self.assertEqual(report.status, ExpenseReport.Status.APPROVED)
        self.assertEqual(report.sync_status, ExpenseReport.SyncStatus.FAILED)
        self.assertIn("Invalid category", report.last_sync_error)
        self.assertEqual(report.sync_attempts, 1)

    def test_draft_cannot_be_pushed(self):
        with self.assertRaises(ValueError):
            push_expense_report(self.make_report(), client=MockNetSuiteClient())

    @with_netsuite(receipt_restlet_script_id="100", receipt_restlet_deploy_id="1")
    def test_receipts_uploaded_via_restlet(self):
        report = self.approved()
        line = report.lines.first()
        line.receipt = SimpleUploadedFile("r.pdf", b"%PDF-1.4 test")
        line.save()
        client = MockNetSuiteClient()
        push_expense_report(report, client=client)
        line.refresh_from_db()
        self.assertTrue(line.ns_receipt_file_id)
        self.assertEqual(client.files[0]["expenseReportId"], report.ns_internal_id)
        line.receipt.delete()


class ViewTests(BaseCase):
    def login(self, user, employee=None):
        """Log in through the real login view (fires the signal), then pick a subsidiary."""
        self.client.post(reverse("login"), {"username": user.username, "password": "pw"})
        if employee:
            self.client.post(reverse("expenses:select_employee"), {"employee": employee.pk})

    def test_create_report_through_form(self):
        self.login(self.emp_user, self.employee)
        data = {
            "tran_date": "2026-11-20", "purpose": "Conference",
            "lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "0", "lines-MIN_NUM_FORMS": "0", "lines-MAX_NUM_FORMS": "1000",
            "lines-0-expense_date": "2026-11-19", "lines-0-category": self.meals.pk, "lines-0-memo": "Lunch",
            "lines-0-currency": self.usd.pk, "lines-0-amount": "25.50", "lines-0-exchange_rate": "1",
            "submit": "1",
        }
        resp = self.client.post(reverse("expenses:report_create"), data)
        report = ExpenseReport.objects.get(purpose="Conference")
        self.assertRedirects(resp, reverse("expenses:report_detail", args=[report.pk]))
        self.assertEqual(report.status, ExpenseReport.Status.PENDING_APPROVAL)
        self.assertEqual(report.total, Decimal("25.50"))

    def test_other_users_cannot_see_report(self):
        report = self.make_report()
        self.login(self.other_user)
        self.assertEqual(self.client.get(reverse("expenses:report_detail", args=[report.pk])).status_code, 404)
        self.login(self.mgr_user)
        url = reverse("expenses:report_detail", args=[report.pk])
        self.assertEqual(self.client.get(url).status_code, 404)  # drafts are private
        services.submit(report, self.emp_user)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_unlinked_user_gets_403_on_create(self):
        self.login(self.other_user)
        self.assertEqual(self.client.get(reverse("expenses:report_create")).status_code, 403)

    def test_pages_render(self):
        self.login(self.emp_user, self.employee)
        for name in ["expenses:report_list", "expenses:report_create", "expenses:approval_list"]:
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)


class SubsidiaryContextTests(BaseCase):
    def login(self, user):
        return self.client.post(reverse("login"), {"username": user.username, "password": "pw"}, follow=True)

    def test_multi_subsidiary_user_must_choose_after_login(self):
        resp = self.login(self.emp_user)
        self.assertTemplateUsed(resp, "expenses/select_employee.html")
        self.assertContains(resp, "Parent Company")
        self.assertContains(resp, "Indonesia Operations")
        # Any page redirects to the picker until a choice is made
        resp = self.client.get(reverse("expenses:report_create"))
        self.assertRedirects(resp, reverse("expenses:select_employee") + "?next=%2Freports%2Fnew%2F")

    def test_single_subsidiary_user_skips_picker(self):
        resp = self.login(self.mgr_user)
        self.assertTemplateUsed(resp, "expenses/report_list.html")

    def test_choice_scopes_new_reports_and_list(self):
        self.login(self.emp_user)
        resp = self.client.post(reverse("expenses:select_employee"),
                                {"employee": self.employee_id_sub.pk, "next": reverse("expenses:report_create")})
        self.assertRedirects(resp, reverse("expenses:report_create"))
        resp = self.client.get(reverse("expenses:report_create"))
        self.assertContains(resp, "Indonesia Operations")
        self.assertEqual(resp.context["formset"].empty_form.fields["currency"].initial,
                         Currency.objects.get(symbol="IDR").pk)
        # A report in the parent subsidiary is not listed while working in Indonesia
        parent_report = self.make_report()
        resp = self.client.get(reverse("expenses:report_list"))
        self.assertNotIn(parent_report, resp.context["reports"])
        # ...and can't be edited/submitted from here, but can be viewed with a switch prompt
        self.assertEqual(self.client.get(reverse("expenses:report_edit", args=[parent_report.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("expenses:report_submit", args=[parent_report.pk])).status_code, 404)
        resp = self.client.get(reverse("expenses:report_detail", args=[parent_report.pk]))
        self.assertContains(resp, "Switch to Parent Company")

    def test_navbar_switch_lands_on_new_subsidiary_list(self):
        self.login(self.emp_user)
        self.client.post(reverse("expenses:select_employee"), {"employee": self.employee.pk})
        resp = self.client.get(reverse("expenses:report_list"))
        self.assertContains(resp, f'href="{reverse("expenses:select_employee")}"')
        resp = self.client.post(reverse("expenses:select_employee"), {"employee": self.employee_id_sub.pk})
        self.assertRedirects(resp, reverse("expenses:report_list"))

    def test_cannot_choose_someone_elses_employee_record(self):
        self.login(self.emp_user)
        mgr_emp = self.mgr_user.employees.get()
        resp = self.client.post(reverse("expenses:select_employee"), {"employee": mgr_emp.pk})
        self.assertEqual(resp.status_code, 200)
        self.assertNotEqual(self.client.session.get("active_employee_id"), mgr_emp.pk)

    def test_choice_is_asked_again_on_next_login(self):
        self.login(self.emp_user)
        self.client.post(reverse("expenses:select_employee"), {"employee": self.employee.pk})
        self.client.post(reverse("logout"))
        resp = self.login(self.emp_user)
        self.assertTemplateUsed(resp, "expenses/select_employee.html")

    def test_open_redirect_is_blocked(self):
        self.login(self.emp_user)
        resp = self.client.post(reverse("expenses:select_employee"),
                                {"employee": self.employee.pk, "next": "https://evil.example.com/"})
        self.assertRedirects(resp, reverse("expenses:report_list"))

    def test_supervisor_approves_reports_from_every_subsidiary(self):
        report = ExpenseReport.objects.create(employee=self.employee_id_sub, purpose="Jakarta trip",
                                              subsidiary=self.employee_id_sub.subsidiary)
        report.lines.create(category=self.meals, amount=Decimal("150000"), currency=Currency.objects.get(symbol="IDR"))
        services.submit(report, self.emp_user)
        self.assertIn(report, services.reports_awaiting(self.mgr_user))
        # Still cannot approve your own report, even from another subsidiary's record
        self.assertFalse(services.can_approve(self.emp_user, report))

    def test_push_uses_subsidiary_specific_employee_record(self):
        report = ExpenseReport.objects.create(employee=self.employee_id_sub, purpose="Jakarta trip",
                                              subsidiary=self.employee_id_sub.subsidiary)
        report.lines.create(category=self.meals, amount=Decimal("150000"), currency=Currency.objects.get(symbol="IDR"))
        payload = build_expense_report_payload(report)
        self.assertEqual(payload["entity"], {"id": "13"})
        self.assertEqual(payload["subsidiary"], {"id": "2"})


class HierarchyVisibilityTests(BaseCase):
    """
    Demo hierarchy:  manager (Alex) <- employee (Sam, 2 subsidiaries) <- staff (Rina)
    plus 'eve', who is outside the hierarchy.
    """

    def setUp(self):
        super().setUp()
        self.staff_user = User.objects.create_user("rina", "staff@example.com", "pw")
        pull_reference_data(client=MockNetSuiteClient())  # links the new login
        self.staff_emp = Employee.objects.get(user=self.staff_user)

    def submitted_report(self, employee, user):
        report = ExpenseReport.objects.create(employee=employee, purpose=f"Trip {employee.name}")
        report.lines.create(category=self.meals, amount=Decimal("10"), currency=self.usd)
        services.submit(report, user)
        return report

    def test_subordinates_include_whole_chain(self):
        self.assertEqual(services.subordinate_employee_ids(self.mgr_user),
                         {self.employee.pk, self.employee_id_sub.pk, self.staff_emp.pk})
        self.assertEqual(services.subordinate_employee_ids(self.emp_user), {self.staff_emp.pk})
        self.assertEqual(services.subordinate_employee_ids(self.staff_user), frozenset())
        self.assertEqual(services.subordinate_employee_ids(self.other_user), frozenset())

    def test_grand_manager_sees_but_cannot_approve(self):
        report = self.submitted_report(self.staff_emp, self.staff_user)
        self.assertIn(report, services.visible_reports(self.mgr_user))
        self.assertIn(report, services.team_reports(self.mgr_user))
        self.assertFalse(services.can_approve(self.mgr_user, report))   # not the direct supervisor
        self.assertTrue(services.can_approve(self.emp_user, report))    # direct supervisor
        self.assertNotIn(report, services.reports_awaiting(self.mgr_user))

    def test_nobody_sees_upwards_or_sideways(self):
        mgr_emp = self.mgr_user.employees.get()
        mgr_report = self.submitted_report(mgr_emp, self.mgr_user)
        sam_report = self.submitted_report(self.employee, self.emp_user)
        self.assertNotIn(mgr_report, services.visible_reports(self.emp_user))
        self.assertNotIn(mgr_report, services.visible_reports(self.staff_user))
        self.assertNotIn(sam_report, services.visible_reports(self.staff_user))
        self.assertFalse(services.visible_reports(self.other_user).exists())

    def test_finance_sees_everything_submitted(self):
        grant_permissions(self.other_user, Permission.objects.get(codename="sync_expensereport"))
        finance = User.objects.get(pk=self.other_user.pk)
        report = self.submitted_report(self.staff_emp, self.staff_user)
        self.assertIn(report, services.team_reports(finance))

    def test_supervisor_cycle_does_not_loop(self):
        mgr_emp = self.mgr_user.employees.get()
        mgr_emp.supervisor = self.staff_emp  # bad data: Alex -> Rina -> Sam -> Alex
        mgr_emp.save()
        self.assertEqual(services.subordinate_employee_ids(self.mgr_user),
                         {self.employee.pk, self.employee_id_sub.pk, self.staff_emp.pk})

    def test_team_page_and_direct_urls_enforce_hierarchy(self):
        report = self.submitted_report(self.staff_emp, self.staff_user)
        line = report.lines.get()
        line.receipt = SimpleUploadedFile("r.pdf", b"%PDF-1.4")
        line.save()
        detail = reverse("expenses:report_detail", args=[report.pk])
        receipt = reverse("expenses:receipt_download", args=[line.pk])
        approve = reverse("expenses:report_approve", args=[report.pk])

        self.client.post(reverse("login"), {"username": "alex", "password": "pw"})
        resp = self.client.get(reverse("expenses:team_list"))
        self.assertIn(report, resp.context["reports"])
        self.assertEqual(self.client.get(detail).status_code, 200)
        self.assertEqual(self.client.get(receipt).status_code, 200)

        self.client.post(reverse("login"), {"username": "eve", "password": "pw"})
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(self.client.get(receipt).status_code, 404)
        self.assertEqual(self.client.post(approve).status_code, 404)
        self.assertFalse(self.client.get(reverse("expenses:team_list")).context["reports"].paginator.count)
        self.assertEqual(self.client.get(line.receipt.url).status_code, 404)  # media is never served directly
        line.receipt.delete()


class SegmentsFollowEmployeeTests(BaseCase):
    def form_data(self, **extra):
        return {
            "tran_date": "2026-11-20", "purpose": "Segments",
            "lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "0", "lines-MIN_NUM_FORMS": "0", "lines-MAX_NUM_FORMS": "1000",
            "lines-0-expense_date": "2026-11-19", "lines-0-category": self.meals.pk, "lines-0-memo": "Lunch",
            "lines-0-currency": self.usd.pk, "lines-0-amount": "10", "lines-0-exchange_rate": "1",
            **extra,
        }

    def login_as_parent(self):
        self.client.post(reverse("login"), {"username": "sam", "password": "pw"})
        self.client.post(reverse("expenses:select_employee"), {"employee": self.employee.pk})

    def test_header_segments_come_from_employee_and_cannot_be_overridden(self):
        from .models import Department, Location, NsClass
        self.login_as_parent()
        other_dept = Department.objects.exclude(pk=self.employee.department_id).first()
        other_loc = Location.objects.exclude(pk=self.employee.location_id).first()
        other_cls = NsClass.objects.exclude(pk=self.employee.ns_class_id).first()
        self.client.post(reverse("expenses:report_create"), self.form_data(
            department=other_dept.pk, ns_class=other_cls.pk, location=other_loc.pk,
            **{"lines-0-department": other_dept.pk},
        ))
        report = ExpenseReport.objects.get(purpose="Segments")
        self.assertEqual((report.subsidiary, report.department, report.ns_class, report.location),
                         (self.employee.subsidiary, self.employee.department,
                          self.employee.ns_class, self.employee.location))

    def test_form_shows_segments_disabled_and_lines_have_none(self):
        self.login_as_parent()
        resp = self.client.get(reverse("expenses:report_create"))
        self.assertNotIn("department", resp.context["form"].fields)
        self.assertNotIn("department", resp.context["formset"].empty_form.fields)
        self.assertContains(resp, f'value="{self.employee.department}" disabled')

    def test_employee_record_changes_are_picked_up_on_save_and_submit(self):
        from .models import Department
        report = self.make_report()
        new_dept = Department.objects.exclude(pk=self.employee.department_id).first()
        self.employee.department = new_dept  # e.g. changed in NetSuite, then synced
        self.employee.save()
        services.submit(report, self.emp_user)
        report.refresh_from_db()
        self.assertEqual(report.department, new_dept)

    def test_every_netsuite_line_carries_header_segments(self):
        report = self.make_report()
        report.apply_employee_segments()
        report.save()
        for item in build_expense_report_payload(report)["expense"]["items"]:
            self.assertEqual(item["department"], {"id": self.employee.department.ns_id})
            self.assertEqual(item["class"], {"id": self.employee.ns_class.ns_id})
            self.assertEqual(item["location"], {"id": self.employee.location.ns_id})


class StatusTests(BaseCase):
    def test_four_statuses_in_order(self):
        self.assertEqual([s.label for s in ExpenseReport.Status],
                         ["Draft", "Pending Approval", "Approved", "Paid"])

    def test_header_shows_netsuite_style_status(self):
        report = self.make_report()
        self.client.force_login(self.emp_user)
        self.client.post(reverse("expenses:select_employee"), {"employee": self.employee.pk})
        resp = self.client.get(reverse("expenses:report_detail", args=[report.pk]))
        self.assertContains(resp, '<div class="record-type">Expense Report</div>', html=True)
        self.assertContains(resp, 'data-status="draft">Draft</span>')
        services.submit(report, self.emp_user)
        resp = self.client.get(reverse("expenses:report_detail", args=[report.pk]))
        self.assertContains(resp, 'data-status="pending_approval">Pending Approval</span>')
        resp = self.client.get(reverse("expenses:report_create"))
        self.assertContains(resp, "To Be Generated")
        self.assertContains(resp, 'data-status="draft">Draft</span>')

    def test_returned_draft_visible_to_approver_but_new_drafts_private(self):
        report = self.make_report()
        self.assertNotIn(report, services.visible_reports(self.mgr_user))
        services.submit(report, self.emp_user)
        services.reject(report, self.mgr_user, "Add attendees")
        self.assertEqual(report.status, ExpenseReport.Status.DRAFT)
        self.assertIn(report, services.visible_reports(self.mgr_user))
        self.assertFalse(services.can_delete(self.emp_user, report))  # keeps its history

    def test_old_statuses_are_migrated(self):
        import importlib
        from django.apps import apps as global_apps
        mig = importlib.import_module("expenses.migrations.0004_four_statuses_and_payment")
        old = {"draft": None, "rejected": "Wrong project", "submitted": None, "approved": None,
               "synced": None, "sync_failed": None}
        ids = {}
        for status, reason in old.items():
            r = self.make_report()
            ExpenseReport.objects.filter(pk=r.pk).update(status=status, rejection_reason=reason or "")
            ids[status] = r.pk
        mig.forwards(global_apps, None)
        got = {k: tuple(ExpenseReport.objects.filter(pk=v).values_list("status", "sync_status")[0])
               for k, v in ids.items()}
        self.assertEqual(got, {
            "draft": ("draft", "not_sent"), "rejected": ("draft", "not_sent"),
            "submitted": ("pending_approval", "not_sent"), "approved": ("approved", "not_sent"),
            "synced": ("approved", "sent"), "sync_failed": ("approved", "failed"),
        })


class BackgroundJobTests(BaseCase):
    def test_approve_only_queues_the_push(self):
        report = self.make_report()
        services.submit(report, self.emp_user)
        with mock.patch("django_q.tasks.async_task") as queued:
            services.approve(report, self.mgr_user)
        # jobs run later for the same account
        queued.assert_any_call("tenants.jobs.run_in_tenant", self.tenant.pk, "expenses.tasks.push_report", report.pk)
        queued.assert_any_call("tenants.jobs.run_in_tenant", self.tenant.pk, "expenses.notifications.send",
                               "approved", report.pk, None)
        report.refresh_from_db()
        self.assertEqual((report.status, report.sync_status), ("approved", "not_sent"))

    def test_push_job_is_safe_to_run_late_or_twice(self):
        from . import tasks
        report = self.make_report()
        self.assertEqual(tasks.push_report(report.pk), "skipped")       # still a draft
        self.assertEqual(tasks.push_report(999999), "skipped")          # deleted meanwhile
        ExpenseReport.objects.filter(pk=report.pk).update(status="approved")
        self.assertEqual(tasks.push_report(report.pk), "sent")
        self.assertEqual(tasks.push_report(report.pk), "skipped")       # already sent

    def test_push_job_failure_is_recorded_not_raised(self):
        from . import tasks
        report = self.make_report()
        ExpenseReport.objects.filter(pk=report.pk).update(status="approved")
        with mock.patch("netsuite.sync.get_client") as gc:
            gc.return_value.upsert_record.side_effect = NetSuiteError("NetSuite is down")
            self.assertIn("NetSuite is down", tasks.push_report(report.pk))
        report.refresh_from_db()
        self.assertEqual(report.sync_status, "failed")

    def test_setup_schedules_is_idempotent(self):
        from django.core.management import call_command
        from django_q.models import Schedule
        call_command("setup_schedules", stdout=open("/dev/null", "w"))
        first = dict(Schedule.objects.values_list("name", "next_run"))
        call_command("setup_schedules", stdout=open("/dev/null", "w"))
        self.assertEqual(dict(Schedule.objects.values_list("name", "next_run")), first)
        self.assertIn("expenses.tasks.retry_failed_pushes", Schedule.objects.values_list("func", flat=True))


class EmailNotificationTests(BaseCase):
    def setUp(self):
        super().setUp()
        from django.core import mail
        self.mail = mail

    def last(self):
        return self.mail.outbox[-1]

    def test_full_lifecycle_emails(self):
        report = self.make_report()
        services.submit(report, self.emp_user)
        msg = self.last()
        self.assertEqual(msg.to, ["manager@example.com"])
        self.assertIn("needs your approval", msg.subject)
        self.assertIn(f"/reports/{report.pk}/", msg.body)
        self.assertIn("Total:", msg.body)
        html = msg.alternatives[0][0]
        self.assertIn("Expense Report", html)
        self.assertIn("Pending Approval", html)

        services.reject(report, self.mgr_user, "Please add the attendees")
        self.assertEqual(self.last().to, ["employee@example.com"])
        self.assertIn("returned", self.last().subject)
        self.assertIn("Please add the attendees", self.last().body)

        services.submit(report, self.emp_user)
        services.approve(report, self.mgr_user)
        approved = [m for m in self.mail.outbox if "was approved" in m.subject]
        self.assertEqual(len(approved), 1)
        self.assertEqual(approved[0].to, ["employee@example.com"])

        report.refresh_from_db()
        import datetime
        services.apply_netsuite_status(report, "paid", paid_date=datetime.date(2026, 12, 5), payment_reference="PMT-9")
        self.assertIn("has been paid", self.last().subject)
        self.assertIn("PMT-9", self.last().body)
        count = len(self.mail.outbox)
        services.apply_netsuite_status(report, "paid", paid_date=datetime.date(2026, 12, 5), payment_reference="PMT-9")
        self.assertEqual(len(self.mail.outbox), count)  # repeated NetSuite message: no duplicate email
        services.apply_netsuite_status(report, "approved")
        self.assertIn("reversed", self.last().subject)

    def test_no_supervisor_goes_to_finance(self):
        finance = User.objects.create_user("fin", "finance@example.com", "pw")
        ApprovalGroup.finance().members.add(finance)
        self.employee.supervisor = None
        self.employee.save()
        services.submit(self.make_report(), self.emp_user)
        self.assertEqual(self.last().to, ["finance@example.com"])

    def test_switch_off(self):
        from django.test import override_settings
        with override_settings(EMAIL_NOTIFICATIONS=False):
            services.submit(self.make_report(), self.emp_user)
        self.assertEqual(len(self.mail.outbox), 0)


class ApproverRoutingTests(BaseCase):
    """alex (manager) <- sam (employee) <- rina (staff); eve has no employee record."""

    def setUp(self):
        super().setUp()
        from django.core import mail
        self.mail = mail
        self.staff_user = User.objects.create_user("rina", "staff@example.com", "pw")
        pull_reference_data(client=MockNetSuiteClient())
        self.rina = Employee.objects.get(user=self.staff_user)

    def pending(self, employee=None, user=None):
        employee, user = employee or self.rina, user or self.staff_user
        report = ExpenseReport.objects.create(employee=employee, purpose="Trip")
        report.lines.create(category=self.meals, amount=Decimal("10"), currency=self.usd)
        services.submit(report, user)
        return report

    def test_direct_supervisor(self):
        report = self.pending()
        self.assertEqual(services.approval_role(self.emp_user, report), "Direct supervisor")
        self.assertFalse(services.can_approve(self.mgr_user, report))   # skip-level: view only
        self.assertEqual(services.pending_with(report), ["Sam Employee"])   # NetSuite employee name

    def test_escalates_when_supervisor_inactive_or_without_login(self):
        report = self.pending()
        self.employee.is_active = False                     # Sam inactive in NetSuite
        self.employee.save()
        report.refresh_from_db()
        self.assertEqual(services.approval_role(self.mgr_user, report), "Escalated: supervisor unavailable")
        self.assertFalse(services.can_approve(self.emp_user, report))
        self.assertIn(report, services.reports_awaiting(self.mgr_user))
        self.assertIn(report, services.visible_reports(self.mgr_user))

        self.employee.is_active, self.employee.user = True, None   # active, but no portal login
        self.employee.save()
        report.refresh_from_db()
        self.assertTrue(services.can_approve(self.mgr_user, report))

        self.emp_user.is_active = False                     # login disabled
        self.emp_user.save()
        self.employee.user = self.emp_user
        self.employee.save()
        report.refresh_from_db()
        self.assertTrue(services.can_approve(self.mgr_user, report))

    def test_finance_when_nobody_in_chain(self):
        finance = User.objects.create_user("fin", "fin@example.com", "pw")
        ApprovalGroup.finance().members.add(finance)
        finance = User.objects.get(pk=finance.pk)
        self.employee.supervisor = None
        self.employee.save()
        report = self.pending(self.employee, self.emp_user)
        self.assertEqual(services.approval_role(finance, report), "Finance: no supervisor available")
        self.assertEqual(services.pending_with(report), ["Finance"])
        self.assertEqual(self.mail.outbox[-1].to, ["fin@example.com"])

    def test_supervisor_cycle_terminates(self):
        mgr = self.mgr_user.employees.get()
        mgr.supervisor = self.rina                         # alex -> rina -> sam -> alex
        mgr.save()
        for emp in (mgr, self.employee, self.rina):
            Employee.objects.filter(pk=emp.pk).update(is_active=False)
        report = ExpenseReport.objects.create(employee=self.rina, purpose="x")
        self.assertEqual(services.responsible_approver(report), (None, False))

    def test_delegation(self):
        from datetime import timedelta

        from django.utils import timezone

        from .models import ApprovalDelegation
        report = self.pending(self.employee, self.emp_user)         # waiting for alex
        self.assertFalse(services.can_approve(self.other_user, report))
        today = timezone.localdate()
        d = ApprovalDelegation.objects.create(delegator=self.mgr_user, delegate=self.other_user,
                                              start_date=today, end_date=today + timedelta(days=5))
        self.assertTrue(services.approval_role(self.other_user, report).startswith("Delegated by"))
        self.assertIn(report, services.reports_awaiting(self.other_user))
        self.assertIn(report, services.visible_reports(self.other_user))
        self.assertIn("eve@example.com", [u.email for u in services.approval_recipients(report)])
        services.approve(report, self.other_user)
        report.refresh_from_db()
        self.assertEqual((report.approved_by, report.approved_on_behalf_of), (self.other_user, self.mgr_user))
        self.assertIn(report, services.visible_reports(self.other_user))   # still visible after approving
        # expired delegations no longer count
        d.start_date = d.end_date = today - timedelta(days=1)
        d.save()
        other = self.pending(self.employee, self.emp_user)
        self.assertFalse(services.can_approve(self.other_user, other))

    def test_delegate_cannot_approve_own_report(self):
        from django.utils import timezone

        from .models import ApprovalDelegation
        today = timezone.localdate()
        ApprovalDelegation.objects.create(delegator=self.mgr_user, delegate=self.emp_user,
                                          start_date=today, end_date=today)
        report = self.pending(self.employee, self.emp_user)
        self.assertFalse(services.can_approve(self.emp_user, report))
        self.assertNotIn(self.emp_user, services.approval_recipients(report))

    def test_reminders(self):
        from datetime import timedelta

        from django.utils import timezone
        report = self.pending()
        ExpenseReport.objects.filter(pk=report.pk).update(submitted_at=timezone.now() - timedelta(days=4))
        before = len(self.mail.outbox)
        self.assertEqual(services.send_approval_reminders(), 1)
        self.assertEqual(self.mail.outbox[-1].to, ["employee@example.com"])
        self.assertIn("Reminder", self.mail.outbox[-1].subject)
        self.assertEqual(services.send_approval_reminders(), 0)            # not again today
        later = timezone.now() + timedelta(days=3, minutes=1)
        self.assertEqual(services.send_approval_reminders(now=later), 1)   # every N days
        self.assertEqual(len(self.mail.outbox), before + 2)

    def test_out_of_office_page(self):
        from datetime import timedelta

        from django.utils import timezone

        from .models import ApprovalDelegation
        self.client.force_login(self.mgr_user)
        url = reverse("expenses:delegations")
        today = timezone.localdate()
        resp = self.client.post(url, {"delegate": self.emp_user.pk, "start_date": today,
                                      "end_date": today - timedelta(days=1)})
        self.assertContains(resp, "must be on or after the start date")
        self.assertEqual(self.client.post(url, {"delegate": self.mgr_user.pk, "start_date": today,
                                                "end_date": today}).status_code, 200)  # not to self
        self.assertFalse(ApprovalDelegation.objects.exists())
        self.client.post(url, {"delegate": self.emp_user.pk, "start_date": today,
                               "end_date": today + timedelta(days=7), "reason": "Annual leave"})
        d = ApprovalDelegation.objects.get()
        self.assertEqual((d.delegator, d.delegate, d.reason), (self.mgr_user, self.emp_user, "Annual leave"))
        self.client.force_login(self.emp_user)
        self.client.post(reverse("expenses:select_employee"), {"employee": self.employee.pk})
        self.client.post(url, {"delete": d.pk})                             # not theirs to delete
        self.assertTrue(ApprovalDelegation.objects.exists())
        resp = self.client.get(reverse("expenses:approval_list"))
        self.assertContains(resp, "You are approving on behalf of")
        self.client.force_login(self.mgr_user)
        self.client.post(url, {"delete": d.pk})
        self.assertFalse(ApprovalDelegation.objects.exists())


class PolicyTests(BaseCase):
    def setUp(self):
        super().setUp()
        from .models import CategoryLimit
        CategoryLimit.objects.create(category=self.meals, currency=self.usd, max_amount=Decimal("100"))

    def report_with(self, **line):
        from .policy import check
        report = ExpenseReport.objects.create(employee=self.employee, purpose="Policy", **line.pop("report", {}))
        report.apply_employee_segments()
        report.save()
        report.lines.create(**{"category": self.meals, "amount": Decimal("50"), "currency": self.usd, **line})
        return report, check(report)

    def test_clean_report_passes(self):
        _, result = self.report_with()
        self.assertEqual(result.as_dict(), {"errors": [], "warnings": []})

    def test_future_dates_are_errors(self):
        from datetime import timedelta

        from django.utils import timezone
        tomorrow = timezone.localdate() + timedelta(days=1)
        _, result = self.report_with(expense_date=tomorrow, report={"tran_date": tomorrow})
        self.assertEqual(len(result.errors), 2)
        self.assertTrue(all("future" in e for e in result.errors))

    def test_max_age(self):
        from datetime import timedelta

        from django.utils import timezone
        old = timezone.localdate() - timedelta(days=91)
        with override_settings(EXPENSE_MAX_AGE_DAYS=90):
            _, result = self.report_with(expense_date=old)
            self.assertIn("older than 90 days", result.errors[0])
            _, result = self.report_with(expense_date=old + timedelta(days=2))
            self.assertEqual(result.errors, [])

    def test_closed_and_ap_locked_periods(self):
        import datetime
        for day, name in ((datetime.date(2026, 9, 15), "Sep 2026"), (datetime.date(2026, 10, 15), "Oct 2026")):
            _, result = self.report_with(expense_date=day, report={"tran_date": day})
            self.assertEqual(len(result.errors), 1, result.errors)
            self.assertIn(f"falls in {name}, which is closed", result.errors[0])
        _, result = self.report_with(expense_date=datetime.date(2026, 11, 2),
                                     report={"tran_date": datetime.date(2026, 11, 2)})
        self.assertEqual(result.errors, [])                       # Nov 2026 is open

    def test_limit_and_rate_warnings(self):
        _, result = self.report_with(amount=Decimal("120"))
        self.assertIn("over the Meals limit of 100.00 USD", result.warnings[0])
        import datetime
        eur = Currency.objects.get(symbol="EUR")
        _, result = self.report_with(currency=eur, exchange_rate=Decimal("1.30"),
                                     expense_date=datetime.date(2026, 11, 20))
        self.assertTrue(any("differs from NetSuite's 1.095" in w for w in result.warnings), result.warnings)
        _, result = self.report_with(currency=eur, exchange_rate=Decimal("1.10"),
                                     expense_date=datetime.date(2026, 11, 20))
        self.assertFalse(any("differs" in w for w in result.warnings))   # within 5%

    def test_duplicates(self):
        first, _ = self.report_with()
        second, result = self.report_with()
        self.assertIn(f"already in {first.reference}", result.warnings[0])
        # same employee in the other subsidiary counts too (same person)
        self.assertTrue(result.warnings)
        first.lines.create(category=self.meals, amount=Decimal("50"), currency=self.usd)
        from .policy import check
        self.assertTrue(any("already in this report" in w for w in check(first).warnings))

    def test_submit_blocked_by_errors_not_warnings(self):
        from datetime import timedelta

        from django.utils import timezone
        report, _ = self.report_with(amount=Decimal("500"))     # warning only
        services.submit(report, self.emp_user)
        self.assertEqual(report.status, "pending_approval")
        report, _ = self.report_with(expense_date=timezone.localdate() + timedelta(days=3))
        with self.assertRaisesMessage(ValidationError, "in the future"):
            services.submit(report, self.emp_user)

    def test_policy_shown_on_pages(self):
        report, _ = self.report_with(amount=Decimal("150"))
        services.submit(report, self.emp_user)
        self.client.force_login(self.mgr_user)
        resp = self.client.get(reverse("expenses:approval_list"))
        self.assertContains(resp, "bi-exclamation-triangle")
        resp = self.client.get(reverse("expenses:report_detail", args=[report.pk]))
        self.assertContains(resp, "over the Meals limit")

"""Role restrictions (NetSuite: Role → Restrictions) decide which of other people's reports a role sees."""
from datetime import date
from decimal import Decimal

from django.urls import reverse

from netsuite.client import MockNetSuiteClient
from netsuite.sync import pull_reference_data
from tenants.context import activate_role
from tenants.models import Membership, TenantRole
from tenants.testing import TenantTestCase, restrict, switch

from . import services
from .models import Currency, Department, Employee, ExpenseCategory, ExpenseReport, Location
from .tests import User


class RestrictionTests(TenantTestCase):
    """
    Departments: Sales > Sales East, Sales West; Engineering. Locations: Jakarta Office > Jakarta Warehouse.
    Viera (the viewer) works in Sales at the Jakarta Office.
    """

    def setUp(self):
        pull_reference_data(client=MockNetSuiteClient())
        d = {x.name: x for x in Department.objects.all()}
        loc = {x.name: x for x in Location.objects.all()}
        self.viewer = User.objects.create_user("viera@example.com", "viera@example.com", "pw")
        self.viewer_emp = self.employee("Viera", self.viewer, d["Sales"], loc["Jakarta Office"])
        self.reports = {
            "sales": self.report(self.employee("Sales rep", None, d["Sales"], loc["Headquarters"])),
            "east": self.report(self.employee("East rep", None, d["Sales East"], loc["Jakarta Warehouse"])),
            "eng": self.report(self.employee("Engineer", None, d["Engineering"], loc["Jakarta Office"])),
            "none": self.report(self.employee("No department", None, None, None)),
            "report_of_mine": self.report(self.employee("Direct report", None, d["Engineering"], None,
                                                        supervisor=self.viewer_emp)),
        }

    def employee(self, name, user, department, location, supervisor=None):
        n = Employee.objects.count() + 100
        return Employee.objects.create(ns_id=str(n), name=name, user=user, department=department,
                                       location=location, supervisor=supervisor,
                                       subsidiary=Employee.objects.exclude(subsidiary=None).first().subsidiary)

    def report(self, emp):
        r = ExpenseReport.objects.create(employee=emp, purpose=emp.name, tran_date=date(2026, 11, 20),
                                         status="pending_approval")
        r.apply_employee_segments()
        r.save()
        r.lines.create(category=ExpenseCategory.objects.get(name="Meals"), amount=Decimal("5"),
                       currency=Currency.objects.get(symbol="USD"))
        return r

    def seen(self, user=None):
        names = {r.pk: k for k, r in self.reports.items()}
        return {names[r.pk] for r in services.team_reports(user or User.objects.get(pk=self.viewer.pk))
                if r.pk in names}

    def test_none_sees_everything(self):
        restrict(self.viewer, "none")
        self.assertEqual(self.seen(), set(self.reports))

    def test_own_and_unassigned(self):
        restrict(self.viewer, "own_unassigned", "department")
        self.assertEqual(self.seen(), {"sales", "none"})

    def test_own_and_segment_subordinates(self):
        restrict(self.viewer, "segment_subordinates", "department")
        self.assertEqual(self.seen(), {"sales", "east"})            # Sales and the departments below it

    def test_own_and_employee_subordinates(self):
        restrict(self.viewer, "employee_subordinates")
        self.assertEqual(self.seen(), {"report_of_mine"})            # the supervisor hierarchy, as before

    def test_members_without_role_follow_the_hierarchy(self):
        self.assertEqual(self.seen(), {"report_of_mine"})

    def test_several_segments_must_all_match(self):
        restrict(self.viewer, "segment_subordinates", "department", "location")
        self.assertEqual(self.seen(), {"east"})                      # Sales East at the Jakarta Warehouse

    def test_segment_option_without_segments_shows_nothing_extra(self):
        restrict(self.viewer, "segment_subordinates")
        self.assertEqual(self.seen(), set())

    def test_own_and_approvals_always_visible(self):
        restrict(self.viewer, "own_unassigned", "department")
        mine = self.report(self.viewer_emp)
        self.assertIn(mine, services.visible_reports(self.viewer))
        self.assertNotIn(self.reports["eng"], services.visible_reports(User.objects.get(pk=self.viewer.pk)))

    def test_active_role_decides(self):
        wide = TenantRole.objects.create(name="Controller", restriction="none")
        narrow = TenantRole.objects.create(name="Sales lead", restriction="segment_subordinates")
        Membership.objects.get(user=self.viewer).roles.add(wide, narrow)
        self.assertEqual(self.seen(), set(self.reports))             # no role chosen: everything allowed
        token = activate_role(self.viewer, str(narrow.pk))
        try:
            self.assertEqual(self.seen(), {"sales", "east"})
        finally:
            from tenants.context import _role
            _role.reset(token)

    def test_segments_have_parents_from_netsuite(self):
        east = Department.objects.get(name="Sales East")
        self.assertEqual(east.parent.name, "Sales")
        self.assertEqual(Department.with_descendants({east.parent_id}),
                         {east.parent_id, east.pk, Department.objects.get(name="Sales West").pk})


class RoleEditorTests(TenantTestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("root", "root@example.com", "pw")
        self.client.force_login(self.admin)
        switch(self.client, self.tenant)

    def test_restrictions_tab(self):
        page = self.client.get(reverse("expenses:setup_add", args=["roles"])).content.decode()
        for text in ("Restrictions", "Own and unassigned", "Own and segment&#x27;s subordinates",
                     "Own and employee&#x27;s subordinates"):
            self.assertIn(text, page)
        url = reverse("expenses:setup_add", args=["roles"])
        bad = self.client.post(url, {"name": "Sales lead", "restriction": "segment_subordinates"})
        self.assertContains(bad, "Tick at least one segment")
        self.client.post(url, {"name": "Sales lead", "restriction": "segment_subordinates",
                               "restrict_department": "on", "restrict_location": "on"})
        role = TenantRole.objects.get(name="Sales lead")
        self.assertEqual((role.restriction, role.restricted_segments),
                         ("segment_subordinates", ["department", "location"]))

"""Portal Setup pages (instead of the Django admin), the sidebar menu, and report search."""
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import Permission
from django.urls import reverse
from rest_framework.test import APIClient

from .models import ApprovalRule, CategoryLimit, Department, ExpenseReport
from .setup import BY_KEY, SECTIONS
from .tests import BaseCase, User


from tenants.models import Membership, TenantRole
from tenants.testing import grant, switch


def login(client, user):
    """Log in and pick the first subsidiary when the user has several."""
    client.force_login(user)
    from .models import Employee
    emp = Employee.objects.filter(user=user).order_by("pk").first()
    if emp:
        client.post(reverse("expenses:select_employee"), {"employee": emp.pk})


class MenuTests(BaseCase):
    def menu_for(self, user):
        """{group label: [item labels]}; Setup sub-groups are flattened to their pages."""
        login(self.client, user)
        resp = self.client.get(reverse("expenses:report_list"))
        return {g["label"]: [c["label"] for i in g["items"] for c in (i.get("children") or [i])
                             if c["label"] != "Setup manager"] for g in resp.context["menu"]}

    def test_dashboard_is_first(self):
        login(self.client, self.emp_user)
        menu = self.client.get(reverse("expenses:report_list")).context["menu"]
        self.assertEqual([i["label"] for i in menu[0]["items"]], ["Dashboard"])
        self.assertEqual(menu[1]["label"], "Expense")

    def test_setup_is_grouped(self):
        admin = User.objects.create_superuser("root", "root@example.com", "pw")
        login(self.client, admin)
        setup = next(g for g in self.client.get(reverse("expenses:report_list")).context["menu"]
                     if g["label"] == "Setup")
        groups = {i["label"]: [c["label"] for c in i["children"]] for i in setup["items"] if i.get("children")}
        self.assertEqual(setup["items"][0]["label"], "Setup manager")
        self.assertEqual(groups["Approvals"], ["Approval rules", "Approval groups", "Out-of-office delegations"])
        self.assertIn("Budgets", groups["Expense policies"])
        self.assertEqual(groups["Corporate cards"], ["Corporate cards", "Card transactions"])
        resp = self.client.get(reverse("expenses:setup_manager"))
        self.assertContains(resp, "Expense policies")
        self.assertContains(resp, BY_KEY["budgets"].list_url())

    def test_employee_sees_expense_group_only(self):
        menu = self.menu_for(self.emp_user)
        self.assertIn("My reports", menu["Expense"])
        self.assertNotIn("Setup", menu)

    def test_one_permission_shows_setup_with_that_item(self):
        grant(self.emp_user, "view_categorylimit")
        menu = self.menu_for(self.emp_user)
        self.assertEqual(menu["Setup"], ["Category limits"])

    def test_any_action_counts(self):
        grant(self.emp_user, "delete_approvalgroup")
        self.assertEqual(self.menu_for(self.emp_user)["Setup"], ["Approval groups"])

    def test_superuser_sees_everything(self):
        admin = User.objects.create_superuser("root", "root@example.com", "pw")
        setup = self.menu_for(admin)["Setup"]
        for label in ("Approval rules", "Category limits", "Users", "Roles", "NetSuite data", "NetSuite integration"):
            self.assertIn(label, setup)

    def test_django_admin_only_for_superusers(self):
        login(self.client, self.emp_user)
        self.assertNotContains(self.client.get(reverse("expenses:report_list")), "Django admin")
        self.emp_user.is_staff = True                    # "staff" alone is not enough any more
        self.emp_user.save()
        self.assertNotContains(self.client.get(reverse("expenses:report_list")), "Django admin")
        self.assertNotEqual(self.client.get("/admin/").status_code, 200)   # sent to the admin login
        self.emp_user.is_superuser = True
        self.emp_user.save()
        self.assertContains(self.client.get(reverse("expenses:report_list")), "Django admin (fallback)")
        self.assertEqual(self.client.get("/admin/").status_code, 200)


class SetupPageTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser("root", "root@example.com", "pw")
        self.sales = Department.objects.get(name="Sales")

    def test_every_list_and_add_page_renders(self):
        self.client.force_login(self.admin)
        for section in SECTIONS:
            self.assertEqual(self.client.get(section.list_url()).status_code, 200, section.key)
            add = self.client.get(reverse("expenses:setup_add", args=[section.key]))
            self.assertEqual(add.status_code, 200 if section.form and section.can_add else 403, section.key)

    def test_no_permission_is_forbidden(self):
        login(self.client, self.emp_user)
        self.assertEqual(self.client.get(BY_KEY["category-limits"].list_url()).status_code, 403)
        self.assertEqual(self.client.get("/setup/nope/").status_code, 404)

    def test_create_category_limit_with_scope(self):
        user = grant(self.emp_user, "add_categorylimit")
        login(self.client, user)
        resp = self.client.post(reverse("expenses:setup_add", args=["category-limits"]), {
            "category": self.meals.pk, "currency": self.usd.pk, "max_amount": "75", "blocking": "on",
            "departments": [self.sales.pk]})
        self.assertRedirects(resp, BY_KEY["category-limits"].list_url(), fetch_redirect_response=False)
        limit = CategoryLimit.objects.get()
        self.assertTrue(limit.blocking)
        self.assertEqual(list(limit.departments.all()), [self.sales])

    def test_view_only_cannot_save_or_delete(self):
        limit = CategoryLimit.objects.create(category=self.meals, currency=self.usd, max_amount=Decimal("100"))
        user = grant(self.emp_user, "view_categorylimit")
        login(self.client, user)
        url = reverse("expenses:setup_edit", args=["category-limits", limit.pk])
        resp = self.client.get(url)
        self.assertContains(resp, "can view this category limit but not change it")
        self.assertNotContains(resp, "Delete category limit")
        self.client.post(url, {"category": self.meals.pk, "currency": self.usd.pk, "max_amount": "1"})
        limit.refresh_from_db()
        self.assertEqual(limit.max_amount, Decimal("100"))
        self.assertEqual(self.client.post(reverse("expenses:setup_delete", args=["category-limits", limit.pk]))
                         .status_code, 403)

    def test_approval_rule_with_steps(self):
        self.client.force_login(self.admin)
        url = reverse("expenses:setup_add", args=["approval-rules"])
        base = {"name": "Big ones", "priority": "5", "is_active": "on", "settlement": "any", "min_amount": "1000",
                "steps-INITIAL_FORMS": "0", "steps-MIN_NUM_FORMS": "1", "steps-MAX_NUM_FORMS": "1000"}
        resp = self.client.post(url, {**base, "steps-TOTAL_FORMS": "0"})
        self.assertEqual(resp.status_code, 200)              # a rule needs at least one step
        self.assertFalse(ApprovalRule.objects.exists())
        resp = self.client.post(url, {**base, "steps-TOTAL_FORMS": "2",
                                      "steps-0-sequence": "1", "steps-0-approver_type": "supervisor",
                                      "steps-0-supervisor_level": "1",
                                      "steps-1-sequence": "2", "steps-1-approver_type": "person",
                                      "steps-1-supervisor_level": "1"})
        self.assertContains(resp, "Choose the person.")      # model validation is shown
        resp = self.client.post(url, {**base, "steps-TOTAL_FORMS": "2",
                                      "steps-0-sequence": "1", "steps-0-approver_type": "supervisor",
                                      "steps-0-supervisor_level": "1",
                                      "steps-1-sequence": "2", "steps-1-approver_type": "person",
                                      "steps-1-user": self.mgr_user.pk, "steps-1-supervisor_level": "1"})
        self.assertRedirects(resp, reverse("expenses:approval_rules"), fetch_redirect_response=False)
        rule = ApprovalRule.objects.get()
        self.assertEqual([s.approver_type for s in rule.steps.all()], ["supervisor", "person"])
        self.assertContains(self.client.get(reverse("expenses:approval_rules")),
                            reverse("expenses:setup_edit", args=["approval-rules", rule.pk]))

    def test_netsuite_data_is_read_only(self):
        self.client.force_login(self.admin)
        url = reverse("expenses:setup_edit", args=["departments", self.sales.pk])
        self.assertContains(self.client.get(url), "From NetSuite.")     # only the document number prefix changes
        self.client.post(url, {"name": "Changed", "doc_number_prefix": "SLS"})
        self.sales.refresh_from_db()
        self.assertEqual((self.sales.name, self.sales.doc_number_prefix), ("Sales", "SLS"))
        self.assertEqual(self.client.post(reverse("expenses:setup_delete", args=["departments", self.sales.pk]))
                         .status_code, 403)

    def test_protected_delete_shows_message(self):
        from .models import ApprovalGroup, ApprovalRuleStep
        group = ApprovalGroup.objects.create(name="Treasury")
        rule = ApprovalRule.objects.create(name="R")
        ApprovalRuleStep.objects.create(rule=rule, approver_type="group", group=group)
        self.client.force_login(self.admin)
        resp = self.client.post(reverse("expenses:setup_delete", args=["approval-groups", group.pk]), follow=True)
        self.assertContains(resp, "still in use")
        self.assertTrue(ApprovalGroup.objects.filter(pk=group.pk).exists())


class UserAndRoleTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser("root", "root@example.com", "pw")
        self.manager = grant(self.mgr_user, "view_membership", "add_membership", "change_membership",
                             "view_tenantrole", "add_tenantrole", "change_tenantrole",
                             "view_categorylimit", "change_categorylimit")

    def membership(self, user):
        return Membership.objects.get(user=user)

    def test_admin_adds_new_person_with_role_and_password(self):
        role = TenantRole.objects.create(name="Approvers")
        self.client.force_login(self.admin)
        resp = self.client.post(reverse("expenses:setup_add", args=["users"]), {
            "email": "Newbie@Example.com", "is_active": "on", "roles": [role.pk],
            "password1": "A-long-pass-123", "password2": "A-long-pass-123"})
        self.assertEqual(resp.status_code, 302, resp.content[:2000])
        user = User.objects.get(email="newbie@example.com")
        self.assertEqual(user.username, "newbie@example.com")
        self.assertTrue(user.check_password("A-long-pass-123"))
        self.assertEqual(list(self.membership(user).roles.all()), [role])

    def test_existing_login_from_another_account_is_reused(self):
        other = self.other_account()
        from tenants.context import tenant_context
        with tenant_context(other):
            shared = User.objects.create_user("shared@example.com", "shared@example.com", "their-own-pw")
            Membership.objects.get_or_create(user=shared)
        self.client.force_login(self.admin)
        switch(self.client, self.tenant)
        resp = self.client.post(reverse("expenses:setup_add", args=["users"]),
                                {"email": "SHARED@example.com", "is_active": "on",
                                 "password1": "Overwrite-123!", "password2": "Overwrite-123!"}, follow=True)
        self.assertContains(resp, "already had a login")
        shared.refresh_from_db()
        self.assertTrue(shared.check_password("their-own-pw"))        # one account cannot change it
        self.assertEqual(Membership.all_tenants.filter(user=shared).count(), 2)

    def test_shared_login_details_are_read_only(self):
        other = self.other_account()
        Membership.all_tenants.create(tenant=other, user=self.emp_user)
        self.client.force_login(self.admin)
        switch(self.client, self.tenant)
        url = reverse("expenses:setup_edit", args=["users", self.membership(self.emp_user).pk])
        form = self.client.get(url).context["form"]
        self.assertTrue(form.fields["email"].disabled and form.fields["password1"].disabled)

    def test_cannot_remove_own_access(self):
        Membership.objects.filter(user=self.admin).update(is_admin=True)
        self.client.force_login(self.admin)
        resp = self.client.post(reverse("expenses:setup_edit", args=["users", self.membership(self.admin).pk]),
                                {"email": "root@example.com", "is_admin": "on"})
        self.assertContains(resp, "cannot remove your own access")

    def test_non_admin_cannot_touch_administrators(self):
        Membership.objects.filter(user=self.admin).update(is_admin=True)
        login(self.client, self.manager)
        url = reverse("expenses:setup_edit", args=["users", self.membership(self.admin).pk])
        self.assertEqual(self.client.get(url).status_code, 403)
        form = self.client.get(reverse("expenses:setup_add", args=["users"])).context["form"]
        self.assertTrue(form.fields["is_admin"].disabled)

    def test_role_editor_can_only_grant_own_permissions(self):
        role = TenantRole.objects.create(name="Mixed")
        sync = Permission.objects.get(codename="sync_expensereport")
        role.permissions.add(sync)                     # the manager does not hold this one
        mine = Permission.objects.get(codename="view_categorylimit")
        login(self.client, self.manager)
        url = reverse("expenses:setup_edit", args=["roles", role.pk])
        form = self.client.get(url).context["form"]
        self.assertNotIn(sync.pk, form.allowed_ids)
        delete_any = Permission.objects.get(codename="delete_expensereport")
        resp = self.client.post(url, {"name": "Mixed", "permissions": [mine.pk, delete_any.pk]})
        self.assertEqual(resp.status_code, 200)                       # not theirs to grant: refused
        self.assertEqual(set(role.permissions.all()), {sync})
        self.client.post(url, {"name": "Mixed", "permissions": [mine.pk]})
        self.assertEqual(set(role.permissions.all()), {sync, mine})   # kept sync, which they cannot see

    def test_role_with_permissions_outside_yours_cannot_be_assigned(self):
        big = TenantRole.objects.create(name="Big")
        big.permissions.add(Permission.objects.get(codename="sync_expensereport"))
        small = TenantRole.objects.create(name="Small")
        small.permissions.add(Permission.objects.get(codename="view_categorylimit"))
        login(self.client, self.manager)
        form = self.client.get(reverse("expenses:setup_add", args=["users"])).context["form"]
        self.assertIn(small, form.fields["roles"].queryset)
        self.assertNotIn(big, form.fields["roles"].queryset)


class ReportSearchTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.a = self.make_report(tran_date=date(2026, 11, 5))
        self.b = self.make_report(tran_date=date(2026, 11, 20))
        ExpenseReport.objects.filter(pk=self.b.pk).update(ns_tran_id="EXP-7781")
        self.client.force_login(self.emp_user)
        self.client.post(reverse("expenses:select_employee"), {"employee": self.employee.pk})

    def found(self, **params):
        resp = self.client.get(reverse("expenses:report_list"), params)
        return {r.pk for r in resp.context["reports"]}

    def test_portal_reference(self):
        self.assertEqual(self.found(number=f"ER-{self.a.pk:05d}"), {self.a.pk})
        self.assertEqual(self.found(number=f"er{self.a.pk}"), {self.a.pk})
        self.assertIn(self.a.pk, self.found(number=str(self.a.pk)))   # digits also match NetSuite numbers

    def test_netsuite_number_partial(self):
        self.assertEqual(self.found(number="exp-778"), {self.b.pk})
        self.assertEqual(self.found(number="nothing"), set())

    def test_date_range(self):
        self.assertEqual(self.found(date_from="2026-11-10"), {self.b.pk})
        self.assertEqual(self.found(date_to="2026-11-10"), {self.a.pk})
        self.assertEqual(self.found(date_from="2026-11-01", date_to="2026-11-30"), {self.a.pk, self.b.pk})

    def test_bad_range_shows_error_and_filters_nothing(self):
        resp = self.client.get(reverse("expenses:report_list"), {"date_from": "2026-12-01", "date_to": "2026-01-01"})
        self.assertContains(resp, "must be on or after")
        self.assertEqual(len(resp.context["reports"]), 2)

    def test_search_on_team_and_approvals(self):
        from . import services
        services.submit(self.a, self.emp_user)
        services.submit(self.b, self.emp_user)
        ExpenseReport.objects.filter(pk=self.b.pk).update(ns_tran_id="EXP-7781")
        self.client.force_login(self.mgr_user)
        for name in ("team_list", "approval_list"):
            resp = self.client.get(reverse(f"expenses:{name}"), {"number": "EXP-7781"})
            self.assertEqual([r.pk for r in resp.context["reports"]], [self.b.pk], name)

    def test_api(self):
        api = APIClient()
        api.force_authenticate(self.emp_user)
        data = api.get("/api/v1/reports/", {"number": "EXP-7781"}).data
        rows = data["results"] if isinstance(data, dict) else data
        self.assertEqual([r["id"] for r in rows], [self.b.pk])
        data = api.get("/api/v1/reports/", {"date_from": "2026-11-01", "date_to": "2026-11-10"}).data
        rows = data["results"] if isinstance(data, dict) else data
        self.assertEqual([r["id"] for r in rows], [self.a.pk])
        self.assertEqual(api.get("/api/v1/reports/", {"date_from": "bad"}).status_code, 400)


class FinanceGroupTests(BaseCase):
    def test_migration_created_the_finance_group(self):
        from .models import ApprovalGroup
        self.assertIsNotNone(ApprovalGroup.finance())

    def test_only_one_finance_group(self):
        from .models import ApprovalGroup
        old = ApprovalGroup.finance()
        new = ApprovalGroup.objects.create(name="Accounts Payable", is_finance=True)
        self.assertEqual(ApprovalGroup.finance(), new)
        old.refresh_from_db()
        self.assertFalse(old.is_finance)

    def test_finance_group_cannot_be_deleted(self):
        from .models import ApprovalGroup
        admin = User.objects.create_superuser("root", "root@example.com", "pw")
        self.client.force_login(admin)
        group = ApprovalGroup.finance()
        resp = self.client.post(reverse("expenses:setup_delete", args=["approval-groups", group.pk]), follow=True)
        self.assertContains(resp, "is the Finance group")
        self.assertTrue(ApprovalGroup.objects.filter(pk=group.pk).exists())

    def test_warning_when_finance_group_is_empty(self):
        admin = User.objects.create_superuser("root", "root@example.com", "pw")
        self.client.force_login(admin)
        self.assertContains(self.client.get(reverse("expenses:approval_rules")), "has no active members")

    def test_restriction_none_is_visibility_only(self):
        from tenants.testing import restrict

        from . import services
        user = restrict(self.other_user, "none")
        report = self.make_report()
        services.submit(report, self.emp_user)
        self.assertIn(report, services.visible_reports(user))
        self.assertFalse(services.can_approve(user, report))


class RolePermissionGroupsTests(BaseCase):
    def test_grouped_like_netsuite_and_parts_follow_parent(self):
        admin = User.objects.create_superuser("root", "root@example.com", "pw")
        self.client.force_login(admin)
        from tenants.testing import switch
        switch(self.client, self.tenant)
        form = self.client.get(reverse("expenses:setup_add", args=["roles"])).context["form"]
        groups = {g["label"]: [r["label"] for r in g["rows"]] for g in form.permission_grid}
        self.assertEqual(list(groups)[:3], ["Transactions", "Lists", "Setup"])
        self.assertIn("Expense reports", groups["Transactions"])
        self.assertIn("Departments", groups["Lists"])
        self.assertIn("Approval rules", groups["Setup"])
        self.assertNotIn("Approval rule steps", sum(groups.values(), []))     # follows Approval rules
        change_rule = Permission.objects.get(codename="change_approvalrule")
        self.client.post(reverse("expenses:setup_add", args=["roles"]),
                         {"name": "Routing", "permissions": [change_rule.pk]})
        codenames = set(TenantRole.objects.get(name="Routing").permissions.values_list("codename", flat=True))
        self.assertEqual(codenames, {"change_approvalrule", "change_approvalrulestep"})


class SegmentTreeTests(BaseCase):
    """Departments, classes, locations and subsidiaries are listed as a tree, children indented."""

    def test_children_follow_their_parent_indented(self):
        from .models import tree_order

        self.client.force_login(User.objects.create_superuser("root", "root@example.com", "pw"))
        html = self.client.get(reverse("expenses:setup_list", args=["departments"])).content.decode()
        order = [html.index(f">{name}</a>") for name in ("Engineering", "Finance", "Sales", "Sales East", "Sales West")]
        self.assertEqual(order, sorted(order))
        self.assertIn('style="padding-left: 20px"', html)
        sub = self.client.get(reverse("expenses:setup_list", args=["subsidiaries"])).content.decode()
        self.assertLess(sub.index(">Parent Company</a>"), sub.index(">Indonesia Operations</a>"))  # parent from NetSuite
        # a filtered list keeps the depth; a loop in the data does not hang
        east = Department.objects.get(name="Sales East")
        Department.objects.filter(name="Sales").update(parent=east)
        self.assertEqual([d.tree_depth for d in tree_order(Department, [east])], [1])

    def test_segment_checklists_are_indented_trees(self):
        from .models import CategoryLimit  # noqa: F401  (the form's model)

        self.client.force_login(User.objects.create_superuser("root2", "root2@example.com", "pw"))
        html = self.client.get(reverse("expenses:setup_add", args=["category-limits"])).content.decode()
        order = [html.index(f"{name}</span>") for name in ("Engineering", "Finance", "Sales", "Sales East", "Sales West")]
        self.assertEqual(order, sorted(order))
        self.assertIn('bi-arrow-return-right', html)
        self.assertEqual(html.count("checklist checklist-tree"), 3)          # one column for each segment
        self.assertLess(html.index("Jakarta Office"), html.index("Jakarta Warehouse"))

    def test_segment_dropdowns_are_indented_trees(self):
        self.client.force_login(User.objects.create_superuser("root3", "root3@example.com", "pw"))
        html = self.client.get(reverse("expenses:setup_add", args=["approval-rules"])).content.decode()
        sales, east = html.index(">Sales</option>"), html.index("  ↳ Sales East</option>")
        self.assertLess(sales, east)
        self.assertLess(html.index(">Parent Company</option>"), html.index("↳ Indonesia Operations</option>"))
        self.assertIn("↳ Jakarta Warehouse</option>", html)

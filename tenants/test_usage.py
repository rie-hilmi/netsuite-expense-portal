"""Plans and usage: estimated bill, monthly figures, the user limit, the system owner's admin views."""
from decimal import Decimal
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from .models import Membership, Plan, UsageMonth
from .testing import TenantTestCase
from .usage import compute, month_start, record, user_limit_problem

User = get_user_model()


class UsageTests(TenantTestCase):
    def setUp(self):
        self.plan = Plan.objects.create(name="Starter", monthly_price=Decimal("49"), included_users=2,
                                        price_per_extra_user=Decimal("5"), max_users=3)
        self.tenant.plan = self.plan
        self.tenant.save()

    def test_bill(self):
        self.assertEqual(self.plan.bill(1), Decimal("49.00"))
        self.assertEqual(self.plan.bill(5), Decimal("64.00"))           # 3 extra × 5

    def test_monthly_figures(self):
        a = User.objects.create_user("a", "a@example.com", "pw")
        User.objects.create_user("b", "b@example.com", "pw")
        Membership.objects.filter(user=a).update(last_used_at=timezone.now())    # opened the account this month
        figures = compute(self.tenant, timezone.localdate())
        self.assertEqual((figures["members"], figures["active_users"]), (2, 1))
        usage = record(self.tenant)
        self.assertEqual((usage.month, usage.estimated_bill, usage.plan_name),
                         (month_start(timezone.localdate()), Decimal("49.00"), "Starter"))
        out = StringIO()
        call_command("record_usage", account="test", stdout=out)
        self.assertIn("1 active users", out.getvalue())
        self.assertEqual(UsageMonth.objects.count(), 1)

    def test_user_limit(self):
        for n in range(3):
            User.objects.create_user(f"u{n}", f"u{n}@example.com", "pw")
        self.assertIn("allows 3 users", user_limit_problem(self.tenant))
        admin = User.objects.create_superuser("root", "root@example.com", "pw")
        Membership.objects.filter(user=admin).update(is_active=False)    # the superuser is not counted here
        self.client.force_login(admin)
        resp = self.client.post(reverse("expenses:setup_add", args=["users"]), {
            "email": "new@example.com", "first_name": "New", "is_active": "on",
            "password1": "A-good-pass-123", "password2": "A-good-pass-123"})
        self.assertContains(resp, "The Starter plan allows 3 users")


class AdminTests(TenantTestCase):
    def test_system_owner_views(self):
        plan = Plan.objects.create(name="Business", monthly_price=Decimal("199"))
        self.tenant.plan = plan
        self.tenant.save()
        record(self.tenant)
        self.client.force_login(User.objects.create_superuser("root", "root@example.com", "pw"))
        self.assertContains(self.client.get("/admin/tenants/plan/"), "Business")
        listing = self.client.get("/admin/tenants/tenant/")
        self.assertContains(listing, "Estimated bill")
        self.assertContains(listing, "199.00 USD")
        self.assertContains(self.client.get(f"/admin/tenants/tenant/{self.tenant.pk}/change/"), "Usage by month")
        resp = self.client.post("/admin/tenants/usagemonth/", {
            "action": "export_csv", "_selected_action": list(UsageMonth.objects.values_list("pk", flat=True))})
        self.assertEqual(resp["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn("Test Company,test,", resp.content.decode())

    def test_account_settings_shows_the_plan(self):
        plan = Plan.objects.create(name="Starter", max_users=25)
        self.tenant.plan, self.tenant.trial_ends_on = plan, timezone.localdate()
        self.tenant.save()
        admin = User.objects.create_user("ada", "ada@example.com", "pw")
        Membership.objects.filter(user=admin).update(is_admin=True)
        self.client.force_login(admin)
        page = self.client.get(reverse("tenants:account_settings"))
        self.assertContains(page, "Plan and usage")
        title = page.content.decode().split("<title>")[1].split("</title>")[0]
        self.assertNotIn("Plan and usage", title)                     # in the page, not the title
        self.assertContains(page, "Starter")
        self.assertContains(page, "1 of 25")

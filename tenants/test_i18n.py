"""Languages and local formats (tenants/i18n.py)."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core import mail
from django.urls import reverse
from django.utils import translation

from .i18n import language_for, set_user_language
from .models import Membership
from .testing import TenantTestCase

User = get_user_model()


class LanguageTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("ani@example.com", "ani@example.com", "pw-123456789")

    def test_browser_language_before_sign_in(self):
        r = self.client.get(reverse("login"), HTTP_ACCEPT_LANGUAGE="id")
        self.assertContains(r, "Masuk dengan single sign-on")
        self.assertEqual(r["Content-Language"], "id")
        r = self.client.get(reverse("login"), HTTP_ACCEPT_LANGUAGE="en")
        self.assertContains(r, "Sign in with single sign-on")

    def test_language_cookie_from_switcher(self):
        r = self.client.post(reverse("set_language"), {"language": "id", "next": reverse("login")})
        self.assertRedirects(r, reverse("login"), fetch_redirect_response=False)
        self.assertContains(self.client.get(reverse("login")), "Lupa kata sandi?")

    def test_account_default_then_personal_choice(self):
        self.client.force_login(self.user)
        self.tenant.language = "id"
        self.tenant.save()
        r = self.client.get(reverse("expenses:report_list"))
        self.assertContains(r, "Laporan saya")                     # sidebar
        set_user_language(self.user, "en")
        r = self.client.get(reverse("expenses:report_list"), HTTP_ACCEPT_LANGUAGE="id")
        self.assertContains(r, "My reports")
        self.client.post(reverse("set_language"), {"language": ""})   # back to the account default
        self.assertContains(self.client.get(reverse("expenses:report_list")), "Laporan saya")

    def test_language_for(self):
        self.assertEqual(language_for(self.user, self.tenant), "en")
        self.tenant.language = "id"
        self.assertEqual(language_for(self.user, self.tenant), "id")
        set_user_language(self.user, "en")
        self.assertEqual(language_for(self.user, self.tenant), "en")
        self.assertEqual(language_for(None, self.tenant), "id")

    def test_security_page_language_card(self):
        self.client.force_login(self.user)
        r = self.client.get(reverse("security"))
        self.assertContains(r, "Bahasa Indonesia")
        self.assertContains(r, "Account default (English)")

    def test_local_formats(self):
        from expenses.policy import _d, _money

        from datetime import date

        with translation.override("id"):
            self.assertEqual(_money(Decimal("1234567.5"), "IDR"), "1.234.567,50 IDR")
            self.assertEqual(_d(date(2026, 8, 17)), "17 Agu 2026")
        with translation.override("en"):
            self.assertEqual(_money(Decimal("1234567.5"), "USD"), "1,234,567.50 USD")

    def test_invitation_in_recipient_language(self):
        from expenses.onboarding import send_invitation

        set_user_language(self.user, "id")
        send_invitation(self.user.pk, self.tenant.pk, self.user.pk, True)
        self.assertIn("Anda diundang", mail.outbox[-1].subject)
        self.assertIn("Atur kata sandi", mail.outbox[-1].body)

    def test_all_messages_translated(self):
        """Every string has an Indonesian translation (run makemessages, translate, compilemessages)."""
        import re

        from django.conf import settings

        text = (settings.BASE_DIR / "locale" / "id" / "LC_MESSAGES" / "django.po").read_text()
        entries = text.split("\n\n")[1:]
        empty = [e for e in entries if re.search(r'^msgstr(\[0\])? ""\s*$', e, re.M | re.S)
                 and not re.search(r'^msgstr(\[0\])? ""\n"', e, re.M)]
        self.assertEqual(empty, [])
        self.assertNotIn("#, fuzzy", text.split("\n\n", 1)[1])
        self.assertTrue((settings.BASE_DIR / "locale" / "id" / "LC_MESSAGES" / "django.mo").exists())

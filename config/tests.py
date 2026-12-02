"""Content Security Policy (config/csp.py)."""
import re
from pathlib import Path

from django.conf import settings
from django.test import TestCase, override_settings


class CspTests(TestCase):
    def test_header_and_nonce(self):
        r = self.client.get("/accounts/login/")
        header = r["Content-Security-Policy"]
        nonce = re.search(r"'nonce-([^']+)'", header).group(1)
        self.assertIn("frame-ancestors 'none'", header)
        self.assertIn("object-src 'none'", header)
        scripts = re.findall(r"<script([^>]*)>", r.content.decode())
        inline = [s for s in scripts if "src=" not in s]
        self.assertTrue(inline)
        for attrs in inline:
            self.assertIn(f'nonce="{nonce}"', attrs)
        self.assertNotEqual(nonce, re.search(r"'nonce-([^']+)'",
                                             self.client.get("/accounts/login/")["Content-Security-Policy"]).group(1))

    @override_settings(CSP_REPORT_ONLY=True)
    def test_report_only(self):
        r = self.client.get("/accounts/login/")
        self.assertIn("Content-Security-Policy-Report-Only", r)
        self.assertNotIn("Content-Security-Policy", r)

    def test_not_on_json(self):
        self.assertNotIn("Content-Security-Policy", self.client.get("/healthz/"))

    def test_report_endpoint(self):
        with self.assertLogs("security.csp", "WARNING") as logs:
            r = self.client.post("/csp-report/", data='{"csp-report": {"violated-directive": "script-src", '
                                 '"blocked-uri": "inline", "document-uri": "https://x/reports/?q=secret"}}',
                                 content_type="application/csp-report")
        self.assertEqual(r.status_code, 204)
        self.assertNotIn("secret", logs.output[0])
        self.assertEqual(self.client.post("/csp-report/", data="not json", content_type="text/plain").status_code, 204)

    def test_no_inline_event_handlers_in_templates(self):
        """onclick= etc. are blocked by the policy: use data-confirm / data-href / data-autosubmit instead."""
        bad = []
        for folder in [settings.BASE_DIR / "templates", settings.BASE_DIR / "expenses", settings.BASE_DIR / "tenants"]:
            for path in Path(folder).rglob("*.html"):
                if "emails" in path.parts:
                    continue
                text = path.read_text()
                if re.search(r"\son[a-z]+=\"", text):
                    bad.append(str(path))
                for attrs in re.findall(r"<script([^>]*)>", text):
                    if "src=" not in attrs and "csp_nonce" not in attrs and "json" not in attrs:
                        bad.append(f"{path}: <script{attrs}>")
        self.assertEqual(bad, [])

"""
Content Security Policy: the browser runs only ClaimBucket's own scripts.

* Scripts: files from this site, and inline <script> blocks that carry this request's nonce
  (`<script nonce="{{ csp_nonce }}">`). Inline event handlers (onclick=…) are not allowed: use the
  data attributes handled in templates/base.html (data-confirm, data-autosubmit, data-href, data-select-all).
* Everything else (styles, fonts, images, connections, forms) only from this site; images also from
  data:/blob: (QR codes, receipt previews). Nothing may frame the site.
* CSP_REPORT_ONLY=true reports violations without blocking (try this first after a change); reports are
  logged by `csp_report` (as warnings in the app log).
"""
import json
import logging
import secrets

from django.conf import settings
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

logger = logging.getLogger("security.csp")


def policy(nonce: str, form_action=()) -> str:
    extra_img = " ".join(settings.CSP_EXTRA_IMG_SRC)
    forms = " ".join(["'self'", *form_action])
    directives = [
        "default-src 'self'",
        f"script-src 'self' 'nonce-{nonce}'",
        "style-src 'self' 'unsafe-inline'",          # style="" attributes; no script can run from CSS
        f"img-src 'self' data: blob:{' ' + extra_img if extra_img else ''}",
        "font-src 'self'",
        "connect-src 'self'",
        "worker-src 'self' blob:",          # the API docs (Redoc) use a worker
        "object-src 'none'",
        "base-uri 'self'",
        f"form-action {forms}",                       # + the SSO provider while redirecting to it
        "frame-ancestors 'none'",
        "report-uri /csp-report/",
    ]
    return "; ".join(directives)


class ContentSecurityPolicyMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.csp_nonce = secrets.token_urlsafe(16)
        response = self.get_response(request)
        if settings.CSP_ENABLED and "text/html" in response.get("Content-Type", ""):
            header = ("Content-Security-Policy-Report-Only" if settings.CSP_REPORT_ONLY
                      else "Content-Security-Policy")
            response.setdefault(header, policy(request.csp_nonce, getattr(request, "csp_form_action", ())))
        return response


def nonce(request):
    """Context processor: {{ csp_nonce }} for inline <script> blocks."""
    return {"csp_nonce": getattr(request, "csp_nonce", "")}


@csrf_exempt
@require_POST
def csp_report(request):
    """Browsers post violations here. Logged (no personal data beyond the page URL), never stored."""
    try:
        body = json.loads(request.body[:10000] or b"{}")
        report = body.get("csp-report", body)
        logger.warning("CSP violation: %s blocked %s on %s", report.get("violated-directive")
                       or report.get("effectiveDirective"), report.get("blocked-uri") or report.get("blockedURL"),
                       (report.get("document-uri") or report.get("documentURL") or "").split("?")[0])
    except Exception:  # noqa: BLE001 - a bad report is ignored
        pass
    return HttpResponse(status=204)

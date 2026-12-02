"""
Languages: English and Bahasa Indonesia (add more in settings.LANGUAGES plus a locale/<code> folder).

* Web pages: the person's own choice (`UserSettings.language`, set on Security & language), else the active
  account's default language (`Tenant.language`, Account settings), else the browser's Accept-Language.
* E-mails: the recipient's language, worked out the same way (`language_for`).
* Dates and numbers follow the language (Django's locale formats: 1,234.50 in English, 1.234,50 in
  Indonesian). Form fields and values read by scripts stay unlocalized.
"""
from django.conf import settings
from django.utils import translation

CODES = {code for code, _ in settings.LANGUAGES}


def user_language(user) -> str:
    if user is None or not getattr(user, "pk", None):
        return ""
    cached = getattr(user, "_language_cache", None)
    if cached is None:
        from .models import UserSettings

        cached = UserSettings.objects.filter(user_id=user.pk).values_list("language", flat=True).first() or ""
        user._language_cache = cached
    return cached if cached in CODES else ""


def language_for(user, tenant=None) -> str:
    """The language to use for this person (e-mails, background work)."""
    if tenant is None:
        from .context import get_current_tenant

        tenant = get_current_tenant()
    return user_language(user) or (tenant.language if tenant is not None and tenant.language in CODES else "") \
        or settings.LANGUAGE_CODE


def set_user_language(user, code):
    from .models import UserSettings

    UserSettings.objects.update_or_create(user=user, defaults={"language": code if code in CODES else ""})
    user._language_cache = code if code in CODES else ""


class LanguageMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        tenant = getattr(request, "tenant", None)
        code = user_language(user) if user is not None and user.is_authenticated else ""
        if not code and tenant is not None and tenant.language in CODES:
            code = tenant.language
        if not code:
            code = translation.get_language_from_request(request)
        translation.activate(code)
        request.LANGUAGE_CODE = translation.get_language()
        response = self.get_response(request)
        response.headers.setdefault("Content-Language", request.LANGUAGE_CODE)
        patch = response.get("Vary", "")
        if "Accept-Language" not in patch:
            response["Vary"] = f"{patch}, Accept-Language" if patch else "Accept-Language"
        translation.deactivate()
        return response


def set_language(request):
    """POST language=<code>: remembered for the login (every device) and in a cookie (before signing in)."""
    from django.http import HttpResponseRedirect
    from django.utils.http import url_has_allowed_host_and_scheme

    code = request.POST.get("language", "")
    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER") or "/"
    if not url_has_allowed_host_and_scheme(next_url, {request.get_host()}, request.is_secure()):
        next_url = "/"
    response = HttpResponseRedirect(next_url)
    if request.method == "POST" and (code in CODES or code == ""):
        if request.user.is_authenticated:
            set_user_language(request.user, code)
        if code:
            response.set_cookie(settings.LANGUAGE_COOKIE_NAME, code, max_age=365 * 86400, samesite="Lax",
                                secure=request.is_secure())
        else:
            response.delete_cookie(settings.LANGUAGE_COOKIE_NAME)
    return response

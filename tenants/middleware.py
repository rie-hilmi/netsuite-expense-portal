"""
Activates the user's account and role for each web request.

The choice lives in the session ("account:role"). With one choice it is picked
automatically; with several, the last one used is the default and the user can
switch on the "Change role" page. API calls (JWT) choose with the X-Role header
(see api/authentication.py).
"""
from django.shortcuts import redirect
from django.urls import reverse

from . import roles
from .context import _current, _role, activate_time_zone

SESSION_KEY = "tenant_role"
OPEN_PATHS = ("/accounts/", "/static/", "/media/", "/healthz", "/api/", "/admin/", "/switch-role/", "/no-access/")


def set_choice(request, choice):
    request.session[SESSION_KEY] = choice.key
    from expenses.employee_context import SESSION_KEY as EMPLOYEE_KEY

    request.session.pop(EMPLOYEE_KEY, None)        # the subsidiary is chosen again in the new account
    roles.remember(request.user, choice)


class TenantMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token, role_token = _current.set(None), _role.set(None)
        request.tenant, request.role_choice, request.role_choices = None, None, []
        try:
            user = getattr(request, "user", None)
            if user is not None and user.is_authenticated:
                choices = roles.choices_for(user)
                request.role_choices = choices
                choice = roles.find(user, request.session.get(SESSION_KEY, ""), choices)
                if choice is None and choices:
                    choice = roles.default_choice(user, choices)
                    set_choice(request, choice)
                if choice is not None:
                    request.tenant, request.role_choice = choice.tenant, choice
                    _current.set(choice.tenant)
                    activate_time_zone(choice.tenant)
                    _role.set((user.pk, choice.role_key))
                elif not user.is_superuser and not request.path.startswith(OPEN_PATHS):
                    return redirect(reverse("tenants:no_access"))
            return self.get_response(request)
        finally:
            _role.reset(role_token)
            _current.reset(token)
            activate_time_zone(None)

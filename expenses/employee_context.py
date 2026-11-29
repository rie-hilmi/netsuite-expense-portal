"""
Which NetSuite employee record (and therefore which subsidiary) the logged-in
user is currently working as.

The choice is stored in the session. It is cleared on every login, so users
linked to several employee records are asked to pick a subsidiary each time
they sign in. Users with a single record are switched to it automatically.
"""
from django.contrib.auth.signals import user_logged_in
from django.dispatch import receiver
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import urlencode

SESSION_KEY = "active_employee_id"


def employees_for(user):
    if not user.is_authenticated:
        from .models import Employee

        return Employee.objects.none()
    return user.employees.filter(is_active=True).select_related("subsidiary", "subsidiary__currency")


def set_active_employee(request, employee):
    request.session[SESSION_KEY] = employee.pk
    request.employee = employee


@receiver(user_logged_in)
def _reset_on_login(sender, request, user, **kwargs):
    if request is not None:
        request.session.pop(SESSION_KEY, None)


class ActiveEmployeeMiddleware:
    """Sets request.employee / request.employee_choices and enforces a subsidiary choice."""

    EXEMPT_URL_NAMES = ("expenses:select_employee", "logout", "login", "tenants:switch_role", "tenants:no_access")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from tenants.context import get_current_tenant

        request.employee = None
        request.employee_choices = []
        if request.user.is_authenticated and get_current_tenant() is not None:   # employees belong to a company
            choices = list(employees_for(request.user))
            request.employee_choices = choices
            selected = request.session.get(SESSION_KEY)
            employee = next((e for e in choices if e.pk == selected), None)
            if employee is None and len(choices) == 1:
                employee = choices[0]
                request.session[SESSION_KEY] = employee.pk
            elif employee is None and selected is not None:
                request.session.pop(SESSION_KEY, None)  # record deactivated or unlinked
            request.employee = employee

            if employee is None and len(choices) > 1 and not self._exempt(request.path):
                url = reverse("expenses:select_employee")
                if request.method == "GET":
                    url += "?" + urlencode({"next": request.get_full_path()})
                return redirect(url)
        return self.get_response(request)

    def _exempt(self, path):
        from django.conf import settings

        prefixes = [reverse(name) for name in self.EXEMPT_URL_NAMES]
        prefixes += [reverse("admin:index"), settings.STATIC_URL, settings.MEDIA_URL, "/api/", "/healthz/"]
        return any(path.startswith(p if p.startswith("/") else "/" + p) for p in prefixes)

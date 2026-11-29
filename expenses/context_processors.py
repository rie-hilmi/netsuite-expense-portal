from django.conf import settings


def portal(request):
    ctx = {
        "netsuite_mode": request.tenant.netsuite.auth_mode if getattr(request, "tenant", None) else "",
        "tenant": getattr(request, "tenant", None),
        "role_choice": getattr(request, "role_choice", None),
        "role_choice_count": len(getattr(request, "role_choices", [])),
        "active_employee": getattr(request, "employee", None),
        "employee_choice_count": len(getattr(request, "employee_choices", [])),
    }
    if getattr(request, "user", None) and request.user.is_authenticated and getattr(request, "tenant", None):
        from .services import is_finance, reports_awaiting, subordinate_employee_ids

        ctx["approval_count"] = reports_awaiting(request.user).count()
        ctx["has_team"] = is_finance(request.user) or bool(subordinate_employee_ids(request.user))
        from .setup import menu

        ctx["menu"] = menu(request, ctx["approval_count"], ctx["has_team"])
    return ctx

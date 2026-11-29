from django.conf import settings


def portal(request):
    ctx = {
        "netsuite_mode": settings.NETSUITE["AUTH_MODE"],
        "active_employee": getattr(request, "employee", None),
        "employee_choice_count": len(getattr(request, "employee_choices", [])),
    }
    if getattr(request, "user", None) and request.user.is_authenticated:
        from .services import is_finance, reports_awaiting, subordinate_employee_ids

        ctx["approval_count"] = reports_awaiting(request.user).count()
        ctx["has_team"] = is_finance(request.user) or bool(subordinate_employee_ids(request.user))
        from .setup import menu

        ctx["menu"] = menu(request, ctx["approval_count"], ctx["has_team"])
    return ctx

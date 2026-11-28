from django.conf import settings


def portal(request):
    ctx = {
        "netsuite_mode": settings.NETSUITE["AUTH_MODE"],
        "active_employee": getattr(request, "employee", None),
        "employee_choice_count": len(getattr(request, "employee_choices", [])),
    }
    if getattr(request, "user", None) and request.user.is_authenticated:
        from .services import reports_awaiting

        ctx["approval_count"] = reports_awaiting(request.user).count()
    return ctx

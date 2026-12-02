

def portal(request):
    from tenants.features import all_flags

    from .local_formats import separators

    ctx = {
        "number_separators": separators(),
        "features": all_flags(getattr(request, "tenant", None)),
        "netsuite_mode": request.tenant.netsuite.auth_mode if getattr(request, "tenant", None) else "",
        "tenant": getattr(request, "tenant", None),
        "role_choice": getattr(request, "role_choice", None),
        "role_choice_count": len(getattr(request, "role_choices", [])),
        "active_employee": getattr(request, "employee", None),
        "employee_choice_count": len(getattr(request, "employee_choices", [])),
    }
    if getattr(request, "user", None) and request.user.is_authenticated and getattr(request, "tenant", None):
        from .services import has_team, reports_awaiting

        ctx["approval_count"] = reports_awaiting(request.user).count()
        from tenants.models import EmailSuppression

        ctx["my_email_bounces"] = bool(request.user.email) and EmailSuppression.objects.filter(
            email=request.user.email.lower()).exists()
        ctx["has_team"] = has_team(request.user)
        from .setup import menu

        from .setup import is_account_admin

        if is_account_admin(request.user):
            from .onboarding import progress

            ctx["onboarding"] = progress(request)
        ctx["menu"] = menu(request, ctx["approval_count"], ctx["has_team"], ctx.get("onboarding"))
    ctx["account_menu"] = account_menu(request)
    return ctx


def account_menu(request):
    """NetSuite-style user menu: roles in this account, then the other accounts (default role of each)."""
    current = getattr(request, "role_choice", None)
    choices = getattr(request, "role_choices", None) or []
    if current is None:
        return None
    from tenants.models import Membership, NetSuiteConnection

    last_role = dict(Membership.all_tenants.filter(user=request.user).values_list("tenant_id", "last_role_key"))
    others, seen = [], set()
    for c in choices:
        if c.tenant.pk == current.tenant.pk or c.tenant.pk in seen:
            continue
        seen.add(c.tenant.pk)
        same = [x for x in choices if x.tenant.pk == c.tenant.pk]
        default = next((x for x in same if x.role_key == last_role.get(c.tenant.pk)), same[0])
        others.append({"tenant": c.tenant, "key": default.key, "role": default.role_name, "badge": ""})
    connections = {row["tenant_id"]: row for row in NetSuiteConnection.objects.filter(
        tenant_id__in=[o["tenant"].pk for o in others]).values("tenant_id", "auth_mode", "account_id")}
    for o in others:
        conn = connections.get(o["tenant"].pk)
        if conn is None or conn["auth_mode"] == "mock":
            o["badge"] = "Demo"
        elif "_SB" in conn["account_id"].upper() or "-SB" in conn["account_id"].upper():
            o["badge"] = "SB"
    return {
        "current": current,
        "roles": [c for c in choices if c.tenant.pk == current.tenant.pk],
        "others": sorted(others, key=lambda o: o["tenant"].name.lower()),
        "badge": request.tenant.badge,
    }

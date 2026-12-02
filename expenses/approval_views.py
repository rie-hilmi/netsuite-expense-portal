"""Approving from the approval e-mail (signed links) and approving several reports at once."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from . import services
from .email_actions import LinkInvalid, resolve


def email_action(request, action, token):
    """GET: confirmation page. POST: approve, or reject with a reason. No login needed: the link is the proof."""
    from tenants.context import tenant_context

    if action not in ("approve", "reject"):
        action = "approve"
    try:
        tenant, user, report = resolve(token)
    except LinkInvalid as exc:
        return render(request, "expenses/email_action.html", {"error": str(exc)}, status=410)
    with tenant_context(tenant, user):
        from tenants.features import enabled

        from .policy import check

        if not enabled("email_approval"):     # Setup → Enable features
            return render(request, "expenses/email_action.html", {
                "error": f"Approving from e-mail is turned off. Open {report.reference} in the portal."}, status=410)

        context = {"report": report, "approver": user, "tenant": tenant, "action": action, "token": token,
                   "lines": list(report.lines.select_related("category", "currency")),
                   "role": services.approval_role(user, report)}
        if not context["role"]:
            context["error"] = f"You may not approve {report.reference} any more. Open it in the portal."
            return render(request, "expenses/email_action.html", context, status=403)
        context["policy"] = check(report)
        if request.method == "POST":
            reason = request.POST.get("reason", "")
            try:
                if action == "approve":
                    services.approve(report, user)
                else:
                    services.reject(report, user, reason)
            except PermissionDenied:
                context["error"] = f"You may not approve {report.reference}."
                return render(request, "expenses/email_action.html", context, status=403)
            except ValidationError as exc:
                context["form_error"] = " ".join(exc.messages)
                return render(request, "expenses/email_action.html", context, status=400)
            report.refresh_from_db()
            context.update(done=True, pending_with=services.pending_with(report))
        return render(request, "expenses/email_action.html", context)


@login_required
@require_POST
def approve_many(request):
    action = request.POST.get("action", "")
    ids = [int(i) for i in request.POST.getlist("report") if i.isdigit()]
    if not ids:
        messages.warning(request, "Tick the reports first.")
        return redirect("expenses:approval_list")
    try:
        results = services.decide_many(request.user, ids, action, request.POST.get("reason", ""))
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("expenses:approval_list")
    done = [r for r in results if r["ok"]]
    failed = [r for r in results if not r["ok"]]
    verb = "Approved" if action == "approve" else "Returned"
    if done:
        messages.success(request, f"{verb} {len(done)} report{'s' if len(done) != 1 else ''}: "
                                  + ", ".join(r["report"].reference for r in done) + ".")
    for r in failed:
        ref = r["report"].reference if r["report"] else f"#{r['id']}"
        messages.error(request, f"{ref}: {r['error']}")
    return redirect("expenses:approval_list")

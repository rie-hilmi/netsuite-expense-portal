from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from . import roles
from .middleware import set_choice


@login_required
@require_http_methods(["GET", "POST"])
def switch_role(request):
    """NetSuite-style 'Change role': every account and role this login may use."""
    choices = request.role_choices or roles.choices_for(request.user)
    if request.method == "POST":
        choice = roles.find(request.user, request.POST.get("choice", ""), choices)
        if choice is not None:
            set_choice(request, choice)
            return redirect("expenses:report_list")
    current = request.role_choice.key if request.role_choice else ""
    return render(request, "tenants/switch_role.html", {"choices": choices, "current": current})


@login_required
def no_access(request):
    return render(request, "tenants/no_access.html", status=403)

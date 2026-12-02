"""Generic Setup pages: list, add/edit and delete for every section in setup.SECTIONS."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import ProtectedError, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .models import CustomField
from . import numbering
from .setup import OptionFormSet, BY_KEY, FAMILIES, ConnectionForm, StepFormSet, family_tabs, has_any_perm, is_account_admin


def _section(key, user, action=None):
    section = BY_KEY.get(key)
    if section is None:
        raise Http404
    if not section.allowed(user, action):
        raise PermissionDenied
    return section


def _rows(section, objects):
    return [{"obj": o, "depth": getattr(o, "tree_depth", 0), "cells": [(c.value(o), c.css) for c in section.columns]}
            for o in objects]


@login_required
def setup_list(request, key):
    from .views import _page

    section = _section(key, request.user)
    if key == "document-numbering":
        from .models import DocumentNumbering
        DocumentNumbering.ensure_all()
    if key == "cash-advance-policy":
        from .models import AdvancePolicy
        AdvancePolicy.current()
    qs = section.get_queryset()
    q = request.GET.get("q", "").strip()
    if q and section.search:
        cond = Q()
        for name in section.search:
            cond |= Q(**{f"{name}__icontains": q})
        qs = qs.filter(cond)
    active_filters = []
    for param, label, options, names in section.filters:
        value = request.GET.get(param, "")
        if value in options:
            qs = qs.filter(options[value])
        active_filters.append({"param": param, "label": label, "value": value, "choices": list(names.items())})
    if not section.tree and not qs.ordered:   # stable pages: the same record never shows on two pages
        qs = qs.order_by("pk")
    if section.tree:   # hierarchy order: parents first, children indented under them
        from .models import tree_order
        qs = tree_order(section.model, qs)
    page = _page(request, qs)
    return render(request, "expenses/setup/list.html", {
        "section": section, "rows": _rows(section, page), "page": page, "q": q, "filters": active_filters,
        "tabs": family_tabs(section, request.user), "family_label": FAMILIES.get(section.family, ""),
        "can_add": section.allowed(request.user, "add"),
        "can_import": bool(section.action) and request.user.has_perm(section.perm("add")),
    })


@login_required
def setup_edit(request, key, pk=None):
    section = _section(key, request.user, "view" if pk else "add")
    obj = get_object_or_404(section.get_queryset(), pk=pk) if pk else None
    if obj is not None and getattr(obj, "is_admin", False) and section.key == "users" \
            and not is_account_admin(request.user):
        raise PermissionDenied   # only administrators edit administrators
    can_save = section.allowed(request.user, "change" if pk else "add")
    if section.read_only:
        return render(request, "expenses/setup/detail.html", {
            "section": section, "obj": obj, "fields": _field_values(obj),
            "tabs": family_tabs(section, request.user), "family_label": FAMILIES.get(section.family, "")})

    data = request.POST if request.method == "POST" and can_save else None
    form = section.form(data, request.FILES or None, instance=obj, request=request)
    if hasattr(form, "hide_disabled_features"):
        form.hide_disabled_features()
    steps = StepFormSet(data, instance=obj or section.model(), prefix="steps") if key == "approval-rules" else None
    options = OptionFormSet(data, instance=obj or section.model(), prefix="options") \
        if key == "custom-fields" else None
    if not can_save:
        form.make_read_only()
        for formset in (steps, options):
            for f in (formset.forms if formset is not None else []):
                for field in f.fields.values():
                    field.disabled = True
    options_valid = True
    if options is not None and data is not None and form.is_valid():
        typed_list = form.cleaned_data.get("field_type") == CustomField.Type.LIST
        options_valid = not typed_list or options.is_valid()
        if typed_list and options_valid and not any(
                f.cleaned_data.get("value") and not f.cleaned_data.get("DELETE") for f in options.forms):
            options_valid = False
            form.add_error(None, "Add at least one option to the list.")
    if data is not None and form.is_valid() and (steps is None or steps.is_valid()) and options_valid:
        with transaction.atomic():
            saved = form.save()
            if steps is not None:
                steps.instance = saved
                steps.save()
            if options is not None and saved.field_type == CustomField.Type.LIST:
                options.instance = saved
                options.save()
        if options is not None and saved.field_type == CustomField.Type.NETSUITE_LIST:
            _refresh_netsuite_options(request, saved)
        if getattr(form, "joined_existing", False):
            messages.success(request, f"{saved.user.email} already had a login (another account); "
                                      "it now has access to this account too, with the same password.")
        else:
            messages.success(request, f"{section.singular.capitalize()} “{saved}” saved.")
        if "save_add" in request.POST:
            return redirect("expenses:setup_add", key=key)
        if key == "approval-rules":
            return redirect("expenses:approval_rules")
        return redirect(section.list_url())
    return render(request, "expenses/setup/form.html", {
        "section": section, "obj": obj, "form": form, "steps": steps, "options": options, "can_save": can_save,
        "can_delete": obj is not None and section.allowed(request.user, "delete"),
        "history": _history(obj),
        "numbering_sample": numbering.sample_values() if key == "document-numbering" else None,
    })


@login_required
@require_POST
def setup_delete(request, key, pk):
    section = _section(key, request.user, "delete")
    obj = get_object_or_404(section.get_queryset(), pk=pk)
    name = str(obj)
    if isinstance(obj, CustomField) and obj.is_used():
        messages.error(request, f"Reports already have values for “{name}”. Deactivate it instead, so they "
                                "keep their values.")
        return redirect("expenses:setup_edit", key=key, pk=pk)
    if getattr(obj, "is_finance", False):
        messages.error(request, f"“{name}” is the Finance group, which approves when nobody else can. "
                                "Make another group the Finance group first.")
        return redirect("expenses:setup_edit", key=key, pk=pk)
    try:
        obj.delete()
    except ProtectedError:
        messages.error(request, f"“{name}” is still in use and cannot be deleted. Deactivate it instead.")
        return redirect("expenses:setup_edit", key=key, pk=pk)
    messages.success(request, f"{section.singular.capitalize()} “{name}” deleted.")
    return redirect("expenses:approval_rules" if key == "approval-rules" else section.list_url())


def _field_values(obj):
    rows = []
    for f in obj._meta.concrete_fields:
        if f.name == "id":
            continue
        value = getattr(obj, f"get_{f.name}_display")() if f.choices else getattr(obj, f.name)
        rows.append((f.verbose_name.capitalize(), value))
    return rows


def _history(obj, limit=15):
    history = getattr(obj, "history", None)
    if obj is None or history is None:
        return []
    kinds = {"+": "Created", "~": "Changed", "-": "Deleted"}
    return [{"when": h.history_date, "what": kinds.get(h.history_type, ""),
             "who": (h.history_user.get_full_name() or h.history_user.username) if h.history_user else "System"}
            for h in history.select_related("history_user")[:limit]]


@login_required
def netsuite_connection(request):
    """Setup → NetSuite connection: how the portal signs in to this account's NetSuite."""
    from tenants.models import NetSuiteConnection

    if not has_any_perm(request.user, NetSuiteConnection):
        raise PermissionDenied
    connection = request.tenant.netsuite
    can_change = request.user.has_perm("tenants.change_netsuiteconnection")
    new_token = None
    if request.method == "POST" and can_change:
        action = request.POST.get("action", "save")
        if action == "new_key":
            new_token = connection.new_inbound_token()
            messages.warning(request, "New inbound key created. Copy it now: it is shown only once. "
                                      "The previous key stops working immediately.")
            form = ConnectionForm(instance=connection)
        elif action == "test":
            form = ConnectionForm(instance=connection)
            _test_connection(request)
        else:
            form = ConnectionForm(request.POST, request.FILES, instance=connection)
            if form.is_valid():
                form.save()
                messages.success(request, "NetSuite connection saved.")
                return redirect("expenses:netsuite_connection")
    else:
        form = ConnectionForm(instance=connection)
    if not can_change:
        for f in form.fields.values():
            f.disabled = True
    inbound = request.build_absolute_uri("/api/v1/netsuite/")
    return render(request, "expenses/setup/netsuite_connection.html", {
        "form": form, "connection": connection, "can_change": can_change, "new_token": new_token,
        "status_url": inbound + "expense-report-status/", "deleted_url": inbound + "expense-report-deleted/",
    })


def _test_connection(request):
    """Sign in and run one small read; the full exchange is in the integration log."""
    from netsuite.client import get_client
    from netsuite.exceptions import NetSuiteError

    try:
        next(iter(get_client().suiteql("SELECT id, name FROM currency")), None)
    except NetSuiteError as exc:
        messages.error(request, f"Connection failed: {exc}")
    except Exception as exc:   # e.g. a key that cannot be read
        messages.error(request, f"Connection failed: {exc}")
    else:
        messages.success(request, "Connected: NetSuite answered.")


def _refresh_netsuite_options(request, field):
    from netsuite.exceptions import NetSuiteError

    from .custom_fields import refresh_options
    try:
        count = refresh_options(field)
    except NetSuiteError as exc:
        messages.warning(request, f"Saved, but the options could not be read from NetSuite: {exc}")
    else:
        messages.info(request, f"{count} option(s) read from {field.ns_list}.")

"""Saved search pages: list, editor, results and CSV export (engine: searches.py)."""
import json

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.text import slugify
from django.views.decorators.http import require_POST

from tenants.models import TenantRole

from . import searches
from .forms import StyledFieldsMixin
from .models import SavedSearch


class SavedSearchForm(StyledFieldsMixin, forms.ModelForm):
    class Meta:
        model = SavedSearch
        fields = ["name", "search_type", "description", "audience", "roles", "show_in_menu"]
        labels = {"show_in_menu": "Show in the menu"}
        widgets = {"roles": forms.CheckboxSelectMultiple}

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.fields["roles"].queryset = TenantRole.objects.order_by("name")
        self.publish = user.has_perm("expenses.change_savedsearch")
        if not self.publish:   # sharing a search is like NetSuite's "Publish Search"
            self.fields["audience"].choices = [(SavedSearch.Audience.PRIVATE, "Only me")]
            del self.fields["roles"]
            del self.fields["show_in_menu"]
        self._style()
        if self.publish:
            self.fields["roles"].widget.attrs["class"] = "size-4 rounded border-slate-300"

    def clean(self):
        data = super().clean()
        if data.get("audience") == SavedSearch.Audience.ROLES and not data.get("roles"):
            self.add_error("roles", "Choose at least one role.")
        return data


def _definition_from_post(post):
    def load(name):
        try:
            value = json.loads(post.get(name) or "[]")
        except ValueError:
            return []
        return value if isinstance(value, list) else []
    return load("criteria"), load("columns"), load("sort")


@login_required
def search_list(request):
    items = list(searches.available(request.user).select_related("owner"))
    for s in items:
        s.can_change = searches.can_change(request.user, s)
    return render(request, "expenses/searches/list.html", {
        "items": items, "can_add": request.user.has_perm("expenses.add_savedsearch")})


@login_required
def search_edit(request, pk=None):
    if pk:
        search = get_object_or_404(searches.available(request.user), pk=pk)
        if not searches.can_change(request.user, search):
            raise PermissionDenied
    else:
        if not request.user.has_perm("expenses.add_savedsearch"):
            raise PermissionDenied
        search = SavedSearch(owner=request.user, columns=[
            {"field": "number", "label": "", "summary": ""}, {"field": "employee", "label": "", "summary": ""},
            {"field": "tran_date", "label": "", "summary": ""}, {"field": "status", "label": "", "summary": ""},
            {"field": "total", "label": "", "summary": ""}, {"field": "currency", "label": "", "summary": ""}],
            sort=[{"field": "tran_date", "desc": True}])
        if "copy" in request.GET:   # "Save as": start from a copy of another search
            source = get_object_or_404(searches.available(request.user), pk=request.GET["copy"])
            search.search_type, search.criteria, search.columns, search.sort = (
                source.search_type, source.criteria, source.columns, source.sort)
            search.name = f"{source.name} (copy)"
            search.description = source.description
    errors = []
    if request.method == "POST":
        form = SavedSearchForm(request.POST, instance=search, user=request.user)
        criteria, columns, sort = _definition_from_post(request.POST)
        if form.is_valid():
            try:
                criteria, columns, sort = searches.clean_definition(
                    form.cleaned_data["search_type"], criteria, columns, sort)
            except ValidationError as exc:
                errors = exc.messages
        if form.is_valid() and not errors:
            obj = form.save(commit=False)
            obj.criteria, obj.columns, obj.sort = criteria, columns, sort
            if not obj.owner_id:
                obj.owner = request.user
            if not form.publish:
                obj.audience = SavedSearch.Audience.PRIVATE
            obj.save()
            form.save_m2m()
            messages.success(request, f"Saved search “{obj.name}” saved.")
            if "save_run" in request.POST:
                return redirect("expenses:search_run", pk=obj.pk)
            return redirect("expenses:search_list")
        search.criteria, search.columns, search.sort = criteria, columns, sort   # keep what was entered
    else:
        form = SavedSearchForm(instance=search, user=request.user)
    return render(request, "expenses/searches/edit.html", {
        "search": search, "form": form, "errors": errors,
        "meta": searches.editor_metadata(SavedSearch.SearchType.choices),
        "definition": {"criteria": search.criteria, "columns": search.columns, "sort": search.sort},
        "can_delete": search.pk and searches.can_change(request.user, search),
    })


@login_required
@require_POST
def search_delete(request, pk):
    search = get_object_or_404(searches.available(request.user), pk=pk)
    if not searches.can_change(request.user, search):
        raise PermissionDenied
    name = search.name
    search.delete()
    messages.success(request, f"Saved search “{name}” deleted.")
    return redirect("expenses:search_list")


@login_required
def search_run(request, pk):
    search = get_object_or_404(searches.available(request.user), pk=pk)
    result = searches.run(search, request.user, page=request.GET.get("page") or 1)
    rows = [{"pk": r["pk"], "cells": [(searches.display(v, c), c) for v, c in zip(r["values"], result.columns)]}
            for r in result.rows]
    total = [(searches.display(v, c), c) for v, c in zip(result.total, result.columns)] if result.total else None
    return render(request, "expenses/searches/results.html", {
        "search": search, "result": result, "rows": rows, "total": total, "page": result.page,
        "criteria": searches.describe_criteria(search), "can_change": searches.can_change(request.user, search),
        "can_add": request.user.has_perm("expenses.add_savedsearch"),
    })


@login_required
def search_csv(request, pk):
    search = get_object_or_404(searches.available(request.user), pk=pk)
    response = HttpResponse(searches.to_csv(search, request.user), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{slugify(search.name) or "search"}.csv"'
    return response

"""Setup → Deleted records."""
from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import render

from . import deleted_records


def can_view(user) -> bool:
    from .setup import is_account_admin

    return is_account_admin(user) or user.has_perm("expenses.view_deletedrecord")


class Filters(forms.Form):
    type = forms.ChoiceField(required=False, label="Record type")
    user = forms.ChoiceField(required=False, label="Deleted by")
    date_from = forms.DateField(required=False, label="From", widget=forms.DateInput(attrs={"type": "date"}))
    date_to = forms.DateField(required=False, label="To", widget=forms.DateInput(attrs={"type": "date"}))

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        from tenants.models import Membership

        from .services import display_name

        self.fields["type"].choices = [("", "All record types")] + deleted_records.type_choices()
        people = [m.user for m in Membership.objects.select_related("user")]
        self.fields["user"].choices = [("", "Anyone"), ("system", "System (no person)")] + sorted(
            ((str(u.pk), display_name(u)) for u in people), key=lambda c: c[1].lower())
        for f in self.fields.values():
            f.widget.attrs["class"] = "select w-auto" if isinstance(f.widget, forms.Select) else "input w-auto"


@login_required
def deleted_list(request):
    if request.tenant is None or not can_view(request.user):
        raise PermissionDenied
    form = Filters(request.GET or None)
    data = form.cleaned_data if form.is_bound and form.is_valid() else {}
    user = data.get("user") or None
    rows = deleted_records.deleted(request.tenant, data.get("type") or "",
                                   user_id=None if user in (None, "system") else int(user),
                                   date_from=data.get("date_from"), date_to=data.get("date_to"))
    if user == "system":
        rows = [r for r in rows if r["user"] is None]
    if request.GET.get("format") == "csv":
        return deleted_records.to_csv(rows)
    page = Paginator(rows, 50).get_page(request.GET.get("page"))
    deleted_records.name_rows(page.object_list)
    query = request.GET.copy()
    query.pop("page", None)
    return render(request, "expenses/deleted/list.html", {"form": form, "page": page, "total": len(rows),
                                                          "query": query.urlencode()})


@login_required
def deleted_detail(request, key, history_id):
    if request.tenant is None or not can_view(request.user):
        raise PermissionDenied
    found = deleted_records.detail(request.tenant, key, history_id)
    if found is None:
        raise Http404
    row, values, history, parts = found
    return render(request, "expenses/deleted/detail.html", {"row": row, "values": values, "history": history,
                                                            "parts": parts})

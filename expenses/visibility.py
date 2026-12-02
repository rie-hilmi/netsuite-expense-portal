"""
Which of other people's expense reports a user sees: the role's Restriction (NetSuite: Role → Restrictions).

  None                              every report in the account
  Own and unassigned                reports in the user's own department/class/location, or with it empty
  Own and segment's subordinates    reports in the user's own segment or any segment below it
  Own and employee's subordinates   reports of everyone below the user in the supervisor hierarchy

"Own" segments are those on the user's employee record(s). The segment options apply
to the segments the role ticks ("restrict by"); a report must pass all of them.

The person working in a chosen role gets that role's restriction. In background jobs,
and for checks about other people, everything their roles allow applies (as for
permissions). Members without a role ("Employee") get "own and employee's subordinates".

Always visible on top, whatever the restriction (see services.visible_reports): the
user's own reports, those they enter as an expense delegate, and reports they are
asked to approve or have approved.
"""
from django.db.models import Q

from tenants.context import get_current_role, get_current_tenant
from tenants.models import Membership, Restriction, TenantRole

DEFAULT = Restriction.OWN_AND_EMPLOYEE_SUBORDINATES
SEGMENT_MODELS = {"department": "Department", "ns_class": "NsClass", "location": "Location"}


def role_restrictions(user):
    """[(restriction, [segment field names])] that apply to `user` right now."""
    if user.is_superuser:
        return [(Restriction.NONE, [])]
    tenant = get_current_tenant()
    membership = Membership.all_tenants.filter(user=user, tenant=tenant, is_active=True).first() if tenant else None
    if membership is None:
        return [(DEFAULT, [])]
    role = get_current_role(user)
    if role == "admin":
        return [(Restriction.NONE if membership.is_admin else DEFAULT, [])]
    if role == "employee":
        return [(DEFAULT, [])]
    if role and role.isdigit():
        chosen = TenantRole.all_tenants.filter(pk=int(role), tenant=tenant, memberships=membership).first()
        return [(chosen.restriction, chosen.restricted_segments)] if chosen else [(DEFAULT, [])]
    # No chosen role (jobs, other people): all of their roles in this account
    found = [(Restriction.NONE, [])] if membership.is_admin else []
    found += [(r.restriction, r.restricted_segments) for r in TenantRole.all_tenants.filter(memberships=membership)]
    return found or [(DEFAULT, [])]


def others_filter(user):
    """A Q selecting the other people's reports `user` may see, or None for all of them."""
    tenant = get_current_tenant()
    cache_name = f"_visibility_{tenant.pk if tenant else 0}_{get_current_role(user)}"
    if hasattr(user, cache_name):
        return getattr(user, cache_name)
    combined = Q(pk__in=[])
    result = None
    for restriction, segments in role_restrictions(user):
        if restriction == Restriction.NONE:
            break
        if restriction == Restriction.OWN_AND_EMPLOYEE_SUBORDINATES:
            from .services import subordinate_employee_ids
            combined |= Q(employee_id__in=subordinate_employee_ids(user))
        else:
            combined |= _segment_filter(user, restriction, segments)
    else:
        result = combined
    setattr(user, cache_name, result)
    return result


def sees_all(user) -> bool:
    return user.is_authenticated and others_filter(user) is None


def _segment_filter(user, restriction, segments):
    from . import models

    from tenants.features import segment_on

    segments = [s for s in segments if segment_on(s)]   # segments turned off (Enable features) are ignored
    if not segments:
        return Q(pk__in=[])          # a segment restriction without segments shows nothing extra
    own = list(models.Employee.objects.filter(user=user, is_active=True)
               .values("department_id", "ns_class_id", "location_id"))
    condition = Q()
    for segment in segments:
        ids = {row[f"{segment}_id"] for row in own if row[f"{segment}_id"]}
        if restriction == Restriction.OWN_AND_SEGMENT_SUBORDINATES:
            ids = getattr(models, SEGMENT_MODELS[segment]).with_descendants(ids)
            condition &= Q(**{f"{segment}_id__in": ids})
        else:   # own and unassigned
            condition &= Q(**{f"{segment}_id__in": ids}) | Q(**{f"{segment}__isnull": True})
    return condition

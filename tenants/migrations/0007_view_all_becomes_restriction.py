"""
"View all expense reports" (a permission) becomes the role restriction "None".

Roles holding it (or "push expense reports to NetSuite", which also showed every
report before) get restriction None; every other role keeps today's behaviour
(own and employee's subordinates). The old permission is then removed.
"""
from django.db import migrations


def forwards(apps, schema_editor):
    Permission = apps.get_model("auth", "Permission")
    TenantRole = apps.get_model("tenants", "TenantRole")
    old = Permission.objects.filter(content_type__app_label="expenses",
                                    codename__in=["view_all_expensereport", "sync_expensereport"])
    TenantRole.objects.filter(permissions__in=old).update(restriction="none")
    Permission.objects.filter(content_type__app_label="expenses", codename="view_all_expensereport").delete()


class Migration(migrations.Migration):
    dependencies = [
        ("tenants", "0006_role_restrictions"),
        ("expenses", "0023_role_restrictions"),
    ]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]

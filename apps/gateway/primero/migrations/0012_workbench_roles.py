from django.db import migrations


ROLE_GRANTS = {
    "primero-mapping-viewers": {"mappingdraft": ("view",), "referenceset": ("view",)},
    "primero-mapping-editors": {"mappingdraft": ("view", "add", "change"), "referenceset": ("view", "add")},
    "primero-mapping-approvers": {"mappingdraft": ("view", "approve"), "referenceset": ("view",)},
}


def add_groups(apps, schema_editor):
    db = schema_editor.connection.alias
    group_model = apps.get_model("auth", "Group")
    content_type_model = apps.get_model("contenttypes", "ContentType")
    permission_model = apps.get_model("auth", "Permission")
    for name, grants in ROLE_GRANTS.items():
        group, _ = group_model.objects.using(db).get_or_create(name=name)
        for model, actions in grants.items():
            content_type, _ = content_type_model.objects.using(db).get_or_create(app_label="primero", model=model)
            for action in actions:
                permission, _ = permission_model.objects.using(db).get_or_create(
                    content_type=content_type, codename=f"{action}_{model}",
                    defaults={"name": f"Can {action} {model}"},
                )
                group.permissions.add(permission)


class Migration(migrations.Migration):
    dependencies = [("primero", "0011_workbench_review_context")]
    operations = [migrations.RunPython(add_groups, migrations.RunPython.noop)]

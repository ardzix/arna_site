"""Constrain each slug namespace before removing the former global constraint."""

from django.db import migrations, models
from django.db.models import Count


def allow_reverse_without_collisions(apps, schema_editor):
    templates = apps.get_model("core", "Template").objects.using(schema_editor.connection.alias)
    if templates.values("slug").annotate(total=Count("pk")).filter(total__gt=1).exists():
        raise RuntimeError(
            "Cannot restore global template slug uniqueness while workspace slugs overlap. "
            "Keep this migration applied and roll forward without changing existing template IDs or slugs."
        )


class Migration(migrations.Migration):
    dependencies = [("core", "0010_template_ownership")]

    operations = [
        migrations.AddConstraint(
            model_name="template",
            constraint=models.UniqueConstraint(
                fields=("source_organization_id", "source_tenant_id", "slug"),
                condition=models.Q(source_tenant_id__isnull=False), name="core_template_owner_slug",
            ),
        ),
        migrations.AddConstraint(
            model_name="template",
            constraint=models.UniqueConstraint(
                fields=("slug",), condition=models.Q(is_published=True), name="core_template_public_slug",
            ),
        ),
        migrations.AlterField(model_name="template", name="slug", field=models.SlugField()),
        migrations.RunPython(migrations.RunPython.noop, allow_reverse_without_collisions),
    ]

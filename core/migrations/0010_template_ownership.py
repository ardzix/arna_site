"""Backfill exact ownership for dedicated tenants and verifiable AI publications."""

from uuid import UUID

from django.db import migrations, models
from django_tenants.utils import schema_context


def backfill_dedicated(apps, schema_editor):
    tenant_model = apps.get_model("core", "Tenant")
    template_model = apps.get_model("core", "Template")
    db = schema_editor.connection.alias
    templates = template_model.objects.using(db).filter(source_tenant_id__isnull=True)
    for schema in templates.order_by().values_list("source_tenant_schema", flat=True).distinct():
        if not schema or schema == "public":
            continue
        tenants = list(tenant_model.objects.using(db).filter(schema_name=schema)[:2])
        if len(tenants) != 1 or tenants[0].tenancy_mode != "dedicated":
            continue
        tenant = tenants[0]
        try:
            organization_id = UUID(tenant.sso_organization_id)
        except (TypeError, ValueError, AttributeError):
            continue
        templates.filter(source_tenant_schema=schema).update(
            source_tenant_id=tenant.public_id, source_organization_id=organization_id,
        )


def backfill_ai_publications(apps, schema_editor):
    connection = schema_editor.connection
    db = connection.alias
    template_model = apps.get_model("core", "Template")
    tenant_model = apps.get_model("core", "Tenant")
    job_model = apps.get_model("ai_helper", "AIAsyncJob")
    draft_model = apps.get_model("ai_helper", "AIGenerationDraft")
    templates = template_model.objects.using(db).filter(source_tenant_id__isnull=True)
    schemas = set(templates.values_list("source_tenant_schema", flat=True))
    for schema in sorted(schemas - {None, "", "public"}):
        tenants = {tenant.slug: tenant for tenant in tenant_model.objects.using(db).filter(schema_name=schema)}
        if not tenants:
            continue
        # Check the exact schema, rather than allowing search_path to fall through to public.
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = %s AND table_name IN (%s, %s, %s)",
                [schema, job_model._meta.db_table, draft_model._meta.db_table, "ai_helper_aicopilotsession"],
            )
            if cursor.fetchone()[0] != 3:
                continue
            cursor.execute(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_schema = %s AND table_name = %s AND column_name IN (%s, %s)",
                [schema, "ai_helper_aicopilotsession", "tenant_slug", "organization_id"],
            )
            if cursor.fetchone()[0] != 2:
                continue

        mappings = {}
        with schema_context(schema):
            jobs = job_model.objects.using(db).select_related("session").filter(
                operation="publish", status="done", session__mode="template",
            )
            for job in jobs.iterator():
                result = job.result_json or {}
                if not isinstance(result, dict) or result.get("status") != "published":
                    continue
                try:
                    template_id = UUID(str(result["template_id"]))
                except (KeyError, TypeError, ValueError):
                    continue
                mappings.setdefault(template_id, []).append(job)
            for template_id, jobs in mappings.items():
                if len(jobs) != 1:
                    continue
                job = jobs[0]
                session = job.session
                tenant = tenants.get(session.tenant_slug)
                if (tenant is None or session.status != "published" or not session.created_by_user_id
                        or not job.started_at or not job.finished_at
                        or not (session.created_at <= job.created_at <= job.started_at <= job.finished_at)
                        or tenant.created_on > session.created_at.date()
                        or tenant.sso_organization_id != session.organization_id):
                    continue
                try:
                    input_data = job.input_json if isinstance(job.input_json, dict) else {}
                    draft_id = UUID(str(input_data.get("template_draft_id")))
                    organization_id = UUID(tenant.sso_organization_id)
                except (TypeError, ValueError, AttributeError):
                    continue
                draft = draft_model.objects.using(db).filter(
                    pk=draft_id, session_id=session.pk, draft_type="template", is_selected=True,
                    created_at__gte=session.created_at, created_at__lte=job.started_at,
                    updated_at__gte=job.started_at, updated_at__lte=job.finished_at,
                ).first()
                payload = draft.payload_json if draft and isinstance(draft.payload_json, dict) else {}
                slug = payload.get("slug")
                if isinstance(slug, str) and slug:
                    with schema_context("public"):
                        templates.filter(pk=template_id, source_tenant_schema=schema, slug=slug).update(
                            source_tenant_id=tenant.public_id, source_organization_id=organization_id,
                        )


class Migration(migrations.Migration):
    dependencies = [("core", "0009_domain_ownership_proof"), ("ai_helper", "0005_aicopilotsession_tenant_scope")]

    operations = [
        migrations.AddField(
            model_name="template", name="source_tenant_id", field=models.UUIDField(null=True, editable=False),
        ),
        migrations.AddField(
            model_name="template", name="source_organization_id", field=models.UUIDField(null=True, editable=False),
        ),
        migrations.AlterField(
            model_name="template", name="source_tenant_schema", field=models.CharField(
                max_length=63, null=True, blank=True, db_index=True,
                help_text="Legacy source schema, retained for migration and API compatibility.",
            ),
        ),
        migrations.RunPython(backfill_dedicated, migrations.RunPython.noop),
        migrations.RunPython(backfill_ai_publications, migrations.RunPython.noop),
        migrations.AddIndex(
            model_name="template", index=models.Index(
                fields=("source_organization_id", "source_tenant_id", "is_active"),
                name="core_template_scope_active",
            ),
        ),
        migrations.AddConstraint(
            model_name="template", constraint=models.CheckConstraint(
                check=(models.Q(source_tenant_id__isnull=True, source_organization_id__isnull=True)
                       | models.Q(source_tenant_id__isnull=False, source_organization_id__isnull=False)),
                name="core_template_complete_owner",
            ),
        ),
    ]

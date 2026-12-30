"""Regression coverage for shared-pool template ownership on disposable PostgreSQL."""

import json
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4
from pathlib import Path
import jwt

from django.apps import apps
from django.core.cache import cache
from django.db import connection, connections, IntegrityError, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TransactionTestCase, override_settings
from django_tenants.utils import schema_context, tenant_context

from ai_helper.models import AIAsyncJob, AICopilotSession, AIGenerationDraft
from ai_helper.services import publish_template_from_draft
from ai_helper.tasks import run_ai_job
from authentication.test_helpers import generate_rsa_keypair, make_jwt
from core.models import Domain, Template, Tenant
from core.template_ownership import TemplateLimitError, owner_fields
from sites.models import Page


PREMIUM = {
    "arnasite.premium.enabled": "true",
    "arnasite.template.manual_creation.enabled": "true",
    "arnasite.ai.template_generation.enabled": "true",
    "arnasite.max_templates": "5",
    "arnasite.max_pages_per_template": "10",
}


@override_settings(ALLOWED_HOSTS=[".example.test"], CACHES={
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
})
class TemplateOwnershipPostgresTests(TransactionTestCase):
    schema = "samudra_template_qa_pool"

    def setUp(self):
        connection.set_schema_to_public()
        cache.clear()
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.private_key, public_key = generate_rsa_keypair()
        key_path = Path(directory.name) / "synthetic-public.pem"
        key_path.write_bytes(public_key)
        key_settings = override_settings(SSO_JWT_PUBLIC_KEY_PATH=str(key_path), SSO_JWT_AUDIENCE="arnasite")
        key_settings.enable()
        self.addCleanup(key_settings.disable)
        self.org, self.other_org = str(uuid4()), str(uuid4())
        self.a = self.make_tenant("workspace-a", self.org, create_schema=True)
        self.b = self.make_tenant("workspace-b", self.org)
        self.c = self.make_tenant("workspace-c", self.other_org)
        self.public_tenant = Tenant.objects.get(schema_name="public")
        Domain.objects.create(tenant=self.public_tenant, domain="catalog.example.test", is_primary=False)
        self.entitlements = patch("core.views.fetch_runtime_entitlements", return_value=PREMIUM)
        self.mock_entitlements = self.entitlements.start()
        self.addCleanup(self.entitlements.stop)

    def tearDown(self):
        connection.set_schema_to_public()
        with connection.cursor() as cursor:
            cursor.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        super().tearDown()

    def make_tenant(self, slug, organization_id, create_schema=False):
        tenant = Tenant(schema_name=self.schema, name=slug, slug=slug, sso_organization_id=organization_id)
        tenant.auto_create_schema = create_schema
        tenant.save()
        Domain.objects.create(tenant=tenant, domain=f"{slug}.example.test")
        return tenant

    def request(self, method, path, tenant, data=None, *, org=None, roles=("site_admin",), owner=False, headers=None):
        host = "catalog" if tenant == self.public_tenant else tenant.slug
        key = make_jwt(self.private_key, uuid4(), org or tenant.sso_organization_id, roles=list(roles), is_owner=owner)
        return Client().generic(method, path, json.dumps(data or {}), "application/json",
                                HTTP_HOST=f"{host}.example.test", HTTP_AUTHORIZATION=f"Bearer {key}",
                                **(headers or {}))

    @staticmethod
    def body(slug, page_count=1):
        return {"name": slug.title(), "slug": slug, "pages": [
            {"title": f"Page {i + 1}", "slug": f"page-{i + 1}", "is_home": i == 0, "sections": []}
            for i in range(page_count)
        ]}

    def seed(self, tenant, total):
        with schema_context("public"):
            for i in range(total):
                slug = f"{tenant.slug}-seed-{i}"
                Template.objects.create(name=slug, slug=slug, is_published=i == 0,
                                        source_tenant_schema=self.schema, **owner_fields(tenant))

    def make_draft(self, tenant, slug, page_count=1):
        with tenant_context(tenant):
            session = AICopilotSession.objects.create(mode="template", created_by_user_id=str(uuid4()),
                                                     tenant_slug=tenant.slug, organization_id=tenant.sso_organization_id)
            payload = self.body(slug, page_count)
            payload.update(description="", category="", preview_image_url="https://example.test/preview",
                           extra_conventions={})
            for i, page in enumerate(payload["pages"], start=1):
                page["order"] = i
                page["sections"] = [{
                    "type": "hero", "order": 1, "is_active": True,
                    "blocks": [{"title": "Example", "subtitle": "", "description": "",
                                "image_url": "https://example.test/image", "order": 1, "extra": {}, "items": []}],
                }]
            draft = AIGenerationDraft.objects.create(session=session, draft_type="template", payload_json=payload)
        return session, draft

    def test_private_and_public_routes_on_the_same_schema(self):
        response = self.request("POST", "/api/templates/", self.a, {
            **self.body("mine"), "source_tenant_id": str(self.b.public_id),
            "source_organization_id": self.other_org,
        })
        self.assertEqual(response.status_code, 201, response.content)
        self.assertIs(response.json()["is_owned"], True)
        template_id = response.json()["id"]
        template = Template.objects.get(pk=template_id)
        self.assertEqual(template.source_tenant_id, self.a.public_id)
        self.assertEqual(template.source_organization_id.hex, self.org.replace("-", ""))
        self.assertEqual([item["id"] for item in self.request("GET", "/api/templates/?visibility=private", self.a).json()],
                         [template_id])
        path = f"/api/templates/{template_id}/"
        for other in (self.b, self.c):
            self.assertEqual(self.request("GET", "/api/templates/?visibility=private", other).json(), [])
            for method, route in (("GET", path), ("PATCH", path), ("DELETE", path),
                                  ("POST", path + "publish/"), ("DELETE", path + "publish/"),
                                  ("POST", "/api/tenant/apply-template/")):
                result = self.request(method, route, other, {"template_id": template_id},
                                      headers={"HTTP_X_TENANT_ID": str(self.a.public_id)})
                self.assertEqual(result.status_code, 404, result.content)
        self.assertEqual(self.request("GET", path, self.a, org=self.other_org).status_code, 403)
        result = self.request("POST", "/api/ai/sessions/", self.b, {"mode": "site", "template_id": template_id})
        self.assertEqual(result.status_code, 404, result.content)
        self.assertEqual(self.request("POST", path + "publish/", self.a).status_code, 200)
        self.assertIs(self.request("GET", path, self.b).json()["is_owned"], False)
        self.assertEqual(self.request("GET", f"/templates/{template_id}/", self.public_tenant).status_code, 200)
        result = self.request("POST", "/api/ai/sessions/", self.b, {"mode": "site", "template_id": template_id})
        self.assertEqual(result.status_code, 201, result.content)
        self.assertEqual(self.request("POST", "/api/tenant/apply-template/", self.b, {
            "template_id": template_id,
        }).status_code, 200)
        self.assertEqual(self.request("DELETE", path + "publish/", self.a).status_code, 200)
        self.assertEqual(self.request("GET", f"/templates/{template_id}/", self.public_tenant).status_code, 404)
        with tenant_context(self.b):
            self.assertTrue(Page.objects.filter(tenant_id=self.b.public_id, source_template_id=template_id).exists())

    def test_flags_roles_page_limit_and_active_quota(self):
        self.seed(self.b, 5)
        self.seed(self.c, 5)
        self.seed(self.a, 4)
        Template.objects.create(name="Legacy ambiguous", slug="legacy-ambiguous", source_tenant_schema=self.schema,
                                is_published=False)
        Template.objects.create(name="Inactive", slug="inactive", is_active=False, **owner_fields(self.a))
        self.assertEqual(self.request("POST", "/api/templates/", self.a, self.body("no-role"), roles=()).status_code, 403)
        self.mock_entitlements.return_value = {**PREMIUM, "arnasite.template.manual_creation.enabled": "false"}
        response = self.request("POST", "/api/templates/", self.a, self.body("disabled"))
        self.assertEqual(response.json()["error"], "template_manual_creation_disabled")
        self.assertIn("detail", response.json())
        self.assertIn("request_id", response.json())
        self.mock_entitlements.return_value = PREMIUM
        response = self.request("POST", "/api/templates/", self.a, self.body("eleven", 11))
        self.assertEqual(response.json()["error"], "template_pages_limit_exceeded")
        response = self.request("POST", "/api/templates/", self.a, self.body("ten", 10), roles=(), owner=True)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(len(response.json()["pages"]), 10)
        response = self.request("POST", "/api/templates/", self.a, self.body("sixth"))
        self.assertEqual(response.json()["error"], "template_quota_exceeded")

    def test_private_slug_is_scoped_and_public_slug_is_unique(self):
        Template.objects.create(name="Unknown legacy", slug="same-slug", source_tenant_schema=self.schema,
                                is_published=False)
        a = self.request("POST", "/api/templates/", self.a, self.body("same-slug"))
        b = self.request("POST", "/api/templates/", self.b, self.body("another-slug"))
        c = self.request("POST", "/api/templates/", self.c, self.body("same-slug"))
        self.assertEqual([a.status_code, b.status_code, c.status_code], [201, 201, 201])
        a_path, b_path, c_path = (f"/api/templates/{response.json()['id']}/" for response in (a, b, c))
        self.assertEqual(self.request("PATCH", b_path, self.b, {"slug": "same-slug"}).status_code, 200)
        self.assertEqual(self.request("GET", a_path, self.b).status_code, 404)
        self.assertEqual(self.request("GET", c_path, self.b).status_code, 404)
        duplicate = self.request("POST", "/api/templates/", self.b, self.body("same-slug"))
        self.assertEqual(duplicate.status_code, 409, duplicate.content)
        self.assertEqual(duplicate.json()["error"], "template_slug_conflict")
        self.assertEqual(self.request("POST", a_path + "publish/", self.a).status_code, 200)
        collision = self.request("POST", b_path + "publish/", self.b)
        self.assertEqual(collision.status_code, 409, collision.content)
        self.assertEqual(collision.json()["error"], "template_public_slug_conflict")
        self.assertFalse(self.request("GET", b_path, self.b).json()["is_published"])
        self.assertEqual(self.request("GET", b_path, self.a).status_code, 404)
        self.assertEqual(self.request("DELETE", a_path + "publish/", self.a).status_code, 200)
        self.assertEqual(self.request("POST", b_path + "publish/", self.b).status_code, 200)
        self.assertEqual(self.request("POST", b_path + "publish/", self.b).status_code, 200)
        system = Template.objects.get(slug="modern-business", is_published=True)
        draft = self.request("POST", "/api/templates/", self.a, self.body(system.slug))
        self.assertEqual(draft.status_code, 201, draft.content)
        result = self.request("PATCH", b_path, self.b, {"slug": system.slug})
        self.assertEqual(result.status_code, 409, result.content)
        self.assertEqual(result.json()["error"], "template_public_slug_conflict")
        self.assertEqual(self.request("GET", b_path, self.b).json()["slug"], "same-slug")

    def test_concurrent_publish_has_one_global_winner(self):
        a = self.request("POST", "/api/templates/", self.a, self.body("concurrent-slug"))
        b = self.request("POST", "/api/templates/", self.b, self.body("concurrent-slug"))
        self.assertEqual([a.status_code, b.status_code], [201, 201])
        barrier = Barrier(2, timeout=10)

        def publish(tenant, pk):
            connections.close_all()
            try:
                barrier.wait()
                response = self.request("POST", f"/api/templates/{pk}/publish/", tenant)
                return response.status_code, response.json().get("error")
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as threads:
            first, second = (threads.submit(publish, tenant, result.json()["id"])
                             for tenant, result in ((self.a, a), (self.b, b)))
            self.assertCountEqual([first.result(timeout=20), second.result(timeout=20)],
                                  [(200, None), (409, "template_public_slug_conflict")])
        self.assertEqual(Template.objects.filter(slug="concurrent-slug", is_published=True).count(), 1)

    def test_ai_private_slug_conflict_is_workspace_local_and_redacted(self):
        self.assertEqual(self.request("POST", "/api/templates/", self.a, self.body("shared-ai-slug")).status_code, 201)
        for label, tenant in (("allowed", self.b), ("denied", self.a)):
            session, draft = self.make_draft(tenant, "shared-ai-slug")
            with tenant_context(tenant):
                job = AIAsyncJob.objects.create(session=session, operation="publish", input_json={
                    "template_draft_id": str(draft.pk),
                    "publish_scope": {"tenant_id": str(tenant.public_id), "organization_id": self.org,
                                      "template_limits": [5, 10]},
                })
            run_ai_job(str(job.pk), self.schema)
            with tenant_context(tenant):
                job.refresh_from_db()
                if label == "allowed":
                    self.assertEqual(job.status, AIAsyncJob.STATUS_DONE, job.error)
                else:
                    self.assertEqual(job.status, AIAsyncJob.STATUS_FAILED, job.error)
                    self.assertEqual(job.result_json["error"], "template_slug_conflict")
                    self.assertEqual(job.error, "This workspace already uses this template slug.")

    def test_explicit_token_tenant_and_cms_permission(self):
        def token(tenant_id, token_type="access"):
            return jwt.encode({
                "user_id": str(uuid4()), "org_id": self.org, "aud": "arnasite",
                "tenant_id": str(tenant_id), "token_type": token_type,
                "permissions": ["arnasite.cms.manage"], "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
            }, self.private_key, algorithm="RS256")

        for tenant_id, token_type in ((self.b.public_id, "access"), (self.a.public_id, "refresh")):
            result = Client().post("/api/templates/", self.body("scope-mismatch"), content_type="application/json",
                                   HTTP_HOST=f"{self.a.slug}.example.test",
                                   HTTP_AUTHORIZATION=f"Bearer {token(tenant_id, token_type)}")
            self.assertEqual(result.status_code, 403, result.content)
        result = Client().post("/api/templates/", self.body("scoped-grant"), content_type="application/json",
                               HTTP_HOST=f"{self.a.slug}.example.test",
                               HTTP_AUTHORIZATION=f"Bearer {token(self.a.public_id)}")
        self.assertEqual(result.status_code, 201, result.content)

    def test_parallel_manual_and_ai_share_the_last_slot(self):
        self.seed(self.a, 4)
        session, draft = self.make_draft(self.a, "ai-fifth")
        barrier = Barrier(2, timeout=10)

        def manual():
            connections.close_all()
            try:
                barrier.wait()
                result = self.request("POST", "/api/templates/", self.a, self.body("manual-fifth"))
                return "created" if result.status_code == 201 else result.json()["error"]
            finally:
                connections.close_all()

        def ai():
            connections.close_all()
            try:
                with tenant_context(self.a):
                    barrier.wait()
                    try:
                        publish_template_from_draft(session, draft.pk, tenant=self.a, limits=(5, 10))
                    except TemplateLimitError as exc:
                        return exc.code
                    return "created"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as threads:
            manual_result, ai_result = threads.submit(manual), threads.submit(ai)
            self.assertCountEqual([manual_result.result(timeout=20), ai_result.result(timeout=20)],
                                  ["created", "template_quota_exceeded"])
        self.assertEqual(Template.objects.filter(is_active=True, **owner_fields(self.a)).count(), 5)

    def test_ai_publish_job_scope_result_and_redelivery(self):
        session, draft = self.make_draft(self.a, "ai-created")
        path = f"/api/ai/sessions/{session.pk}/publish/"
        with (patch("ai_helper.views.fetch_runtime_entitlements", return_value=PREMIUM),
              patch("ai_helper.views.async_task", return_value="test-task") as enqueue):
            self.assertEqual(self.request("POST", path, self.b, {"template_draft_id": str(draft.pk)}).status_code, 404)
            response = self.request("POST", path, self.a, {"template_draft_id": str(draft.pk)})
        self.assertEqual(response.status_code, 202, response.content)
        job_id = response.json()["job_id"]
        enqueue.assert_called_once_with("ai_helper.tasks.run_ai_job", job_id, self.schema)
        run_ai_job(job_id, self.schema)
        run_ai_job(job_id, self.schema)
        with tenant_context(self.a):
            job = AIAsyncJob.objects.get(pk=job_id)
            self.assertEqual(job.status, AIAsyncJob.STATUS_DONE, job.error)
            self.assertEqual(Template.objects.get(pk=job.result_json["template_id"]).source_tenant_id, self.a.public_id)

        old_session, old_draft = self.make_draft(self.a, "ai-unscoped")
        wide_session, wide_draft = self.make_draft(self.a, "ai-too-many-pages", 11)
        with tenant_context(self.a):
            old = AIAsyncJob.objects.create(session=old_session, operation="publish",
                                            input_json={"template_draft_id": str(old_draft.pk)})
            wide = AIAsyncJob.objects.create(session=wide_session, operation="publish", input_json={
                "template_draft_id": str(wide_draft.pk),
                "publish_scope": {"tenant_id": str(self.a.public_id), "organization_id": self.org,
                                  "template_limits": [5, 10]},
            })
        run_ai_job(str(old.pk), self.schema)
        run_ai_job(str(wide.pk), self.schema)
        with tenant_context(self.a):
            old.refresh_from_db()
            wide.refresh_from_db()
            self.assertIn("missing verified workspace scope", old.error)
            self.assertEqual(wide.result_json["error"], "template_pages_limit_exceeded")

    def test_legacy_dedicated_backfill_preserves_shared_rows_and_page_references(self):
        connection.set_schema_to_public()
        legacy = Tenant(schema_name="template_qa_legacy", tenancy_mode="dedicated", slug="legacy-dedicated",
                        name="Legacy", sso_organization_id=self.org)
        legacy.auto_create_schema = False
        legacy.save()
        dedicated = Template.objects.create(name="Dedicated template", slug="dedicated-template",
                                            source_tenant_schema=legacy.schema_name, is_published=False)
        ambiguous = Template.objects.create(name="Shared template", slug="shared-template",
                                            source_tenant_schema=self.schema, is_published=False)
        with tenant_context(self.b):
            old_page = Page.objects.create(title="Already rendered", slug="already-rendered", tenant_id=self.b.public_id,
                                           source_template_id=ambiguous.pk)
        migration = import_module("core.migrations.0010_template_ownership")
        with connection.schema_editor(atomic=False) as editor:
            migration.backfill_dedicated(apps, editor)
        dedicated.refresh_from_db()
        ambiguous.refresh_from_db()
        self.assertEqual(dedicated.source_tenant_id, legacy.public_id)
        self.assertIsNone(ambiguous.source_tenant_id)
        with tenant_context(self.b):
            old_page.refresh_from_db()
            self.assertEqual(old_page.source_template_id, ambiguous.pk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Template.objects.filter(pk=ambiguous.pk).update(source_tenant_id=self.a.public_id)

    def test_forward_migration_uses_exact_selected_ai_publication_only(self):
        connection.set_schema_to_public()
        previous = [("core", "0009_domain_ownership_proof"), ("ai_helper", "0005_aicopilotsession_tenant_scope")]
        target = [("core", "0011_template_slug_visibility")]
        executor = MigrationExecutor(connection)
        executor.migrate(previous)
        try:
            old_apps = executor.loader.project_state(previous).apps
            old_template = old_apps.get_model("core", "Template")
            verified = old_template.objects.create(name="Verified publication", slug="verified-publication",
                                                   source_tenant_schema=self.schema, is_published=False)
            unknown = old_template.objects.create(name="Orphan publication", slug="unknown-publication",
                                                  source_tenant_schema=self.schema, is_published=False)
            session, draft = self.make_draft(self.a, verified.slug)
            with tenant_context(self.a):
                job = AIAsyncJob.objects.create(session=session, operation="publish",
                                               input_json={"template_draft_id": str(draft.pk)})
                job.started_at = datetime.now(timezone.utc)
                draft.is_selected = True
                draft.save(update_fields=["is_selected", "updated_at"])
                session.status = "published"
                session.save(update_fields=["status"])
                job.result_json = {"status": "published", "template_id": str(verified.pk)}
                job.status = "done"
                job.finished_at = datetime.now(timezone.utc)
                job.save(update_fields=["started_at", "finished_at", "status", "result_json"])
            MigrationExecutor(connection).migrate(target)
            self.assertEqual(Template.objects.get(pk=verified.pk).source_tenant_id, self.a.public_id)
            self.assertIsNone(Template.objects.get(pk=unknown.pk).source_tenant_id)
        finally:
            MigrationExecutor(connection).migrate(target)

    def test_slug_migration_reverse_is_guarded_when_workspaces_share_a_slug(self):
        connection.set_schema_to_public()
        rows = [Template.objects.create(name="Overlap", slug="rollback-safe", is_published=False,
                                        **owner_fields(tenant)) for tenant in (self.a, self.b)]
        with self.assertRaisesMessage(RuntimeError, "while workspace slugs overlap"):
            MigrationExecutor(connection).migrate([("core", "0010_template_ownership")])
        self.assertEqual(Template.objects.filter(pk__in=[row.pk for row in rows]).count(), 2)

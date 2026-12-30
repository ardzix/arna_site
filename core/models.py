"""Module for core.models."""
import uuid

from django.core.exceptions import ValidationError
from django.db import models
from django.utils.text import slugify
from django_tenants.models import TenantMixin, DomainMixin
from django_tenants.postgresql_backend.base import _check_schema_name


class Tenant(TenantMixin):
    """
    One row = one UMKM/business.
    sso_organization_id links this tenant to an Arna SSO organization.
    """
    PLAN_FREE = "free"
    PLAN_PRO = "pro"
    PLAN_ENTERPRISE = "enterprise"
    PLAN_CHOICES = [
        (PLAN_FREE, "Free"),
        (PLAN_PRO, "Pro"),
        (PLAN_ENTERPRISE, "Enterprise"),
    ]

    TENANCY_SHARED = "shared"
    TENANCY_DEDICATED = "dedicated"
    TENANCY_MODE_CHOICES = [
        (TENANCY_SHARED, "Shared"),
        (TENANCY_DEDICATED, "Dedicated"),
    ]

    # Override TenantMixin field to allow multiple tenant rows reusing one shared schema.
    schema_name = models.CharField(max_length=63, db_index=True, validators=[_check_schema_name])
    # Stable cross-service identity. `id` remains the legacy database primary
    # key and must never be used as a public tenant identifier.
    public_id = models.UUIDField(default=uuid.uuid4, editable=False, unique=True, db_index=True)
    sso_organization_id = models.CharField(max_length=255, db_index=True)
    name      = models.CharField(max_length=255)
    slug      = models.SlugField(unique=True)
    plan      = models.CharField(max_length=20, choices=PLAN_CHOICES, default=PLAN_FREE, db_index=True)
    tenancy_mode = models.CharField(
        max_length=20,
        choices=TENANCY_MODE_CHOICES,
        default=TENANCY_SHARED,
        db_index=True,
    )
    shared_pool_key = models.CharField(max_length=63, blank=True, default="pool_shared", db_index=True)
    is_active = models.BooleanField(default=True)
    created_on = models.DateField(auto_now_add=True)

    auto_create_schema = True

    class Meta:
        app_label = "core"

    def __str__(self):
        return self.name


class Domain(DomainMixin):
    """Subdomain or custom domain -> Tenant mapping."""
    ROLE_BACKEND_PRIMARY = "backend_primary"
    ROLE_FRONTEND_DEFAULT = "frontend_default"
    ROLE_FRONTEND_CUSTOM = "frontend_custom"
    ROLE_CHOICES = [
        (ROLE_BACKEND_PRIMARY, "Backend Primary"),
        (ROLE_FRONTEND_DEFAULT, "Frontend Default"),
        (ROLE_FRONTEND_CUSTOM, "Frontend Custom"),
    ]

    STATUS_ACTIVE = "active"
    STATUS_PENDING = "pending_verification"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = [
        (STATUS_ACTIVE, "Active"),
        (STATUS_PENDING, "Pending Verification"),
        (STATUS_FAILED, "Failed"),
    ]

    role = models.CharField(
        max_length=32,
        choices=ROLE_CHOICES,
        default=ROLE_FRONTEND_CUSTOM,
        db_index=True,
    )
    status = models.CharField(
        max_length=32,
        choices=STATUS_CHOICES,
        default=STATUS_ACTIVE,
        db_index=True,
    )
    is_primary_frontend = models.BooleanField(default=False, db_index=True)
    target_backend_domain = models.CharField(max_length=253, blank=True, default="")
    verification_method = models.CharField(max_length=32, blank=True, default="")
    verification_token = models.CharField(max_length=255, blank=True, default="")
    verified_at = models.DateTimeField(null=True, blank=True)
    crm_tenant = models.ForeignKey(
        Tenant, on_delete=models.PROTECT, null=True, blank=True,
        related_name="crm_website_domains",
        help_text="Optional CRM inbox in the same organization; does not change website ownership.",
    )

    def clean(self):
        super().clean()
        if self.crm_tenant_id:
            try:
                same_org = uuid.UUID(str(self.tenant.sso_organization_id)) == uuid.UUID(
                    str(self.crm_tenant.sso_organization_id)
                )
            except (ValueError, TypeError):
                same_org = False
            if not same_org or not self.crm_tenant.is_active:
                raise ValidationError({"crm_tenant": "CRM destination must be active and in the website's organization."})

    class Meta:
        app_label = "core"


# ─── Template Catalog ─────────────────────────────────────────────────────────

class Template(models.Model):
    """
    Master template yang bisa di-clone ke tenant.

    A verified tenant and organization own a template together. A missing
    owner identifies a system template or unresolved legacy record.
    Active, published templates appear in the public catalog.
    """
    id          = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name        = models.CharField(max_length=255)
    slug        = models.SlugField()
    description = models.TextField(blank=True)
    preview_image_url = models.URLField(blank=True, null=True)
    category    = models.CharField(max_length=100, blank=True)
    is_active   = models.BooleanField(default=True)
    is_published = models.BooleanField(
        default=True,
        help_text="Jika True, tampil di katalog publik /templates/.",
    )
    source_tenant_schema = models.CharField(
        max_length=63, null=True, blank=True, db_index=True,
        help_text="Legacy source schema, retained for migration and API compatibility.",
    )
    source_tenant_id = models.UUIDField(null=True, editable=False)
    source_organization_id = models.UUIDField(null=True, editable=False)

    class Meta:
        app_label = "core"
        indexes = [models.Index(fields=("source_organization_id", "source_tenant_id", "is_active"),
                                name="core_template_scope_active")]
        constraints = [
            models.CheckConstraint(
                check=(models.Q(source_tenant_id__isnull=True, source_organization_id__isnull=True)
                       | models.Q(source_tenant_id__isnull=False, source_organization_id__isnull=False)),
                name="core_template_complete_owner",
            ),
            models.UniqueConstraint(
                fields=("source_organization_id", "source_tenant_id", "slug"),
                condition=models.Q(source_tenant_id__isnull=False),
                name="core_template_owner_slug",
            ),
            models.UniqueConstraint(
                fields=("slug",), condition=models.Q(is_published=True),
                name="core_template_public_slug",
            ),
        ]

    def __str__(self):
        return self.name


class TemplatePage(models.Model):
    """Satu halaman dalam sebuah template (misal: Home, About, Pricing)."""
    id       = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    template = models.ForeignKey(Template, on_delete=models.CASCADE,
                                 related_name="pages")
    title    = models.CharField(max_length=255)
    slug     = models.SlugField(max_length=255)
    order    = models.PositiveIntegerField(default=0)
    is_home  = models.BooleanField(default=False,
                   help_text="Tandai sebagai halaman utama template.")

    class Meta:
        app_label = "core"
        ordering  = ["order"]
        unique_together = [("template", "slug")]

    def __str__(self):
        return f"{self.template.name} / {self.title}"


class TemplateSection(models.Model):
    """TemplateSection class."""
    id       = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    template = models.ForeignKey(Template, on_delete=models.CASCADE,
                                 related_name="sections")
    page     = models.ForeignKey(TemplatePage, on_delete=models.CASCADE,
                                 related_name="sections", null=True, blank=True)
    type     = models.CharField(max_length=100)
    order    = models.PositiveIntegerField()
    is_active = models.BooleanField(default=True)

    class Meta:
        app_label = "core"
        ordering  = ["order"]

    def __str__(self):
        return f"{self.template.name} - {self.type}"


class TemplateBlock(models.Model):
    """TemplateBlock class."""
    id          = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    section     = models.ForeignKey(TemplateSection, on_delete=models.CASCADE,
                                    related_name="blocks")
    title       = models.CharField(max_length=500, blank=True)
    subtitle    = models.CharField(max_length=500, blank=True)
    description = models.TextField(blank=True)
    image_url   = models.URLField(blank=True, null=True)
    extra       = models.JSONField(default=dict, blank=True)
    order       = models.PositiveIntegerField()

    class Meta:
        app_label = "core"
        ordering  = ["order"]

    def __str__(self):
        return getattr(self, "title", str(self.id))


class TemplateListItem(models.Model):
    """TemplateListItem class."""
    id          = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    block       = models.ForeignKey(TemplateBlock, on_delete=models.CASCADE,
                                    related_name="list_items")
    title       = models.CharField(max_length=500, blank=True)
    description = models.TextField(blank=True)
    icon        = models.CharField(max_length=100, blank=True)
    order       = models.PositiveIntegerField()

    class Meta:
        app_label = "core"
        ordering  = ["order"]

    def __str__(self):
        return getattr(self, "title", str(self.id))


class DomainOwnershipAudit(models.Model):
    """Nonsecret evidence of an atomic ownership activation; no raw receipt/token."""
    id = models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")
    domain = models.ForeignKey(Domain, on_delete=models.PROTECT, related_name="ownership_audits")
    tenant_public_id = models.UUIDField()
    organization_id = models.UUIDField()
    actor_id = models.UUIDField()
    hostname = models.CharField(max_length=253)
    provider = models.CharField(max_length=32)
    receipt_hash = models.CharField(max_length=64, unique=True)
    evidence_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "core"

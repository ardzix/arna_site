"""Template visibility, admission and per-tenant creation serialization."""

from contextlib import contextmanager
from uuid import UUID, uuid4

from django.db import IntegrityError, connection, transaction
from django.db.models import Q
from django_tenants.utils import schema_context
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from core.limits import _to_int
from core.models import Template, Tenant


def require_template_tenant(request):
    tenant = getattr(connection, "tenant", None)
    if not isinstance(tenant, Tenant) or not tenant.is_active or tenant.schema_name == "public":
        raise PermissionDenied("An active website workspace is required.")
    try:
        organization_id = UUID(str(request.user.org_id))
        routed_organization_id = UUID(str(tenant.sso_organization_id))
    except (TypeError, ValueError, AttributeError):
        raise PermissionDenied("Your organization could not be verified for this workspace.") from None
    if organization_id != routed_organization_id:
        raise PermissionDenied("This workspace belongs to a different organization.")
    if (getattr(request.user, "principal_type", None) not in (None, "user")
            or getattr(request.user, "token_type", None) not in (None, "access")):
        raise PermissionDenied("A user access session is required for templates.")
    token_tenant_id = getattr(request.user, "token_tenant_id", None)
    if token_tenant_id is not None:
        try:
            scope_matches = UUID(str(token_tenant_id)) == tenant.public_id
        except (TypeError, ValueError):
            scope_matches = False
        if not scope_matches:
            raise PermissionDenied("The session does not include this workspace.")
    return tenant


def owner_fields(tenant):
    return {"source_tenant_id": tenant.public_id, "source_organization_id": UUID(str(tenant.sso_organization_id))}


def visible_templates(tenant):
    return Q(is_published=True) | Q(**owner_fields(tenant))


def template_limits(entitlements):
    return (_to_int(entitlements.get("arnasite.max_templates"), 3),
            _to_int(entitlements.get("arnasite.max_pages_per_template"), 1))


class TemplateLimitError(Exception):
    def __init__(self, code, detail):
        self.code = code
        super().__init__(detail)


class TemplateSlugConflict(TemplateLimitError):
    pass


def template_error(code, detail, status=403):
    return Response({"error": code, "detail": detail, "request_id": str(uuid4())}, status=status)


@contextmanager
def handle_template_slug_conflict():
    try:
        with transaction.atomic():
            yield
    except IntegrityError as exc:
        constraint = getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None)
        if constraint == "core_template_owner_slug":
            raise TemplateSlugConflict("template_slug_conflict", "This workspace already uses this template slug.") from None
        if constraint == "core_template_public_slug":
            raise TemplateSlugConflict("template_public_slug_conflict", "The public catalog already uses this template slug.") from None
        raise


@contextmanager
def template_creation(tenant, limits, page_count):
    template_limit, page_limit = limits
    if page_limit > 0 and page_count > page_limit:
        raise TemplateLimitError("template_pages_limit_exceeded", f"This package allows {page_limit} pages per template.")

    with handle_template_slug_conflict():
        # The Tenant row is stable across deployments and independent of a shared schema.
        with schema_context("public"):
            current = Tenant.objects.select_for_update().filter(
                public_id=tenant.public_id, sso_organization_id=tenant.sso_organization_id,
                schema_name=tenant.schema_name, is_active=True,
            ).first()
        if current is None:
            raise PermissionDenied("The website workspace is no longer available.")
        ownership = owner_fields(current)
        count = Template.objects.filter(is_active=True, **ownership).count()
        if template_limit > 0 and count >= template_limit:
            raise TemplateLimitError("template_quota_exceeded",
                                     f"This workspace has reached its limit of {template_limit} active templates.")
        yield {**ownership, "source_tenant_schema": current.schema_name}

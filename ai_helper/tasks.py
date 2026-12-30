"""Module for ai_helper.tasks."""
from django.utils import timezone

from django.shortcuts import get_object_or_404
from django.db import transaction
from django_tenants.utils import schema_context, tenant_context

from ai_helper.models import AIAsyncJob, AICopilotSession
from core.models import Tenant
from core.template_ownership import TemplateLimitError
from ai_helper.services import (
    generate_brainstorm_reply,
    generate_drafts,
    publish_template_from_draft,
    publish_site_content_from_draft,
    CopilotServiceError,
)


def run_ai_job(job_id: str, tenant_schema: str):
    """Execute one async AI job inside the correct tenant schema."""
    with schema_context(tenant_schema):
        job = get_object_or_404(AIAsyncJob, id=job_id)
        if job.operation == AIAsyncJob.OP_PUBLISH:
            _run_publish_job(job.id, tenant_schema)
            return

        with transaction.atomic():
            job.status = AIAsyncJob.STATUS_THINKING
            job.started_at = timezone.now()
            job.save(update_fields=['status', 'started_at'])

        try:
            if job.operation == AIAsyncJob.OP_GENERATE:
                result = _run_generate(job)
            elif job.operation == AIAsyncJob.OP_MESSAGE:
                result = _run_message(job)
            else:
                raise CopilotServiceError(f'Unsupported job operation: {job.operation}')

            with transaction.atomic():
                job.status = AIAsyncJob.STATUS_DONE
                job.result_json = result or {}
                job.error = ''
                job.finished_at = timezone.now()
                job.save(update_fields=['status', 'result_json', 'error', 'finished_at'])

        except Exception as exc:
            with transaction.atomic():
                job.status = AIAsyncJob.STATUS_FAILED
                job.error = str(exc)
                job.finished_at = timezone.now()
                job.save(update_fields=['status', 'error', 'finished_at'])


def _run_generate(job: AIAsyncJob):
    """_run_generate helper."""
    session = get_object_or_404(AICopilotSession, id=job.session_id)
    return generate_drafts(session)


def _run_message(job: AIAsyncJob):
    """_run_message helper."""
    session = get_object_or_404(AICopilotSession, id=job.session_id)
    assistant_reply = generate_brainstorm_reply(session)
    return {'assistant_reply': assistant_reply}


def _run_publish_job(job_id, tenant_schema):
    try:
        with transaction.atomic():
            job = AIAsyncJob.objects.select_for_update().get(id=job_id)
            if job.status != AIAsyncJob.STATUS_ASKING:
                return
            job.started_at = timezone.now()
            job.result_json = _run_publish(job, tenant_schema)
            job.status = AIAsyncJob.STATUS_DONE
            job.finished_at = timezone.now()
            job.save(update_fields=['status', 'result_json', 'started_at', 'finished_at'])
    except Exception as exc:
        error = str(exc)
        result = {"error": exc.code, "detail": error} if isinstance(exc, TemplateLimitError) else {}
        AIAsyncJob.objects.filter(id=job_id, status=AIAsyncJob.STATUS_ASKING).update(
            status=AIAsyncJob.STATUS_FAILED, error=error, result_json=result, finished_at=timezone.now(),
        )


def _run_publish(job: AIAsyncJob, tenant_schema):
    """_run_publish helper."""
    payload = job.input_json or {}
    scope = payload.get('publish_scope')
    if not isinstance(scope, dict) or not scope.get('tenant_id') or not scope.get('organization_id'):
        raise CopilotServiceError("Publish job is missing verified workspace scope. Submit it again.")
    with schema_context("public"):
        tenant = Tenant.objects.filter(public_id=scope['tenant_id'], sso_organization_id=scope['organization_id'],
                                       schema_name=tenant_schema, is_active=True).first()
    if tenant is None:
        raise CopilotServiceError("The website workspace is no longer available.")
    with tenant_context(tenant):
        session = get_object_or_404(AICopilotSession, id=job.session_id,
                                    tenant_slug=tenant.slug, organization_id=tenant.sso_organization_id)
        return _publish_in_workspace(session, payload, tenant, scope.get('template_limits'))


def _publish_in_workspace(session, payload, tenant, limits):
    if session.mode == AICopilotSession.MODE_TEMPLATE:
        template_draft_id = payload.get('template_draft_id')
        if not template_draft_id:
            raise CopilotServiceError('template_draft_id is required for template mode.')
        if not isinstance(limits, list) or len(limits) != 2 or any(type(value) is not int for value in limits):
            raise CopilotServiceError("Publish job is missing verified template package limits. Submit it again.")
        template = publish_template_from_draft(
            session,
            template_draft_id,
            payload.get('fe_guide_draft_id'),
            tenant=tenant,
            limits=limits,
        )
        return {'status': 'published', 'template_id': str(template.id)}

    if session.mode == AICopilotSession.MODE_SITE:
        site_content_draft_id = payload.get('site_content_draft_id')
        if not site_content_draft_id:
            raise CopilotServiceError('site_content_draft_id is required for site mode.')
        return publish_site_content_from_draft(
            session,
            site_content_draft_id,
            overwrite=bool(payload.get('overwrite', False)),
        )

    raise CopilotServiceError('Unsupported mode.')

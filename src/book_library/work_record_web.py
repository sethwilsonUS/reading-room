"""Local-only web and JSON routes for Project work records."""
from __future__ import annotations

import base64
import binascii
from copy import deepcopy
import re
from typing import Any

from fastapi import HTTPException, Query, Request
from fastapi.responses import Response

from .agent_checkpoint import PolicyRefusalError
from .ai_policy import PolicyConfigurationError
from .projects import ProjectNotFoundError
from .quotation_check import (
    MAX_DOCX_BYTES,
    MAX_TEXT_DRAFT_BYTES,
    QuotationCheckError,
)
from .quotation_check_web import (
    MAX_QUOTATION_UPLOAD_BODY,
    _parse_quotation_upload_form,
)
from .ui_models import (
    PreSubmissionCheckResponse,
    QuotationCheckAckResponse,
    UiAction,
    UiError,
    WorkRecordActivityResponse,
)
from .work_record import (
    AttachmentNotFoundError,
    ConversationNotFoundError,
    GLOBAL_EXPORT_SCOPE,
    MAX_ACTOR_NAME,
    MAX_ATTACHMENT_NOTE,
    MAX_ATTACHMENT_SOURCE_LABEL,
    MAX_CONVERSATION_TITLE,
    MAX_DESCRIPTION,
    MAX_DISCLOSURE_TEXT,
    MAX_EXPORT_SCOPE,
    MAX_FINGERPRINT_NOTE,
    MAX_LINK_NOTE,
    MAX_REDACTION_REASON,
    MAX_SOURCE_PATH,
    MAX_SUBMISSION_BYTES,
    MAX_SUBMISSION_NOTE,
    MAX_TOOL,
    MAX_WORK_NOTE_COMMENT,
    MAX_WORK_NOTE_SOURCE,
    MAX_WORK_NOTE_TEXT,
    PartialWorkRecordOperationError,
    WorkRecordIntegrityError,
    conversation_format_label,
    parse_proofread_payload_json,
)
from .work_records import MAX_NOTE

_WORK_RECORD_POST_OPENAPI: dict[str, Any] = {
    'requestBody': {'required': True, 'content': {'application/json': {'schema': deepcopy(UiAction.model_json_schema())}}},
    'parameters': [{'in': 'header', 'name': 'X-CSRF-Token', 'required': True, 'schema': {'type': 'string'}}],
}
_WORK_RECORD_ACTIVITY_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid request, unsupported scope, or unavailable project store'},
    403: {'model': UiError, 'description': 'CSRF or origin check failed'},
    404: {'model': UiError, 'description': 'Unknown project or target'},
    409: {'model': UiError, 'description': 'Tampered Project work record'},
}
_CONVERSATION_LIST_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid conversation archive or store state'},
}
_PROJECT_CONVERSATIONS_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid project identifier or archive state'},
    404: {'model': UiError, 'description': 'Unknown project'},
}
_PROJECT_ATTACHMENTS_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid project identifier or attachment archive state'},
    404: {'model': UiError, 'description': 'Unknown project'},
}
_ATTACHMENT_TEXT_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid project/attachment identifier or non-text attachment'},
    404: {'model': UiError, 'description': 'Unknown project or archived evidence attachment'},
    409: {'model': UiError, 'description': 'Tampered Project work record or attachment archive'},
}
_CONVERSATION_TURNS_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid project/conversation identifier or unlinked conversation'},
    404: {'model': UiError, 'description': 'Unknown project or archived conversation'},
    409: {'model': UiError, 'description': 'Tampered Project work record or conversation archive'},
}
_REDACTION_FORM_HTML_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {
        'description': 'Invalid redaction target, offsets, scope, or deletion confirmation',
        'content': {'text/html': {'schema': {'type': 'string'}}},
    },
    403: {
        'description': 'CSRF or origin check failed',
        'content': {'text/html': {'schema': {'type': 'string'}}},
    },
    404: {
        'description': 'Unknown project or archived conversation',
        'content': {'text/html': {'schema': {'type': 'string'}}},
    },
    409: {
        'description': 'Tampered Project work record or conversation archive',
        'content': {'text/html': {'schema': {'type': 'string'}}},
    },
    413: {
        'description': 'Request body too large',
        'content': {'text/html': {'schema': {'type': 'string'}}},
    },
    415: {
        'description': 'Unsupported request content type',
        'content': {'text/html': {'schema': {'type': 'string'}}},
    },
}
_CONVERSATION_FORM_HTML_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {
        'description': 'Invalid conversation path, identifier, or request body',
        'content': {'text/html': {'schema': {'type': 'string'}}},
    },
    403: {
        'description': 'CSRF or origin check failed',
        'content': {'text/html': {'schema': {'type': 'string'}}},
    },
    404: {
        'description': 'Unknown project or archived conversation',
        'content': {'text/html': {'schema': {'type': 'string'}}},
    },
    409: {
        'description': 'Tampered Project work record or conversation archive',
        'content': {'text/html': {'schema': {'type': 'string'}}},
    },
    413: {
        'description': 'Request body too large',
        'content': {'text/html': {'schema': {'type': 'string'}}},
    },
    415: {
        'description': 'Unsupported request content type',
        'content': {'text/html': {'schema': {'type': 'string'}}},
    },
    500: {
        'description': 'Uncertain commit or partial work-record durability failure',
        'content': {'text/html': {'schema': {'type': 'string'}}},
    },
}


def _conversation_json_action_schema(
    properties: dict[str, dict[str, Any]],
    required: list[str],
) -> dict[str, Any]:
    required_set = set(required)
    schema = deepcopy(UiAction.model_json_schema())
    schema['required'] = ['fields']
    fields_schema = schema['properties']['fields']
    field_props: dict[str, Any] = {}
    for field_name, field_schema in properties.items():
        # Match form() decoding (value[-1] on list[str] inputs): require non-empty arrays for
        # required fields without imposing stricter per-element constraints than the handler enforces.
        array_schema: dict[str, Any] = {'type': 'array', 'items': {'type': 'string'}}
        if field_name in required_set:
            array_schema['minItems'] = 1
        field_props[field_name] = {'anyOf': [dict(field_schema), array_schema]}
    fields_schema['properties'] = field_props
    fields_schema['required'] = list(required)
    return schema


def _conversation_form_openapi(
    properties: dict[str, dict[str, Any]],
    required: list[str],
) -> dict[str, Any]:
    form_properties: dict[str, dict[str, Any]] = {
        'csrf': {'type': 'string', 'description': 'CSRF token matching the session cookie (required for form submissions)'},
        **properties,
    }
    return {
        'requestBody': {
            'required': True,
            'content': {
                'application/x-www-form-urlencoded': {
                    'schema': {
                        'type': 'object',
                        'properties': form_properties,
                        'required': ['csrf', *required],
                    },
                },
                'application/json': {
                    'schema': _conversation_json_action_schema(properties, required),
                },
            },
        },
        'parameters': [
            {
                'in': 'header',
                'name': 'X-CSRF-Token',
                'required': False,
                'description': 'CSRF token matching the session cookie (required for application/json submissions)',
                'schema': {'type': 'string'},
            },
        ],
    }


_IMPORT_CONVERSATION_FIELDS: dict[str, dict[str, Any]] = {
    'source_path': {'type': 'string', 'minLength': 1, 'maxLength': MAX_SOURCE_PATH},
    'format': {'type': 'string', 'enum': ['auto', 'antigravity', 'codex'], 'default': 'auto'},
    'title': {'type': 'string', 'maxLength': MAX_CONVERSATION_TITLE},
    'note': {'type': 'string', 'maxLength': MAX_LINK_NOTE},
}
_LINK_CONVERSATION_FIELDS: dict[str, dict[str, Any]] = {
    'conversation_id': {'type': 'string', 'minLength': 1, 'maxLength': 64},
    'note': {'type': 'string', 'maxLength': MAX_LINK_NOTE},
}
_UNLINK_CONVERSATION_FIELDS: dict[str, dict[str, Any]] = {
    'conversation_id': {'type': 'string', 'minLength': 1, 'maxLength': 64},
    'reason': {'type': 'string', 'maxLength': MAX_LINK_NOTE},
}
_IMPORT_CONVERSATION_OPENAPI = _conversation_form_openapi(
    _IMPORT_CONVERSATION_FIELDS,
    required=['source_path'],
)
_LINK_CONVERSATION_OPENAPI = _conversation_form_openapi(
    _LINK_CONVERSATION_FIELDS,
    required=['conversation_id'],
)
_UNLINK_CONVERSATION_OPENAPI = _conversation_form_openapi(
    _UNLINK_CONVERSATION_FIELDS,
    required=['conversation_id'],
)
_ADD_REDACTION_FIELDS: dict[str, dict[str, Any]] = {
    'target_kind': {'type': 'string', 'enum': ['entry', 'conversation_turn', 'attachment'], 'default': 'entry'},
    'entry_id': {'type': 'string', 'maxLength': 160},
    'conversation_id': {'type': 'string', 'maxLength': 64},
    'attachment_id': {'type': 'string', 'maxLength': 64},
    'turn_index': {'type': 'string', 'maxLength': 12},
    'field': {'type': 'string', 'maxLength': 160},
    'start': {'type': 'string', 'minLength': 1, 'maxLength': 12},
    'end': {'type': 'string', 'minLength': 1, 'maxLength': 12},
    'export_scope': {'type': 'string', 'maxLength': MAX_EXPORT_SCOPE},
    'reason': {'type': 'string', 'maxLength': MAX_REDACTION_REASON},
}
_REMOVE_REDACTION_FIELDS: dict[str, dict[str, Any]] = {
    'redaction_id': {'type': 'string', 'minLength': 1, 'maxLength': 160},
    'reason': {'type': 'string', 'maxLength': MAX_REDACTION_REASON},
}
_DELETE_WORK_RECORD_FIELDS: dict[str, dict[str, Any]] = {
    'confirm': {'type': 'string', 'minLength': 1, 'maxLength': 16},
    'confirm_project_id': {'type': 'string', 'minLength': 1, 'maxLength': 160},
    'acknowledge_retention_risk': {'type': 'string', 'maxLength': 16},
}
_RECORD_PROOFREAD_FIELDS: dict[str, dict[str, Any]] = {
    'agent_name': {'type': 'string', 'minLength': 1, 'maxLength': MAX_ACTOR_NAME},
    'draft_path': {'type': 'string', 'minLength': 1, 'maxLength': MAX_SOURCE_PATH},
    'edits_json': {'type': 'string', 'minLength': 1, 'maxLength': 28_000},
    'conversation_id': {'type': 'string', 'maxLength': 64},
    'attachment_id': {'type': 'string', 'maxLength': 160},
}
_RECONCILE_PROOFREAD_FIELDS: dict[str, dict[str, Any]] = {
    'draft_path': {'type': 'string', 'minLength': 1, 'maxLength': MAX_SOURCE_PATH},
    'pass_id': {'type': 'string', 'maxLength': 160},
}
_CONFIRM_PROOFREAD_FIELDS: dict[str, dict[str, Any]] = {
    'pass_id': {'type': 'string', 'minLength': 1, 'maxLength': 160},
    'decisions_json': {'type': 'string', 'minLength': 1, 'maxLength': 28_000},
    'note': {'type': 'string', 'maxLength': MAX_NOTE},
}
_ADD_REDACTION_OPENAPI = _conversation_form_openapi(
    _ADD_REDACTION_FIELDS,
    required=['start', 'end'],
)
_REMOVE_REDACTION_OPENAPI = _conversation_form_openapi(
    _REMOVE_REDACTION_FIELDS,
    required=['redaction_id'],
)
_DELETE_WORK_RECORD_OPENAPI = _conversation_form_openapi(
    _DELETE_WORK_RECORD_FIELDS,
    required=['confirm', 'confirm_project_id'],
)
_PRODUCE_FINGERPRINT_FIELDS: dict[str, dict[str, Any]] = {
    'note': {'type': 'string', 'maxLength': MAX_FINGERPRINT_NOTE},
}
_VERIFY_FINGERPRINT_FIELDS: dict[str, dict[str, Any]] = {
    'against': {'type': 'string', 'maxLength': 2000},
}
_PRODUCE_FINGERPRINT_OPENAPI = _conversation_form_openapi(
    _PRODUCE_FINGERPRINT_FIELDS,
    required=[],
)
_VERIFY_FINGERPRINT_OPENAPI = _conversation_form_openapi(
    _VERIFY_FINGERPRINT_FIELDS,
    required=['against'],
)
FINGERPRINT_UI_JSON_SCHEMAS: dict[str, dict[str, Any]] = {
    'ui_produce_work_record_fingerprint': _conversation_json_action_schema(
        _PRODUCE_FINGERPRINT_FIELDS,
        required=[],
    ),
    'ui_verify_work_record_fingerprint': _conversation_json_action_schema(
        _VERIFY_FINGERPRINT_FIELDS,
        required=['against'],
    ),
}
_RECORD_PROOFREAD_OPENAPI = _conversation_form_openapi(
    _RECORD_PROOFREAD_FIELDS,
    required=['agent_name', 'draft_path', 'edits_json'],
)
_RECONCILE_PROOFREAD_OPENAPI = _conversation_form_openapi(
    _RECONCILE_PROOFREAD_FIELDS,
    required=['draft_path'],
)
_CONFIRM_PROOFREAD_OPENAPI = _conversation_form_openapi(
    _CONFIRM_PROOFREAD_FIELDS,
    required=['pass_id', 'decisions_json'],
)
CONVERSATION_UI_JSON_SCHEMAS: dict[str, dict[str, Any]] = {
    'ui_import_work_record_conversation': _conversation_json_action_schema(
        _IMPORT_CONVERSATION_FIELDS,
        required=['source_path'],
    ),
    'ui_link_work_record_conversation': _conversation_json_action_schema(
        _LINK_CONVERSATION_FIELDS,
        required=['conversation_id'],
    ),
    'ui_unlink_work_record_conversation': _conversation_json_action_schema(
        _UNLINK_CONVERSATION_FIELDS,
        required=['conversation_id'],
    ),
}
REDACTION_UI_JSON_SCHEMAS: dict[str, dict[str, Any]] = {
    'ui_add_work_record_redaction': _conversation_json_action_schema(
        _ADD_REDACTION_FIELDS,
        required=['start', 'end'],
    ),
    'ui_remove_work_record_redaction': _conversation_json_action_schema(
        _REMOVE_REDACTION_FIELDS,
        required=['redaction_id'],
    ),
    'ui_delete_work_record': _conversation_json_action_schema(
        _DELETE_WORK_RECORD_FIELDS,
        required=['confirm', 'confirm_project_id'],
    ),
    'ui_record_proofread_pass': _conversation_json_action_schema(
        _RECORD_PROOFREAD_FIELDS,
        required=['agent_name', 'draft_path', 'edits_json'],
    ),
    'ui_reconcile_proofread_pass': _conversation_json_action_schema(
        _RECONCILE_PROOFREAD_FIELDS,
        required=['draft_path'],
    ),
    'ui_confirm_proofread_decisions': _conversation_json_action_schema(
        _CONFIRM_PROOFREAD_FIELDS,
        required=['pass_id', 'decisions_json'],
    ),
}
_ADD_WORK_NOTE_FIELDS: dict[str, dict[str, Any]] = {
    'note_date': {'type': 'string', 'maxLength': 20},
    'note_category': {'type': 'string', 'enum': ['reading', 'drafting', 'research', 'discussion']},
    'text': {'type': 'string', 'minLength': 1, 'maxLength': MAX_WORK_NOTE_TEXT},
    'source': {'type': 'string', 'maxLength': MAX_WORK_NOTE_SOURCE},
}
_CONFIRM_WORK_NOTE_FIELDS: dict[str, dict[str, Any]] = {
    'note_id': {'type': 'string', 'minLength': 1, 'maxLength': 160},
    'note': {'type': 'string', 'maxLength': MAX_WORK_NOTE_COMMENT},
}
_EDIT_WORK_NOTE_FIELDS: dict[str, dict[str, Any]] = {
    'note_id': {'type': 'string', 'minLength': 1, 'maxLength': 160},
    'note_date': {'type': 'string', 'maxLength': 20},
    'note_category': {'type': 'string', 'enum': ['reading', 'drafting', 'research', 'discussion']},
    'text': {'type': 'string', 'minLength': 1, 'maxLength': MAX_WORK_NOTE_TEXT},
    'source': {'type': 'string', 'maxLength': MAX_WORK_NOTE_SOURCE},
    'clear_source': {'type': 'string', 'maxLength': 16},
    'revision_note': {'type': 'string', 'maxLength': MAX_WORK_NOTE_COMMENT},
}
_DISMISS_WORK_NOTE_FIELDS: dict[str, dict[str, Any]] = {
    'note_id': {'type': 'string', 'minLength': 1, 'maxLength': 160},
    'reason': {'type': 'string', 'maxLength': MAX_WORK_NOTE_COMMENT},
}
_ATTACH_EVIDENCE_FIELDS: dict[str, dict[str, Any]] = {
    'source_path': {'type': 'string', 'minLength': 1, 'maxLength': MAX_SOURCE_PATH},
    'kind': {'type': 'string', 'enum': ['external_chat', 'process_evidence']},
    'source_label': {'type': 'string', 'minLength': 1, 'maxLength': MAX_ATTACHMENT_SOURCE_LABEL},
    'event_date': {'type': 'string', 'maxLength': 20},
    'note': {'type': 'string', 'maxLength': MAX_ATTACHMENT_NOTE},
}
_UNLINK_EVIDENCE_FIELDS: dict[str, dict[str, Any]] = {
    'attachment_id': {'type': 'string', 'minLength': 1, 'maxLength': 64},
    'reason': {'type': 'string', 'maxLength': MAX_ATTACHMENT_NOTE},
}
_ADD_WORK_NOTE_OPENAPI = _conversation_form_openapi(_ADD_WORK_NOTE_FIELDS, required=['note_category', 'text'])
_CONFIRM_WORK_NOTE_OPENAPI = _conversation_form_openapi(_CONFIRM_WORK_NOTE_FIELDS, required=['note_id'])
_EDIT_WORK_NOTE_OPENAPI = _conversation_form_openapi(_EDIT_WORK_NOTE_FIELDS, required=['note_id'])
_DISMISS_WORK_NOTE_OPENAPI = _conversation_form_openapi(_DISMISS_WORK_NOTE_FIELDS, required=['note_id'])
_ATTACH_EVIDENCE_OPENAPI = _conversation_form_openapi(
    _ATTACH_EVIDENCE_FIELDS,
    required=['source_path', 'kind', 'source_label'],
)
_UNLINK_EVIDENCE_OPENAPI = _conversation_form_openapi(_UNLINK_EVIDENCE_FIELDS, required=['attachment_id'])
_PRE_SUBMISSION_CHECK_FIELDS: dict[str, dict[str, Any]] = {
    'draft_filename': {'type': 'string', 'maxLength': 300},
    'draft_format': {'type': 'string', 'enum': ['auto', 'docx', 'markdown', 'md', 'txt'], 'default': 'auto'},
    'draft_base64': {'type': 'string'},
    'draft_text': {'type': 'string'},
    'draft_path': {'type': 'string', 'maxLength': MAX_SOURCE_PATH},
    'include_assistive_tech': {'type': 'string', 'maxLength': 16},
}
_PRE_SUBMISSION_ASSISTIVE_FIELDS: dict[str, dict[str, Any]] = {
    'enabled': {'type': 'string', 'minLength': 1, 'maxLength': 16},
}
_PRE_SUBMISSION_ACK_FIELDS: dict[str, dict[str, Any]] = {
    'finding_kind': {'type': 'string', 'minLength': 1, 'maxLength': 120},
    'target_key': {'type': 'string', 'minLength': 1, 'maxLength': 300},
    'target_sha256': {'type': 'string', 'minLength': 64, 'maxLength': 64},
    'reason': {'type': 'string', 'minLength': 1, 'maxLength': 2000},
    'finding_label': {'type': 'string', 'maxLength': 300},
    'request_id': {'type': 'string', 'maxLength': 160},
}
_PRE_SUBMISSION_REVOKE_FIELDS: dict[str, dict[str, Any]] = {
    'acknowledgment_id': {'type': 'string', 'minLength': 1, 'maxLength': 160},
    'reason': {'type': 'string', 'maxLength': 2000},
    'request_id': {'type': 'string', 'maxLength': 160},
}
_PRE_SUBMISSION_CHECK_OPENAPI = _conversation_form_openapi(_PRE_SUBMISSION_CHECK_FIELDS, required=[])
_PRE_SUBMISSION_ASSISTIVE_OPENAPI = _conversation_form_openapi(
    _PRE_SUBMISSION_ASSISTIVE_FIELDS,
    required=['enabled'],
)
_PRE_SUBMISSION_ACK_OPENAPI = _conversation_form_openapi(
    _PRE_SUBMISSION_ACK_FIELDS,
    required=['finding_kind', 'target_key', 'target_sha256', 'reason'],
)
_PRE_SUBMISSION_REVOKE_OPENAPI = _conversation_form_openapi(
    _PRE_SUBMISSION_REVOKE_FIELDS,
    required=['acknowledgment_id'],
)
PRE_SUBMISSION_UI_JSON_SCHEMAS: dict[str, dict[str, Any]] = {
    'ui_run_pre_submission_check': _conversation_json_action_schema(
        _PRE_SUBMISSION_CHECK_FIELDS,
        required=[],
    ),
    'ui_set_assistive_tech_disclosure': _conversation_json_action_schema(
        _PRE_SUBMISSION_ASSISTIVE_FIELDS,
        required=['enabled'],
    ),
}
HYBRID_UI_JSON_SCHEMAS: dict[str, dict[str, Any]] = {
    'ui_add_work_note': _conversation_json_action_schema(_ADD_WORK_NOTE_FIELDS, required=['note_category', 'text']),
    'ui_confirm_work_note': _conversation_json_action_schema(_CONFIRM_WORK_NOTE_FIELDS, required=['note_id']),
    'ui_edit_work_note': _conversation_json_action_schema(_EDIT_WORK_NOTE_FIELDS, required=['note_id']),
    'ui_dismiss_work_note': _conversation_json_action_schema(_DISMISS_WORK_NOTE_FIELDS, required=['note_id']),
    'ui_attach_work_record_evidence': _conversation_json_action_schema(
        _ATTACH_EVIDENCE_FIELDS,
        required=['source_path', 'kind', 'source_label'],
    ),
    'ui_unlink_work_record_evidence': _conversation_json_action_schema(
        _UNLINK_EVIDENCE_FIELDS,
        required=['attachment_id'],
    ),
}
_SEAL_SUBMISSION_FIELDS: dict[str, dict[str, Any]] = {
    'disclosure_text': {'type': 'string', 'minLength': 1, 'maxLength': MAX_DISCLOSURE_TEXT},
    'source_path': {'type': 'string', 'maxLength': MAX_SOURCE_PATH},
    'submitted_filename': {'type': 'string', 'maxLength': 255},
    'submitted_base64': {'type': 'string', 'maxLength': MAX_QUOTATION_UPLOAD_BODY},
    'note': {'type': 'string', 'maxLength': MAX_SUBMISSION_NOTE},
    'no_file': {'type': 'string', 'enum': ['true', 'false', '1', '0', 'on', 'off', 'yes', 'no', '']},
}
_SEAL_SUBMISSION_OPENAPI = _conversation_form_openapi(
    _SEAL_SUBMISSION_FIELDS,
    required=['disclosure_text'],
)
SUBMISSION_UI_JSON_SCHEMAS: dict[str, dict[str, Any]] = {
    'ui_seal_work_record_submission': _conversation_json_action_schema(
        _SEAL_SUBMISSION_FIELDS,
        required=['disclosure_text'],
    ),
}

_NONNEG_INT_RE = re.compile(r'^(0|[1-9][0-9]{0,8})$')


def _parse_nonneg_int(raw: str, label: str, *, minimum: int = 0) -> int:
    cleaned = raw.strip()
    if not _NONNEG_INT_RE.fullmatch(cleaned):
        raise HTTPException(400, f'{label} must be a whole number.')
    value = int(cleaned)
    if value < minimum:
        raise HTTPException(400, f'{label} must be at least {minimum}.')
    return value


def register_work_record_routes(app, library, page, form, call, identifier):
    def clean(value: str, maximum: int = 4000) -> str:
        if len(value) > maximum:
            raise HTTPException(400, f'Please keep this field to {maximum:,} characters or fewer.')
        return value.strip()

    async def render_project_view(
        request: Request,
        project_id: str,
        *,
        message: str = '',
        error: str = '',
        status_code: int = 200,
        produced_fingerprint: dict[str, Any] | None = None,
        fingerprint_verification: dict[str, Any] | None = None,
        pre_submission_report: dict[str, Any] | None = None,
    ):
        try:
            project_item = await call('project', identifier(project_id))
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        usage_entries = await call('usage', limit=100, project_id=project_item['id'])
        work_record = await call('project_work_record', project_item['id'])
        quotation_acks = (
            await call('quotation_acknowledgments', project_item['id'], include_revoked=False)
            if hasattr(library, 'quotation_acknowledgments')
            else []
        )
        return page(
            request,
            'project.html',
            status_code=status_code,
            title=project_item['title'],
            nav='projects',
            project=project_item,
            usage_entries=usage_entries,
            work_record=work_record,
            quotation_acknowledgments=quotation_acks,
            pre_submission_report=pre_submission_report,
            produced_fingerprint=produced_fingerprint,
            fingerprint_verification=fingerprint_verification,
            message=message,
            error=error,
        )

    async def run_mutation(method: str, *args: Any, **kwargs: Any) -> Any:
        try:
            return await call(method, *args, **kwargs)
        except (ProjectNotFoundError, ConversationNotFoundError, AttachmentNotFoundError) as exc:
            raise HTTPException(404, str(exc)) from None
        except PolicyRefusalError:
            raise
        except WorkRecordIntegrityError as exc:
            raise HTTPException(409, str(exc)) from None
        except PartialWorkRecordOperationError as exc:
            if exc.failed_status == 'committed_durability_uncertain':
                detail = (
                    'The conversation change may already be visible in this Project work record, '
                    'but final disk durability could not be confirmed. Reload the page and check '
                    'the current linked conversations before retrying.'
                )
            else:
                detail = (
                    'The conversation change did not finish cleanly and may already be visible or '
                    'pending recovery in this Project work record. Reload the page and check the '
                    'current linked conversations before retrying.'
                )
            raise HTTPException(500, detail) from None
        except (ValueError, PolicyConfigurationError, QuotationCheckError) as exc:
            raise HTTPException(400, str(exc)) from None

    async def build_export_response(project_id: str, fmt: str, export_scope: str = '') -> Response:
        cleaned_scope = clean(export_scope, MAX_EXPORT_SCOPE) if export_scope else ''
        exported = await run_mutation(
            'export_work_record',
            identifier(project_id),
            fmt=fmt,
            export_scope=cleaned_scope or None,
        )
        return Response(
            exported['content'],
            media_type=exported['media_type'],
            headers={'Content-Disposition': f'attachment; filename="{exported["filename"]}"'},
        )

    async def build_bundle_response(project_id: str, export_scope: str = '') -> Response:
        cleaned_scope = clean(export_scope, MAX_EXPORT_SCOPE) if export_scope else ''
        exported = await run_mutation(
            'export_submission_bundle',
            identifier(project_id),
            fmt='zip',
            export_scope=cleaned_scope or None,
        )
        headers = {
            'Content-Disposition': f'attachment; filename="{exported["filename"]}"',
            'Cache-Control': 'no-store',
            'X-Content-Type-Options': 'nosniff',
        }
        if not exported.get('content_withheld'):
            manifest_obj = exported.get('manifest') if isinstance(exported.get('manifest'), dict) else {}
            chain_obj = manifest_obj.get('chain') if isinstance(manifest_obj.get('chain'), dict) else {}
            sub_obj = (
                manifest_obj.get('submission_seal')
                if isinstance(manifest_obj.get('submission_seal'), dict)
                else None
            )
            head_seq_val = (
                chain_obj['head_seq']
                if type(chain_obj.get('head_seq')) is int
                else (chain_obj['entry_count'] if type(chain_obj.get('entry_count')) is int else None)
            )
            if head_seq_val is not None:
                headers['X-Reading-Room-Export-Head-Seq'] = str(head_seq_val)
            headers['X-Reading-Room-Export-Submission-Id'] = str(
                (sub_obj or {}).get('submission_id') or ''
            )
        return Response(
            exported['zip_bytes'],
            media_type=exported['media_type'],
            headers=headers,
        )

    async def render_after_saved(
        request: Request,
        project_id: str,
        *,
        message: str,
        fallback_project: dict[str, Any] | None = None,
        fallback_work_record: dict[str, Any] | None = None,
        saved_entry: dict[str, Any] | None = None,
        produced_fingerprint: dict[str, Any] | None = None,
        fallback_latest_fingerprint: dict[str, Any] | None = None,
        fallback_latest_submission: dict[str, Any] | None = None,
    ):
        """Return HTTP 200 confirmation after a durable write even if post-save refresh fails."""
        cleaned_id = identifier(project_id)
        refresh_errors: list[str] = []

        if fallback_project is not None:
            project_item = fallback_project
        else:
            try:
                project_item = await call('project', cleaned_id)
            except Exception:
                project_item = {'id': cleaned_id, 'title': cleaned_id, 'work_record_enabled': True, 'archived': False}
                refresh_errors.append('project details')

        if fallback_work_record is not None:
            work_record = fallback_work_record
        else:
            try:
                work_record = await call('project_work_record', cleaned_id)
            except Exception:
                work_record = {
                    'project_id': cleaned_id,
                    'enabled': bool(project_item.get('work_record_enabled', True)),
                    'verification': {'valid': None, 'status': 'unavailable', 'issues': []},
                    'has_record_files': False,
                    'retention': {},
                    'linked_conversations': [],
                    'available_conversations': [],
                    'available_conversations_available': False,
                    'work_notes': [],
                    'pending_work_notes': [],
                    'work_note_counts': {'total': 0, 'confirmed': 0, 'pending': 0, 'dismissed': 0},
                    'evidence_attachments': [],
                    'unlinked_evidence_attachments': [],
                    'evidence_history': [],
                    'proofreading_passes': [],
                    'redactions': [],
                    'redaction_history': [],
                    'export_scopes': [],
                    'submissions': [fallback_latest_submission] if fallback_latest_submission is not None else [],
                    'latest_submission': fallback_latest_submission,
                    'latest_fingerprint': fallback_latest_fingerprint,
                    'entries': [saved_entry] if saved_entry is not None else [],
                }
                refresh_errors.append('work record entries')

        try:
            usage_entries = await call('usage', limit=100, project_id=cleaned_id)
        except Exception:
            usage_entries = []
            refresh_errors.append('research history')

        try:
            quotation_acks = (
                await call('quotation_acknowledgments', cleaned_id, include_revoked=False)
                if hasattr(library, 'quotation_acknowledgments')
                else []
            )
        except Exception:
            quotation_acks = []

        refresh_warning = ''
        if refresh_errors:
            refresh_warning = (
                'Your change was saved, but the page could not refresh '
                + ', '.join(refresh_errors)
                + '. Reload the page before submitting again.'
            )

        return page(
            request,
            'project.html',
            status_code=200,
            title=str(project_item.get('title') or cleaned_id),
            nav='projects',
            project=project_item,
            usage_entries=usage_entries,
            work_record=work_record,
            quotation_acknowledgments=quotation_acks,
            produced_fingerprint=produced_fingerprint,
            message=message,
            error=refresh_warning,
        )

    @app.post('/projects/{project_id}/work-record/toggle')
    async def toggle_work_record(request: Request, project_id: str):
        data = await form(request)
        raw = data.get('enabled', '').strip().lower()
        desired: bool | None
        if raw in ('true', 'on', '1'):
            desired = True
        elif raw in ('false', 'off', '0'):
            desired = False
        elif raw == 'default':
            desired = None
        else:
            raise HTTPException(400, 'Choose whether to enable, pause, or reset the Project work record.')
        result = await run_mutation(
            'set_project_work_record',
            identifier(project_id),
            enabled=desired,
            producer='reading_room_ui',
        )
        project_item = result['project']
        if desired is None:
            state_word = 'on' if project_item['work_record_enabled'] else 'off'
            message = f"Reset Project work record for “{project_item['title']}” to its default ({state_word})."
        elif project_item['work_record_enabled']:
            message = f"Enabled Project work record for “{project_item['title']}”."
        else:
            message = f"Paused Project work record for “{project_item['title']}”. Existing entries remain intact."
        return await render_after_saved(
            request,
            project_item['id'],
            message=message,
            fallback_project=project_item,
            fallback_work_record=result.get('work_record'),
        )

    @app.post('/projects/{project_id}/work-record/manual-ai')
    async def add_manual_ai_entry(request: Request, project_id: str):
        data = await form(request)
        event_date = clean(data.get('event_date', ''), 20)
        tool = clean(data.get('tool', ''), MAX_TOOL)
        description = clean(data.get('description', ''), MAX_DESCRIPTION)
        entry = await run_mutation(
            'add_manual_ai_entry',
            identifier(project_id),
            event_date=event_date,
            tool=tool,
            description=description,
            producer='reading_room_ui',
        )
        recorded_tool = entry.get('details', {}).get('tool', tool)
        return await render_after_saved(
            request,
            identifier(project_id),
            message=f'Added Manual AI entry (attested by author) for {recorded_tool}.',
            saved_entry=entry,
        )

    @app.post(
        '/projects/{project_id}/work-record/notes',
        responses=deepcopy(_REDACTION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_ADD_WORK_NOTE_OPENAPI),
    )
    async def add_work_note(request: Request, project_id: str):
        data = await form(request)
        note_date = clean(data.get('note_date', ''), 20)
        note_category = clean(data.get('note_category', ''), 40)
        note_text = clean(data.get('text', ''), MAX_WORK_NOTE_TEXT)
        source = clean(data.get('source', ''), MAX_WORK_NOTE_SOURCE)
        cleaned_project_id = identifier(project_id)
        entry = await run_mutation(
            'add_work_note',
            cleaned_project_id,
            note_category=note_category,
            text=note_text,
            note_date=note_date or None,
            source=source,
            producer='reading_room_ui',
        )
        return await render_after_saved(
            request,
            cleaned_project_id,
            message='Added Work note (attested by author).',
            saved_entry=entry,
        )

    @app.post(
        '/projects/{project_id}/work-record/notes/confirm',
        responses=deepcopy(_REDACTION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_CONFIRM_WORK_NOTE_OPENAPI),
    )
    async def confirm_work_note(request: Request, project_id: str):
        data = await form(request)
        note_id = identifier(clean(data.get('note_id', ''), 160))
        note_comment = clean(data.get('note', ''), MAX_WORK_NOTE_COMMENT)
        cleaned_project_id = identifier(project_id)
        entry = await run_mutation(
            'confirm_work_note',
            cleaned_project_id,
            note_id,
            note=note_comment,
            producer='reading_room_ui',
        )
        return await render_after_saved(
            request,
            cleaned_project_id,
            message=f'Confirmed Work note {note_id} as author-attested work.',
            saved_entry=entry,
        )

    @app.post(
        '/projects/{project_id}/work-record/notes/edit',
        responses=deepcopy(_REDACTION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_EDIT_WORK_NOTE_OPENAPI),
    )
    async def edit_work_note(request: Request, project_id: str):
        data = await form(request)
        note_id = identifier(clean(data.get('note_id', ''), 160))
        note_date = clean(data.get('note_date', ''), 20) if 'note_date' in data else None
        note_category = clean(data.get('note_category', ''), 40) if 'note_category' in data else None
        note_text = clean(data.get('text', ''), MAX_WORK_NOTE_TEXT) if 'text' in data else None
        source = clean(data.get('source', ''), MAX_WORK_NOTE_SOURCE) if 'source' in data else None
        clear_source = data.get('clear_source', '').strip().lower() in ('true', '1', 'on', 'yes')
        revision_note = clean(data.get('revision_note', ''), MAX_WORK_NOTE_COMMENT)
        cleaned_project_id = identifier(project_id)
        entry = await run_mutation(
            'edit_work_note',
            cleaned_project_id,
            note_id,
            note_date=note_date,
            note_category=note_category,
            text=note_text,
            source=source,
            clear_source=clear_source,
            revision_note=revision_note,
            producer='reading_room_ui',
        )
        return await render_after_saved(
            request,
            cleaned_project_id,
            message=f'Recorded revision for Work note {note_id} (attested by author).',
            saved_entry=entry,
        )

    @app.post(
        '/projects/{project_id}/work-record/notes/dismiss',
        responses=deepcopy(_REDACTION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_DISMISS_WORK_NOTE_OPENAPI),
    )
    async def dismiss_work_note(request: Request, project_id: str):
        data = await form(request)
        note_id = identifier(clean(data.get('note_id', ''), 160))
        reason = clean(data.get('reason', ''), MAX_WORK_NOTE_COMMENT)
        cleaned_project_id = identifier(project_id)
        entry = await run_mutation(
            'dismiss_work_note',
            cleaned_project_id,
            note_id,
            reason=reason,
            producer='reading_room_ui',
        )
        return await render_after_saved(
            request,
            cleaned_project_id,
            message=f'Dismissed pending agent Work note {note_id}. Original entry remains in the timeline.',
            saved_entry=entry,
        )

    @app.post(
        '/projects/{project_id}/work-record/attachments/attach',
        responses=deepcopy(_REDACTION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_ATTACH_EVIDENCE_OPENAPI),
    )
    async def attach_work_record_evidence(request: Request, project_id: str):
        data = await form(request)
        raw_source_path = data.get('source_path', '')
        if len(raw_source_path) > MAX_SOURCE_PATH:
            raise HTTPException(400, f'Please keep this field to {MAX_SOURCE_PATH:,} characters or fewer.')
        kind = clean(data.get('kind', ''), 40)
        source_label = clean(data.get('source_label', ''), MAX_ATTACHMENT_SOURCE_LABEL)
        event_date = clean(data.get('event_date', ''), 20)
        note = clean(data.get('note', ''), MAX_ATTACHMENT_NOTE)
        cleaned_project_id = identifier(project_id)
        result = await run_mutation(
            'attach_work_record_evidence',
            cleaned_project_id,
            raw_source_path,
            kind=kind,
            source_label=source_label,
            event_date=event_date or None,
            note=note,
            producer='reading_room_ui',
        )
        att = result['attachment']
        return await render_after_saved(
            request,
            cleaned_project_id,
            message=f"Archived and attached {att['raw_filename']} ({att['attachment_id']}).",
            saved_entry=result['entry'],
        )

    @app.post(
        '/projects/{project_id}/work-record/attachments/unlink',
        responses=deepcopy(_REDACTION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_UNLINK_EVIDENCE_OPENAPI),
    )
    async def unlink_work_record_evidence(request: Request, project_id: str):
        data = await form(request)
        attachment_id = clean(data.get('attachment_id', ''), 64)
        reason = clean(data.get('reason', ''), MAX_ATTACHMENT_NOTE)
        cleaned_project_id = identifier(project_id)
        result = await run_mutation(
            'unlink_work_record_evidence',
            cleaned_project_id,
            attachment_id,
            reason=reason,
            producer='reading_room_ui',
        )
        return await render_after_saved(
            request,
            cleaned_project_id,
            message=f'Unlinked evidence attachment {attachment_id}. Original archived bytes remain intact.',
            saved_entry=result['entry'],
        )

    @app.post('/projects/{project_id}/work-record/verify')
    async def verify_work_record(request: Request, project_id: str):
        await form(request)
        verification = await run_mutation('verify_work_record', identifier(project_id))
        if verification['valid']:
            count = verification['entry_count']
            if count == 0:
                msg = 'Project work record verified intact (no entries recorded yet).'
            else:
                unit = 'entry' if count == 1 else 'entries'
                msg = f"Project work record verified intact ({count} {unit})."
            return await render_project_view(request, identifier(project_id), message=msg)
        first_issue = (
            verification['issues'][0]['message']
            if verification.get('issues')
            else 'Work-record integrity verification failed.'
        )
        return await render_project_view(
            request,
            identifier(project_id),
            error=f'Project work record verification failed: {first_issue}',
            status_code=409,
        )

    @app.post(
        '/projects/{project_id}/work-record/fingerprint',
        responses=deepcopy(_REDACTION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_PRODUCE_FINGERPRINT_OPENAPI),
    )
    async def produce_work_record_fingerprint(request: Request, project_id: str):
        data = await form(request)
        note = clean(data.get('note', ''), MAX_FINGERPRINT_NOTE)
        cleaned_project_id = identifier(project_id)
        produced = await run_mutation(
            'produce_work_record_fingerprint',
            cleaned_project_id,
            note=note,
            producer='reading_room_ui',
        )
        produced_fp = {
            'fingerprint': produced.get('fingerprint', ''),
            'format_version': produced.get('format_version', 'RRFP1'),
            'record_tag': produced.get('record_tag', ''),
            'fingerprinted_seq': produced.get('fingerprinted_seq'),
            'fingerprinted_hash': produced.get('fingerprinted_hash', ''),
            'utc_time': produced.get('utc_time', ''),
            'spoken_summary': produced.get('spoken_summary', ''),
            'note': produced.get('note', ''),
            'delivery_claimed': bool(produced.get('delivery_claimed', False)),
            'entry_id': (produced.get('entry') or {}).get('entry_id', ''),
            'entry_seq': (produced.get('entry') or {}).get('seq'),
            'recorded_at': (produced.get('entry') or {}).get('timestamp', ''),
            'actor': produced.get('actor'),
        }
        return await render_after_saved(
            request,
            cleaned_project_id,
            message=str(produced.get('message') or 'Created Record stamp (work record reference).'),
            saved_entry=produced.get('entry'),
            produced_fingerprint=produced_fp,
            fallback_latest_fingerprint=produced_fp,
        )

    @app.post(
        '/projects/{project_id}/work-record/verify-fingerprint',
        responses=deepcopy(_REDACTION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_VERIFY_FINGERPRINT_OPENAPI),
    )
    async def verify_work_record_fingerprint(request: Request, project_id: str):
        data = await form(request)
        against = data.get('against', '')
        if not isinstance(against, str):
            raise HTTPException(400, 'Work record reference must be text.')
        if len(against) > 2000:
            raise HTTPException(400, 'Please keep the work record reference to 2,000 characters or fewer.')
        cleaned_project_id = identifier(project_id)
        raw_fp_result = await run_mutation(
            'verify_work_record',
            cleaned_project_id,
            against=against,
        )
        fp_result = {**raw_fp_result, 'submitted_fingerprint': against}
        if fp_result.get('valid'):
            return await render_project_view(
                request,
                cleaned_project_id,
                message=str(fp_result.get('message') or 'Work record reference verified.'),
                fingerprint_verification=fp_result,
            )
        status_code = 409 if fp_result.get('failure_code') == 'chain_tampering' else 400
        return await render_project_view(
            request,
            cleaned_project_id,
            error=str(fp_result.get('message') or 'Work record reference verification failed.'),
            status_code=status_code,
            fingerprint_verification=fp_result,
        )

    @app.post(
        '/projects/{project_id}/work-record/conversations/import',
        responses=deepcopy(_CONVERSATION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_IMPORT_CONVERSATION_OPENAPI),
    )
    async def import_work_record_conversation(request: Request, project_id: str):
        data = await form(request)
        raw_source_path = data.get('source_path', '')
        if len(raw_source_path) > MAX_SOURCE_PATH:
            raise HTTPException(400, f'Please keep this field to {MAX_SOURCE_PATH:,} characters or fewer.')
        source_path = raw_source_path
        fmt = clean(data.get('format', 'auto') or 'auto', 20)
        title = clean(data.get('title', ''), MAX_CONVERSATION_TITLE)
        note = clean(data.get('note', ''), MAX_LINK_NOTE)
        cleaned_project_id = identifier(project_id)
        result = await run_mutation(
            'import_work_record_conversation',
            source_path,
            fmt=fmt,
            title=title,
            project_ids=[cleaned_project_id],
            note=note,
            producer='reading_room_ui',
        )
        conv = result['conversation']
        fmt_label = conversation_format_label(str(conv.get('format') or ''))
        verb = 'Linked archived' if result.get('already_imported') else 'Imported and linked'
        saved_entry = result['entries'][0] if result.get('entries') else None
        return await render_after_saved(
            request,
            cleaned_project_id,
            message=f"{verb} {fmt_label} “{conv['title']}” ({conv['conversation_id']}).",
            saved_entry=saved_entry,
        )

    @app.post(
        '/projects/{project_id}/work-record/conversations/link',
        responses=deepcopy(_CONVERSATION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_LINK_CONVERSATION_OPENAPI),
    )
    async def link_work_record_conversation(request: Request, project_id: str):
        data = await form(request)
        conversation_id = clean(data.get('conversation_id', ''), 64)
        note = clean(data.get('note', ''), MAX_LINK_NOTE)
        cleaned_project_id = identifier(project_id)
        result = await run_mutation(
            'link_work_record_conversation',
            conversation_id,
            [cleaned_project_id],
            note=note,
            producer='reading_room_ui',
        )
        conv = result['conversation']
        saved_entry = result['entries'][0] if result.get('entries') else None
        return await render_after_saved(
            request,
            cleaned_project_id,
            message=f"Linked conversation “{conv['title']}” ({conv['conversation_id']}) to this project.",
            saved_entry=saved_entry,
        )

    @app.post(
        '/projects/{project_id}/work-record/conversations/unlink',
        responses=deepcopy(_CONVERSATION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_UNLINK_CONVERSATION_OPENAPI),
    )
    async def unlink_work_record_conversation(request: Request, project_id: str):
        data = await form(request)
        conversation_id = clean(data.get('conversation_id', ''), 64)
        reason = clean(data.get('reason', ''), MAX_LINK_NOTE)
        cleaned_project_id = identifier(project_id)
        result = await run_mutation(
            'unlink_work_record_conversation',
            conversation_id,
            [cleaned_project_id],
            reason=reason,
            producer='reading_room_ui',
        )
        conv = result['conversation']
        saved_entry = result['entries'][0] if result.get('entries') else None
        return await render_after_saved(
            request,
            cleaned_project_id,
            message=(
                f"Unlinked conversation “{conv['title']}” ({conv['conversation_id']}) from this project. "
                'The archived transcript copy remains intact.'
            ),
            saved_entry=saved_entry,
        )

    @app.post(
        '/projects/{project_id}/work-record/redactions',
        responses=deepcopy(_REDACTION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_ADD_REDACTION_OPENAPI),
    )
    async def add_work_record_redaction(request: Request, project_id: str):
        data = await form(request)
        target_kind = clean(data.get('target_kind', 'entry') or 'entry', 40)
        start = _parse_nonneg_int(data.get('start', ''), 'Start character offset', minimum=0)
        end = _parse_nonneg_int(data.get('end', ''), 'End character offset', minimum=1)
        reason = clean(data.get('reason', ''), MAX_REDACTION_REASON)
        export_scope = clean(data.get('export_scope', '') or GLOBAL_EXPORT_SCOPE, MAX_EXPORT_SCOPE)

        if target_kind == 'entry':
            entry_id = clean(data.get('entry_id', ''), 160)
            raw_field = data.get('field', '')
            if len(raw_field) > 160:
                raise HTTPException(400, 'Please keep this field to 160 characters or fewer.')
            field = raw_field if raw_field.startswith('details.') else raw_field.strip()
            entry = await run_mutation(
                'redact_work_record_entry',
                identifier(project_id),
                entry_id=entry_id,
                field=field,
                start=start,
                end=end,
                reason=reason,
                export_scope=export_scope,
                producer='reading_room_ui',
            )
        elif target_kind == 'conversation_turn':
            conversation_id = clean(data.get('conversation_id', ''), 64)
            turn_index = _parse_nonneg_int(data.get('turn_index', ''), 'Conversation turn number', minimum=1)
            field = clean(data.get('field', 'text') or 'text', 64)
            entry = await run_mutation(
                'redact_work_record_conversation_turn',
                identifier(project_id),
                conversation_id=conversation_id,
                turn_index=turn_index,
                start=start,
                end=end,
                field=field,
                reason=reason,
                export_scope=export_scope,
                producer='reading_room_ui',
            )
        elif target_kind == 'attachment':
            attachment_id = clean(data.get('attachment_id', ''), 64)
            field = clean(data.get('field', 'content') or 'content', 64)
            entry = await run_mutation(
                'redact_work_record_attachment',
                identifier(project_id),
                attachment_id=attachment_id,
                start=start,
                end=end,
                field=field,
                reason=reason,
                export_scope=export_scope,
                producer='reading_room_ui',
            )
        else:
            raise HTTPException(
                400,
                "Choose 'entry', 'conversation_turn', or 'attachment' as the redaction target.",
            )

        recorded_scope = entry.get('details', {}).get('export_scope', export_scope)
        scope_label = 'all exports' if recorded_scope == GLOBAL_EXPORT_SCOPE else f'export scope “{recorded_scope}”'
        return await render_after_saved(
            request,
            identifier(project_id),
            message=(
                f"Recorded visible export redaction (Entry #{entry['seq']}) for {scope_label}. "
                'Original bytes remain intact in the private work record.'
            ),
            saved_entry=entry,
        )

    @app.post(
        '/projects/{project_id}/work-record/redactions/remove',
        responses=deepcopy(_REDACTION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_REMOVE_REDACTION_OPENAPI),
    )
    async def remove_work_record_redaction(request: Request, project_id: str):
        data = await form(request)
        redaction_id = clean(data.get('redaction_id', ''), 160)
        reason = clean(data.get('reason', ''), MAX_REDACTION_REASON)
        removed_entry = await run_mutation(
            'remove_work_record_redaction',
            identifier(project_id),
            redaction_id,
            reason=reason,
            producer='reading_room_ui',
        )
        return await render_after_saved(
            request,
            identifier(project_id),
            message=(
                f'Removed export redaction {redaction_id}. '
                'The prior redaction entry remains in the work record.'
            ),
            saved_entry=removed_entry,
        )

    @app.post(
        '/projects/{project_id}/work-record/delete',
        responses=deepcopy(_REDACTION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_DELETE_WORK_RECORD_OPENAPI),
    )
    async def delete_work_record(request: Request, project_id: str):
        data = await form(request)
        confirm = data.get('confirm', '').strip().lower() == 'true'
        confirm_project_id = clean(data.get('confirm_project_id', ''), 160)
        acknowledge_retention_risk = data.get('acknowledge_retention_risk', '').strip().lower() == 'true'
        deleted = await run_mutation(
            'delete_work_record',
            identifier(project_id),
            confirm=confirm,
            confirm_project_id=confirm_project_id,
            acknowledge_retention_risk=acknowledge_retention_risk,
        )
        count = deleted.get('deleted_entry_count', 0)
        unit = 'entry' if count == 1 else 'entries'
        return await render_after_saved(
            request,
            identifier(project_id),
            message=(
                f"Deleted Project work record for “{deleted['project_title']}” ({count} {unit} removed). "
                'The Project itself and any archived conversations remain intact in private storage.'
            ),
        )

    @app.get('/projects/{project_id}/work-record/export')
    async def export_work_record(
        project_id: str,
        format: str = Query('html', max_length=20),
        export_scope: str = Query('', max_length=MAX_EXPORT_SCOPE),
    ):
        return await build_export_response(project_id, format, export_scope=export_scope)

    @app.post('/projects/{project_id}/work-record/export')
    async def download_work_record(request: Request, project_id: str):
        data = await form(request)
        return await build_export_response(
            project_id,
            data.get('format', 'html'),
            export_scope=data.get('export_scope', ''),
        )

    @app.get('/projects/{project_id}/work-record/export-bundle')
    async def export_submission_bundle(
        project_id: str,
        export_scope: str = Query('', max_length=MAX_EXPORT_SCOPE),
    ):
        return await build_bundle_response(project_id, export_scope=export_scope)

    @app.post('/projects/{project_id}/work-record/export-bundle')
    async def download_submission_bundle(request: Request, project_id: str):
        data = await form(request)
        return await build_bundle_response(
            project_id,
            export_scope=data.get('export_scope', ''),
        )

    @app.post(
        '/projects/{project_id}/work-record/seal-submission',
        responses=deepcopy(_REDACTION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_SEAL_SUBMISSION_OPENAPI),
    )
    async def seal_work_record_submission(request: Request, project_id: str):
        content_type = request.headers.get('content-type', '').split(';')[0].strip().lower()
        if content_type == 'application/json':
            data = await _parse_quotation_upload_form(request)
        elif content_type == 'application/x-www-form-urlencoded':
            data = await form(request)
        else:
            raise HTTPException(415, 'Submit this form using the Reading Room controls.')

        cleaned_project_id = identifier(project_id)
        disclosure_text = data.get('disclosure_text', '')
        note = clean(data.get('note', ''), MAX_SUBMISSION_NOTE)
        raw_source_path = data.get('source_path', '').strip()
        if len(raw_source_path) > MAX_SOURCE_PATH:
            raise HTTPException(400, f'Please keep this field to {MAX_SOURCE_PATH:,} characters or fewer.')
        raw_b64 = data.get('submitted_base64', '')
        submitted_filename = data.get('submitted_filename', '').strip()[:255]
        raw_no_file = data.get('no_file', '').strip().lower()
        no_file = raw_no_file in ('true', '1', 'on', 'yes')

        file_bytes: bytes | None = None
        if raw_b64:
            if len(raw_b64) > MAX_QUOTATION_UPLOAD_BODY:
                raise HTTPException(413, 'The submitted file exceeds the safety size limit.')
            try:
                file_bytes = base64.b64decode(raw_b64, validate=True)
            except (binascii.Error, ValueError):
                raise HTTPException(400, 'The uploaded submission file could not be decoded.') from None
            if len(file_bytes) > MAX_SUBMISSION_BYTES:
                raise HTTPException(413, f'The submitted file exceeds the {MAX_SUBMISSION_BYTES:,}-byte safety limit.')
        if no_file and (raw_source_path or file_bytes is not None):
            raise HTTPException(400, 'Choose either submitting without a file or attaching a .docx/.pdf file, not both.')
        if raw_source_path and file_bytes is not None:
            raise HTTPException(400, 'Provide either a local file path or an uploaded file, not both.')

        sealed = await run_mutation(
            'seal_work_record_submission',
            cleaned_project_id,
            disclosure_text=disclosure_text,
            source_path=None if no_file else (raw_source_path or None),
            file_bytes=None if no_file else file_bytes,
            filename=submitted_filename or None,
            note=note,
            producer='reading_room_ui',
        )
        fp_entry = sealed['fingerprint_entry']
        fp_details = fp_entry.get('details', {})
        fallback_fp = {
            'entry_id': fp_entry['entry_id'],
            'seq': fp_entry['seq'],
            'timestamp': fp_entry['timestamp'],
            'fingerprint': sealed['fingerprint'],
            'spoken_summary': sealed['spoken_summary'],
            'captured_at': fp_details.get('captured_at', ''),
            'fingerprinted_seq': sealed['fingerprinted_seq'],
            'fingerprinted_hash': sealed['fingerprinted_hash'],
            'record_tag': fp_details.get('record_tag', ''),
            'current_head_seq': fp_entry['seq'],
            'current_head_hash': fp_entry['content_hash'],
            'entries_added_since': 1,
            'head_verified': True,
        }
        produced_fp = {
            'project_id': cleaned_project_id,
            'project_title': sealed.get('project_title', cleaned_project_id),
            'fingerprint': sealed['fingerprint'],
            'spoken_summary': sealed['spoken_summary'],
            'fingerprinted_seq': sealed['fingerprinted_seq'],
            'fingerprinted_hash': sealed['fingerprinted_hash'],
            'utc_time': fp_details.get('captured_at', ''),
            'entry': fp_entry,
            'message': sealed['message'],
        }
        return await render_after_saved(
            request,
            cleaned_project_id,
            message=sealed['message'],
            saved_entry=sealed['seal_entry'],
            produced_fingerprint=produced_fp,
            fallback_latest_fingerprint=fallback_fp,
            fallback_latest_submission=sealed['submission'],
        )

    @app.post(
        '/projects/{project_id}/work-record/proofread/record',
        responses=deepcopy(_REDACTION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_RECORD_PROOFREAD_OPENAPI),
    )
    async def record_proofread_pass(request: Request, project_id: str):
        data = await form(request)
        agent_name = clean(data.get('agent_name', ''), MAX_ACTOR_NAME)
        if not agent_name:
            raise HTTPException(400, 'Provide the local agent name for this proofreading pass.')
        raw_draft_path = data.get('draft_path', '')
        if len(raw_draft_path) > MAX_SOURCE_PATH:
            raise HTTPException(400, f'Please keep this field to {MAX_SOURCE_PATH:,} characters or fewer.')
        edits_json = data.get('edits_json', '')
        conversation_id = clean(data.get('conversation_id', ''), 64) or None
        attachment_id = clean(data.get('attachment_id', ''), 160) or None
        cleaned_project_id = identifier(project_id)
        result = await run_mutation(
            'record_proofread_pass',
            cleaned_project_id,
            agent_name=agent_name,
            draft_path=raw_draft_path,
            edits_json=edits_json,
            conversation_id=conversation_id,
            attachment_id=attachment_id,
            producer='reading_room_ui',
        )
        snap = result['snapshot']
        edit_count = int(result['edit_count'])
        comment_count = int(result['comment_count'])
        return await render_after_saved(
            request,
            cleaned_project_id,
            message=(
                f"Recorded proofreading pass {result['pass_id']} from {result['agent_name']} "
                f"with .{snap['draft_format']} draft snapshot ({snap['snapshot_id']}, "
                f"{edit_count} mechanics {'edit' if edit_count == 1 else 'edits'}, "
                f"{comment_count} substantive {'comment' if comment_count == 1 else 'comments'})."
            ),
            saved_entry=result['draft_snapshot_entry'],
        )

    @app.post(
        '/projects/{project_id}/work-record/proofread/reconcile',
        responses=deepcopy(_REDACTION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_RECONCILE_PROOFREAD_OPENAPI),
    )
    async def reconcile_proofread_pass(request: Request, project_id: str):
        data = await form(request)
        raw_draft_path = data.get('draft_path', '')
        if len(raw_draft_path) > MAX_SOURCE_PATH:
            raise HTTPException(400, f'Please keep this field to {MAX_SOURCE_PATH:,} characters or fewer.')
        pass_id = clean(data.get('pass_id', ''), 160) or None
        cleaned_project_id = identifier(project_id)
        result = await run_mutation(
            'reconcile_proofread_pass',
            cleaned_project_id,
            draft_path=raw_draft_path,
            pass_id=pass_id,
            producer='reading_room_ui',
        )
        return await render_after_saved(
            request,
            cleaned_project_id,
            message=(
                f"Reconciled proofreading pass {result['pass_id']}: "
                f"{result['adopted_count']} adopted, {result['rejected_count']} rejected, "
                f"{result['rewritten_count']} rewritten, {result['ambiguous_count']} ambiguous."
            ),
            saved_entry=result['entry'],
        )

    @app.post(
        '/projects/{project_id}/work-record/proofread/confirm',
        responses=deepcopy(_REDACTION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_CONFIRM_PROOFREAD_OPENAPI),
    )
    async def confirm_proofread_decisions(request: Request, project_id: str):
        data = await form(request)
        pass_id = clean(data.get('pass_id', ''), 160)
        if not pass_id:
            raise HTTPException(400, 'Provide the proofreading pass ID to confirm.')
        raw_decisions = data.get('decisions_json', '')
        try:
            parsed_decisions = parse_proofread_payload_json(raw_decisions, label='Editorial decisions JSON')
        except (ValueError, PolicyConfigurationError, QuotationCheckError) as exc:
            raise HTTPException(400, str(exc)) from None
        if not isinstance(parsed_decisions, dict):
            raise HTTPException(400, 'Editorial decisions must be a JSON object mapping edit_id to classification.')
        note = clean(data.get('note', ''), MAX_NOTE)
        checked_draft_sha256 = clean(data.get('checked_draft_sha256', ''), 64) or None
        cleaned_project_id = identifier(project_id)
        result = await run_mutation(
            'confirm_proofread_decisions',
            cleaned_project_id,
            pass_id=pass_id,
            decisions=parsed_decisions,
            note=note,
            producer='reading_room_ui',
            checked_draft_sha256=checked_draft_sha256,
        )
        return await render_after_saved(
            request,
            cleaned_project_id,
            message=(
                f"Confirmed author editorial decisions for pass {result['pass_id']} "
                f"({result['confirmed_count']} edit(s) confirmed; {result['unresolved_count']} unresolved)."
            ),
            saved_entry=result['entry'],
        )

    async def _parse_pre_submission_payload(request: Request) -> dict[str, Any]:
        content_type = request.headers.get('content-type', '').split(';')[0].strip().lower()
        if content_type == 'application/json':
            data = await _parse_quotation_upload_form(request)
        elif content_type == 'application/x-www-form-urlencoded':
            data = await form(request)
        else:
            raise HTTPException(415, 'Submit this draft using the Reading Room controls.')

        fmt = data.get('draft_format', 'auto').strip().lower() or 'auto'
        if fmt not in ('auto', 'docx', 'markdown', 'md', 'txt'):
            raise HTTPException(400, 'Choose a supported draft format (auto, docx, markdown, or txt).')
        filename = data.get('draft_filename', '').strip()[:300]
        raw_b64 = data.get('draft_base64', '')
        draft_text = data.get('draft_text', '')
        draft_path = data.get('draft_path', '').strip()

        raw_include = data.get('include_assistive_tech', '').strip().lower()
        include_assistive: bool | None = None
        if raw_include in ('true', 'on', '1', 'yes'):
            include_assistive = True
        elif raw_include in ('false', 'off', '0', 'no'):
            include_assistive = False
        elif raw_include != '':
            raise HTTPException(400, 'Invalid assistive-technology disclosure toggle value.')

        raw_bytes: bytes | None = None
        if raw_b64:
            if len(raw_b64) > MAX_QUOTATION_UPLOAD_BODY:
                raise HTTPException(413, 'The submitted draft file exceeds the safety size limit.')
            try:
                raw_bytes = base64.b64decode(raw_b64, validate=True)
            except (binascii.Error, ValueError):
                raise HTTPException(400, 'The uploaded draft file could not be decoded.') from None
            limit = MAX_DOCX_BYTES if (fmt == 'docx' or filename.lower().endswith('.docx')) else MAX_TEXT_DRAFT_BYTES
            if len(raw_bytes) > limit:
                raise HTTPException(413, f'The submitted draft exceeds the {limit:,}-byte safety limit.')
            return {
                'raw_bytes': raw_bytes,
                'text': None,
                'file_path': None,
                'fmt': fmt,
                'filename': filename or 'Draft',
                'include_assistive_tech': include_assistive,
            }
        if draft_text.strip():
            if len(draft_text.encode('utf-8')) > MAX_TEXT_DRAFT_BYTES:
                raise HTTPException(413, f'The submitted draft exceeds the {MAX_TEXT_DRAFT_BYTES:,}-byte safety limit.')
            return {
                'raw_bytes': None,
                'text': draft_text,
                'file_path': None,
                'fmt': 'md' if fmt == 'auto' else fmt,
                'filename': filename or 'Draft text',
                'include_assistive_tech': include_assistive,
            }
        if draft_path:
            return {
                'raw_bytes': None,
                'text': None,
                'file_path': draft_path,
                'fmt': fmt,
                'filename': filename,
                'include_assistive_tech': include_assistive,
            }
        raise HTTPException(400, 'Choose a .docx, Markdown, or plain-text file, or paste draft text to check.')

    @app.post(
        '/projects/{project_id}/work-record/pre-submission-check',
        responses=deepcopy(_REDACTION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_PRE_SUBMISSION_CHECK_OPENAPI),
    )
    async def run_pre_submission_check_ui(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        parsed = await _parse_pre_submission_payload(request)
        report = await run_mutation(
            'pre_submission_check',
            clean_pid,
            file_path=parsed['file_path'],
            raw_bytes=parsed['raw_bytes'],
            text=parsed['text'],
            fmt=parsed['fmt'],
            filename=parsed['filename'],
            include_assistive_tech=parsed['include_assistive_tech'],
            producer='reading_room_ui',
        )
        counts = report.get('counts') or {}
        blocking = int(counts.get('blocking_count', 0))
        status_phrase = (
            'Ready (soft gate — no blocking items remain)'
            if report.get('ready')
            else f'Review recommended ({blocking} blocking {"item" if blocking == 1 else "items"})'
        )
        return await render_project_view(
            request,
            clean_pid,
            pre_submission_report=report,
            message=(
                f"Ready-to-submit check complete for {report['draft']['filename']}: "
                f"{status_phrase}. Never blocks export or submission."
            ),
        )

    @app.post(
        '/api/projects/{project_id}/work-record/pre-submission-check',
        response_model=PreSubmissionCheckResponse,
        responses=deepcopy(_WORK_RECORD_ACTIVITY_RESPONSES),
        openapi_extra=deepcopy(_PRE_SUBMISSION_CHECK_OPENAPI),
    )
    async def api_run_pre_submission_check(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        parsed = await _parse_pre_submission_payload(request)
        return await run_mutation(
            'pre_submission_check',
            clean_pid,
            file_path=parsed['file_path'],
            raw_bytes=parsed['raw_bytes'],
            text=parsed['text'],
            fmt=parsed['fmt'],
            filename=parsed['filename'],
            include_assistive_tech=parsed['include_assistive_tech'],
            producer='reading_room_ui',
        )

    @app.post(
        '/projects/{project_id}/work-record/pre-submission-check/assistive-tech',
        responses=deepcopy(_REDACTION_FORM_HTML_RESPONSES),
        openapi_extra=deepcopy(_PRE_SUBMISSION_ASSISTIVE_OPENAPI),
    )
    async def set_assistive_tech_disclosure(request: Request, project_id: str):
        data = await form(request)
        raw = data.get('enabled', '').strip().lower()
        if raw in ('true', 'on', '1', 'yes'):
            enabled = True
        elif raw in ('false', 'off', '0', 'no'):
            enabled = False
        else:
            raise HTTPException(400, 'Choose whether to include the optional assistive-technology disclosure sentence.')
        clean_pid = identifier(project_id)
        updated = await run_mutation(
            'set_project_assistive_technology_disclosure',
            clean_pid,
            enabled=enabled,
        )
        return await render_after_saved(
            request,
            clean_pid,
            fallback_project=updated,
            message=(
                'Included optional assistive-technology disclosure sentence for this Project (remembered).'
                if enabled
                else 'Omitted optional assistive-technology disclosure sentence for this Project (remembered).'
            ),
        )

    @app.post(
        '/api/projects/{project_id}/work-record/pre-submission-check/acknowledge',
        response_model=QuotationCheckAckResponse,
        responses=deepcopy(_WORK_RECORD_ACTIVITY_RESPONSES),
        openapi_extra=deepcopy(_PRE_SUBMISSION_ACK_OPENAPI),
    )
    async def api_acknowledge_pre_submission(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        data = await form(request)
        finding_kind = clean(data.get('finding_kind', ''), 120)
        target_key = clean(data.get('target_key', ''), 300)
        target_sha256 = clean(data.get('target_sha256', ''), 64)
        reason = data.get('reason', '')
        finding_label = clean(data.get('finding_label', ''), 300)
        raw_req_id = clean(data.get('request_id', ''), 160)
        request_id = identifier(raw_req_id) if raw_req_id else None
        result = await run_mutation(
            'acknowledge_pre_submission_finding',
            clean_pid,
            finding_kind=finding_kind,
            target_key=target_key,
            target_sha256=target_sha256,
            reason=reason,
            finding_label=finding_label,
            producer='reading_room_ui',
            request_id=request_id,
        )
        acknowledgments = await run_mutation(
            'pre_submission_acknowledgments',
            clean_pid,
            include_revoked=True,
        )
        return {
            'ok': True,
            'message': str(result.get('message') or 'Acknowledged ready-to-submit finding.'),
            'acknowledgment': result.get('acknowledgment'),
            'acknowledgments': acknowledgments,
            'work_record_entry': result.get('work_record_entry'),
        }

    @app.post(
        '/api/projects/{project_id}/work-record/pre-submission-check/revoke',
        response_model=QuotationCheckAckResponse,
        responses=deepcopy(_WORK_RECORD_ACTIVITY_RESPONSES),
        openapi_extra=deepcopy(_PRE_SUBMISSION_REVOKE_OPENAPI),
    )
    async def api_revoke_pre_submission_ack(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        data = await form(request)
        ack_id = identifier(data.get('acknowledgment_id', '').strip())
        reason = data.get('reason', '').strip()
        raw_req_id = clean(data.get('request_id', ''), 160)
        request_id = identifier(raw_req_id) if raw_req_id else None
        result = await run_mutation(
            'revoke_pre_submission_acknowledgment',
            clean_pid,
            ack_id,
            reason=reason,
            producer='reading_room_ui',
            request_id=request_id,
        )
        acknowledgments = await run_mutation(
            'pre_submission_acknowledgments',
            clean_pid,
            include_revoked=True,
        )
        return {
            'ok': True,
            'message': str(result.get('message') or 'Reopened ready-to-submit finding.'),
            'acknowledgment': result.get('acknowledgment'),
            'acknowledgments': acknowledgments,
            'work_record_entry': result.get('work_record_entry'),
        }

    @app.get('/api/work-record/conversations', responses=deepcopy(_CONVERSATION_LIST_RESPONSES))
    async def api_work_record_conversations() -> Any:
        try:
            return await call('list_work_record_conversations')
        except (ValueError, PolicyConfigurationError, QuotationCheckError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/projects/{project_id}/work-record')
    async def api_project_work_record(project_id: str) -> Any:
        try:
            return await call('project_work_record', identifier(project_id))
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get(
        '/api/projects/{project_id}/work-record/conversations',
        responses=deepcopy(_PROJECT_CONVERSATIONS_RESPONSES),
    )
    async def api_project_work_record_conversations(project_id: str) -> Any:
        try:
            return await call('list_work_record_conversations', project_id=identifier(project_id))
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except (ValueError, PolicyConfigurationError, QuotationCheckError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get(
        '/api/projects/{project_id}/work-record/conversations/{conversation_id}/turns',
        responses=deepcopy(_CONVERSATION_TURNS_RESPONSES),
    )
    async def api_project_work_record_conversation_turns(project_id: str, conversation_id: str) -> Any:
        try:
            return await call(
                'work_record_conversation_turns',
                identifier(project_id),
                identifier(conversation_id),
            )
        except (ProjectNotFoundError, ConversationNotFoundError) as exc:
            raise HTTPException(404, str(exc)) from None
        except WorkRecordIntegrityError as exc:
            raise HTTPException(409, str(exc)) from None
        except (ValueError, PolicyConfigurationError, QuotationCheckError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get(
        '/api/projects/{project_id}/work-record/attachments',
        responses=deepcopy(_PROJECT_ATTACHMENTS_RESPONSES),
    )
    async def api_project_work_record_attachments(project_id: str) -> Any:
        try:
            return await call('list_work_record_attachments', identifier(project_id))
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except (ValueError, PolicyConfigurationError, QuotationCheckError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get(
        '/api/projects/{project_id}/work-record/attachments/{attachment_id}/text',
        responses=deepcopy(_ATTACHMENT_TEXT_RESPONSES),
    )
    async def api_project_work_record_attachment_text(project_id: str, attachment_id: str) -> Any:
        try:
            return await call(
                'work_record_attachment_text',
                identifier(project_id),
                identifier(attachment_id),
            )
        except (ProjectNotFoundError, AttachmentNotFoundError) as exc:
            raise HTTPException(404, str(exc)) from None
        except WorkRecordIntegrityError as exc:
            raise HTTPException(409, str(exc)) from None
        except (ValueError, PolicyConfigurationError, QuotationCheckError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get(
        '/api/projects/{project_id}/work-record/verify',
        responses=deepcopy(_PROJECT_CONVERSATIONS_RESPONSES),
    )
    async def api_verify_work_record(
        project_id: str,
        against: str | None = Query(None, max_length=2000),
    ) -> Any:
        try:
            return await call('verify_work_record', identifier(project_id), against=against)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except (ValueError, PolicyConfigurationError, QuotationCheckError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/projects/{project_id}/work-record/mark-read',
        response_model=WorkRecordActivityResponse,
        responses=deepcopy(_WORK_RECORD_ACTIVITY_RESPONSES),
        openapi_extra=deepcopy(_WORK_RECORD_POST_OPENAPI),
    )
    async def api_mark_read(request: Request, project_id: str) -> Any:
        data = await form(request)
        scope = data.get('scope', '').strip().lower()
        if scope not in ('unit', 'passage'):
            raise HTTPException(
                400,
                'Mark as read applies strictly to one reading unit or passage, never a whole book.',
            )
        target_id = identifier(data.get('target_id', '').strip())
        note = clean(data.get('note', ''), MAX_NOTE)
        return await run_mutation(
            'mark_read',
            identifier(project_id),
            unit_id=target_id if scope == 'unit' else None,
            passage_id=target_id if scope == 'passage' else None,
            note=note,
            producer='reading_room_ui',
        )

    @app.post(
        '/api/projects/{project_id}/work-record/verify-quotation',
        response_model=WorkRecordActivityResponse,
        responses=deepcopy(_WORK_RECORD_ACTIVITY_RESPONSES),
        openapi_extra=deepcopy(_WORK_RECORD_POST_OPENAPI),
    )
    async def api_verify_quotation(request: Request, project_id: str) -> Any:
        data = await form(request)
        scope = data.get('scope', '').strip().lower()
        if scope not in ('selection', 'passage', 'unit'):
            raise HTTPException(400, 'Choose a selection, passage, or reading unit to verify.')
        target_id = identifier(data.get('target_id', '').strip())
        raw_segment = clean(data.get('segment_id', ''), 160)
        segment_id = identifier(raw_segment) if raw_segment else None
        locator_value = clean(data.get('locator_value', ''), 300)
        locator: dict[str, Any] | None = None
        if locator_value:
            locator_type = clean(data.get('locator_type', 'page'), 20) or 'page'
            locator_verified = data.get('locator_verified', '').strip().lower() in ('yes', 'true', '1', 'on')
            locator_evidence = clean(data.get('locator_evidence', ''), MAX_NOTE)
            locator = {
                'type': locator_type,
                'value': locator_value,
                'verified': locator_verified,
                'evidence': locator_evidence,
            }
        evidence = clean(data.get('evidence', ''), MAX_NOTE)
        note = clean(data.get('note', ''), MAX_NOTE)
        raw_request_id = clean(data.get('request_id', ''), 160)
        request_id = identifier(raw_request_id) if raw_request_id else None
        verify_kwargs: dict[str, Any] = {
            'selection_id': target_id if scope == 'selection' else None,
            'passage_id': target_id if scope == 'passage' else None,
            'unit_id': target_id if scope == 'unit' else None,
            'segment_id': segment_id,
            'locator': locator,
            'evidence': evidence,
            'note': note,
            'producer': 'reading_room_ui',
        }
        if request_id is not None:
            verify_kwargs['request_id'] = request_id
        return await run_mutation(
            'record_quotation_verification',
            identifier(project_id),
            **verify_kwargs,
        )

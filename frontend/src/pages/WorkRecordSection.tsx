import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { apiGet, type Fields, type JsonObject, type UiPage } from '../api';
import { humanize, number, object, records, text } from './AdminShared';
import { ProofreadingSection } from './ProofreadingSection';

type RunAction = (
  path: string,
  fields: Fields,
  options?: {
    onSuccess?: (page: UiPage) => void;
    onError?: (message: string) => void;
    focusFallback?: () => HTMLElement | null;
    focusScope?: () => HTMLElement | null;
  },
) => Promise<UiPage | undefined>;

type RunDownload = (path: string, fields: Fields, successMessage: string) => Promise<boolean>;

interface ParsedTurnToolCall {
  index: number;
  name: string;
  call_id: string;
  args_text: string;
}

interface ParsedTurn {
  index: number;
  line_number: number;
  speaker_role: string;
  speaker_label: string;
  record_type: string;
  timestamp: string;
  text: string;
  thinking: string;
  tool_calls: ParsedTurnToolCall[];
}

const CATEGORY_LABELS: Record<string, string> = {
  author_work: 'Author’s work',
  ai_assistance: 'AI assistance',
  record_event: 'Record event',
};

const WORK_NOTE_CATEGORY_LABELS: Record<string, string> = {
  reading: 'Reading',
  drafting: 'Drafting',
  research: 'Research',
  discussion: 'Discussion',
};

const ATTACHMENT_KIND_LABELS: Record<string, string> = {
  process_evidence: 'Author’s work (process evidence)',
  external_chat: 'AI assistance (external chat)',
};

const INLINE_ATTACHMENT_EXTENSIONS = new Set(['.md', '.txt']);

const FORMAT_LABELS: Record<string, string> = {
  antigravity: 'Antigravity transcript',
  codex: 'Codex session log',
};

const ENTRY_TYPE_LABELS: Record<string, string> = {
  author_note: 'Author note',
  work_note: 'Work note',
  work_note_confirmed: 'Work note confirmed',
  work_note_edited: 'Work note edited',
  work_note_dismissed: 'Work note dismissed',
  reading_marked: 'Marked as read',
  reading_opened: 'Reading session',
  read_aloud: 'Read-aloud session',
  selection_created: 'Selection created',
  quotation_verified: 'Quotation verified',
  quotation_check_acknowledged: 'Quotation-check discrepancy acknowledged',
  quotation_check_acknowledgment_revoked: 'Quotation-check acknowledgment reopened',
  pre_submission_check: 'Ready-to-submit check',
  pre_submission_acknowledged: 'Ready-to-submit finding acknowledged',
  pre_submission_acknowledgment_revoked: 'Ready-to-submit acknowledgment reopened',
  citation_verified: 'Citation details verified',
  draft_snapshot: 'Draft snapshot',
  editorial_decision: 'Editorial decision',
  author_action: 'Author action',
  manual_ai_entry: 'Manual AI entry',
  agent_search: 'Agent search',
  agent_read: 'Agent reading',
  agent_selection: 'Agent selection',
  agent_citation: 'Agent citation draft',
  agent_action: 'Agent action',
  conversation_linked: 'Linked agent conversation',
  conversation_unlinked: 'Unlinked agent conversation',
  evidence_attached: 'Evidence attachment archived',
  evidence_unlinked: 'Evidence attachment unlinked',
  ai_revision: 'AI revision',
  work_record_enabled: 'Project work record enabled',
  work_record_disabled: 'Project work record paused',
  redaction: 'Visible export redaction',
  redaction_removed: 'Visible export redaction removed',
  submission_seal: 'Submission seal',
  record_fingerprint_shared: 'Record stamp',
  record_event: 'Record event',
};

function formatLabel(fmt: string): string {
  return FORMAT_LABELS[fmt] ?? (fmt ? humanize(fmt) : 'Agent conversation');
}

function sourceDescription(enabled: boolean, source: string): string {
  if (source === 'course_default') return 'On by default for Course projects';
  if (source === 'project') {
    return enabled
      ? 'Enabled explicitly for this project'
      : 'Paused for this project (existing entries retained)';
  }
  return 'Off by default for standalone projects';
}

function actorLabel(actor: JsonObject): string {
  const kind = text(actor.kind);
  const name = text(actor.name, 'Author');
  if (kind === 'agent') return `Agent: ${name}`;
  return `${name} (author)`;
}

function entryHeading(entry: JsonObject): string {
  const seq = number(entry.seq);
  const entryType = text(entry.entry_type);
  const details = object(entry.details);
  if (entryType === 'manual_ai_entry') {
    const tool = text(details.tool, 'Manual AI entry');
    const eventDate = text(details.event_date);
    return `Entry #${seq}: ${tool}${eventDate ? ` (${eventDate})` : ''}`;
  }
  if (entryType === 'conversation_linked' || entryType === 'conversation_unlinked') {
    const typeLabel = ENTRY_TYPE_LABELS[entryType] ?? humanize(entryType);
    const title = text(details.title) || text(details.conversation_id);
    return title ? `Entry #${seq}: ${typeLabel} — ${title}` : `Entry #${seq}: ${typeLabel}`;
  }
  if (
    entryType === 'work_note' ||
    entryType === 'work_note_confirmed' ||
    entryType === 'work_note_edited' ||
    entryType === 'work_note_dismissed'
  ) {
    const typeLabel = ENTRY_TYPE_LABELS[entryType] ?? humanize(entryType);
    const noteCat = text(details.note_category);
    const noteCatLabel = noteCat ? (WORK_NOTE_CATEGORY_LABELS[noteCat] ?? humanize(noteCat)) : '';
    const noteDate = text(details.note_date);
    const noteId = text(details.note_id);
    const extra = [noteCatLabel, noteDate || noteId].filter(Boolean).join(' · ');
    return extra ? `Entry #${seq}: ${typeLabel} — ${extra}` : `Entry #${seq}: ${typeLabel}`;
  }
  if (entryType === 'evidence_attached' || entryType === 'evidence_unlinked') {
    const typeLabel = ENTRY_TYPE_LABELS[entryType] ?? humanize(entryType);
    const label =
      text(details.source_label) || text(details.raw_filename) || text(details.attachment_id);
    return label ? `Entry #${seq}: ${typeLabel} — ${label}` : `Entry #${seq}: ${typeLabel}`;
  }
  const typeLabel = ENTRY_TYPE_LABELS[entryType] ?? humanize(entryType);
  const actor = object(entry.actor);
  if (text(actor.kind) === 'agent') {
    return `Entry #${seq}: ${typeLabel} — ${text(actor.name, 'Agent')}`;
  }
  return `Entry #${seq}: ${typeLabel}`;
}

const ENTRY_DETAIL_FIELD_LABELS = new Map<string, string>([
  ['summary', 'Details: summary'],
  ['fingerprint', 'Work record reference (Record stamp)'],
  ['fingerprinted_hash', 'Stamped verification code'],
  ['fingerprinted_utc', 'Stamped UTC time'],
  ['fingerprinted_record_tag', 'Stamped record label'],
  ['content_sha256', 'File verification code'],
  ['file_sha256', 'Submitted file verification code'],
  ['span_sha256', 'Redacted span verification code'],
  ['sealed_head_hash', 'Pre-seal verification code'],
  ['draft_sha256', 'Draft verification code'],
  ['post_seal_fingerprint', 'Post-seal work record reference'],
  ['request_fingerprint', 'Request verification code'],
  ['quotation_sha256', 'Quotation verification code'],
  ['extracted_text_sha256', 'Extracted text verification code'],
  ['current_sha256', 'Current draft verification code'],
  ['confirmed_draft_sha256', 'Confirmed draft verification code'],
  ['target_sha256', 'Finding target verification code'],
  ['quote_sha256', 'Quote verification code'],
  ['locator_sha256', 'Locator verification code'],
  ['head_hash', 'Latest record verification code'],
  ['prev_hash', 'Previous entry verification code'],
  ['content_hash', 'Entry verification code'],
]);

function formatEntryDetailFieldLabel(key: string): string {
  const mapped = ENTRY_DETAIL_FIELD_LABELS.get(key);
  if (mapped) return mapped;
  const cleaned = key
    .replace(/pre[_-]?submission/gi, 'ready_to_submit')
    .replace(/bundle\w*/gi, 'packet')
    .replace(/(?:^|[_-])(?:sha-?256|sha|hash\w*|fingerprint\w*)(?=[_-]|$)/gi, '_verification_code')
    .replace(/^[_-]+|[_-]+$/g, '')
    .replace(/[_-]+/g, '_');
  return humanize(cleaned || 'detail');
}

function entryTextFields(entry: JsonObject): { field: string; label: string; value: string }[] {
  const fields: { field: string; label: string; value: string }[] = [];
  const summaryVal = text(entry.summary).replace(/\r\n?/g, '\n');
  if (summaryVal) {
    fields.push({ field: 'summary', label: 'Entry summary', value: summaryVal });
  }
  const details = object(entry.details);
  for (const key of Object.keys(details).sort()) {
    const val = details[key];
    if (typeof val === 'string' && val.length > 0) {
      let label = formatEntryDetailFieldLabel(key);
      if (label.toLowerCase() === 'entry summary') {
        label = `Details: ${label}`;
      }
      fields.push({
        field: `details.${key}`,
        label,
        value: val.replace(/\r\n?/g, '\n'),
      });
    }
  }
  const labelCounts = new Map<string, number>();
  const usedLabels = new Set<string>();
  for (const item of fields) {
    const norm = item.label.toLowerCase();
    labelCounts.set(norm, (labelCounts.get(norm) ?? 0) + 1);
    usedLabels.add(norm);
  }
  const nextIndexByBase = new Map<string, number>();
  return fields.map((item) => {
    const norm = item.label.toLowerCase();
    if ((labelCounts.get(norm) ?? 0) <= 1) return item;
    let index = nextIndexByBase.get(norm) ?? 1;
    let candidate = `${item.label} (${index})`;
    while (usedLabels.has(candidate.toLowerCase())) {
      index += 1;
      candidate = `${item.label} (${index})`;
    }
    nextIndexByBase.set(norm, index + 1);
    usedLabels.add(candidate.toLowerCase());
    return { ...item, label: candidate };
  });
}

function turnTextFields(turn: ParsedTurn): { field: string; label: string; value: string }[] {
  const fields: { field: string; label: string; value: string }[] = [];
  if (turn.text.length > 0) {
    fields.push({ field: 'text', label: 'Turn text (text)', value: turn.text });
  }
  if (turn.thinking.length > 0) {
    fields.push({
      field: 'thinking',
      label: 'Model reasoning / thinking (thinking)',
      value: turn.thinking,
    });
  }
  for (const call of turn.tool_calls) {
    if (call.args_text.length > 0) {
      fields.push({
        field: `tool_call.${call.index}.args`,
        label: `Tool call #${call.index} (${call.name}) arguments`,
        value: call.args_text,
      });
    }
  }
  return fields;
}

function parseConversationTurnsResponse(raw: unknown): ParsedTurn[] | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const payload = raw as Record<string, unknown>;
  if (!Array.isArray(payload.turns)) return null;
  const parsed: ParsedTurn[] = [];
  for (const item of payload.turns) {
    if (!item || typeof item !== 'object' || Array.isArray(item)) return null;
    const rec = item as Record<string, unknown>;
    if (typeof rec.index !== 'number' || !Number.isInteger(rec.index) || rec.index < 1) return null;
    if (typeof rec.line_number !== 'number' || !Number.isInteger(rec.line_number)) return null;
    if (typeof rec.text !== 'string' || typeof rec.thinking !== 'string') return null;
    const calls: ParsedTurnToolCall[] = [];
    if (Array.isArray(rec.tool_calls)) {
      for (const callItem of rec.tool_calls) {
        if (!callItem || typeof callItem !== 'object' || Array.isArray(callItem)) return null;
        const c = callItem as Record<string, unknown>;
        if (typeof c.index !== 'number' || !Number.isInteger(c.index)) return null;
        if (typeof c.args_text !== 'string') return null;
        calls.push({
          index: c.index,
          name: typeof c.name === 'string' ? c.name : 'tool',
          call_id: typeof c.call_id === 'string' ? c.call_id : '',
          args_text: c.args_text,
        });
      }
    }
    parsed.push({
      index: rec.index,
      line_number: rec.line_number,
      speaker_role: typeof rec.speaker_role === 'string' ? rec.speaker_role : 'system',
      speaker_label: typeof rec.speaker_label === 'string' ? rec.speaker_label : 'Turn',
      record_type: typeof rec.record_type === 'string' ? rec.record_type : '',
      timestamp: typeof rec.timestamp === 'string' ? rec.timestamp : '',
      text: rec.text,
      thinking: rec.thinking,
      tool_calls: calls,
    });
  }
  return parsed;
}

function parseAttachmentTextResponse(raw: unknown): string | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const payload = object(raw);
  return typeof payload.text === 'string' ? payload.text : null;
}

function redactionTargetLabel(item: JsonObject): string {
  const kind = text(item.target_kind);
  const field = text(item.field);
  const start = number(item.start);
  const end = number(item.end);
  if (kind === 'conversation_turn') {
    const cid = text(item.conversation_id);
    const turn = number(item.turn_index);
    return `Conversation ${cid}, turn ${turn} (${field}, chars ${start}–${end})`;
  }
  if (kind === 'attachment') {
    const aid = text(item.attachment_id);
    return `Attachment ${aid} (${field}, chars ${start}–${end})`;
  }
  const targetSeq = number(item.target_seq);
  const entryId = text(item.entry_id);
  const prefix = targetSeq > 0 ? `Entry #${targetSeq} (${entryId})` : `Entry ${entryId}`;
  return `${prefix} (${field}, chars ${start}–${end})`;
}

function codePointLength(value: string): number {
  return Array.from(value).length;
}

function locateCodePointSpan(
  haystack: string,
  needle: string,
): { start: number; end: number; length: number } | null {
  const utf16Idx = haystack.indexOf(needle);
  if (utf16Idx === -1) return null;
  const start = Array.from(haystack.slice(0, utf16Idx)).length;
  const length = Array.from(needle).length;
  return { start, end: start + length, length };
}

function isElementVisibleForFocus(el: HTMLElement): boolean {
  let cur: HTMLElement | null = el;
  while (cur) {
    if (cur.hasAttribute('hidden')) return false;
    const style = window.getComputedStyle(cur);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    cur = cur.parentElement;
  }
  return true;
}

function getDialogFocusableElements(container: HTMLElement): HTMLElement[] {
  return Array.from(
    container.querySelectorAll<HTMLElement>(
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
    ),
  ).filter((el) => isElementVisibleForFocus(el));
}

export function WorkRecordSection({
  project,
  workRecord,
  producedFingerprint = null,
  fingerprintVerification = null,
  busy,
  runAction,
  runDownload,
  announceStatus,
  announceError,
}: {
  project: JsonObject;
  workRecord: JsonObject;
  producedFingerprint?: JsonObject | null;
  fingerprintVerification?: JsonObject | null;
  busy: boolean;
  runAction: RunAction;
  runDownload: RunDownload;
  announceStatus?: (message: string) => void;
  announceError?: (message: string) => void;
}) {
  const projectId = text(project.id);
  const projectTitle = text(project.title, projectId);
  const archived = project.archived === true;
  const enabled =
    typeof workRecord.enabled === 'boolean'
      ? workRecord.enabled
      : project.work_record_enabled === true;
  const effectiveOverride =
    workRecord.override !== undefined ? workRecord.override : project.work_record_override;
  const hasExplicitOverride = effectiveOverride === true || effectiveOverride === false;
  const source = text(workRecord.source, text(project.work_record_source, 'default'));
  const verification = object(workRecord.verification);
  const summary = object(workRecord.summary);
  const retention = object(workRecord.retention);
  const entries = useMemo(() => records(workRecord.entries), [workRecord.entries]);
  const issues = records(verification.issues);
  const linkedConversations = useMemo(
    () => records(workRecord.linked_conversations),
    [workRecord.linked_conversations],
  );
  const availableConversations = records(workRecord.available_conversations);
  const archiveListAvailable = workRecord.available_conversations_available !== false;
  const workNotes = useMemo(() => records(workRecord.work_notes), [workRecord.work_notes]);
  const pendingWorkNotesFallback = useMemo(
    () => records(workRecord.pending_work_notes),
    [workRecord.pending_work_notes],
  );
  const confirmedWorkNotes = useMemo(
    () => workNotes.filter((item) => text(item.status) === 'confirmed'),
    [workNotes],
  );
  const pendingWorkNotes = useMemo(() => {
    if (workNotes.length > 0) {
      return workNotes.filter((item) => text(item.status) === 'pending_confirmation');
    }
    return pendingWorkNotesFallback;
  }, [workNotes, pendingWorkNotesFallback]);
  const dismissedWorkNotes = useMemo(
    () => workNotes.filter((item) => text(item.status) === 'dismissed'),
    [workNotes],
  );
  const linkedAttachments = useMemo(
    () => records(workRecord.evidence_attachments),
    [workRecord.evidence_attachments],
  );
  const unlinkedAttachments = useMemo(
    () => records(workRecord.unlinked_evidence_attachments),
    [workRecord.unlinked_evidence_attachments],
  );
  const inlineRedactableAttachments = useMemo(
    () =>
      linkedAttachments.filter((att) =>
        INLINE_ATTACHMENT_EXTENSIONS.has(text(att.extension).toLowerCase()),
      ),
    [linkedAttachments],
  );
  const activeRedactions = records(workRecord.redactions);
  const rawExportScopes = Array.isArray(workRecord.export_scopes)
    ? Array.from(
        new Set(
          workRecord.export_scopes
            .filter((item): item is string => typeof item === 'string')
            .map((item) => item.trim())
            .filter((item) => item.length > 0 && item !== 'all'),
        ),
      )
    : [];

  const verificationStatus = text(verification.status, entries.length > 0 ? 'valid' : 'empty');
  const tampered = verification.valid === false;
  const verificationUnavailable =
    !tampered && (verificationStatus === 'unavailable' || verification.valid === null);
  const valid = !tampered && !verificationUnavailable;
  const entryCount = number(verification.entry_count, entries.length);
  const headHash = text(verification.head_hash);
  const hasRecordFiles = verificationUnavailable
    ? false
    : typeof workRecord.has_record_files === 'boolean'
      ? workRecord.has_record_files
      : entryCount > 0 || tampered;

  const retentionSummary = verificationUnavailable
    ? 'Unavailable (refresh needed)'
    : text(
        retention.status_summary,
        'No retention date set. Work records are never deleted automatically.',
      );
  const retentionWarnOnDelete = !verificationUnavailable && retention.warn_on_delete === true;
  const retentionWarningTitle = text(retention.warning_title, 'Retention warning');
  const retentionWarningMessage = text(retention.warning_message);
  const retentionWindowState = text(retention.window_state, 'unset');

  const [manualDate, setManualDate] = useState('');
  const [manualTool, setManualTool] = useState('');
  const [manualDescription, setManualDescription] = useState('');
  const [exportFormat, setExportFormat] = useState<'html' | 'markdown'>('html');
  const [rawExportScope, setRawExportScope] = useState('all');

  const [convSourcePath, setConvSourcePath] = useState('');
  const [convFormat, setConvFormat] = useState<'auto' | 'antigravity' | 'codex'>('auto');
  const [convTitle, setConvTitle] = useState('');
  const [convNote, setConvNote] = useState('');

  const [rawExistingId, setRawExistingId] = useState('');
  const [existingNotes, setExistingNotes] = useState<Record<string, string>>({});
  const [unlinkReasons, setUnlinkReasons] = useState<Record<string, string>>({});

  // Work notes state
  const [noteDate, setNoteDate] = useState('');
  const [noteCategory, setNoteCategory] = useState<
    'reading' | 'drafting' | 'research' | 'discussion'
  >('reading');
  const [noteSource, setNoteSource] = useState('');
  const [noteText, setNoteText] = useState('');
  const [dismissReasons, setDismissReasons] = useState<Record<string, string>>({});
  const [editingNote, setEditingNote] = useState<{
    noteId: string;
    noteDate: string;
    noteCategory: string;
    source: string;
    text: string;
    revisionNote: string;
  } | null>(null);

  // Evidence attachments state
  const [attSourcePath, setAttSourcePath] = useState('');
  const [attKind, setAttKind] = useState<'process_evidence' | 'external_chat'>('process_evidence');
  const [attSourceLabel, setAttSourceLabel] = useState('');
  const [attEventDate, setAttEventDate] = useState('');
  const [attNote, setAttNote] = useState('');
  const [unlinkAttReasons, setUnlinkAttReasons] = useState<Record<string, string>>({});

  const [pendingConvAction, setPendingConvAction] = useState<
    | { kind: 'import' }
    | { kind: 'link' }
    | { kind: 'unlink'; conversationId: string }
    | { kind: 'add_note' }
    | { kind: 'confirm_note'; noteId: string }
    | { kind: 'edit_note'; noteId: string }
    | { kind: 'dismiss_note'; noteId: string }
    | { kind: 'attach_evidence' }
    | { kind: 'unlink_evidence'; attachmentId: string }
    | { kind: 'manual' }
    | { kind: 'redact' }
    | { kind: 'remove_redaction'; redactionId: string }
    | { kind: 'produce_fingerprint' }
    | { kind: 'verify_fingerprint' }
    | { kind: 'delete' }
    | null
  >(null);

  const [fingerprintNote, setFingerprintNote] = useState('');
  const [verifyFingerprintInput, setVerifyFingerprintInput] = useState('');
  const [lastVerifiedInput, setLastVerifiedInput] = useState<string | null>(null);
  const [supersededFpVer, setSupersededFpVer] = useState<JsonObject | null>(null);
  const [copyingFingerprint, setCopyingFingerprint] = useState(false);
  const [fingerprintCopyMessage, setFingerprintCopyMessage] = useState('');

  // Redaction form state
  const [redactTargetKind, setRedactTargetKind] = useState<
    'entry' | 'conversation_turn' | 'attachment'
  >('entry');
  const [rawRedactEntryId, setRawRedactEntryId] = useState('');
  const [rawRedactEntryField, setRawRedactEntryField] = useState('');
  const [rawRedactConvId, setRawRedactConvId] = useState('');
  const [rawRedactAttId, setRawRedactAttId] = useState('');
  const [loadedAttTextState, setLoadedAttTextState] = useState<{
    attachmentId: string;
    text: string;
    loading: boolean;
    error: string;
  }>({ attachmentId: '', text: '', loading: false, error: '' });
  const [loadedTurnsState, setLoadedTurnsState] = useState<{
    conversationId: string;
    turns: ParsedTurn[];
    loading: boolean;
    error: string;
  }>({ conversationId: '', turns: [], loading: false, error: '' });
  const [rawRedactTurnIndex, setRawRedactTurnIndex] = useState('');
  const [rawRedactTurnField, setRawRedactTurnField] = useState('');
  const [redactFindText, setRedactFindText] = useState('');
  const [redactStart, setRedactStart] = useState('');
  const [redactEnd, setRedactEnd] = useState('');
  const [redactScope, setRedactScope] = useState('all');
  const [redactReason, setRedactReason] = useState('');
  const [removeRedactionReasons, setRemoveRedactionReasons] = useState<Record<string, string>>({});
  const [localHelperStatus, setLocalHelperStatus] = useState('');

  const redactDraftRef = useRef({
    findText: redactFindText,
    start: redactStart,
    end: redactEnd,
  });
  redactDraftRef.current = {
    findText: redactFindText,
    start: redactStart,
    end: redactEnd,
  };

  // Delete confirmation dialog state
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [deleteConfirmInput, setDeleteConfirmInput] = useState('');
  const [deleteAckRisk, setDeleteAckRisk] = useState(false);
  const [deleteDialogError, setDeleteDialogError] = useState('');
  const [deleteDialogErrorField, setDeleteDialogErrorField] = useState<
    'confirm' | 'ack' | 'both' | null
  >(null);

  const announceErrorRef = useRef(announceError);
  useEffect(() => {
    announceErrorRef.current = announceError;
  }, [announceError]);

  const mountedRef = useRef(false);
  const copyReqIdRef = useRef(0);
  const turnsReqIdRef = useRef(0);
  const attTextReqIdRef = useRef(0);
  const openFocusFrameRef = useRef<number | null>(null);
  const closeFocusFrameRef = useRef<number | null>(null);
  const helperFrameRef = useRef<number | null>(null);
  const dialogErrorFrameRef = useRef<number | null>(null);
  const copyFrameRef = useRef<number | null>(null);
  const cancelEditFrameRef = useRef<number | null>(null);

  const workRecordHeadingRef = useRef<HTMLHeadingElement>(null);
  const toggleButtonRef = useRef<HTMLButtonElement>(null);
  const verifyButtonRef = useRef<HTMLButtonElement>(null);
  const produceFpButtonRef = useRef<HTMLButtonElement>(null);
  const copyFpButtonRef = useRef<HTMLButtonElement>(null);
  const fingerprintInputRef = useRef<HTMLInputElement>(null);
  const verifyFpSubmitRef = useRef<HTMLButtonElement>(null);
  const workNotesHeadingRef = useRef<HTMLHeadingElement>(null);
  const editNoteTriggerRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const addNoteSubmitRef = useRef<HTMLButtonElement>(null);
  const attachmentsHeadingRef = useRef<HTMLHeadingElement>(null);
  const attachSubmitRef = useRef<HTMLButtonElement>(null);
  const manualSubmitRef = useRef<HTMLButtonElement>(null);
  const conversationsHeadingRef = useRef<HTMLHeadingElement>(null);
  const importSubmitRef = useRef<HTMLButtonElement>(null);
  const redactionsHeadingRef = useRef<HTMLHeadingElement>(null);
  const redactSubmitRef = useRef<HTMLButtonElement>(null);
  const deleteTriggerRef = useRef<HTMLButtonElement>(null);
  const deleteDialogRef = useRef<HTMLDivElement>(null);
  const deleteConfirmInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      copyReqIdRef.current += 1;
      if (openFocusFrameRef.current !== null) cancelAnimationFrame(openFocusFrameRef.current);
      if (closeFocusFrameRef.current !== null) cancelAnimationFrame(closeFocusFrameRef.current);
      if (helperFrameRef.current !== null) cancelAnimationFrame(helperFrameRef.current);
      if (dialogErrorFrameRef.current !== null) cancelAnimationFrame(dialogErrorFrameRef.current);
      if (copyFrameRef.current !== null) cancelAnimationFrame(copyFrameRef.current);
      if (cancelEditFrameRef.current !== null) cancelAnimationFrame(cancelEditFrameRef.current);
    };
  }, []);

  const cancelNoteEdit = useCallback((noteId: string) => {
    setEditingNote(null);
    if (cancelEditFrameRef.current !== null) cancelAnimationFrame(cancelEditFrameRef.current);
    cancelEditFrameRef.current = requestAnimationFrame(() => {
      cancelEditFrameRef.current = null;
      if (mountedRef.current) {
        editNoteTriggerRefs.current[noteId]?.focus();
      }
    });
  }, []);

  const closeNoteEditIfUnchanged = useCallback(
    (
      noteId: string,
      submitted: {
        noteId: string;
        noteDate: string;
        noteCategory: string;
        source: string;
        text: string;
        revisionNote: string;
      },
    ) => {
      setEditingNote((cur) =>
        cur &&
        cur.noteId === noteId &&
        cur.noteDate === submitted.noteDate &&
        cur.noteCategory === submitted.noteCategory &&
        cur.source === submitted.source &&
        cur.text === submitted.text &&
        cur.revisionNote === submitted.revisionNote
          ? null
          : cur,
      );
    },
    [],
  );

  function clearHelperStatus() {
    if (helperFrameRef.current !== null) {
      cancelAnimationFrame(helperFrameRef.current);
      helperFrameRef.current = null;
    }
    setLocalHelperStatus('');
  }

  function announceHelper(message: string) {
    if (helperFrameRef.current !== null) {
      cancelAnimationFrame(helperFrameRef.current);
      helperFrameRef.current = null;
    }
    setLocalHelperStatus('');
    announceStatus?.(message);
    if (!message) return;
    helperFrameRef.current = requestAnimationFrame(() => {
      helperFrameRef.current = null;
      if (mountedRef.current) setLocalHelperStatus(message);
    });
  }

  const announceDialogError = useCallback(
    (message: string, field: 'confirm' | 'ack' | 'both' | null = null) => {
      if (dialogErrorFrameRef.current !== null) {
        cancelAnimationFrame(dialogErrorFrameRef.current);
        dialogErrorFrameRef.current = null;
      }
      setDeleteDialogError('');
      setDeleteDialogErrorField(message ? field : null);
      if (!message) return;
      dialogErrorFrameRef.current = requestAnimationFrame(() => {
        dialogErrorFrameRef.current = null;
        if (mountedRef.current) setDeleteDialogError(message);
      });
    },
    [],
  );

  const encodedId = encodeURIComponent(projectId);
  const activeConvAction = busy ? pendingConvAction : null;
  const effectiveExportScope = verificationUnavailable
    ? rawExportScope
    : rawExportScope === 'all' || rawExportScopes.includes(rawExportScope)
      ? rawExportScope
      : 'all';
  const selectedExistingId = availableConversations.some(
    (item) => text(item.conversation_id) === rawExistingId,
  )
    ? rawExistingId
    : text(availableConversations[0]?.conversation_id);
  const selectedExistingNote = selectedExistingId ? (existingNotes[selectedExistingId] ?? '') : '';

  // Eligible entries for redaction (exclude redaction audit entries themselves)
  const redactableEntries = useMemo(
    () =>
      entries.filter((entry) => {
        const entryType = text(entry.entry_type);
        if (entryType === 'redaction' || entryType === 'redaction_removed') return false;
        return entryTextFields(entry).length > 0;
      }),
    [entries],
  );

  const effectiveTargetKind: 'entry' | 'conversation_turn' | 'attachment' =
    redactTargetKind === 'conversation_turn' && linkedConversations.length > 0
      ? 'conversation_turn'
      : redactTargetKind === 'attachment' && inlineRedactableAttachments.length > 0
        ? 'attachment'
        : 'entry';

  const selectedRedactAttId = inlineRedactableAttachments.some(
    (att) => text(att.attachment_id) === rawRedactAttId,
  )
    ? rawRedactAttId
    : text(inlineRedactableAttachments[0]?.attachment_id);

  const selectedRedactEntry =
    redactableEntries.find((entry) => text(entry.entry_id) === rawRedactEntryId) ??
    redactableEntries[0];
  const selectedRedactEntryId = selectedRedactEntry ? text(selectedRedactEntry.entry_id) : '';
  const selectedEntryFields = useMemo(
    () => (selectedRedactEntry ? entryTextFields(selectedRedactEntry) : []),
    [selectedRedactEntry],
  );
  const defaultEntryField =
    selectedEntryFields.find((f) => f.field === 'details.description')?.field ??
    selectedEntryFields[0]?.field ??
    '';
  const selectedEntryFieldObj =
    selectedEntryFields.find((f) => f.field === rawRedactEntryField) ??
    selectedEntryFields.find((f) => f.field === defaultEntryField) ??
    selectedEntryFields[0];
  const selectedEntryField = selectedEntryFieldObj?.field ?? '';

  const selectedRedactConvId = linkedConversations.some(
    (conv) => text(conv.conversation_id) === rawRedactConvId,
  )
    ? rawRedactConvId
    : text(linkedConversations[0]?.conversation_id);

  // Fetch linked conversation turns on demand with AbortController cleanup
  useEffect(() => {
    if (
      effectiveTargetKind !== 'conversation_turn' ||
      !selectedRedactConvId ||
      archived ||
      !enabled ||
      !valid
    ) {
      return;
    }
    const controller = new AbortController();
    const reqId = ++turnsReqIdRef.current;
    setLoadedTurnsState({
      conversationId: selectedRedactConvId,
      turns: [],
      loading: true,
      error: '',
    });

    void apiGet<unknown>(
      `/api/projects/${encodedId}/work-record/conversations/${encodeURIComponent(selectedRedactConvId)}/turns`,
      controller.signal,
    )
      .then((payload) => {
        if (controller.signal.aborted || turnsReqIdRef.current !== reqId) return;
        const parsed = parseConversationTurnsResponse(payload);
        if (!parsed) {
          const msg = 'Received an unexpected turn listing from the local server.';
          setLoadedTurnsState({
            conversationId: selectedRedactConvId,
            turns: [],
            loading: false,
            error: msg,
          });
          announceErrorRef.current?.(msg);
          return;
        }
        setLoadedTurnsState({
          conversationId: selectedRedactConvId,
          turns: parsed,
          loading: false,
          error: '',
        });
      })
      .catch((caught: unknown) => {
        if (controller.signal.aborted || turnsReqIdRef.current !== reqId) return;
        if (caught instanceof DOMException && caught.name === 'AbortError') return;
        const msg =
          caught instanceof Error
            ? caught.message
            : 'Could not load turns for this archived conversation.';
        setLoadedTurnsState({
          conversationId: selectedRedactConvId,
          turns: [],
          loading: false,
          error: msg,
        });
        announceErrorRef.current?.(msg);
      });

    return () => {
      controller.abort();
    };
  }, [effectiveTargetKind, selectedRedactConvId, encodedId, archived, enabled, valid]);

  useEffect(() => {
    if (
      effectiveTargetKind !== 'attachment' ||
      !selectedRedactAttId ||
      archived ||
      !enabled ||
      !valid
    ) {
      return;
    }
    const controller = new AbortController();
    const reqId = ++attTextReqIdRef.current;
    setLoadedAttTextState({
      attachmentId: selectedRedactAttId,
      text: '',
      loading: true,
      error: '',
    });

    void apiGet<unknown>(
      `/api/projects/${encodedId}/work-record/attachments/${encodeURIComponent(selectedRedactAttId)}/text`,
      controller.signal,
    )
      .then((payload) => {
        if (controller.signal.aborted || attTextReqIdRef.current !== reqId) return;
        const parsedText = parseAttachmentTextResponse(payload);
        if (parsedText === null) {
          const msg = 'Received an unexpected attachment text payload from the local server.';
          setLoadedAttTextState({
            attachmentId: selectedRedactAttId,
            text: '',
            loading: false,
            error: msg,
          });
          announceErrorRef.current?.(msg);
          return;
        }
        setLoadedAttTextState({
          attachmentId: selectedRedactAttId,
          text: parsedText,
          loading: false,
          error: '',
        });
      })
      .catch((caught: unknown) => {
        if (controller.signal.aborted || attTextReqIdRef.current !== reqId) return;
        if (caught instanceof DOMException && caught.name === 'AbortError') return;
        const msg =
          caught instanceof Error
            ? caught.message
            : 'Could not load text for this archived attachment.';
        setLoadedAttTextState({
          attachmentId: selectedRedactAttId,
          text: '',
          loading: false,
          error: msg,
        });
        announceErrorRef.current?.(msg);
      });

    return () => {
      controller.abort();
    };
  }, [effectiveTargetKind, selectedRedactAttId, encodedId, archived, enabled, valid]);

  const activeAttText =
    loadedAttTextState.attachmentId === selectedRedactAttId ? loadedAttTextState.text : '';
  const attTextLoading =
    effectiveTargetKind === 'attachment' &&
    loadedAttTextState.attachmentId === selectedRedactAttId &&
    loadedAttTextState.loading;
  const attTextError =
    effectiveTargetKind === 'attachment' && loadedAttTextState.attachmentId === selectedRedactAttId
      ? loadedAttTextState.error
      : '';

  const activeConversationTurns = useMemo(
    () => (loadedTurnsState.conversationId === selectedRedactConvId ? loadedTurnsState.turns : []),
    [loadedTurnsState.conversationId, loadedTurnsState.turns, selectedRedactConvId],
  );
  const turnsLoading =
    effectiveTargetKind === 'conversation_turn' &&
    loadedTurnsState.conversationId === selectedRedactConvId &&
    loadedTurnsState.loading;
  const turnsError =
    effectiveTargetKind === 'conversation_turn' &&
    loadedTurnsState.conversationId === selectedRedactConvId
      ? loadedTurnsState.error
      : '';

  const redactableTurns = useMemo(
    () => activeConversationTurns.filter((turn) => turnTextFields(turn).length > 0),
    [activeConversationTurns],
  );
  const selectedTurn =
    redactableTurns.find((turn) => String(turn.index) === rawRedactTurnIndex) ?? redactableTurns[0];
  const selectedTurnIndexStr = selectedTurn ? String(selectedTurn.index) : '';
  const selectedTurnFields = useMemo(
    () => (selectedTurn ? turnTextFields(selectedTurn) : []),
    [selectedTurn],
  );
  const selectedTurnFieldObj =
    selectedTurnFields.find((f) => f.field === rawRedactTurnField) ?? selectedTurnFields[0];
  const selectedTurnField = selectedTurnFieldObj?.field ?? '';

  const previewText =
    effectiveTargetKind === 'entry'
      ? (selectedEntryFieldObj?.value ?? '')
      : effectiveTargetKind === 'attachment'
        ? activeAttText
        : (selectedTurnFieldObj?.value ?? '');
  const previewCodePointLength = useMemo(() => codePointLength(previewText), [previewText]);

  const showDeleteDialog = deleteDialogOpen && !verificationUnavailable;

  // Dialog open/close focus management
  useEffect(() => {
    if (!showDeleteDialog) return;
    if (closeFocusFrameRef.current !== null) {
      cancelAnimationFrame(closeFocusFrameRef.current);
      closeFocusFrameRef.current = null;
    }
    if (openFocusFrameRef.current !== null) cancelAnimationFrame(openFocusFrameRef.current);
    openFocusFrameRef.current = requestAnimationFrame(() => {
      openFocusFrameRef.current = null;
      if (mountedRef.current) {
        deleteConfirmInputRef.current?.focus();
      }
    });
    return () => {
      if (openFocusFrameRef.current !== null) {
        cancelAnimationFrame(openFocusFrameRef.current);
        openFocusFrameRef.current = null;
      }
    };
  }, [showDeleteDialog]);

  function openDeleteDialog() {
    if (busy || verificationUnavailable) return;
    setDeleteConfirmInput('');
    setDeleteAckRisk(false);
    announceDialogError('');
    setDeleteDialogOpen(true);
  }

  const closeDeleteDialog = useCallback(
    (restoreTriggerFocus: boolean) => {
      if (busy) return;
      setDeleteDialogOpen(false);
      announceDialogError('');
      if (restoreTriggerFocus) {
        if (closeFocusFrameRef.current !== null) cancelAnimationFrame(closeFocusFrameRef.current);
        closeFocusFrameRef.current = requestAnimationFrame(() => {
          closeFocusFrameRef.current = null;
          if (!mountedRef.current) return;
          const active = document.activeElement;
          if (!active || active === document.body || !document.contains(active)) {
            deleteTriggerRef.current?.focus();
          }
        });
      }
    },
    [busy, announceDialogError],
  );

  // Document-level Escape and focus trap while delete confirmation alertdialog is open
  useEffect(() => {
    if (!showDeleteDialog) return;
    function onDocumentKeyDown(event: globalThis.KeyboardEvent) {
      if (event.key === 'Escape') {
        event.preventDefault();
        closeDeleteDialog(true);
        return;
      }
      if (event.key !== 'Tab') return;
      const container = deleteDialogRef.current;
      if (!container) return;
      const focusable = getDialogFocusableElements(container);
      if (focusable.length === 0) {
        event.preventDefault();
        container.focus();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      const active = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      const insideDialog = active !== null && container.contains(active);
      if (!insideDialog || active === container) {
        event.preventDefault();
        (event.shiftKey ? last : first).focus();
        return;
      }
      if (event.shiftKey && active === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && active === last) {
        event.preventDefault();
        first.focus();
      }
    }
    document.addEventListener('keydown', onDocumentKeyDown);
    return () => {
      document.removeEventListener('keydown', onDocumentKeyDown);
    };
  }, [showDeleteDialog, closeDeleteDialog]);

  function handleLocateSpan() {
    if (!redactFindText) {
      announceHelper('Enter text to locate within the selected field preview.');
      return;
    }
    if (!previewText) {
      setRedactStart('');
      setRedactEnd('');
      announceHelper('No target field text is loaded to search.');
      return;
    }
    const located = locateCodePointSpan(previewText, redactFindText);
    if (!located) {
      setRedactStart('');
      setRedactEnd('');
      announceHelper('That exact text was not found in the selected field.');
      return;
    }
    setRedactStart(String(located.start));
    setRedactEnd(String(located.end));
    announceHelper(
      `Selected characters ${located.start} to ${located.end} (${located.length} ${located.length === 1 ? 'character' : 'characters'}).`,
    );
  }

  const producedFingerprintObj =
    producedFingerprint &&
    typeof producedFingerprint === 'object' &&
    !Array.isArray(producedFingerprint) &&
    text(producedFingerprint.fingerprint)
      ? producedFingerprint
      : null;
  const latestWorkRecordFingerprintObj =
    !verificationUnavailable &&
    valid &&
    workRecord.latest_fingerprint &&
    typeof workRecord.latest_fingerprint === 'object' &&
    !Array.isArray(workRecord.latest_fingerprint)
      ? workRecord.latest_fingerprint
      : null;
  const latestFingerprintObj = producedFingerprintObj ?? latestWorkRecordFingerprintObj;
  const latestFingerprintConcurrentNotice =
    producedFingerprintObj !== null &&
    latestWorkRecordFingerprintObj !== null &&
    text(latestWorkRecordFingerprintObj.fingerprint) !== '' &&
    text(latestWorkRecordFingerprintObj.fingerprint) !== text(producedFingerprintObj.fingerprint);
  const latestFingerprintValue = latestFingerprintObj ? text(latestFingerprintObj.fingerprint) : '';
  const latestFingerprintSpoken = latestFingerprintObj
    ? text(latestFingerprintObj.spoken_summary)
    : '';
  const latestFingerprintUtc = latestFingerprintObj ? text(latestFingerprintObj.utc_time) : '';
  const latestFingerprintNote = latestFingerprintObj ? text(latestFingerprintObj.note) : '';
  const latestFingerprintActor = latestFingerprintObj ? object(latestFingerprintObj.actor) : null;

  function announceCopyFeedback(message: string) {
    if (copyFrameRef.current !== null) {
      cancelAnimationFrame(copyFrameRef.current);
      copyFrameRef.current = null;
    }
    setFingerprintCopyMessage('');
    announceStatus?.(message);
    if (!message) return;
    copyFrameRef.current = requestAnimationFrame(() => {
      copyFrameRef.current = null;
      if (mountedRef.current) setFingerprintCopyMessage(message);
    });
  }

  async function handleCopyFingerprint() {
    if (!latestFingerprintValue || copyingFingerprint) return;
    const reqId = ++copyReqIdRef.current;
    setCopyingFingerprint(true);
    try {
      if (!navigator.clipboard?.writeText) {
        throw new Error('Clipboard write API is unavailable.');
      }
      await navigator.clipboard.writeText(latestFingerprintValue);
      if (!mountedRef.current || copyReqIdRef.current !== reqId) return;
      announceCopyFeedback('Work record reference copied.');
    } catch {
      if (!mountedRef.current || copyReqIdRef.current !== reqId) return;
      const active = document.activeElement;
      const shouldFocusInput =
        !active || active === document.body || active === copyFpButtonRef.current;
      if (shouldFocusInput && fingerprintInputRef.current) {
        fingerprintInputRef.current.focus();
        fingerprintInputRef.current.select();
      } else {
        fingerprintInputRef.current?.select();
      }
      announceCopyFeedback(
        'Work record reference selected. Press Command+C or Control+C to copy it.',
      );
    } finally {
      if (mountedRef.current && copyReqIdRef.current === reqId) {
        setCopyingFingerprint(false);
      }
    }
  }

  const fpVerObj =
    fingerprintVerification &&
    typeof fingerprintVerification === 'object' &&
    !Array.isArray(fingerprintVerification)
      ? fingerprintVerification
      : null;
  const fpVerHasSubmitted = fpVerObj !== null && typeof fpVerObj.submitted_fingerprint === 'string';
  const fpVerTargetInput = fpVerObj
    ? fpVerHasSubmitted
      ? text(fpVerObj.submitted_fingerprint)
      : (lastVerifiedInput ?? '')
    : '';
  const fpVerMatchesInput =
    fpVerObj !== null &&
    fpVerObj !== supersededFpVer &&
    activeConvAction?.kind !== 'verify_fingerprint' &&
    (fpVerHasSubmitted || lastVerifiedInput !== null
      ? verifyFingerprintInput.trim() === fpVerTargetInput.trim()
      : true);
  const activeFpVer = fpVerMatchesInput ? fpVerObj : null;
  const fpVerValid = activeFpVer?.valid === true;
  const fpVerFailureCode = activeFpVer ? text(activeFpVer.failure_code) : '';
  const fpVerMessage = activeFpVer ? text(activeFpVer.message) : '';
  const fpVerSpoken = activeFpVer ? text(activeFpVer.spoken_summary) : '';
  const fpVerAddedSince =
    activeFpVer && typeof activeFpVer.entries_added_since === 'number'
      ? activeFpVer.entries_added_since
      : null;
  const fpVerSeq =
    activeFpVer && typeof activeFpVer.fingerprinted_seq === 'number'
      ? activeFpVer.fingerprinted_seq
      : null;
  const fpVerHeadSeq =
    activeFpVer && typeof activeFpVer.current_head_seq === 'number'
      ? activeFpVer.current_head_seq
      : null;
  const fpVerHeading = fpVerValid
    ? 'Record stamp verified — matching entries intact'
    : fpVerFailureCode === 'malformed_fingerprint'
      ? 'Verification failed — Malformed work record reference'
      : fpVerFailureCode === 'unknown_or_other_record'
        ? 'Verification failed — Unknown or other record'
        : fpVerFailureCode === 'sequence_beyond_head'
          ? 'Verification failed — Sequence beyond current head'
          : fpVerFailureCode === 'hash_mismatch'
            ? 'Verification failed — Record mismatch (rebuilt or altered)'
            : fpVerFailureCode === 'archive_verification_failed'
              ? 'Verification failed — Linked conversation archive check failed'
              : fpVerFailureCode === 'chain_tampering'
                ? 'Verification failed — Record tampering detected'
                : 'Verification failed';

  const manualAiCount = number(summary.manual_ai_count);
  const agentActionCount = number(summary.agent_action_count);
  const convEventCount = number(summary.conversation_link_event_count);
  const proofreadingPasses = records(workRecord.proofreading_passes);
  const proofreadPassCount = number(summary.proofread_pass_count) || proofreadingPasses.length;
  const draftSnapshotCount = number(summary.draft_snapshot_count);
  const aiRevisionCount = number(summary.ai_revision_count);
  const editorialDecisionCount = number(summary.editorial_decision_count);
  const linkedTitleCounts = new Map<string, number>();
  for (const conv of linkedConversations) {
    const label = text(conv.title) || text(conv.conversation_id);
    linkedTitleCounts.set(label, (linkedTitleCounts.get(label) ?? 0) + 1);
  }

  return (
    <section className="projects-section work-record-section" aria-labelledby="work-record-heading">
      <div className="projects-section-header">
        <div>
          <h2 id="work-record-heading" ref={workRecordHeadingRef} tabIndex={-1}>
            Project work record
          </h2>
          <p className="hint">
            Append-only, tamper-evident account of the author’s own work and AI assistance, stored
            in private <code>.library</code> state and never deleted automatically.
          </p>
        </div>
        <div className="work-record-badges">
          <span className="status-badge">{enabled ? 'Recording on' : 'Recording off'}</span>
          <span className={`status-badge${tampered ? ' status-badge-error' : ''}`}>
            {tampered
              ? 'Integrity warning — tampering detected'
              : verificationUnavailable
                ? 'Refresh needed'
                : verificationStatus === 'empty'
                  ? 'Empty (intact)'
                  : 'Verified intact'}
          </span>
        </div>
      </div>

      {tampered && (
        <aside
          className="notice review-error work-record-tamper-alert"
          aria-labelledby="work-record-tamper-heading"
        >
          <h3 id="work-record-tamper-heading">Work-record integrity verification failed</h3>
          <p>
            One or more entries or archived transcripts in this project work record may have been
            altered, removed, inserted, or reordered.
          </p>
          {issues.length > 0 && (
            <>
              <ul>
                {issues.map((issue, idx) => (
                  <li key={`${text(issue.code)}-${idx}`}>{text(issue.message)}</li>
                ))}
              </ul>
              <details className="technical-details">
                <summary>Technical details</summary>
                <dl className="work-record-entry-meta">
                  {issues.map((issue, idx) => (
                    <div key={`${text(issue.code)}-${idx}`}>
                      <dt>Issue code</dt>
                      <dd>
                        <code>{text(issue.code, 'integrity_issue')}</code>
                      </dd>
                    </div>
                  ))}
                </dl>
              </details>
            </>
          )}
        </aside>
      )}

      {verificationUnavailable && (
        <aside className="notice" aria-labelledby="work-record-refresh-heading">
          <h3 id="work-record-refresh-heading">Work record refresh needed</h3>
          <p>
            The latest verification status, redactions, linked conversations, and retention rules
            could not be reloaded. Reload the page before recording further changes or deleting this
            work record.
          </p>
        </aside>
      )}

      <div className="work-record-panel">
        <h3 id="work-record-status-heading">Integrity and export</h3>
        <dl className="work-record-summary">
          <div>
            <dt>Recording state</dt>
            <dd>
              {enabled ? 'Enabled' : 'Off'} — {sourceDescription(enabled, source)}
            </dd>
          </div>
          <div>
            <dt>Author’s work entries</dt>
            <dd>
              {verificationUnavailable
                ? 'Unavailable (refresh needed)'
                : number(summary.author_work_count)}
            </dd>
          </div>
          <div>
            <dt>AI assistance entries</dt>
            <dd>
              {verificationUnavailable ? (
                'Unavailable (refresh needed)'
              ) : (
                <>
                  {number(summary.ai_assistance_count)} ({manualAiCount} Manual AI{' '}
                  {manualAiCount === 1 ? 'entry' : 'entries'}, {agentActionCount} agent{' '}
                  {agentActionCount === 1 ? 'action' : 'actions'}
                  {convEventCount > 0
                    ? `, ${convEventCount} conversation ${convEventCount === 1 ? 'event' : 'events'}`
                    : ''}
                  )
                </>
              )}
            </dd>
          </div>
          <div>
            <dt>Linked conversations</dt>
            <dd>
              {verificationUnavailable
                ? 'Unavailable (refresh needed)'
                : linkedConversations.length}
            </dd>
          </div>
          <div>
            <dt>Work notes</dt>
            <dd>
              {verificationUnavailable ? (
                'Unavailable (refresh needed)'
              ) : (
                <>
                  {confirmedWorkNotes.length} confirmed
                  {pendingWorkNotes.length > 0
                    ? `, ${pendingWorkNotes.length} pending author confirmation`
                    : ''}
                </>
              )}
            </dd>
          </div>
          <div>
            <dt>Evidence attachments</dt>
            <dd>
              {verificationUnavailable ? 'Unavailable (refresh needed)' : linkedAttachments.length}
            </dd>
          </div>
          <div>
            <dt>Proofreading passes</dt>
            <dd>
              {verificationUnavailable
                ? 'Unavailable (refresh needed)'
                : `${proofreadPassCount} (${draftSnapshotCount} snapshots, ${aiRevisionCount} AI revisions, ${editorialDecisionCount} editorial decisions)`}
            </dd>
          </div>
          <div>
            <dt>Active export redactions</dt>
            <dd>
              {verificationUnavailable ? 'Unavailable (refresh needed)' : activeRedactions.length}
            </dd>
          </div>
          <div>
            <dt>Retention</dt>
            <dd>{retentionSummary}</dd>
          </div>
          <div>
            <dt>Total recorded entries</dt>
            <dd>{verificationUnavailable ? 'Unavailable (refresh needed)' : entryCount}</dd>
          </div>
        </dl>
        {headHash && (
          <details className="technical-details">
            <summary>Technical details</summary>
            <dl className="work-record-summary">
              <div>
                <dt>Head SHA-256 hash</dt>
                <dd>
                  <code className="work-record-hash">{headHash}</code>
                </dd>
              </div>
            </dl>
          </details>
        )}

        <div className="work-record-actions">
          {!archived && (
            <button
              ref={toggleButtonRef}
              type="button"
              className="secondary"
              aria-disabled={busy}
              onClick={() =>
                void runAction(
                  `/projects/${encodedId}/work-record/toggle`,
                  { enabled: String(!enabled) },
                  { focusFallback: () => toggleButtonRef.current },
                )
              }
            >
              {enabled ? 'Pause Project work record' : 'Enable Project work record'}
            </button>
          )}
          {!archived && hasExplicitOverride && (
            <button
              type="button"
              className="secondary"
              aria-disabled={busy}
              onClick={() =>
                void runAction(
                  `/projects/${encodedId}/work-record/toggle`,
                  { enabled: 'default' },
                  { focusFallback: () => toggleButtonRef.current },
                )
              }
            >
              Use default setting
            </button>
          )}
          <button
            ref={verifyButtonRef}
            type="button"
            className="secondary"
            aria-disabled={busy}
            onClick={() =>
              void runAction(
                `/projects/${encodedId}/work-record/verify`,
                {},
                { focusFallback: () => verifyButtonRef.current },
              )
            }
          >
            Verify work record
          </button>
        </div>

        {verificationUnavailable ? (
          <p className="hint">
            Reload the page to refresh the work record and its active export redactions before
            exporting.
          </p>
        ) : (
          <form
            className="work-record-export-form"
            onSubmit={(event) => {
              event.preventDefault();
              if (busy) return;
              const label = exportFormat === 'html' ? 'HTML' : 'Markdown';
              const scopeSuffix =
                effectiveExportScope === 'all' ? '' : ` (scope: ${effectiveExportScope})`;
              void runDownload(
                `/projects/${encodedId}/work-record/export`,
                { format: exportFormat, export_scope: effectiveExportScope },
                `Exported Project work record as ${label}${scopeSuffix}.`,
              );
            }}
          >
            <div className="work-record-export-controls">
              <div>
                <label htmlFor="work-record-export-format">Export readable timeline</label>
                <select
                  id="work-record-export-format"
                  name="format"
                  value={exportFormat}
                  onChange={(event) =>
                    setExportFormat(event.target.value === 'markdown' ? 'markdown' : 'html')
                  }
                >
                  <option value="html">Screen-reader HTML (.html)</option>
                  <option value="markdown">Markdown (.md)</option>
                </select>
              </div>
              {rawExportScopes.length > 0 && (
                <div>
                  <label htmlFor="work-record-export-scope">Export redaction scope</label>
                  <select
                    id="work-record-export-scope"
                    name="export_scope"
                    value={effectiveExportScope}
                    onChange={(event) => setRawExportScope(event.target.value)}
                  >
                    <option value="all">All exports (global redactions only)</option>
                    {rawExportScopes.map((scope) => (
                      <option key={scope} value={scope}>
                        {scope} (global + scope redactions)
                      </option>
                    ))}
                  </select>
                </div>
              )}
              <div className="work-record-export-submit">
                <button type="submit" className="secondary" aria-disabled={busy}>
                  Export work record
                </button>
              </div>
            </div>
            <p className="hint">
              Exports place a process summary of the author’s own work first, followed by AI
              assistance, any linked agent conversations in full, and the complete tamper-evident
              timeline. Active redactions for the selected scope appear as visible labelled markers
              while original bytes remain intact.
            </p>
          </form>
        )}
      </div>

      <div className="projects-subform work-record-fingerprint-panel">
        <h3 id="work-record-fingerprint-heading">Record stamp</h3>
        <p className="hint">
          Produce a short, paste-safe single-line <strong>work record reference</strong> (
          <strong>Record stamp</strong>) for the current work record (containing only an opaque
          record label, sequence number, verification code, and UTC time—never your project title,
          course name, or book text). Paste it into your paper’s AI disclosure or email to establish
          when the record existed; later, verify the record against that work record reference to
          confirm the full current record verifies intact and starts with those exact stamped
          entries.
        </p>

        {archived ? (
          <p className="hint">
            Restore this archived project before producing a new Record stamp. Existing Record
            stamps remain verifiable below.
          </p>
        ) : !enabled ? (
          <p className="hint">
            Enable the Project work record above before producing a Record stamp.
          </p>
        ) : verificationUnavailable ? (
          <p className="hint">
            Reload the page to refresh the work record before producing a Record stamp.
          </p>
        ) : tampered ? (
          <p className="hint">
            New Record stamps cannot be produced while work-record integrity verification is
            failing.
          </p>
        ) : entryCount === 0 ? (
          <p className="hint">Record at least one entry before producing a Record stamp.</p>
        ) : (
          <form
            className="editor-form work-record-produce-fingerprint-form"
            onSubmit={(event) => {
              event.preventDefault();
              if (busy) return;
              const submittedNote = fingerprintNote;
              setPendingConvAction({ kind: 'produce_fingerprint' });
              void runAction(
                `/projects/${encodedId}/work-record/fingerprint`,
                { note: submittedNote },
                {
                  onSuccess: () => {
                    setFingerprintNote((prev) => (prev === submittedNote ? '' : prev));
                    setFingerprintCopyMessage('');
                  },
                  focusFallback: () => produceFpButtonRef.current ?? workRecordHeadingRef.current,
                },
              ).finally(() => {
                if (mountedRef.current) {
                  setPendingConvAction((cur) => (cur?.kind === 'produce_fingerprint' ? null : cur));
                }
              });
            }}
          >
            <label htmlFor="work-record-fingerprint-note">
              Sharing note{' '}
              <span className="optional">
                (optional — excluded from the copied work record reference; included in work-record
                exports unless redacted)
              </span>
            </label>
            <div className="work-record-unlink-row">
              <input
                id="work-record-fingerprint-note"
                type="text"
                name="note"
                maxLength={1000}
                value={fingerprintNote}
                onChange={(event) => setFingerprintNote(event.target.value)}
                placeholder="e.g., Paper 1 AI disclosure, Paper 1 outline"
              />
              <button ref={produceFpButtonRef} type="submit" aria-disabled={busy}>
                {activeConvAction?.kind === 'produce_fingerprint'
                  ? 'Producing…'
                  : 'Produce Record stamp'}
              </button>
            </div>
          </form>
        )}

        {latestFingerprintValue && (
          <div className="work-record-fingerprint-output">
            <label htmlFor="latest-record-fingerprint-value">
              Latest work record reference (Record stamp)
            </label>
            <div className="work-record-unlink-row">
              <input
                ref={fingerprintInputRef}
                id="latest-record-fingerprint-value"
                type="text"
                className="work-record-hash"
                readOnly
                value={latestFingerprintValue}
                aria-describedby="latest-record-fingerprint-spoken"
              />
              <button
                ref={copyFpButtonRef}
                type="button"
                className="secondary"
                aria-disabled={copyingFingerprint}
                onClick={() => void handleCopyFingerprint()}
              >
                {copyingFingerprint ? 'Copying…' : 'Copy work record reference'}
              </button>
            </div>
            <p id="latest-record-fingerprint-spoken" className="hint">
              <strong>Spoken summary:</strong> {latestFingerprintSpoken}
              {latestFingerprintUtc ? (
                <>
                  {' '}
                  (UTC: <time dateTime={latestFingerprintUtc}>{latestFingerprintUtc}</time>)
                </>
              ) : null}
            </p>
            {latestFingerprintConcurrentNotice && (
              <p className="hint">
                Showing the Record stamp produced by this request (another entry was also recorded).
              </p>
            )}
            {latestFingerprintNote && (
              <p className="hint">
                <strong>Note:</strong> {latestFingerprintNote}
              </p>
            )}
            {latestFingerprintActor && text(latestFingerprintActor.kind) === 'agent' && (
              <p className="hint">
                Requested by Agent: {text(latestFingerprintActor.name, 'Agent')} — copy and paste it
                yourself (the agent did not deliver it).
              </p>
            )}
            {!announceStatus && (
              <div className="visually-hidden" role="status" aria-live="polite" aria-atomic="true">
                {fingerprintCopyMessage}
              </div>
            )}
            {fingerprintCopyMessage && <p className="hint">{fingerprintCopyMessage}</p>}
          </div>
        )}

        <div className="work-record-verify-fingerprint-block">
          {verificationUnavailable ? (
            <p className="hint">
              Reload the page to refresh the work record before verifying a Record stamp.
            </p>
          ) : (
            <form
              className="editor-form work-record-verify-fingerprint-form"
              onSubmit={(event) => {
                event.preventDefault();
                if (busy) return;
                const submittedAgainst = verifyFingerprintInput;
                setSupersededFpVer(fpVerObj);
                setLastVerifiedInput(submittedAgainst);
                setPendingConvAction({ kind: 'verify_fingerprint' });
                void runAction(
                  `/projects/${encodedId}/work-record/verify-fingerprint`,
                  { against: submittedAgainst },
                  {
                    onSuccess: () => {
                      if (mountedRef.current) setSupersededFpVer(null);
                    },
                    focusFallback: () => verifyFpSubmitRef.current ?? workRecordHeadingRef.current,
                  },
                ).finally(() => {
                  if (mountedRef.current) {
                    setPendingConvAction((cur) =>
                      cur?.kind === 'verify_fingerprint' ? null : cur,
                    );
                  }
                });
              }}
            >
              <label htmlFor="verify-fingerprint-against">
                Verify against a Record stamp (work record reference)
              </label>
              <div className="work-record-unlink-row">
                <input
                  id="verify-fingerprint-against"
                  type="text"
                  name="against"
                  maxLength={2000}
                  value={verifyFingerprintInput}
                  onChange={(event) => {
                    const nextVal = event.target.value;
                    setVerifyFingerprintInput(nextVal);
                    if (fpVerObj && nextVal.trim() !== fpVerTargetInput.trim()) {
                      setSupersededFpVer(fpVerObj);
                    }
                  }}
                  placeholder="Paste work record reference (starts with RRFP1)"
                />
                <button
                  ref={verifyFpSubmitRef}
                  type="submit"
                  className="secondary"
                  aria-disabled={busy}
                >
                  {activeConvAction?.kind === 'verify_fingerprint'
                    ? 'Verifying…'
                    : 'Verify Record stamp'}
                </button>
              </div>
            </form>
          )}

          {activeFpVer && (
            <aside
              className={
                fpVerValid
                  ? 'notice work-record-fingerprint-result'
                  : 'notice review-error work-record-fingerprint-result'
              }
              aria-labelledby="fingerprint-verification-result-heading"
            >
              <h4 id="fingerprint-verification-result-heading">{fpVerHeading}</h4>
              <p>{fpVerMessage}</p>
              <dl className="work-record-entry-meta">
                <div>
                  <dt>Checked work record reference</dt>
                  <dd>
                    <code className="work-record-hash">
                      {fpVerTargetInput.trim() || '(empty input)'}
                    </code>
                  </dd>
                </div>
                <div>
                  <dt>Verification outcome</dt>
                  <dd>{fpVerValid ? 'Passed (verified intact)' : 'Failed'}</dd>
                </div>
                <div>
                  <dt>Work-record integrity</dt>
                  <dd>
                    {activeFpVer.chain_valid === true
                      ? fpVerFailureCode === 'archive_verification_failed'
                        ? 'Entries intact (linked conversation archive failed verification)'
                        : 'Verified intact'
                      : 'Failed (record tampering)'}
                  </dd>
                </div>
                {fpVerSeq !== null && (
                  <div>
                    <dt>Stamped sequence</dt>
                    <dd>Sequence #{fpVerSeq}</dd>
                  </div>
                )}
                {fpVerSpoken && (
                  <div>
                    <dt>Spoken summary</dt>
                    <dd>{fpVerSpoken}</dd>
                  </div>
                )}
                {fpVerAddedSince !== null && (
                  <div>
                    <dt>Entries following Record stamp</dt>
                    <dd>
                      {fpVerAddedSince} {fpVerAddedSince === 1 ? 'entry' : 'entries'}
                    </dd>
                  </div>
                )}
                {fpVerHeadSeq !== null && (
                  <div>
                    <dt>Current record head</dt>
                    <dd>Sequence #{fpVerHeadSeq}</dd>
                  </div>
                )}
              </dl>
              {!fpVerValid && fpVerFailureCode && (
                <details className="technical-details">
                  <summary>Technical details</summary>
                  <dl className="work-record-entry-meta">
                    <div>
                      <dt>Failure code</dt>
                      <dd>
                        <code>{fpVerFailureCode}</code>
                      </dd>
                    </div>
                  </dl>
                </details>
              )}
            </aside>
          )}
        </div>
      </div>

      <div className="work-record-notes">
        <h3 ref={workNotesHeadingRef} id="work-record-notes-heading" tabIndex={-1}>
          Work notes
        </h3>
        <p className="hint">
          Record reading, drafting, research, and discussion milestones directly into the
          tamper-evident work record. Notes added directly in the UI or author CLI are{' '}
          <strong>attested by author</strong>; agent-dictated notes remain{' '}
          <strong>pending author confirmation</strong> under AI assistance until confirmed, edited,
          or dismissed here.
        </p>

        {pendingWorkNotes.length > 0 && (
          <div className="work-record-pending-notes">
            <h4>Pending author confirmation ({pendingWorkNotes.length})</h4>
            <ol className="project-card-list work-record-note-list">
              {pendingWorkNotes.map((note) => {
                const nid = text(note.note_id);
                const nDate = text(note.note_date);
                const nCat = text(note.note_category);
                const nCatLabel = WORK_NOTE_CATEGORY_LABELS[nCat] ?? humanize(nCat);
                const nSource = text(note.source);
                const nText = text(note.text);
                const dictated = object(note.dictated_by);
                const cardHeadingId = `pending-note-${nid}-heading`;
                const isEditingThis = editingNote?.noteId === nid;
                const dismissReasonVal = dismissReasons[nid] ?? '';
                const noteSummaryLabel = `${nCatLabel}${nDate ? ` (${nDate})` : ''}`;
                return (
                  <li key={nid}>
                    <article
                      className="project-card work-record-note work-record-note-pending"
                      aria-labelledby={cardHeadingId}
                    >
                      <div className="project-card-header">
                        <h5 id={cardHeadingId}>
                          {nCatLabel}
                          {nDate ? ` — ${nDate}` : ''}
                        </h5>
                        <span className="status-badge">
                          Recorded by agent, pending author confirmation
                        </span>
                      </div>
                      <dl className="work-record-entry-meta">
                        <div>
                          <dt>Note ID</dt>
                          <dd>
                            <code>{nid}</code>
                          </dd>
                        </div>
                        {nDate && (
                          <div>
                            <dt>Date</dt>
                            <dd>
                              <time dateTime={nDate}>{nDate}</time>
                            </dd>
                          </div>
                        )}
                        <div>
                          <dt>Category</dt>
                          <dd>{nCatLabel}</dd>
                        </div>
                        {nSource && (
                          <div>
                            <dt>Source or surface</dt>
                            <dd>{nSource}</dd>
                          </div>
                        )}
                        <div>
                          <dt>Dictated by</dt>
                          <dd>{actorLabel(dictated)}</dd>
                        </div>
                        <div>
                          <dt>Note text</dt>
                          <dd className="policy-text">{nText}</dd>
                        </div>
                      </dl>

                      {!archived && enabled && valid && (
                        <>
                          <div className="work-record-note-actions">
                            <button
                              type="button"
                              aria-disabled={busy}
                              aria-describedby={cardHeadingId}
                              onClick={() => {
                                if (busy) return;
                                setPendingConvAction({ kind: 'confirm_note', noteId: nid });
                                void runAction(
                                  `/projects/${encodedId}/work-record/notes/confirm`,
                                  { note_id: nid, note: '' },
                                  { focusFallback: () => workNotesHeadingRef.current },
                                ).finally(() => {
                                  if (mountedRef.current) {
                                    setPendingConvAction((cur) =>
                                      cur?.kind === 'confirm_note' && cur.noteId === nid
                                        ? null
                                        : cur,
                                    );
                                  }
                                });
                              }}
                            >
                              {activeConvAction?.kind === 'confirm_note' &&
                              activeConvAction.noteId === nid ? (
                                <>
                                  Confirming…{' '}
                                  <span className="visually-hidden">({noteSummaryLabel})</span>
                                </>
                              ) : (
                                <>
                                  Confirm note{' '}
                                  <span className="visually-hidden">({noteSummaryLabel})</span>
                                </>
                              )}
                            </button>

                            <button
                              ref={(el) => {
                                editNoteTriggerRefs.current[nid] = el;
                              }}
                              type="button"
                              className="secondary"
                              aria-expanded={isEditingThis}
                              aria-controls={`edit-note-form-${nid}`}
                              aria-describedby={cardHeadingId}
                              onClick={() => {
                                if (isEditingThis) {
                                  setEditingNote(null);
                                  return;
                                }
                                setEditingNote({
                                  noteId: nid,
                                  noteDate: nDate,
                                  noteCategory: nCat || 'reading',
                                  source: nSource,
                                  text: nText,
                                  revisionNote: '',
                                });
                              }}
                            >
                              {isEditingThis ? 'Close editor' : 'Edit & confirm'}{' '}
                              <span className="visually-hidden">({noteSummaryLabel})</span>
                            </button>
                          </div>

                          {isEditingThis && editingNote && (
                            <form
                              id={`edit-note-form-${nid}`}
                              className="projects-subform work-record-note-edit-form"
                              onSubmit={(event) => {
                                event.preventDefault();
                                if (busy) return;
                                const submittedDraft = editingNote;
                                setPendingConvAction({ kind: 'edit_note', noteId: nid });
                                void runAction(
                                  `/projects/${encodedId}/work-record/notes/edit`,
                                  {
                                    note_id: nid,
                                    note_date: submittedDraft.noteDate,
                                    note_category: submittedDraft.noteCategory,
                                    source: submittedDraft.source,
                                    clear_source: submittedDraft.source.trim() === '' ? '1' : '0',
                                    text: submittedDraft.text,
                                    revision_note: submittedDraft.revisionNote,
                                  },
                                  {
                                    onSuccess: () => {
                                      closeNoteEditIfUnchanged(nid, submittedDraft);
                                    },
                                    focusFallback: () =>
                                      editNoteTriggerRefs.current[nid] ??
                                      workNotesHeadingRef.current,
                                  },
                                ).finally(() => {
                                  if (mountedRef.current) {
                                    setPendingConvAction((cur) =>
                                      cur?.kind === 'edit_note' && cur.noteId === nid ? null : cur,
                                    );
                                  }
                                });
                              }}
                            >
                              <div className="form-grid">
                                <div>
                                  <label htmlFor={`edit-note-date-${nid}`}>Date</label>
                                  <input
                                    id={`edit-note-date-${nid}`}
                                    type="date"
                                    value={editingNote.noteDate}
                                    onChange={(event) =>
                                      setEditingNote((cur) =>
                                        cur ? { ...cur, noteDate: event.target.value } : null,
                                      )
                                    }
                                    required
                                  />
                                </div>
                                <div>
                                  <label htmlFor={`edit-note-category-${nid}`}>Category</label>
                                  <select
                                    id={`edit-note-category-${nid}`}
                                    value={editingNote.noteCategory}
                                    onChange={(event) =>
                                      setEditingNote((cur) =>
                                        cur ? { ...cur, noteCategory: event.target.value } : null,
                                      )
                                    }
                                  >
                                    <option value="reading">Reading</option>
                                    <option value="drafting">Drafting</option>
                                    <option value="research">Research</option>
                                    <option value="discussion">Discussion</option>
                                  </select>
                                </div>
                              </div>
                              <label htmlFor={`edit-note-source-${nid}`}>
                                Source or surface <span className="optional">(optional)</span>
                              </label>
                              <input
                                id={`edit-note-source-${nid}`}
                                type="text"
                                maxLength={200}
                                value={editingNote.source}
                                onChange={(event) =>
                                  setEditingNote((cur) =>
                                    cur ? { ...cur, source: event.target.value } : null,
                                  )
                                }
                              />
                              <label htmlFor={`edit-note-text-${nid}`}>Note text</label>
                              <textarea
                                id={`edit-note-text-${nid}`}
                                rows={3}
                                maxLength={8000}
                                value={editingNote.text}
                                onChange={(event) =>
                                  setEditingNote((cur) =>
                                    cur ? { ...cur, text: event.target.value } : null,
                                  )
                                }
                                required
                              />
                              <label htmlFor={`edit-note-rev-${nid}`}>
                                Revision note <span className="optional">(optional)</span>
                              </label>
                              <input
                                id={`edit-note-rev-${nid}`}
                                type="text"
                                maxLength={1000}
                                value={editingNote.revisionNote}
                                onChange={(event) =>
                                  setEditingNote((cur) =>
                                    cur ? { ...cur, revisionNote: event.target.value } : null,
                                  )
                                }
                                placeholder="Why this revision was recorded"
                              />
                              <div className="form-actions">
                                <button type="submit" aria-disabled={busy}>
                                  {activeConvAction?.kind === 'edit_note' &&
                                  activeConvAction.noteId === nid
                                    ? 'Saving…'
                                    : 'Save & confirm note'}
                                </button>
                                <button
                                  type="button"
                                  className="secondary"
                                  onClick={() => cancelNoteEdit(nid)}
                                >
                                  Cancel
                                </button>
                              </div>
                            </form>
                          )}

                          <form
                            className="work-record-unlink-form"
                            onSubmit={(event) => {
                              event.preventDefault();
                              if (busy) return;
                              const submittedReason = dismissReasonVal;
                              setPendingConvAction({ kind: 'dismiss_note', noteId: nid });
                              void runAction(
                                `/projects/${encodedId}/work-record/notes/dismiss`,
                                { note_id: nid, reason: submittedReason },
                                {
                                  onSuccess: () => {
                                    setDismissReasons((prev) => {
                                      if ((prev[nid] ?? '') !== submittedReason) return prev;
                                      const next = { ...prev };
                                      delete next[nid];
                                      return next;
                                    });
                                    setEditingNote((cur) => (cur?.noteId === nid ? null : cur));
                                  },
                                  focusFallback: () => workNotesHeadingRef.current,
                                },
                              ).finally(() => {
                                if (mountedRef.current) {
                                  setPendingConvAction((cur) =>
                                    cur?.kind === 'dismiss_note' && cur.noteId === nid ? null : cur,
                                  );
                                }
                              });
                            }}
                          >
                            <label htmlFor={`dismiss-note-reason-${nid}`}>
                              Dismissal reason <span className="optional">(optional)</span>{' '}
                              <span className="visually-hidden">for note {nid}</span>
                            </label>
                            <div className="work-record-unlink-row">
                              <input
                                id={`dismiss-note-reason-${nid}`}
                                type="text"
                                name="reason"
                                maxLength={1000}
                                aria-describedby={cardHeadingId}
                                value={dismissReasonVal}
                                onChange={(event) =>
                                  setDismissReasons((prev) => ({
                                    ...prev,
                                    [nid]: event.target.value,
                                  }))
                                }
                                placeholder="Optional reason recorded when dismissing"
                              />
                              <button
                                type="submit"
                                className="secondary"
                                aria-disabled={busy}
                                aria-describedby={cardHeadingId}
                              >
                                {activeConvAction?.kind === 'dismiss_note' &&
                                activeConvAction.noteId === nid ? (
                                  <>
                                    Dismissing…{' '}
                                    <span className="visually-hidden">({noteSummaryLabel})</span>
                                  </>
                                ) : (
                                  <>
                                    Dismiss{' '}
                                    <span className="visually-hidden">({noteSummaryLabel})</span>
                                  </>
                                )}
                              </button>
                            </div>
                          </form>
                        </>
                      )}
                    </article>
                  </li>
                );
              })}
            </ol>
          </div>
        )}

        <h4>Confirmed author Work notes ({confirmedWorkNotes.length})</h4>
        {confirmedWorkNotes.length > 0 ? (
          <ol className="project-card-list work-record-note-list">
            {confirmedWorkNotes.map((note) => {
              const nid = text(note.note_id);
              const nDate = text(note.note_date);
              const nCat = text(note.note_category);
              const nCatLabel = WORK_NOTE_CATEGORY_LABELS[nCat] ?? humanize(nCat);
              const nSource = text(note.source);
              const nText = text(note.text);
              const revCount = number(note.revision_count);
              const dictated = object(note.dictated_by);
              const dictatedName = text(dictated.name);
              const cardHeadingId = `confirmed-note-${nid}-heading`;
              const isEditingThis = editingNote?.noteId === nid;
              const noteSummaryLabel = `${nCatLabel}${nDate ? ` (${nDate})` : ''}`;
              return (
                <li key={nid}>
                  <article
                    className="project-card work-record-note"
                    aria-labelledby={cardHeadingId}
                  >
                    <div className="project-card-header">
                      <h5 id={cardHeadingId}>
                        {nCatLabel}
                        {nDate ? ` — ${nDate}` : ''}
                      </h5>
                      <span className="status-badge">Attested by author</span>
                      {revCount > 0 && (
                        <span className="status-badge">
                          {revCount} {revCount === 1 ? 'revision' : 'revisions'}
                        </span>
                      )}
                    </div>
                    <dl className="work-record-entry-meta">
                      <div>
                        <dt>Note ID</dt>
                        <dd>
                          <code>{nid}</code>
                        </dd>
                      </div>
                      {nDate && (
                        <div>
                          <dt>Date</dt>
                          <dd>
                            <time dateTime={nDate}>{nDate}</time>
                          </dd>
                        </div>
                      )}
                      <div>
                        <dt>Category</dt>
                        <dd>{nCatLabel}</dd>
                      </div>
                      {nSource && (
                        <div>
                          <dt>Source or surface</dt>
                          <dd>{nSource}</dd>
                        </div>
                      )}
                      {dictatedName && (
                        <div>
                          <dt>Origin</dt>
                          <dd>Originally dictated by agent {dictatedName}; confirmed by author</dd>
                        </div>
                      )}
                      <div>
                        <dt>Note text</dt>
                        <dd className="policy-text">{nText}</dd>
                      </div>
                    </dl>
                    {!archived && enabled && valid && (
                      <>
                        <div className="work-record-note-actions">
                          <button
                            ref={(el) => {
                              editNoteTriggerRefs.current[nid] = el;
                            }}
                            type="button"
                            className="secondary"
                            aria-expanded={isEditingThis}
                            aria-controls={`edit-note-form-${nid}`}
                            aria-describedby={cardHeadingId}
                            onClick={() => {
                              if (isEditingThis) {
                                setEditingNote(null);
                                return;
                              }
                              setEditingNote({
                                noteId: nid,
                                noteDate: nDate,
                                noteCategory: nCat || 'reading',
                                source: nSource,
                                text: nText,
                                revisionNote: '',
                              });
                            }}
                          >
                            {isEditingThis ? 'Close editor' : 'Edit note'}{' '}
                            <span className="visually-hidden">({noteSummaryLabel})</span>
                          </button>
                        </div>
                        {isEditingThis && editingNote && (
                          <form
                            id={`edit-note-form-${nid}`}
                            className="projects-subform work-record-note-edit-form"
                            onSubmit={(event) => {
                              event.preventDefault();
                              if (busy) return;
                              const submittedDraft = editingNote;
                              setPendingConvAction({ kind: 'edit_note', noteId: nid });
                              void runAction(
                                `/projects/${encodedId}/work-record/notes/edit`,
                                {
                                  note_id: nid,
                                  note_date: submittedDraft.noteDate,
                                  note_category: submittedDraft.noteCategory,
                                  source: submittedDraft.source,
                                  clear_source: submittedDraft.source.trim() === '' ? '1' : '0',
                                  text: submittedDraft.text,
                                  revision_note: submittedDraft.revisionNote,
                                },
                                {
                                  onSuccess: () => {
                                    closeNoteEditIfUnchanged(nid, submittedDraft);
                                  },
                                  focusFallback: () =>
                                    editNoteTriggerRefs.current[nid] ?? workNotesHeadingRef.current,
                                },
                              ).finally(() => {
                                if (mountedRef.current) {
                                  setPendingConvAction((cur) =>
                                    cur?.kind === 'edit_note' && cur.noteId === nid ? null : cur,
                                  );
                                }
                              });
                            }}
                          >
                            <div className="form-grid">
                              <div>
                                <label htmlFor={`edit-note-date-${nid}`}>Date</label>
                                <input
                                  id={`edit-note-date-${nid}`}
                                  type="date"
                                  value={editingNote.noteDate}
                                  onChange={(event) =>
                                    setEditingNote((cur) =>
                                      cur ? { ...cur, noteDate: event.target.value } : null,
                                    )
                                  }
                                  required
                                />
                              </div>
                              <div>
                                <label htmlFor={`edit-note-category-${nid}`}>Category</label>
                                <select
                                  id={`edit-note-category-${nid}`}
                                  value={editingNote.noteCategory}
                                  onChange={(event) =>
                                    setEditingNote((cur) =>
                                      cur ? { ...cur, noteCategory: event.target.value } : null,
                                    )
                                  }
                                >
                                  <option value="reading">Reading</option>
                                  <option value="drafting">Drafting</option>
                                  <option value="research">Research</option>
                                  <option value="discussion">Discussion</option>
                                </select>
                              </div>
                            </div>
                            <label htmlFor={`edit-note-source-${nid}`}>
                              Source or surface <span className="optional">(optional)</span>
                            </label>
                            <input
                              id={`edit-note-source-${nid}`}
                              type="text"
                              maxLength={200}
                              value={editingNote.source}
                              onChange={(event) =>
                                setEditingNote((cur) =>
                                  cur ? { ...cur, source: event.target.value } : null,
                                )
                              }
                            />
                            <label htmlFor={`edit-note-text-${nid}`}>Note text</label>
                            <textarea
                              id={`edit-note-text-${nid}`}
                              rows={3}
                              maxLength={8000}
                              value={editingNote.text}
                              onChange={(event) =>
                                setEditingNote((cur) =>
                                  cur ? { ...cur, text: event.target.value } : null,
                                )
                              }
                              required
                            />
                            <label htmlFor={`edit-note-rev-${nid}`}>
                              Revision note <span className="optional">(optional)</span>
                            </label>
                            <input
                              id={`edit-note-rev-${nid}`}
                              type="text"
                              maxLength={1000}
                              value={editingNote.revisionNote}
                              onChange={(event) =>
                                setEditingNote((cur) =>
                                  cur ? { ...cur, revisionNote: event.target.value } : null,
                                )
                              }
                              placeholder="Appends a revision entry without altering earlier versions"
                            />
                            <div className="form-actions">
                              <button type="submit" aria-disabled={busy}>
                                {activeConvAction?.kind === 'edit_note' &&
                                activeConvAction.noteId === nid
                                  ? 'Saving…'
                                  : 'Save revision'}
                              </button>
                              <button
                                type="button"
                                className="secondary"
                                onClick={() => cancelNoteEdit(nid)}
                              >
                                Cancel
                              </button>
                            </div>
                          </form>
                        )}
                      </>
                    )}
                  </article>
                </li>
              );
            })}
          </ol>
        ) : (
          <p className="hint">No confirmed author Work notes recorded yet.</p>
        )}

        {dismissedWorkNotes.length > 0 && (
          <details className="work-record-dismissed-notes">
            <summary>Dismissed agent-dictated notes ({dismissedWorkNotes.length})</summary>
            <ol className="project-card-list work-record-note-list">
              {dismissedWorkNotes.map((note) => {
                const nid = text(note.note_id);
                return (
                  <li key={nid}>
                    <article className="project-card work-record-note">
                      <div className="project-card-header">
                        <h5>
                          {WORK_NOTE_CATEGORY_LABELS[text(note.note_category)] ??
                            humanize(text(note.note_category))}
                          {text(note.note_date) ? ` — ${text(note.note_date)}` : ''}
                        </h5>
                        <span className="status-badge">Dismissed</span>
                      </div>
                      <dl className="work-record-entry-meta">
                        <div>
                          <dt>Note ID</dt>
                          <dd>
                            <code>{nid}</code>
                          </dd>
                        </div>
                        <div>
                          <dt>Original text</dt>
                          <dd className="policy-text">{text(note.text)}</dd>
                        </div>
                        {text(note.dismiss_reason) && (
                          <div>
                            <dt>Dismissal reason</dt>
                            <dd>{text(note.dismiss_reason)}</dd>
                          </div>
                        )}
                      </dl>
                    </article>
                  </li>
                );
              })}
            </ol>
          </details>
        )}

        <div className="projects-subform work-record-note-form">
          <h4 id="add-work-note-heading">Add a Work note</h4>
          {archived ? (
            <p className="hint">Restore this archived project before recording new Work notes.</p>
          ) : !enabled ? (
            <p className="hint">
              Enable the Project work record above before recording Work notes.
            </p>
          ) : verificationUnavailable ? (
            <p className="hint">
              Reload the page to refresh the work record before recording Work notes.
            </p>
          ) : tampered ? (
            <p className="hint">
              New Work notes cannot be appended while integrity verification is failing.
            </p>
          ) : (
            <form
              className="editor-form"
              onSubmit={(event) => {
                event.preventDefault();
                if (busy) return;
                const submittedDate = noteDate;
                const submittedCat = noteCategory;
                const submittedSource = noteSource;
                const submittedText = noteText;
                setPendingConvAction({ kind: 'add_note' });
                void runAction(
                  `/projects/${encodedId}/work-record/notes`,
                  {
                    note_date: submittedDate,
                    note_category: submittedCat,
                    source: submittedSource,
                    text: submittedText,
                  },
                  {
                    onSuccess: () => {
                      setNoteDate((cur) => (cur === submittedDate ? '' : cur));
                      setNoteSource((cur) => (cur === submittedSource ? '' : cur));
                      setNoteText((cur) => (cur === submittedText ? '' : cur));
                    },
                    focusFallback: () => addNoteSubmitRef.current,
                  },
                ).finally(() => {
                  if (mountedRef.current) {
                    setPendingConvAction((cur) => (cur?.kind === 'add_note' ? null : cur));
                  }
                });
              }}
            >
              <div className="form-grid">
                <div>
                  <label htmlFor="work-note-date">
                    Date <span className="optional">(optional — defaults to today)</span>
                  </label>
                  <input
                    id="work-note-date"
                    type="date"
                    name="note_date"
                    value={noteDate}
                    onChange={(event) => setNoteDate(event.target.value)}
                  />
                </div>
                <div>
                  <label htmlFor="work-note-category">Category</label>
                  <select
                    id="work-note-category"
                    name="note_category"
                    value={noteCategory}
                    onChange={(event) => {
                      const val = event.target.value;
                      if (
                        val === 'reading' ||
                        val === 'drafting' ||
                        val === 'research' ||
                        val === 'discussion'
                      ) {
                        setNoteCategory(val);
                      }
                    }}
                  >
                    <option value="reading">Reading</option>
                    <option value="drafting">Drafting</option>
                    <option value="research">Research</option>
                    <option value="discussion">Discussion</option>
                  </select>
                </div>
              </div>
              <label htmlFor="work-note-source">
                Source or reading surface <span className="optional">(optional)</span>
              </label>
              <input
                id="work-note-source"
                type="text"
                name="source"
                maxLength={200}
                value={noteSource}
                onChange={(event) => setNoteSource(event.target.value)}
                placeholder="e.g., Bookshare Web Reader, Logos, Google Docs"
              />
              <label htmlFor="work-note-text">Note text</label>
              <textarea
                id="work-note-text"
                name="text"
                rows={3}
                maxLength={8000}
                value={noteText}
                onChange={(event) => setNoteText(event.target.value)}
                placeholder="Concise milestone note (excluded from public release)"
                required
              />
              <div className="form-actions">
                <button ref={addNoteSubmitRef} type="submit" aria-disabled={busy}>
                  {activeConvAction?.kind === 'add_note' ? 'Saving…' : 'Add Work note'}
                </button>
              </div>
            </form>
          )}
        </div>
      </div>

      <div className="work-record-attachments">
        <h3 ref={attachmentsHeadingRef} id="work-record-attachments-heading" tabIndex={-1}>
          Evidence attachments
        </h3>
        <p className="hint">
          Archive supporting files (<code>.md</code>, <code>.txt</code>, <code>.json</code>,{' '}
          <code>.html</code>, <code>.pdf</code>) byte-identically into private <code>.library</code>{' '}
          storage with integrity verification. Markdown and plain-text files are escaped and
          included inline in exports; JSON, HTML, and PDF attachments are listed with a verified
          file reference.
        </p>

        {linkedAttachments.length > 0 ? (
          <ol className="project-card-list work-record-attachment-list">
            {linkedAttachments.map((att) => {
              const aid = text(att.attachment_id);
              const kind = text(att.kind);
              const kindLabel = ATTACHMENT_KIND_LABELS[kind] ?? humanize(kind);
              const sourceLabel = text(att.source_label);
              const rawFilename = text(att.raw_filename);
              const ext = text(att.extension).toLowerCase();
              const eventDate = text(att.event_date);
              const byteSize = number(att.byte_size);
              const sha = text(att.content_sha256);
              const srcPath = text(att.source_path);
              const attNoteVal = text(att.note);
              const integrityValid = att.integrity_valid !== false;
              const integrityError = text(att.integrity_error);
              const cardHeadingId = `linked-att-${aid}-heading`;
              const displayLabel = sourceLabel || rawFilename || aid;
              const unlinkReasonVal = unlinkAttReasons[aid] ?? '';
              return (
                <li key={aid}>
                  <article
                    className="project-card work-record-attachment"
                    aria-labelledby={cardHeadingId}
                  >
                    <div className="project-card-header">
                      <h4 id={cardHeadingId}>{displayLabel}</h4>
                      <span className="status-badge">{kindLabel}</span>
                      <span className="status-badge">
                        {ext || 'file'} ·{' '}
                        {INLINE_ATTACHMENT_EXTENSIONS.has(ext)
                          ? 'Inline in export'
                          : integrityValid
                            ? 'Verified file reference'
                            : 'File reference'}
                      </span>
                      {!integrityValid && (
                        <span className="status-badge status-badge-error">Integrity issue</span>
                      )}
                    </div>
                    {!integrityValid && integrityError && (
                      <p className="notice review-error">{integrityError}</p>
                    )}
                    <dl className="work-record-entry-meta">
                      <div>
                        <dt>Attachment ID</dt>
                        <dd>
                          <code>{aid}</code>
                        </dd>
                      </div>
                      {rawFilename && (
                        <div>
                          <dt>Filename</dt>
                          <dd>
                            <code>{rawFilename}</code>
                          </dd>
                        </div>
                      )}
                      {eventDate && (
                        <div>
                          <dt>Date</dt>
                          <dd>
                            <time dateTime={eventDate}>{eventDate}</time>
                          </dd>
                        </div>
                      )}
                      <div>
                        <dt>Byte size</dt>
                        <dd>{byteSize.toLocaleString()} bytes</dd>
                      </div>
                      {srcPath && (
                        <div>
                          <dt>Original path</dt>
                          <dd>
                            <code className="work-record-hash">{srcPath}</code>
                          </dd>
                        </div>
                      )}
                      {attNoteVal && (
                        <div>
                          <dt>Note</dt>
                          <dd className="policy-text">{attNoteVal}</dd>
                        </div>
                      )}
                    </dl>
                    {sha && (
                      <details className="technical-details">
                        <summary>Technical details</summary>
                        <dl className="work-record-entry-meta">
                          <div>
                            <dt>SHA-256</dt>
                            <dd>
                              <code className="work-record-hash">{sha}</code>
                            </dd>
                          </div>
                        </dl>
                      </details>
                    )}
                    {!archived && enabled && valid && (
                      <form
                        className="work-record-unlink-form"
                        onSubmit={(event) => {
                          event.preventDefault();
                          if (busy) return;
                          const submittedReason = unlinkReasonVal;
                          setPendingConvAction({ kind: 'unlink_evidence', attachmentId: aid });
                          void runAction(
                            `/projects/${encodedId}/work-record/attachments/unlink`,
                            { attachment_id: aid, reason: submittedReason },
                            {
                              onSuccess: () => {
                                setUnlinkAttReasons((prev) => {
                                  if ((prev[aid] ?? '') !== submittedReason) return prev;
                                  const next = { ...prev };
                                  delete next[aid];
                                  return next;
                                });
                              },
                              focusFallback: () => attachmentsHeadingRef.current,
                            },
                          ).finally(() => {
                            if (mountedRef.current) {
                              setPendingConvAction((cur) =>
                                cur?.kind === 'unlink_evidence' && cur.attachmentId === aid
                                  ? null
                                  : cur,
                              );
                            }
                          });
                        }}
                      >
                        <label htmlFor={`unlink-att-reason-${aid}`}>
                          Unlink reason <span className="optional">(optional)</span>{' '}
                          <span className="visually-hidden">for attachment {displayLabel}</span>
                        </label>
                        <div className="work-record-unlink-row">
                          <input
                            id={`unlink-att-reason-${aid}`}
                            type="text"
                            name="reason"
                            maxLength={1000}
                            aria-describedby={cardHeadingId}
                            value={unlinkReasonVal}
                            onChange={(event) =>
                              setUnlinkAttReasons((prev) => ({
                                ...prev,
                                [aid]: event.target.value,
                              }))
                            }
                            placeholder="Optional reason (archived copy stays intact)"
                          />
                          <button
                            type="submit"
                            className="secondary"
                            aria-disabled={busy}
                            aria-describedby={cardHeadingId}
                          >
                            {activeConvAction?.kind === 'unlink_evidence' &&
                            activeConvAction.attachmentId === aid ? (
                              <>
                                Unlinking… <span className="visually-hidden">({aid})</span>
                              </>
                            ) : (
                              <>
                                Unlink attachment <span className="visually-hidden">({aid})</span>
                              </>
                            )}
                          </button>
                        </div>
                      </form>
                    )}
                  </article>
                </li>
              );
            })}
          </ol>
        ) : verificationUnavailable ? (
          <p className="hint">
            Evidence attachments could not be refreshed. Reload the page to view attachments.
          </p>
        ) : (
          <p className="hint">No evidence files attached to this project work record yet.</p>
        )}

        {unlinkedAttachments.length > 0 && (
          <details className="work-record-unlinked-attachments">
            <summary>
              Previously unlinked attachments ({unlinkedAttachments.length} — archived bytes
              retained)
            </summary>
            <ol className="project-card-list work-record-attachment-list">
              {unlinkedAttachments.map((att) => {
                const aid = text(att.attachment_id);
                return (
                  <li key={aid}>
                    <article className="project-card work-record-attachment">
                      <div className="project-card-header">
                        <h4>{text(att.source_label) || text(att.raw_filename) || aid}</h4>
                        <span className="status-badge">Unlinked (archived bytes intact)</span>
                      </div>
                      <dl className="work-record-entry-meta">
                        <div>
                          <dt>Attachment ID</dt>
                          <dd>
                            <code>{aid}</code>
                          </dd>
                        </div>
                        {text(att.unlink_reason) && (
                          <div>
                            <dt>Unlink reason</dt>
                            <dd>{text(att.unlink_reason)}</dd>
                          </div>
                        )}
                      </dl>
                    </article>
                  </li>
                );
              })}
            </ol>
          </details>
        )}

        <div className="projects-subform work-record-attachment-form">
          <h4 id="attach-evidence-heading">Attach an evidence file</h4>
          {archived ? (
            <p className="hint">Restore this archived project before attaching evidence files.</p>
          ) : !enabled ? (
            <p className="hint">
              Enable the Project work record above before attaching evidence files.
            </p>
          ) : verificationUnavailable ? (
            <p className="hint">
              Reload the page to refresh the work record before attaching evidence files.
            </p>
          ) : tampered ? (
            <p className="hint">
              New evidence files cannot be attached while integrity verification is failing.
            </p>
          ) : (
            <form
              className="editor-form"
              onSubmit={(event) => {
                event.preventDefault();
                if (busy) return;
                const submittedPath = attSourcePath;
                const submittedKind = attKind;
                const submittedLabel = attSourceLabel;
                const submittedDate = attEventDate;
                const submittedNote = attNote;
                setPendingConvAction({ kind: 'attach_evidence' });
                void runAction(
                  `/projects/${encodedId}/work-record/attachments/attach`,
                  {
                    source_path: submittedPath,
                    kind: submittedKind,
                    source_label: submittedLabel,
                    event_date: submittedDate,
                    note: submittedNote,
                  },
                  {
                    onSuccess: () => {
                      setAttSourcePath((cur) => (cur === submittedPath ? '' : cur));
                      setAttSourceLabel((cur) => (cur === submittedLabel ? '' : cur));
                      setAttEventDate((cur) => (cur === submittedDate ? '' : cur));
                      setAttNote((cur) => (cur === submittedNote ? '' : cur));
                    },
                    focusFallback: () => attachSubmitRef.current,
                  },
                ).finally(() => {
                  if (mountedRef.current) {
                    setPendingConvAction((cur) => (cur?.kind === 'attach_evidence' ? null : cur));
                  }
                });
              }}
            >
              <label htmlFor="attachment-source-path">Local evidence file path</label>
              <input
                id="attachment-source-path"
                type="text"
                name="source_path"
                maxLength={2000}
                value={attSourcePath}
                onChange={(event) => setAttSourcePath(event.target.value)}
                placeholder="/path/to/notes.md, .txt, .json, .html, or .pdf"
                required
              />
              <div className="form-grid">
                <div>
                  <label htmlFor="attachment-kind">Evidence kind</label>
                  <select
                    id="attachment-kind"
                    name="kind"
                    value={attKind}
                    onChange={(event) => {
                      const val = event.target.value;
                      if (val === 'process_evidence' || val === 'external_chat') {
                        setAttKind(val);
                      }
                    }}
                  >
                    <option value="process_evidence">Process evidence (Author’s work)</option>
                    <option value="external_chat">External chat log (AI assistance)</option>
                  </select>
                </div>
                <div>
                  <label htmlFor="attachment-event-date">
                    Date <span className="optional">(optional — defaults to today)</span>
                  </label>
                  <input
                    id="attachment-event-date"
                    type="date"
                    name="event_date"
                    value={attEventDate}
                    onChange={(event) => setAttEventDate(event.target.value)}
                  />
                </div>
              </div>
              <label htmlFor="attachment-source-label">Source label</label>
              <input
                id="attachment-source-label"
                type="text"
                name="source_label"
                maxLength={200}
                value={attSourceLabel}
                onChange={(event) => setAttSourceLabel(event.target.value)}
                placeholder="e.g., Outline draft v2, Logos word study export, External web chat"
                required
              />
              <label htmlFor="attachment-note">
                Note <span className="optional">(optional)</span>
              </label>
              <input
                id="attachment-note"
                type="text"
                name="note"
                maxLength={1000}
                value={attNote}
                onChange={(event) => setAttNote(event.target.value)}
                placeholder="Context recorded with this archived file"
              />
              <div className="form-actions">
                <button ref={attachSubmitRef} type="submit" aria-disabled={busy}>
                  {activeConvAction?.kind === 'attach_evidence'
                    ? 'Archiving…'
                    : 'Archive and attach evidence'}
                </button>
              </div>
            </form>
          )}
        </div>
      </div>

      <div className="work-record-redactions">
        <h3 ref={redactionsHeadingRef} id="work-record-redactions-heading" tabIndex={-1}>
          Visible export redactions
        </h3>
        <p className="hint">
          Redact an exact character span for one export scope or all exports without altering the
          record. Each redaction and removal is appended as a tamper-evident audit entry; original
          bytes stay intact in the record and archived transcripts.
        </p>

        {localHelperStatus ? <p className="hint">{localHelperStatus}</p> : null}

        {activeRedactions.length > 0 ? (
          <ol className="project-card-list work-record-redaction-list">
            {activeRedactions.map((red) => {
              const rid = text(red.redaction_id);
              const targetSummary = redactionTargetLabel(red);
              const scope = text(red.export_scope, 'all');
              const reason = text(red.reason);
              const timestamp = text(red.timestamp);
              const actor = object(red.actor);
              const spanDigest = text(red.span_sha256);
              const seq = number(red.seq);
              const cardHeadingId = `redaction-${rid}-heading`;
              const removeReason = removeRedactionReasons[rid] ?? '';
              return (
                <li key={rid}>
                  <article
                    className="project-card work-record-redaction-card"
                    aria-labelledby={cardHeadingId}
                  >
                    <div className="project-card-header">
                      <h4 id={cardHeadingId}>
                        Entry #{seq}: {targetSummary}
                      </h4>
                      <span className="status-badge">
                        {scope === 'all' ? 'All exports' : `Export scope: ${scope}`}
                      </span>
                    </div>
                    <dl className="work-record-entry-meta">
                      <div>
                        <dt>Redaction ID</dt>
                        <dd>
                          <code>{rid}</code>
                        </dd>
                      </div>
                      <div>
                        <dt>Recorded by</dt>
                        <dd>{actorLabel(actor)}</dd>
                      </div>
                      {timestamp && (
                        <div>
                          <dt>Recorded (UTC)</dt>
                          <dd>
                            <time dateTime={timestamp}>{timestamp}</time>
                          </dd>
                        </div>
                      )}
                      {reason && (
                        <div>
                          <dt>Reason</dt>
                          <dd>{reason}</dd>
                        </div>
                      )}
                    </dl>
                    {spanDigest && (
                      <details className="technical-details">
                        <summary>Technical details</summary>
                        <dl className="work-record-entry-meta">
                          <div>
                            <dt>Redacted span SHA-256</dt>
                            <dd>
                              <code className="work-record-hash">{spanDigest}</code>
                            </dd>
                          </div>
                        </dl>
                      </details>
                    )}
                    {!archived && enabled && valid && (
                      <form
                        className="work-record-remove-redaction-form"
                        onSubmit={(event) => {
                          event.preventDefault();
                          if (busy) return;
                          const submittedRemoveReason = removeReason;
                          setPendingConvAction({ kind: 'remove_redaction', redactionId: rid });
                          void runAction(
                            `/projects/${encodedId}/work-record/redactions/remove`,
                            {
                              redaction_id: rid,
                              reason: submittedRemoveReason,
                            },
                            {
                              onSuccess: () => {
                                setRemoveRedactionReasons((prev) => {
                                  if ((prev[rid] ?? '') !== submittedRemoveReason) return prev;
                                  const next = { ...prev };
                                  delete next[rid];
                                  return next;
                                });
                              },
                              focusFallback: () => redactionsHeadingRef.current,
                            },
                          ).finally(() => {
                            if (mountedRef.current) {
                              setPendingConvAction((cur) =>
                                cur?.kind === 'remove_redaction' && cur.redactionId === rid
                                  ? null
                                  : cur,
                              );
                            }
                          });
                        }}
                      >
                        <label htmlFor={`remove-redaction-reason-${rid}`}>
                          Removal reason <span className="optional">(optional)</span>{' '}
                          <span className="visually-hidden">for redaction {rid}</span>
                        </label>
                        <div className="work-record-unlink-row">
                          <input
                            id={`remove-redaction-reason-${rid}`}
                            type="text"
                            name="reason"
                            maxLength={1000}
                            aria-describedby={cardHeadingId}
                            value={removeReason}
                            onChange={(event) =>
                              setRemoveRedactionReasons((prev) => ({
                                ...prev,
                                [rid]: event.target.value,
                              }))
                            }
                            placeholder="Optional reason recorded when removing this redaction"
                          />
                          <button
                            type="submit"
                            className="secondary"
                            aria-disabled={busy}
                            aria-describedby={cardHeadingId}
                          >
                            {activeConvAction?.kind === 'remove_redaction' &&
                            activeConvAction.redactionId === rid ? (
                              <>
                                Removing… <span className="visually-hidden">({rid})</span>
                              </>
                            ) : (
                              <>
                                Remove redaction <span className="visually-hidden">({rid})</span>
                              </>
                            )}
                          </button>
                        </div>
                      </form>
                    )}
                  </article>
                </li>
              );
            })}
          </ol>
        ) : verificationUnavailable ? (
          <p className="hint">
            Active export redactions could not be refreshed. Reload the page to view the latest
            redactions.
          </p>
        ) : (
          <p className="hint">No active export redactions on this project work record.</p>
        )}

        <div className="projects-subform work-record-redaction-form">
          <h4 id="add-redaction-heading">Add a visible export redaction</h4>
          {archived ? (
            <p className="hint">
              Restore this archived project before recording new redactions. Existing redactions
              remain verifiable and applied on export.
            </p>
          ) : !enabled ? (
            <p className="hint">
              Enable the Project work record above before recording export redactions.
            </p>
          ) : verificationUnavailable ? (
            <p className="hint">
              Reload the page to refresh the work record before recording further export redactions.
            </p>
          ) : tampered ? (
            <p className="hint">
              New redactions cannot be appended while work-record integrity verification is failing.
            </p>
          ) : redactableEntries.length === 0 &&
            linkedConversations.length === 0 &&
            inlineRedactableAttachments.length === 0 ? (
            <p className="hint">
              Record an entry, link an agent conversation, or attach a .md/.txt file before creating
              an export redaction.
            </p>
          ) : (
            <form
              className="editor-form"
              onSubmit={(event) => {
                event.preventDefault();
                if (busy) return;
                if (effectiveTargetKind === 'conversation_turn') {
                  if (turnsLoading) {
                    announceError?.('Wait for the conversation turns to finish loading first.');
                    return;
                  }
                  if (!selectedTurnIndexStr || !selectedTurnField) {
                    announceError?.(
                      'Select a conversation turn with text before recording a redaction.',
                    );
                    return;
                  }
                }
                if (effectiveTargetKind === 'attachment') {
                  if (attTextLoading) {
                    announceError?.('Wait for the attachment text to finish loading first.');
                    return;
                  }
                  if (!selectedRedactAttId || attTextError) {
                    announceError?.(
                      'Select a verified .md or .txt attachment before recording a redaction.',
                    );
                    return;
                  }
                }
                const submittedFindText = redactFindText;
                const submittedStart = redactStart;
                const submittedEnd = redactEnd;
                const submittedScope = redactScope.trim() || 'all';
                const submittedReason = redactReason;
                const fields: Fields =
                  effectiveTargetKind === 'entry'
                    ? {
                        target_kind: 'entry',
                        entry_id: selectedRedactEntryId,
                        field: selectedEntryField,
                        start: submittedStart,
                        end: submittedEnd,
                        export_scope: submittedScope,
                        reason: submittedReason,
                      }
                    : effectiveTargetKind === 'attachment'
                      ? {
                          target_kind: 'attachment',
                          attachment_id: selectedRedactAttId,
                          field: 'content',
                          start: submittedStart,
                          end: submittedEnd,
                          export_scope: submittedScope,
                          reason: submittedReason,
                        }
                      : {
                          target_kind: 'conversation_turn',
                          conversation_id: selectedRedactConvId,
                          turn_index: selectedTurnIndexStr,
                          field: selectedTurnField,
                          start: submittedStart,
                          end: submittedEnd,
                          export_scope: submittedScope,
                          reason: submittedReason,
                        };
                setPendingConvAction({ kind: 'redact' });
                void runAction(`/projects/${encodedId}/work-record/redactions`, fields, {
                  onSuccess: () => {
                    const current = redactDraftRef.current;
                    const helperUntouched =
                      current.findText === submittedFindText &&
                      current.start === submittedStart &&
                      current.end === submittedEnd;
                    setRedactFindText((prev) => (prev === submittedFindText ? '' : prev));
                    setRedactStart((prev) => (prev === submittedStart ? '' : prev));
                    setRedactEnd((prev) => (prev === submittedEnd ? '' : prev));
                    setRedactReason((prev) => (prev === submittedReason ? '' : prev));
                    if (helperUntouched) clearHelperStatus();
                  },
                  focusFallback: () => redactSubmitRef.current,
                }).finally(() => {
                  if (mountedRef.current) {
                    setPendingConvAction((cur) => (cur?.kind === 'redact' ? null : cur));
                  }
                });
              }}
            >
              <div className="form-grid">
                <div>
                  <label htmlFor="redaction-target-kind">Redaction target type</label>
                  <select
                    id="redaction-target-kind"
                    name="target_kind"
                    value={effectiveTargetKind}
                    onChange={(event) => {
                      const next =
                        event.target.value === 'conversation_turn'
                          ? 'conversation_turn'
                          : event.target.value === 'attachment'
                            ? 'attachment'
                            : 'entry';
                      setRedactTargetKind(next);
                      setRedactFindText('');
                      setRedactStart('');
                      setRedactEnd('');
                      clearHelperStatus();
                    }}
                  >
                    <option value="entry">Work-record entry</option>
                    {linkedConversations.length > 0 && (
                      <option value="conversation_turn">Linked conversation turn</option>
                    )}
                    {inlineRedactableAttachments.length > 0 && (
                      <option value="attachment">Inline evidence attachment (.md/.txt)</option>
                    )}
                  </select>
                </div>
                <div>
                  <label htmlFor="redaction-export-scope">Export scope</label>
                  <input
                    id="redaction-export-scope"
                    type="text"
                    name="export_scope"
                    maxLength={80}
                    value={redactScope}
                    onChange={(event) => setRedactScope(event.target.value)}
                    placeholder="all or a named export (e.g., instructor-share)"
                  />
                </div>
              </div>

              {effectiveTargetKind === 'entry' ? (
                <div className="form-grid">
                  <div>
                    <label htmlFor="redaction-entry-id">Entry to redact</label>
                    <select
                      id="redaction-entry-id"
                      name="entry_id"
                      value={selectedRedactEntryId}
                      onChange={(event) => {
                        setRawRedactEntryId(event.target.value);
                        setRawRedactEntryField('');
                        setRedactFindText('');
                        setRedactStart('');
                        setRedactEnd('');
                        clearHelperStatus();
                      }}
                    >
                      {redactableEntries.map((entry, idx) => {
                        const eid = text(entry.entry_id);
                        return (
                          <option key={`${eid}-${idx}`} value={eid}>
                            {entryHeading(entry)} ({eid})
                          </option>
                        );
                      })}
                    </select>
                  </div>
                  <div>
                    <label htmlFor="redaction-entry-field">Field</label>
                    <select
                      id="redaction-entry-field"
                      name="field"
                      value={selectedEntryField}
                      onChange={(event) => {
                        setRawRedactEntryField(event.target.value);
                        setRedactFindText('');
                        setRedactStart('');
                        setRedactEnd('');
                        clearHelperStatus();
                      }}
                    >
                      {selectedEntryFields.map((item) => (
                        <option key={item.field} value={item.field}>
                          {item.label}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>
              ) : effectiveTargetKind === 'attachment' ? (
                <>
                  <div>
                    <label htmlFor="redaction-attachment-id">Linked attachment (.md or .txt)</label>
                    <select
                      id="redaction-attachment-id"
                      name="attachment_id"
                      value={selectedRedactAttId}
                      aria-invalid={attTextError ? true : undefined}
                      aria-describedby={attTextError ? 'redaction-att-error' : undefined}
                      onChange={(event) => {
                        setRawRedactAttId(event.target.value);
                        setRedactFindText('');
                        setRedactStart('');
                        setRedactEnd('');
                        clearHelperStatus();
                      }}
                    >
                      {inlineRedactableAttachments.map((att) => {
                        const aid = text(att.attachment_id);
                        const label = text(att.source_label) || text(att.raw_filename) || aid;
                        return (
                          <option key={aid} value={aid}>
                            {label} ({aid})
                          </option>
                        );
                      })}
                    </select>
                  </div>
                  {attTextLoading && <p className="hint">Loading attachment text…</p>}
                  {attTextError && (
                    <p id="redaction-att-error" className="notice review-error">
                      {attTextError}
                    </p>
                  )}
                </>
              ) : (
                <>
                  <div className="form-grid">
                    <div>
                      <label htmlFor="redaction-conversation-id">Linked conversation</label>
                      <select
                        id="redaction-conversation-id"
                        name="conversation_id"
                        value={selectedRedactConvId}
                        onChange={(event) => {
                          setRawRedactConvId(event.target.value);
                          setRawRedactTurnIndex('');
                          setRawRedactTurnField('');
                          setRedactFindText('');
                          setRedactStart('');
                          setRedactEnd('');
                          clearHelperStatus();
                        }}
                      >
                        {linkedConversations.map((conv) => {
                          const cid = text(conv.conversation_id);
                          return (
                            <option key={cid} value={cid}>
                              {text(conv.title, cid)} ({cid})
                            </option>
                          );
                        })}
                      </select>
                    </div>
                    <div>
                      <label htmlFor="redaction-turn-index">Conversation turn</label>
                      <select
                        id="redaction-turn-index"
                        name="turn_index"
                        value={selectedTurnIndexStr}
                        aria-invalid={turnsError ? true : undefined}
                        aria-describedby={turnsError ? 'redaction-turns-error' : undefined}
                        onChange={(event) => {
                          setRawRedactTurnIndex(event.target.value);
                          setRawRedactTurnField('');
                          setRedactFindText('');
                          setRedactStart('');
                          setRedactEnd('');
                          clearHelperStatus();
                        }}
                      >
                        {redactableTurns.length > 0 ? (
                          redactableTurns.map((turn) => (
                            <option key={turn.index} value={String(turn.index)}>
                              Turn {turn.index} — {turn.speaker_label} (line {turn.line_number})
                            </option>
                          ))
                        ) : (
                          <option value="">
                            {turnsLoading
                              ? 'Loading transcript turns…'
                              : turnsError
                                ? 'Could not load transcript turns'
                                : 'No redactable turns available'}
                          </option>
                        )}
                      </select>
                    </div>
                  </div>
                  {turnsError && (
                    <p id="redaction-turns-error" className="notice review-error">
                      {turnsError}
                    </p>
                  )}
                  {selectedTurnFields.length > 0 && (
                    <div>
                      <label htmlFor="redaction-turn-field">Turn field</label>
                      <select
                        id="redaction-turn-field"
                        name="field"
                        value={selectedTurnField}
                        onChange={(event) => {
                          setRawRedactTurnField(event.target.value);
                          setRedactFindText('');
                          setRedactStart('');
                          setRedactEnd('');
                          clearHelperStatus();
                        }}
                      >
                        {selectedTurnFields.map((item) => (
                          <option key={item.field} value={item.field}>
                            {item.label}
                          </option>
                        ))}
                      </select>
                    </div>
                  )}
                </>
              )}

              {previewText && (
                <div className="work-record-redaction-preview">
                  <p className="hint">
                    Selected field text ({previewCodePointLength} characters, valid offsets 0–
                    {previewCodePointLength}):
                  </p>
                  <pre className="work-record-preview-box">{previewText}</pre>
                  <div className="work-record-unlink-row">
                    <label htmlFor="redaction-find-text" className="visually-hidden">
                      Find exact text in preview to fill character offsets
                    </label>
                    <input
                      id="redaction-find-text"
                      type="text"
                      value={redactFindText}
                      onChange={(event) => setRedactFindText(event.target.value)}
                      placeholder="Optional: paste exact phrase from preview to fill start/end"
                    />
                    <button
                      type="button"
                      className="secondary"
                      aria-disabled={busy}
                      onClick={() => {
                        if (busy) return;
                        handleLocateSpan();
                      }}
                    >
                      Locate span
                    </button>
                  </div>
                </div>
              )}

              <div className="form-grid">
                <div>
                  <label htmlFor="redaction-start">Start character (inclusive)</label>
                  <input
                    id="redaction-start"
                    type="number"
                    name="start"
                    min={0}
                    step={1}
                    value={redactStart}
                    onChange={(event) => setRedactStart(event.target.value)}
                    required
                  />
                </div>
                <div>
                  <label htmlFor="redaction-end">End character (exclusive)</label>
                  <input
                    id="redaction-end"
                    type="number"
                    name="end"
                    min={1}
                    step={1}
                    value={redactEnd}
                    onChange={(event) => setRedactEnd(event.target.value)}
                    required
                  />
                </div>
              </div>

              <label htmlFor="redaction-reason">
                Redaction reason{' '}
                <span className="optional">(optional — shown in visible export marker)</span>
              </label>
              <input
                id="redaction-reason"
                type="text"
                name="reason"
                maxLength={1000}
                value={redactReason}
                onChange={(event) => setRedactReason(event.target.value)}
                placeholder="e.g., Unrelated personal contact detail"
              />

              <div className="form-actions">
                <button ref={redactSubmitRef} type="submit" aria-disabled={busy}>
                  {activeConvAction?.kind === 'redact' ? 'Recording…' : 'Record export redaction'}
                </button>
              </div>
            </form>
          )}
        </div>
      </div>

      <div className="work-record-conversations">
        <h3 ref={conversationsHeadingRef} id="work-record-conversations-heading" tabIndex={-1}>
          Linked agent conversations
        </h3>
        <p className="hint">
          Import whole Antigravity full transcripts (<code>transcript_full.jsonl</code>) or Codex
          session logs into private <code>.library</code> storage. Conversations are archived
          byte-for-byte without excerpting (compact Antigravity logs with truncated fields are
          rejected) and can link to several projects; unlinking appends an unlink entry without
          deleting the archived copy.
        </p>

        {linkedConversations.length > 0 ? (
          <ol className="project-card-list work-record-conversation-list">
            {linkedConversations.map((conv) => {
              const convId = text(conv.conversation_id);
              const convDisplayTitle = text(conv.title, convId);
              const convAccessibleLabel =
                (linkedTitleCounts.get(convDisplayTitle) ?? 0) > 1
                  ? `${convDisplayTitle} (${convId})`
                  : convDisplayTitle;
              const cardHeadingId = `linked-conv-${convId}-heading`;
              const convFmt = text(conv.format);
              const prompts = number(conv.user_prompt_count);
              const responses = number(conv.assistant_response_count);
              const byteSize = number(conv.byte_size);
              const sourcePath = text(conv.source_path);
              const contentSha256 = text(conv.content_sha256);
              const integrityValid = conv.integrity_valid !== false;
              const integrityError = text(conv.integrity_error);
              const importedAt = text(conv.imported_at);
              const linkedAt = text(conv.linked_at);
              const linkedSeq = number(conv.linked_seq);
              const linkNote = text(conv.note);
              const reasonValue = unlinkReasons[convId] ?? '';
              return (
                <li key={convId}>
                  <article
                    className="project-card work-record-conversation"
                    aria-labelledby={cardHeadingId}
                  >
                    <div className="project-card-header">
                      <h4 id={cardHeadingId}>{convDisplayTitle}</h4>
                      <span className="status-badge">{formatLabel(convFmt)}</span>
                      <span className="status-badge">
                        {prompts} {prompts === 1 ? 'prompt' : 'prompts'} · {responses}{' '}
                        {responses === 1 ? 'response' : 'responses'}
                      </span>
                      {!integrityValid && (
                        <span className="status-badge status-badge-error">
                          Archive integrity warning
                        </span>
                      )}
                    </div>
                    {!integrityValid && integrityError && (
                      <p className="notice review-error">{integrityError}</p>
                    )}
                    <dl className="work-record-entry-meta">
                      <div>
                        <dt>Conversation ID</dt>
                        <dd>
                          <code>{convId}</code>
                        </dd>
                      </div>
                      <div>
                        <dt>Byte size</dt>
                        <dd>{byteSize.toLocaleString()} bytes</dd>
                      </div>
                      <div>
                        <dt>Original source path</dt>
                        <dd>
                          {sourcePath ? (
                            <code className="work-record-hash">{sourcePath}</code>
                          ) : (
                            'Not recorded'
                          )}
                        </dd>
                      </div>
                      {importedAt && (
                        <div>
                          <dt>Imported (UTC)</dt>
                          <dd>
                            <time dateTime={importedAt}>{importedAt}</time>
                          </dd>
                        </div>
                      )}
                      {linkedAt && (
                        <div>
                          <dt>Linked (UTC)</dt>
                          <dd>
                            <time dateTime={linkedAt}>{linkedAt}</time>
                            {linkedSeq > 0 ? ` (Entry #${linkedSeq})` : ''}
                          </dd>
                        </div>
                      )}
                      {linkNote && (
                        <div>
                          <dt>Link note</dt>
                          <dd className="policy-text">{linkNote}</dd>
                        </div>
                      )}
                    </dl>
                    {contentSha256 && (
                      <details className="technical-details">
                        <summary>Technical details</summary>
                        <dl className="work-record-entry-meta">
                          <div>
                            <dt>Content SHA-256</dt>
                            <dd>
                              <code className="work-record-hash">{contentSha256}</code>
                            </dd>
                          </div>
                        </dl>
                      </details>
                    )}
                    {!archived && enabled && !tampered && !verificationUnavailable && (
                      <form
                        className="work-record-unlink-form"
                        onSubmit={(event) => {
                          event.preventDefault();
                          if (busy) return;
                          const submittedReason = reasonValue;
                          setPendingConvAction({ kind: 'unlink', conversationId: convId });
                          void runAction(
                            `/projects/${encodedId}/work-record/conversations/unlink`,
                            {
                              conversation_id: convId,
                              reason: submittedReason,
                            },
                            {
                              onSuccess: () => {
                                setUnlinkReasons((prev) => {
                                  if ((prev[convId] ?? '') !== submittedReason) return prev;
                                  const next = { ...prev };
                                  delete next[convId];
                                  return next;
                                });
                              },
                              focusFallback: () => conversationsHeadingRef.current,
                            },
                          ).finally(() => setPendingConvAction(null));
                        }}
                      >
                        <label htmlFor={`unlink-reason-${convId}`}>
                          Unlink reason <span className="optional">(optional)</span>{' '}
                          <span className="visually-hidden">for {convAccessibleLabel}</span>
                        </label>
                        <div className="work-record-unlink-row">
                          <input
                            id={`unlink-reason-${convId}`}
                            type="text"
                            name="reason"
                            maxLength={2000}
                            aria-describedby={cardHeadingId}
                            value={reasonValue}
                            onChange={(event) =>
                              setUnlinkReasons((prev) => ({
                                ...prev,
                                [convId]: event.target.value,
                              }))
                            }
                            placeholder="Optional reason recorded on the unlink entry"
                          />
                          <button
                            type="submit"
                            className="secondary"
                            aria-disabled={busy}
                            aria-describedby={cardHeadingId}
                          >
                            {activeConvAction?.kind === 'unlink' &&
                            activeConvAction.conversationId === convId ? (
                              <>
                                Unlinking…{' '}
                                <span className="visually-hidden">({convAccessibleLabel})</span>
                              </>
                            ) : (
                              <>
                                Unlink from project{' '}
                                <span className="visually-hidden">({convAccessibleLabel})</span>
                              </>
                            )}
                          </button>
                        </div>
                      </form>
                    )}
                  </article>
                </li>
              );
            })}
          </ol>
        ) : verificationUnavailable ? (
          <p className="empty-state">
            Linked conversations could not be loaded. Reload the page to view linked conversations.
          </p>
        ) : (
          <p className="hint">No agent conversations are currently linked to this project.</p>
        )}

        <div className="projects-subform work-record-conversation-forms">
          <h4 id="import-conversation-heading">Import and link a conversation</h4>
          {archived ? (
            <p className="hint">
              Restore this archived project before linking conversations. Existing links remain
              verifiable and exportable.
            </p>
          ) : !enabled ? (
            <p className="hint">
              Enable the Project work record above before importing or linking agent conversations.
            </p>
          ) : tampered ? (
            <p className="hint">
              Conversation linking and unlinking are disabled while work-record integrity
              verification reports tampering or corruption. Inspect the integrity issues above
              before making changes.
            </p>
          ) : verificationUnavailable ? (
            <p className="hint">
              Reload the page to verify the Project work record before importing, linking, or
              unlinking conversations.
            </p>
          ) : (
            <>
              <form
                className="editor-form"
                onSubmit={(event) => {
                  event.preventDefault();
                  if (busy) return;
                  const submittedSourcePath = convSourcePath;
                  const submittedFormat = convFormat;
                  const submittedTitle = convTitle;
                  const submittedNote = convNote;
                  setPendingConvAction({ kind: 'import' });
                  void runAction(
                    `/projects/${encodedId}/work-record/conversations/import`,
                    {
                      source_path: submittedSourcePath,
                      format: submittedFormat,
                      title: submittedTitle,
                      note: submittedNote,
                    },
                    {
                      onSuccess: () => {
                        setConvSourcePath((current) =>
                          current === submittedSourcePath ? '' : current,
                        );
                        setConvFormat((current) =>
                          current === submittedFormat ? 'auto' : current,
                        );
                        setConvTitle((current) => (current === submittedTitle ? '' : current));
                        setConvNote((current) => (current === submittedNote ? '' : current));
                      },
                      focusFallback: () =>
                        importSubmitRef.current ?? conversationsHeadingRef.current,
                    },
                  ).finally(() => setPendingConvAction(null));
                }}
              >
                <div className="form-grid">
                  <div>
                    <label htmlFor="conversation-source-path">Transcript file path</label>
                    <input
                      id="conversation-source-path"
                      type="text"
                      name="source_path"
                      value={convSourcePath}
                      onChange={(event) => setConvSourcePath(event.target.value)}
                      maxLength={2000}
                      placeholder="/path/to/transcript_full.jsonl or session rollout.jsonl"
                      required
                    />
                  </div>
                  <div>
                    <label htmlFor="conversation-format">Transcript format</label>
                    <select
                      id="conversation-format"
                      name="format"
                      value={convFormat}
                      onChange={(event) => {
                        const val = event.target.value;
                        setConvFormat(val === 'antigravity' || val === 'codex' ? val : 'auto');
                      }}
                    >
                      <option value="auto">Auto-detect (Antigravity or Codex)</option>
                      <option value="antigravity">Antigravity transcript (.jsonl)</option>
                      <option value="codex">Codex session log (.jsonl)</option>
                    </select>
                  </div>
                </div>
                <div className="form-grid">
                  <div>
                    <label htmlFor="conversation-title">
                      Conversation title <span className="optional">(optional)</span>
                    </label>
                    <input
                      id="conversation-title"
                      type="text"
                      name="title"
                      value={convTitle}
                      onChange={(event) => setConvTitle(event.target.value)}
                      maxLength={240}
                      placeholder="Optional label for timeline and export"
                    />
                  </div>
                  <div>
                    <label htmlFor="conversation-note">
                      Link note <span className="optional">(optional)</span>
                    </label>
                    <input
                      id="conversation-note"
                      type="text"
                      name="note"
                      value={convNote}
                      onChange={(event) => setConvNote(event.target.value)}
                      maxLength={2000}
                      placeholder="Optional note on how this chat relates to the project"
                    />
                  </div>
                </div>
                <div className="form-actions">
                  <button ref={importSubmitRef} type="submit" aria-disabled={busy}>
                    {activeConvAction?.kind === 'import'
                      ? 'Importing…'
                      : 'Import and link conversation'}
                  </button>
                </div>
              </form>

              {!archiveListAvailable ? (
                <p className="hint work-record-link-existing-form">
                  Previously archived conversations could not be loaded right now. Reload the page
                  to link an existing archive.
                </p>
              ) : (
                availableConversations.length > 0 && (
                  <form
                    className="editor-form work-record-link-existing-form"
                    onSubmit={(event) => {
                      event.preventDefault();
                      if (busy || !selectedExistingId) return;
                      const submittedExistingId = selectedExistingId;
                      const submittedExistingNote = existingNotes[submittedExistingId] ?? '';
                      setPendingConvAction({ kind: 'link' });
                      void runAction(
                        `/projects/${encodedId}/work-record/conversations/link`,
                        {
                          conversation_id: submittedExistingId,
                          note: submittedExistingNote,
                        },
                        {
                          onSuccess: () => {
                            setRawExistingId((current) =>
                              current === submittedExistingId ? '' : current,
                            );
                            setExistingNotes((prev) => {
                              if ((prev[submittedExistingId] ?? '') !== submittedExistingNote)
                                return prev;
                              const next = { ...prev };
                              delete next[submittedExistingId];
                              return next;
                            });
                          },
                          focusFallback: () => conversationsHeadingRef.current,
                        },
                      ).finally(() => setPendingConvAction(null));
                    }}
                  >
                    <h4 id="link-existing-conversation-heading">Link an archived conversation</h4>
                    <p className="hint">
                      One archived conversation can be linked to several projects without
                      duplicating its transcript bytes.
                    </p>
                    <div className="form-grid">
                      <div>
                        <label htmlFor="existing-conversation-id">Archived conversation</label>
                        <select
                          id="existing-conversation-id"
                          name="conversation_id"
                          value={selectedExistingId}
                          onChange={(event) => setRawExistingId(event.target.value)}
                        >
                          {availableConversations.map((item) => {
                            const cid = text(item.conversation_id);
                            const label = `${text(item.title) || cid} (${formatLabel(text(item.format))} — ${cid})`;
                            return (
                              <option key={cid} value={cid}>
                                {label}
                              </option>
                            );
                          })}
                        </select>
                      </div>
                      <div>
                        <label htmlFor="existing-conversation-note">
                          Link note <span className="optional">(optional)</span>
                        </label>
                        <input
                          id="existing-conversation-note"
                          type="text"
                          name="note"
                          value={selectedExistingNote}
                          onChange={(event) => {
                            if (!selectedExistingId) return;
                            const nextVal = event.target.value;
                            setExistingNotes((prev) => ({
                              ...prev,
                              [selectedExistingId]: nextVal,
                            }));
                          }}
                          maxLength={2000}
                        />
                      </div>
                    </div>
                    <div className="form-actions">
                      <button type="submit" className="secondary" aria-disabled={busy}>
                        {activeConvAction?.kind === 'link'
                          ? 'Linking…'
                          : 'Link archived conversation'}
                      </button>
                    </div>
                  </form>
                )
              )}
            </>
          )}
        </div>
      </div>

      <div className="projects-subform work-record-manual-form">
        <h3 id="manual-ai-entry-heading">Add a Manual AI entry</h3>
        <p className="hint">
          Record AI use on a platform that left no importable trace. Manual AI entries are attested
          by the author, not verified by the library.
        </p>
        {archived ? (
          <p className="hint">
            Restore this archived project before adding new entries. Existing entries remain
            verifiable and exportable.
          </p>
        ) : !enabled ? (
          <p className="hint">
            Enable the Project work record above before recording a Manual AI entry.
          </p>
        ) : (
          <form
            className="editor-form"
            onSubmit={(event) => {
              event.preventDefault();
              if (busy) return;
              const submittedDate = manualDate;
              const submittedTool = manualTool;
              const submittedDescription = manualDescription;
              setPendingConvAction({ kind: 'manual' });
              void runAction(
                `/projects/${encodedId}/work-record/manual-ai`,
                {
                  event_date: submittedDate,
                  tool: submittedTool,
                  description: submittedDescription,
                },
                {
                  onSuccess: () => {
                    setManualDate((current) => (current === submittedDate ? '' : current));
                    setManualTool((current) => (current === submittedTool ? '' : current));
                    setManualDescription((current) =>
                      current === submittedDescription ? '' : current,
                    );
                  },
                  focusFallback: () => manualSubmitRef.current,
                },
              ).finally(() => setPendingConvAction(null));
            }}
          >
            <div className="form-grid">
              <div>
                <label htmlFor="manual-ai-date">Date of AI use</label>
                <input
                  id="manual-ai-date"
                  type="date"
                  name="event_date"
                  value={manualDate}
                  onChange={(event) => setManualDate(event.target.value)}
                  required
                />
              </div>
              <div>
                <label htmlFor="manual-ai-tool">AI tool or platform</label>
                <input
                  id="manual-ai-tool"
                  type="text"
                  name="tool"
                  value={manualTool}
                  onChange={(event) => setManualTool(event.target.value)}
                  maxLength={200}
                  placeholder="e.g., Google Docs Gemini or web chat"
                  required
                />
              </div>
            </div>
            <label htmlFor="manual-ai-description">Description of AI assistance</label>
            <textarea
              id="manual-ai-description"
              name="description"
              rows={4}
              maxLength={16000}
              value={manualDescription}
              onChange={(event) => setManualDescription(event.target.value)}
              required
            />
            <div className="form-actions">
              <button ref={manualSubmitRef} type="submit" aria-disabled={busy}>
                {activeConvAction?.kind === 'manual' ? 'Recording…' : 'Add Manual AI entry'}
              </button>
            </div>
          </form>
        )}
      </div>

      <ProofreadingSection
        projectId={projectId}
        project={project}
        workRecord={workRecord}
        linkedConversations={linkedConversations}
        enabled={enabled}
        archived={archived}
        isTampered={tampered}
        verificationUnavailable={verificationUnavailable}
        busy={busy}
        runAction={runAction}
        announceError={announceError}
      />

      <div className="work-record-entries">
        <h3 id="work-record-timeline-heading">Recorded entries</h3>
        {verificationUnavailable && entries.length > 0 && (
          <p className="hint">
            Showing the most recently saved entry. Reload the page to view the full timeline and
            verification status.
          </p>
        )}
        {entries.length > 0 ? (
          <ol className="project-card-list work-record-list">
            {entries.map((entry, idx) => {
              const actor = object(entry.actor);
              const details = object(entry.details);
              const category = text(entry.category);
              const attestation = text(entry.attestation);
              const timestamp = text(entry.timestamp);
              const contentHash = text(entry.content_hash);
              const entryType = text(entry.entry_type);
              const isManual = entryType === 'manual_ai_entry';
              const isWorkNoteEvent =
                entryType === 'work_note' ||
                entryType === 'work_note_confirmed' ||
                entryType === 'work_note_edited' ||
                entryType === 'work_note_dismissed';
              const isPendingAgentNote = entryType === 'work_note' && text(actor.kind) === 'agent';
              const isAttachmentEvent =
                entryType === 'evidence_attached' || entryType === 'evidence_unlinked';
              const isConversationEvent =
                entryType === 'conversation_linked' || entryType === 'conversation_unlinked';
              const isRedactionEvent =
                entryType === 'redaction' || entryType === 'redaction_removed';
              const isFingerprintEvent = entryType === 'record_fingerprint_shared';
              const isProofreadEvent =
                entryType === 'draft_snapshot' ||
                entryType === 'ai_revision' ||
                entryType === 'editorial_decision';
              const eventDate = text(details.event_date);
              const verifiedFields = Array.isArray(details.verified_fields)
                ? details.verified_fields.map((item) => text(item)).filter(Boolean)
                : [];
              const provisionalFields = Array.isArray(details.provisional_fields)
                ? details.provisional_fields.map((item) => text(item)).filter(Boolean)
                : [];
              const updatedFields = Array.isArray(details.fields)
                ? details.fields.map((item) => text(item)).filter(Boolean)
                : [];
              const entryTechDigest = isAttachmentEvent
                ? { label: 'File SHA-256', value: text(details.content_sha256) }
                : isConversationEvent
                  ? { label: 'Transcript SHA-256', value: text(details.content_sha256) }
                  : isRedactionEvent
                    ? { label: 'Redacted span SHA-256', value: text(details.span_sha256) }
                    : isFingerprintEvent
                      ? { label: 'Stamped head SHA-256', value: text(details.fingerprinted_hash) }
                      : null;
              const hasEntryTechnicalDetails = Boolean(contentHash || entryTechDigest?.value);
              return (
                <li key={`${text(entry.entry_id, 'entry')}-${idx}`}>
                  <article className="project-card work-record-entry">
                    <div className="project-card-header">
                      <h4>{entryHeading(entry)}</h4>
                      <span className="status-badge">
                        {CATEGORY_LABELS[category] ?? humanize(category)}
                      </span>
                      {isManual ? (
                        <span className="status-badge">Manual AI entry — attested by author</span>
                      ) : isPendingAgentNote ? (
                        <span className="status-badge">
                          Recorded by agent, pending author confirmation
                        </span>
                      ) : attestation === 'user_attested' ? (
                        <span className="status-badge">Attested by author</span>
                      ) : null}
                    </div>
                    <dl className="work-record-entry-meta">
                      <div>
                        <dt>Recorded (UTC)</dt>
                        <dd>
                          <time dateTime={timestamp}>{timestamp}</time>
                        </dd>
                      </div>
                      <div>
                        <dt>Actor</dt>
                        <dd>{actorLabel(actor)}</dd>
                      </div>
                      <div>
                        <dt>Attestation</dt>
                        <dd>
                          {isPendingAgentNote
                            ? 'Recorded by agent, pending author confirmation'
                            : attestation === 'user_attested'
                              ? 'Attested by author (not verified by the library)'
                              : 'Recorded by producer'}
                        </dd>
                      </div>
                      <div>
                        <dt>Producer</dt>
                        <dd>
                          <code>{text(entry.producer)}</code>
                        </dd>
                      </div>
                      {isManual ? (
                        <>
                          {eventDate && (
                            <div>
                              <dt>Date of AI use</dt>
                              <dd>
                                <time dateTime={eventDate}>{eventDate}</time>
                              </dd>
                            </div>
                          )}
                          <div>
                            <dt>AI tool or platform</dt>
                            <dd>{text(details.tool)}</dd>
                          </div>
                          <div>
                            <dt>Description</dt>
                            <dd className="policy-text">{text(details.description)}</dd>
                          </div>
                        </>
                      ) : isWorkNoteEvent ? (
                        <>
                          <div>
                            <dt>Summary</dt>
                            <dd>{text(entry.summary)}</dd>
                          </div>
                          {text(details.note_id) && (
                            <div>
                              <dt>Note ID</dt>
                              <dd>
                                <code>{text(details.note_id)}</code>
                              </dd>
                            </div>
                          )}
                          {text(details.note_date) && (
                            <div>
                              <dt>Note date</dt>
                              <dd>
                                <time dateTime={text(details.note_date)}>
                                  {text(details.note_date)}
                                </time>
                              </dd>
                            </div>
                          )}
                          {text(details.note_category) && (
                            <div>
                              <dt>Category</dt>
                              <dd>
                                {WORK_NOTE_CATEGORY_LABELS[text(details.note_category)] ??
                                  humanize(text(details.note_category))}
                              </dd>
                            </div>
                          )}
                          {text(details.source) && (
                            <div>
                              <dt>Source or surface</dt>
                              <dd>{text(details.source)}</dd>
                            </div>
                          )}
                          {text(details.text) && (
                            <div>
                              <dt>Note text</dt>
                              <dd className="policy-text">{text(details.text)}</dd>
                            </div>
                          )}
                          {text(details.revision_note) && (
                            <div>
                              <dt>Revision note</dt>
                              <dd className="policy-text">{text(details.revision_note)}</dd>
                            </div>
                          )}
                          {text(details.reason) && (
                            <div>
                              <dt>Reason</dt>
                              <dd className="policy-text">{text(details.reason)}</dd>
                            </div>
                          )}
                        </>
                      ) : isAttachmentEvent ? (
                        <>
                          <div>
                            <dt>Summary</dt>
                            <dd>{text(entry.summary)}</dd>
                          </div>
                          {text(details.attachment_id) && (
                            <div>
                              <dt>Attachment ID</dt>
                              <dd>
                                <code>{text(details.attachment_id)}</code>
                              </dd>
                            </div>
                          )}
                          {text(details.kind) && (
                            <div>
                              <dt>Evidence kind</dt>
                              <dd>
                                {ATTACHMENT_KIND_LABELS[text(details.kind)] ??
                                  humanize(text(details.kind))}
                              </dd>
                            </div>
                          )}
                          {text(details.source_label) && (
                            <div>
                              <dt>Source label</dt>
                              <dd>{text(details.source_label)}</dd>
                            </div>
                          )}
                          {text(details.raw_filename) && (
                            <div>
                              <dt>Filename</dt>
                              <dd>
                                <code>{text(details.raw_filename)}</code>
                              </dd>
                            </div>
                          )}
                          {text(details.reason) && (
                            <div>
                              <dt>Unlink reason</dt>
                              <dd className="policy-text">{text(details.reason)}</dd>
                            </div>
                          )}
                          {entryType === 'evidence_unlinked' && (
                            <div>
                              <dt>Archived copy retained</dt>
                              <dd>{details.archived_copy_retained !== false ? 'Yes' : 'No'}</dd>
                            </div>
                          )}
                        </>
                      ) : isConversationEvent ? (
                        <>
                          <div>
                            <dt>Summary</dt>
                            <dd>{text(entry.summary)}</dd>
                          </div>
                          {text(details.conversation_id) && (
                            <div>
                              <dt>Conversation ID</dt>
                              <dd>
                                <code>{text(details.conversation_id)}</code>
                              </dd>
                            </div>
                          )}
                          {text(details.format) && (
                            <div>
                              <dt>Transcript format</dt>
                              <dd>{formatLabel(text(details.format))}</dd>
                            </div>
                          )}
                          {text(details.source_path) && (
                            <div>
                              <dt>Original source path</dt>
                              <dd>
                                <code className="work-record-hash">
                                  {text(details.source_path)}
                                </code>
                              </dd>
                            </div>
                          )}
                          {text(details.note) && (
                            <div>
                              <dt>Link note</dt>
                              <dd className="policy-text">{text(details.note)}</dd>
                            </div>
                          )}
                          {text(details.reason) && (
                            <div>
                              <dt>Unlink reason</dt>
                              <dd className="policy-text">{text(details.reason)}</dd>
                            </div>
                          )}
                          {entryType === 'conversation_unlinked' && (
                            <div>
                              <dt>Archived copy retained</dt>
                              <dd>{details.archived_copy_retained !== false ? 'Yes' : 'No'}</dd>
                            </div>
                          )}
                        </>
                      ) : isRedactionEvent ? (
                        <>
                          <div>
                            <dt>Summary</dt>
                            <dd>{text(entry.summary)}</dd>
                          </div>
                          {text(details.redaction_id) && (
                            <div>
                              <dt>Redaction ID</dt>
                              <dd>
                                <code>{text(details.redaction_id)}</code>
                              </dd>
                            </div>
                          )}
                          {text(details.export_scope) && (
                            <div>
                              <dt>Export scope</dt>
                              <dd>
                                <code>{text(details.export_scope)}</code>
                              </dd>
                            </div>
                          )}
                          {text(details.reason) && (
                            <div>
                              <dt>Reason</dt>
                              <dd>{text(details.reason)}</dd>
                            </div>
                          )}
                        </>
                      ) : isFingerprintEvent ? (
                        <>
                          <div>
                            <dt>Summary</dt>
                            <dd>{text(entry.summary)}</dd>
                          </div>
                          {text(details.fingerprint) && (
                            <div>
                              <dt>Work record reference (Record stamp)</dt>
                              <dd>
                                <code className="work-record-hash">
                                  {text(details.fingerprint)}
                                </code>
                              </dd>
                            </div>
                          )}
                          {text(details.spoken_summary) && (
                            <div>
                              <dt>Spoken summary</dt>
                              <dd>{text(details.spoken_summary)}</dd>
                            </div>
                          )}
                          {typeof details.fingerprinted_seq === 'number' && (
                            <div>
                              <dt>Stamped sequence</dt>
                              <dd>Sequence #{details.fingerprinted_seq}</dd>
                            </div>
                          )}
                          {text(details.note) && (
                            <div>
                              <dt>Note</dt>
                              <dd className="policy-text">{text(details.note)}</dd>
                            </div>
                          )}
                          <div>
                            <dt>Delivery claimed</dt>
                            <dd>
                              {details.delivery_claimed === true
                                ? 'Yes'
                                : 'No (author shares manually)'}
                            </dd>
                          </div>
                        </>
                      ) : isProofreadEvent ? (
                        <>
                          <div>
                            <dt>Summary</dt>
                            <dd>{text(entry.summary)}</dd>
                          </div>
                          {text(details.pass_id) && (
                            <div>
                              <dt>Proofreading pass</dt>
                              <dd>
                                <code>{text(details.pass_id)}</code>
                              </dd>
                            </div>
                          )}
                          {text(details.snapshot_id) && (
                            <div>
                              <dt>Snapshot ID</dt>
                              <dd>
                                <code>{text(details.snapshot_id)}</code>
                              </dd>
                            </div>
                          )}
                          {text(details.filename) && (
                            <div>
                              <dt>Draft file</dt>
                              <dd>
                                <code>{text(details.filename)}</code>
                                {text(details.draft_format)
                                  ? ` (${text(details.draft_format).toUpperCase()})`
                                  : ''}
                              </dd>
                            </div>
                          )}
                          {text(details.category) && (
                            <div>
                              <dt>Category</dt>
                              <dd>{humanize(text(details.category))}</dd>
                            </div>
                          )}
                          {text(details.before) && (
                            <div>
                              <dt>Proposed edit</dt>
                              <dd>
                                <code>{text(details.before)}</code> →{' '}
                                <code>{text(details.after)}</code>
                              </dd>
                            </div>
                          )}
                          {text(details.comment) && (
                            <div>
                              <dt>Substantive comment</dt>
                              <dd className="policy-text">{text(details.comment)}</dd>
                            </div>
                          )}
                          {text(details.decision_kind) && (
                            <div>
                              <dt>Decision kind</dt>
                              <dd>{humanize(text(details.decision_kind))}</dd>
                            </div>
                          )}
                          {text(details.rule) && (
                            <div>
                              <dt>Policy rule</dt>
                              <dd>
                                <code>{text(details.rule)}</code>
                              </dd>
                            </div>
                          )}
                          {text(details.reason) && (
                            <div>
                              <dt>Reason</dt>
                              <dd className="policy-text">{text(details.reason)}</dd>
                            </div>
                          )}
                        </>
                      ) : (
                        <>
                          <div>
                            <dt>Summary</dt>
                            <dd>{text(entry.summary)}</dd>
                          </div>
                          {text(details.scope) && (
                            <div>
                              <dt>Scope</dt>
                              <dd>{humanize(text(details.scope))}</dd>
                            </div>
                          )}
                          {text(details.work_title) && (
                            <div>
                              <dt>Book</dt>
                              <dd>{text(details.work_title)}</dd>
                            </div>
                          )}
                          {text(details.confirmed_title) && (
                            <div>
                              <dt>Confirmed title</dt>
                              <dd>{text(details.confirmed_title)}</dd>
                            </div>
                          )}
                          {text(details.updated_title) && (
                            <div>
                              <dt>Updated title</dt>
                              <dd>{text(details.updated_title)}</dd>
                            </div>
                          )}
                          {text(details.unit_title) && (
                            <div>
                              <dt>Reading unit</dt>
                              <dd>{text(details.unit_title)}</dd>
                            </div>
                          )}
                          {text(details.printed_page) && (
                            <div>
                              <dt>
                                {text(details.locator_origin) === 'page_witness'
                                  ? 'Printed page (page witness)'
                                  : 'Printed page'}
                              </dt>
                              <dd>{text(details.printed_page)}</dd>
                            </div>
                          )}
                          {(text(details.page_witness_identity) ||
                            text(object(details.page_witness).witness_identity)) && (
                            <div>
                              <dt>Page witness</dt>
                              <dd>
                                {text(details.page_witness_identity) ||
                                  text(object(details.page_witness).witness_identity)}
                                {text(details.page_witness_checked_by) ||
                                text(object(details.page_witness).checked_by)
                                  ? ` · Checked by ${text(details.page_witness_checked_by) || text(object(details.page_witness).checked_by)}`
                                  : ''}
                                {text(details.page_witness_checked_at) ||
                                text(object(details.page_witness).checked_at)
                                  ? ` on ${text(details.page_witness_checked_at) || text(object(details.page_witness).checked_at)}`
                                  : ''}
                              </dd>
                            </div>
                          )}
                          {text(details.locator) &&
                            text(details.locator) !== text(details.printed_page) && (
                              <div>
                                <dt>Citation locator</dt>
                                <dd>{text(details.locator)}</dd>
                              </div>
                            )}
                          {text(details.usage_location) && (
                            <div>
                              <dt>Source context</dt>
                              <dd>{text(details.usage_location)}</dd>
                            </div>
                          )}
                          {verifiedFields.length > 0 && (
                            <div>
                              <dt>Verified fields</dt>
                              <dd>{verifiedFields.join(', ')}</dd>
                            </div>
                          )}
                          {provisionalFields.length > 0 && (
                            <div>
                              <dt>Provisional fields</dt>
                              <dd>{provisionalFields.join(', ')}</dd>
                            </div>
                          )}
                          {verifiedFields.length === 0 &&
                            provisionalFields.length === 0 &&
                            updatedFields.length > 0 && (
                              <div>
                                <dt>Updated fields</dt>
                                <dd>{updatedFields.join(', ')}</dd>
                              </div>
                            )}
                          {text(details.evidence) && (
                            <div>
                              <dt>Source evidence</dt>
                              <dd className="policy-text">{text(details.evidence)}</dd>
                            </div>
                          )}
                          {text(details.note) && (
                            <div>
                              <dt>Note</dt>
                              <dd className="policy-text">{text(details.note)}</dd>
                            </div>
                          )}
                        </>
                      )}
                    </dl>
                    {hasEntryTechnicalDetails && (
                      <details className="technical-details">
                        <summary>Technical details</summary>
                        <dl className="work-record-entry-meta">
                          {entryTechDigest?.value && (
                            <div>
                              <dt>{entryTechDigest.label}</dt>
                              <dd>
                                <code className="work-record-hash">{entryTechDigest.value}</code>
                              </dd>
                            </div>
                          )}
                          {contentHash && (
                            <div>
                              <dt>Content hash</dt>
                              <dd>
                                <code className="work-record-hash">{contentHash}</code>
                              </dd>
                            </div>
                          )}
                        </dl>
                      </details>
                    )}
                  </article>
                </li>
              );
            })}
          </ol>
        ) : verificationUnavailable ? (
          <p className="empty-state">
            Work-record entries could not be loaded. Reload the page to view recorded entries.
          </p>
        ) : (
          <p className="empty-state">No work-record entries recorded yet.</p>
        )}
      </div>

      <div className="projects-subform work-record-retention-panel">
        <h3 id="work-record-retention-heading">Retention and deletion</h3>
        <p>{retentionSummary}</p>
        <p className="hint">
          Project work records are never deleted automatically. Rebuilding indexes, compacting
          storage, creating backups, pausing recording, or archiving a project never prunes work
          records.
        </p>
        {verificationUnavailable ? (
          <p className="hint">
            Retention status and stored work-record files could not be refreshed. Reload the page
            before deleting this work record.
          </p>
        ) : hasRecordFiles ? (
          <div className="form-actions">
            <button
              ref={deleteTriggerRef}
              type="button"
              className="secondary danger-button"
              aria-disabled={busy}
              aria-haspopup="dialog"
              onClick={openDeleteDialog}
            >
              Delete work record…
            </button>
          </div>
        ) : (
          <p className="hint">No stored work-record files exist for this project.</p>
        )}
      </div>

      {showDeleteDialog && (
        <div
          className="work-record-dialog-backdrop"
          role="presentation"
          onClick={(event) => {
            if (event.target === event.currentTarget) closeDeleteDialog(true);
          }}
        >
          <div
            ref={deleteDialogRef}
            className="work-record-dialog"
            role="alertdialog"
            aria-modal="true"
            tabIndex={-1}
            aria-labelledby="delete-work-record-dialog-title"
            aria-describedby={
              retentionWarnOnDelete
                ? 'delete-work-record-dialog-desc delete-work-record-retention-warning'
                : 'delete-work-record-dialog-desc'
            }
          >
            <h3 id="delete-work-record-dialog-title">
              Permanently delete work record for “{projectTitle}”?
            </h3>
            <p id="delete-work-record-dialog-desc">
              This permanently removes this project’s tamper-evident work-record files ({entryCount}{' '}
              {entryCount === 1 ? 'entry' : 'entries'}). The Project itself, your source books,
              research-use history, and any shared archived conversations remain intact in private
              storage.
            </p>

            {retentionWarnOnDelete && (
              <div
                id="delete-work-record-retention-warning"
                className="notice review-error work-record-retention-warning"
                data-window-state={retentionWindowState}
              >
                <h4>{retentionWarningTitle}</h4>
                <p>{retentionWarningMessage}</p>
              </div>
            )}

            <div id="delete-dialog-error" role="alert" aria-atomic="true">
              {deleteDialogError ? (
                <p className="notice review-error">{deleteDialogError}</p>
              ) : null}
            </div>

            <form
              className="editor-form"
              onSubmit={(event) => {
                event.preventDefault();
                if (busy) return;
                if (deleteConfirmInput.trim() !== projectId) {
                  const msg = `Type the exact project ID (${projectId}) to confirm deleting this work record.`;
                  announceDialogError(msg, 'confirm');
                  return;
                }
                if (retentionWarnOnDelete && !deleteAckRisk) {
                  const msg =
                    'Check the retention-risk acknowledgment box before deleting this work record.';
                  announceDialogError(msg, 'ack');
                  return;
                }
                setPendingConvAction({ kind: 'delete' });
                void runAction(
                  `/projects/${encodedId}/work-record/delete`,
                  {
                    confirm: 'true',
                    confirm_project_id: deleteConfirmInput.trim(),
                    acknowledge_retention_risk: String(deleteAckRisk),
                  },
                  {
                    onSuccess: () => {
                      setDeleteDialogOpen(false);
                      setDeleteConfirmInput('');
                      setDeleteAckRisk(false);
                      announceDialogError('');
                    },
                    onError: (message) => {
                      announceDialogError(message);
                    },
                    focusFallback: () => workRecordHeadingRef.current,
                    focusScope: () => deleteDialogRef.current,
                  },
                ).finally(() => {
                  if (mountedRef.current) {
                    setPendingConvAction((cur) => (cur?.kind === 'delete' ? null : cur));
                  }
                });
              }}
            >
              <label htmlFor="delete-confirm-project-id">
                Type the exact project ID (<code>{projectId}</code>) to confirm permanent deletion
              </label>
              <input
                ref={deleteConfirmInputRef}
                id="delete-confirm-project-id"
                type="text"
                name="confirm_project_id"
                value={deleteConfirmInput}
                onChange={(event) => setDeleteConfirmInput(event.target.value)}
                autoComplete="off"
                aria-invalid={
                  deleteDialogError &&
                  (deleteDialogErrorField === 'confirm' || deleteDialogErrorField === 'both')
                    ? true
                    : undefined
                }
                aria-describedby={
                  deleteDialogError &&
                  (deleteDialogErrorField === 'confirm' || deleteDialogErrorField === 'both')
                    ? 'delete-dialog-error'
                    : undefined
                }
                required
              />

              {retentionWarnOnDelete && (
                <label className="checkbox-label" htmlFor="delete-ack-retention">
                  <input
                    id="delete-ack-retention"
                    type="checkbox"
                    name="acknowledge_retention_risk"
                    checked={deleteAckRisk}
                    onChange={(event) => setDeleteAckRisk(event.target.checked)}
                    aria-invalid={
                      deleteDialogError &&
                      (deleteDialogErrorField === 'ack' || deleteDialogErrorField === 'both')
                        ? true
                        : undefined
                    }
                    aria-describedby={
                      deleteDialogError &&
                      (deleteDialogErrorField === 'ack' || deleteDialogErrorField === 'both')
                        ? 'delete-dialog-error'
                        : undefined
                    }
                  />
                  I understand this retention warning and want to permanently delete this work
                  record.
                </label>
              )}

              <div className="form-actions">
                <button type="submit" className="danger-button" aria-disabled={busy}>
                  {activeConvAction?.kind === 'delete'
                    ? 'Deleting…'
                    : 'Delete work record permanently'}
                </button>
                <button
                  type="button"
                  className="secondary"
                  aria-disabled={busy}
                  onClick={() => closeDeleteDialog(true)}
                >
                  Cancel
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </section>
  );
}

import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type FormEvent,
} from 'react';
import { Link, useLocation, useParams } from 'react-router-dom';
import { useQueryClient } from '@tanstack/react-query';
import {
  ApiError,
  apiAction,
  apiDownload,
  pageKey,
  usePage,
  type Fields,
  type JsonObject,
  type UiPage,
} from '../api';
import { useChatReadAloud } from '../chatReadAloud';
import {
  apiFinishSubmitCreateStamp,
  apiFinishSubmitGet,
  apiFinishSubmitRunCheck,
  apiFinishSubmitSaveDisclosure,
  apiFinishSubmitSeal,
  apiFinishSubmitUpdateStep,
  parseFinishSubmitState,
  type FinishSubmitState,
  type FinishSubmitStepId,
  type FinishSubmitStepItem,
} from '../finishSubmitApi';
import { encodeBase64, number, object, records, strings, text } from './AdminShared';
import { ErrorMessage } from '../ui';

const ASSISTIVE_TECH_SENTENCE =
  'I used assistive technology to read and write; it did not generate content.';

type BusyAction = 'check' | 'disclosure' | 'stamp' | 'seal' | 'packet' | 'step' | 'note' | null;
type DraftSourceMode = 'upload' | 'downloads' | 'text';

function makeClientRequestId(prefix: string): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return `${prefix}_${crypto.randomUUID().replace(/-/g, '').slice(0, 20)}`;
  }
  return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
}

function isAbortError(err: unknown): boolean {
  return (
    (err instanceof DOMException && err.name === 'AbortError') ||
    (err instanceof Error && err.name === 'AbortError')
  );
}

function errorMessage(err: unknown, fallback: string): string {
  if (err instanceof ApiError || err instanceof Error) {
    return err.message || fallback;
  }
  return fallback;
}

function toggleAssistiveSentence(currentText: string, enabled: boolean): string {
  const escaped = ASSISTIVE_TECH_SENTENCE.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const withoutSentence = currentText
    .replace(new RegExp(`\\s*${escaped}`, 'g'), '')
    .replace(/\s{2,}/g, ' ')
    .trim();
  if (!enabled) {
    return withoutSentence;
  }
  if (!withoutSentence) {
    return ASSISTIVE_TECH_SENTENCE;
  }
  const limitsIdx = withoutSentence.indexOf('Record limits:');
  if (limitsIdx > 0) {
    const before = withoutSentence.slice(0, limitsIdx).trimEnd();
    const after = withoutSentence.slice(limitsIdx).trimStart();
    return `${before} ${ASSISTIVE_TECH_SENTENCE} ${after}`;
  }
  if (limitsIdx === 0) {
    return `${ASSISTIVE_TECH_SENTENCE} ${withoutSentence}`;
  }
  return `${withoutSentence} ${ASSISTIVE_TECH_SENTENCE}`;
}

function formatByteSize(bytes: number): string {
  if (bytes >= 1024 * 1024) {
    return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
  }
  if (bytes >= 1024) {
    return `${(bytes / 1024).toFixed(0)} KiB`;
  }
  return `${bytes} bytes`;
}

function isPlainRecord(value: unknown): value is JsonObject {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

function stepById(steps: FinishSubmitStepItem[], id: FinishSubmitStepId): FinishSubmitStepItem {
  const found = steps.find((item) => item.id === id);
  if (found) return found;
  return {
    id,
    number: 1,
    title: id,
    optional: false,
    status: 'needs_attention',
    status_label: 'needs attention',
    status_reason: '',
    skipped: false,
  };
}

function statusClassName(status: FinishSubmitStepItem['status']): string {
  if (status === 'done') return 'finish-status-badge finish-status-done';
  if (status === 'skipped') return 'finish-status-badge finish-status-skipped';
  return 'finish-status-badge finish-status-attention';
}

export function FinishSubmitPage() {
  const params = useParams();
  const location = useLocation();
  const routeProjectId = params.projectId ?? '';
  const query = usePage();

  if (query.isPending) {
    return (
      <section className="finish-submit-shell">
        <h1>Finish and submit</h1>
        <p role="status">Loading Finish and submit checklist…</p>
      </section>
    );
  }
  if (query.isError) {
    return (
      <section className="finish-submit-shell">
        <h1>Finish and submit</h1>
        <ErrorMessage error={query.error} />
        <p>
          <Link
            to={routeProjectId ? `/projects/${encodeURIComponent(routeProjectId)}` : '/projects'}
          >
            Back to projects
          </Link>
        </p>
      </section>
    );
  }
  const page = query.data;
  if (!page || page.page !== 'finish_submit') {
    return (
      <section className="finish-submit-shell">
        <h1>Finish and submit</h1>
        <ErrorMessage
          error={new Error('Could not open the Finish and submit page for this project.')}
        />
        <p>
          <Link to="/projects">Back to projects</Link>
        </p>
      </section>
    );
  }

  let initialState: FinishSubmitState | null = null;
  let parseError: Error | null = null;
  try {
    initialState = parseFinishSubmitState(page.data, 200);
  } catch (err) {
    parseError = err instanceof Error ? err : new Error('Could not read Finish and submit state.');
  }

  if (parseError || !initialState) {
    return (
      <section className="finish-submit-shell">
        <h1>Finish and submit</h1>
        <ErrorMessage error={parseError ?? new Error('Could not read Finish and submit state.')} />
        <p>
          <Link
            to={routeProjectId ? `/projects/${encodeURIComponent(routeProjectId)}` : '/projects'}
          >
            Back to projects
          </Link>
        </p>
      </section>
    );
  }

  const projectId = text(initialState.project.id, routeProjectId);
  return (
    <FinishSubmitWorkspace
      key={projectId}
      initialState={initialState}
      pageAddress={location.pathname + location.search}
      pageTitle={page.title}
    />
  );
}

export function FinishSubmitWorkspace({
  initialState,
  pageAddress,
  pageTitle,
}: {
  initialState: FinishSubmitState;
  pageAddress: string;
  pageTitle: string;
}) {
  const queryClient = useQueryClient();
  const [state, setState] = useState<FinishSubmitState>(initialState);
  const lastInitialRef = useRef<FinishSubmitState>(initialState);
  const [busyAction, setBusyAction] = useState<BusyAction>(null);
  const [statusMessage, setStatusMessage] = useState('');
  const [errorBanner, setErrorBanner] = useState('');
  const [latestCheckReport, setLatestCheckReport] = useState<JsonObject | null>(null);

  // Step 1 draft check inputs
  const latestDownloadObj = object(state.ready_check.latest_download);
  const latestDownloadCandidate = isPlainRecord(latestDownloadObj.candidate)
    ? latestDownloadObj.candidate
    : null;
  const [draftMode, setDraftMode] = useState<DraftSourceMode>('upload');
  const [checkUploadFilename, setCheckUploadFilename] = useState('');
  const [checkUploadBase64, setCheckUploadBase64] = useState('');
  const [checkUploadReading, setCheckUploadReading] = useState(false);
  const [checkPasteText, setCheckPasteText] = useState('');
  const [checkPasteFormat, setCheckPasteFormat] = useState<'md' | 'txt'>('md');

  // Step 2 AI disclosure inputs
  const [disclosureDraft, setDisclosureDraft] = useState<string>(() => state.disclosure.draft_text);
  const [disclosureDirty, setDisclosureDirty] = useState(false);
  const [includeAssistiveTech, setIncludeAssistiveTech] = useState<boolean>(
    () => state.disclosure.include_assistive_technology_disclosure,
  );
  const [disclosureRequestId, setDisclosureRequestId] = useState<string>(() =>
    makeClientRequestId('disc'),
  );

  // Step 3 stamp inputs
  const [stampNote, setStampNote] = useState('');
  const [stampCopiedLocal, setStampCopiedLocal] = useState(false);

  // Step 4 seal inputs
  const [sealNoFile, setSealNoFile] = useState(false);
  const [sealSourcePath, setSealSourcePath] = useState('');
  const [sealUploadFilename, setSealUploadFilename] = useState('');
  const [sealUploadBase64, setSealUploadBase64] = useState('');
  const [sealFileReading, setSealFileReading] = useState(false);
  const [sealNote, setSealNote] = useState('');

  // Step 5 packet scope
  const [exportScope, setExportScope] = useState<string>(
    () => state.packet.last_export_scope || 'all',
  );

  const mountedRef = useRef(true);
  const abortRef = useRef<AbortController | null>(null);
  const stateEpochRef = useRef(0);
  const statusFrameRef = useRef<number | null>(null);
  const alertFrameRef = useRef<number | null>(null);
  const checkFileReadIdRef = useRef(0);
  const sealFileReadIdRef = useRef(0);
  const copyReqIdRef = useRef(0);

  const disclosureTextareaRef = useRef<HTMLTextAreaElement>(null);
  const stampSectionRef = useRef<HTMLElement>(null);
  const stampLineInputRef = useRef<HTMLInputElement>(null);
  const checkFileInputRef = useRef<HTMLInputElement>(null);
  const sealFileInputRef = useRef<HTMLInputElement>(null);

  const checkFileInputId = useId();
  const checkPasteTextId = useId();
  const checkPasteFmtId = useId();
  const disclosureTextareaId = useId();
  const assistiveCheckboxId = useId();
  const stampNoteId = useId();
  const stampLineInputId = useId();
  const sealFileInputId = useId();
  const sealPathInputId = useId();
  const sealNoFileId = useId();
  const sealNoteId = useId();
  const packetScopeId = useId();

  const announceStatus = useCallback((message: string) => {
    if (statusFrameRef.current !== null) {
      cancelAnimationFrame(statusFrameRef.current);
      statusFrameRef.current = null;
    }
    setStatusMessage('');
    if (!message) return;
    statusFrameRef.current = requestAnimationFrame(() => {
      statusFrameRef.current = null;
      if (mountedRef.current) setStatusMessage(message);
    });
  }, []);

  const announceError = useCallback((message: string) => {
    if (alertFrameRef.current !== null) {
      cancelAnimationFrame(alertFrameRef.current);
      alertFrameRef.current = null;
    }
    setErrorBanner('');
    if (!message) return;
    alertFrameRef.current = requestAnimationFrame(() => {
      alertFrameRef.current = null;
      if (mountedRef.current) setErrorBanner(message);
    });
  }, []);

  const readAloud = useChatReadAloud(announceStatus);
  const stopReadingRef = useRef(readAloud.stopReading);
  useEffect(() => {
    stopReadingRef.current = readAloud.stopReading;
  }, [readAloud.stopReading]);

  useEffect(() => {
    if (lastInitialRef.current === initialState) return;
    lastInitialRef.current = initialState;
    stateEpochRef.current += 1;
    setState(initialState);
    if (!disclosureDirty) {
      setDisclosureDraft(initialState.disclosure.draft_text);
      setIncludeAssistiveTech(initialState.disclosure.include_assistive_technology_disclosure);
    }
  }, [initialState, disclosureDirty]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
      checkFileReadIdRef.current += 1;
      sealFileReadIdRef.current += 1;
      copyReqIdRef.current += 1;
      if (statusFrameRef.current !== null) cancelAnimationFrame(statusFrameRef.current);
      if (alertFrameRef.current !== null) cancelAnimationFrame(alertFrameRef.current);
      stopReadingRef.current(false);
    };
  }, []);

  const projectId = text(state.project.id);
  const encodedId = encodeURIComponent(projectId);
  const projectTitle = text(state.project.title, 'Project');
  const busy = busyAction !== null;

  const syncState = useCallback(
    (nextState: FinishSubmitState) => {
      stateEpochRef.current += 1;
      setState(nextState);
      if (!disclosureDirty) {
        setDisclosureDraft(nextState.disclosure.draft_text);
        setIncludeAssistiveTech(nextState.disclosure.include_assistive_technology_disclosure);
      }
      const nextPage: UiPage = {
        page: 'finish_submit',
        title: pageTitle,
        nav: 'projects',
        data: {
          project: nextState.project,
          work_record_enabled: nextState.work_record_enabled,
          work_record_valid: nextState.work_record_valid,
          work_record_status: nextState.work_record_status,
          work_record_entry_count: nextState.work_record_entry_count,
          work_record_head_seq: nextState.work_record_head_seq,
          work_record_verification_unavailable: nextState.work_record_verification_unavailable,
          work_record_error: nextState.work_record_error,
          state_unavailable: nextState.state_unavailable,
          state_error: nextState.state_error,
          archived: nextState.archived,
          steps: nextState.steps,
          completed_count: nextState.completed_count,
          skipped_count: nextState.skipped_count,
          total_steps: nextState.total_steps,
          resume_step: nextState.resume_step,
          last_active_step: nextState.last_active_step,
          order_guidance: nextState.order_guidance,
          ready_check: nextState.ready_check,
          disclosure: nextState.disclosure,
          stamp: nextState.stamp,
          seal: nextState.seal,
          packet: nextState.packet,
          upload_limits: {
            docx_bytes: nextState.upload_limits.docx_bytes,
            text_bytes: nextState.upload_limits.text_bytes,
            submission_bytes: nextState.upload_limits.submission_bytes,
          },
          message: nextState.message,
          error: nextState.error,
        },
      };
      queryClient.setQueryData(pageKey(pageAddress), nextPage);
      void queryClient.invalidateQueries({ queryKey: pageKey(`/projects/${encodedId}`) });
    },
    [disclosureDirty, encodedId, pageAddress, pageTitle, queryClient],
  );

  function startController(): AbortController {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    return controller;
  }

  const step1 = useMemo(() => stepById(state.steps, 'ready_check'), [state.steps]);
  const step2 = useMemo(() => stepById(state.steps, 'disclosure'), [state.steps]);
  const step3 = useMemo(() => stepById(state.steps, 'stamp'), [state.steps]);
  const step4 = useMemo(() => stepById(state.steps, 'seal'), [state.steps]);
  const step5 = useMemo(() => stepById(state.steps, 'packet'), [state.steps]);

  const effectiveScope =
    exportScope === 'all' || state.packet.export_scopes.includes(exportScope) ? exportScope : 'all';

  const isReadingDisclosure =
    readAloud.status === 'playing' && readAloud.activeTurnId === 'finish-disclosure';

  // Step 1 handlers
  async function handleCheckFileChange(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0];
    const readId = ++checkFileReadIdRef.current;
    setCheckUploadFilename('');
    setCheckUploadBase64('');
    setCheckUploadReading(false);
    setErrorBanner('');
    if (!file) return;
    const lower = file.name.toLowerCase();
    const isDocx = lower.endsWith('.docx');
    const isText = lower.endsWith('.md') || lower.endsWith('.markdown') || lower.endsWith('.txt');
    if (!isDocx && !isText) {
      announceError('Choose a .docx, .md, or .txt draft file for the ready-to-submit check.');
      event.target.value = '';
      return;
    }
    if (file.size === 0) {
      announceError('The selected draft file is empty.');
      event.target.value = '';
      return;
    }
    const maxBytes = isDocx ? state.upload_limits.docx_bytes : state.upload_limits.text_bytes;
    if (file.size > maxBytes) {
      announceError(
        `That draft exceeds the ${formatByteSize(maxBytes)} safety limit for this file type.`,
      );
      event.target.value = '';
      return;
    }
    setCheckUploadReading(true);
    try {
      const buf = await file.arrayBuffer();
      if (!mountedRef.current || checkFileReadIdRef.current !== readId) return;
      setCheckUploadBase64(encodeBase64(new Uint8Array(buf)));
      setCheckUploadFilename(file.name);
    } catch {
      if (!mountedRef.current || checkFileReadIdRef.current !== readId) return;
      announceError('Could not read the selected draft file.');
      event.target.value = '';
    } finally {
      if (mountedRef.current && checkFileReadIdRef.current === readId) {
        setCheckUploadReading(false);
      }
    }
  }

  async function handleRunCheck(event: FormEvent) {
    event.preventDefault();
    if (busy || checkUploadReading) return;
    setErrorBanner('');
    const fields: Fields = { draft_source: draftMode };
    if (draftMode === 'upload') {
      if (!checkUploadBase64 || !checkUploadFilename) {
        announceError('Choose a .docx, .md, or .txt draft file before running the check.');
        return;
      }
      fields.draft_base64 = checkUploadBase64;
      fields.draft_filename = checkUploadFilename;
      fields.draft_format = 'auto';
    } else if (draftMode === 'downloads') {
      const dlName = text(latestDownloadCandidate?.filename);
      if (!dlName) {
        announceError(
          'No eligible draft was found in Downloads. Choose a file upload or paste text.',
        );
        return;
      }
      fields.download_filename = dlName;
      const mtimeNs = text(latestDownloadCandidate?.mtime_ns);
      const byteSize = latestDownloadCandidate?.byte_size;
      if (mtimeNs) fields.expected_mtime_ns = mtimeNs;
      if (typeof byteSize === 'number') fields.expected_size = String(byteSize);
    } else {
      if (!checkPasteText.trim()) {
        announceError('Paste draft text before running the ready-to-submit check.');
        return;
      }
      fields.draft_text = checkPasteText;
      fields.draft_format = checkPasteFormat;
      fields.draft_filename = `Pasted draft.${checkPasteFormat}`;
    }

    const controller = startController();
    setBusyAction('check');
    try {
      const result = await apiFinishSubmitRunCheck(projectId, fields, controller.signal);
      if (!mountedRef.current) return;
      setLatestCheckReport(result.report);
      syncState(result.state);
      const nextStep1 = stepById(result.state.steps, 'ready_check');
      const prefix = nextStep1.status === 'done' ? 'Step 1 done. ' : '';
      announceStatus(`${prefix}${result.message}`);
    } catch (err) {
      if (isAbortError(err) || !mountedRef.current) return;
      announceError(errorMessage(err, 'Could not run the ready-to-submit check.'));
    } finally {
      if (mountedRef.current) setBusyAction(null);
    }
  }

  async function handlePendingNoteAction(noteId: string, verb: 'confirm' | 'dismiss') {
    if (busy) return;
    setErrorBanner('');
    const controller = startController();
    setBusyAction('note');
    try {
      await apiAction(
        `/projects/${encodedId}/work-record/notes/${verb}`,
        { note_id: noteId },
        controller.signal,
      );
      const refreshed = await apiFinishSubmitGet(projectId, controller.signal);
      if (!mountedRef.current) return;
      syncState(refreshed);
      const nextStep1 = stepById(refreshed.steps, 'ready_check');
      const actionText =
        verb === 'confirm'
          ? 'Confirmed Work note as your own work.'
          : 'Dismissed pending Work note.';
      announceStatus(
        nextStep1.status === 'done' ? `${actionText} Step 1 is now done.` : actionText,
      );
    } catch (err) {
      if (isAbortError(err) || !mountedRef.current) return;
      announceError(errorMessage(err, 'Could not update that Work note.'));
    } finally {
      if (mountedRef.current) setBusyAction(null);
    }
  }

  // Step 2 handlers
  function handleDisclosureChange(nextValue: string) {
    setDisclosureDraft(nextValue);
    setDisclosureDirty(true);
    setDisclosureRequestId(makeClientRequestId('disc'));
  }

  function handleAssistiveToggle(checked: boolean) {
    setIncludeAssistiveTech(checked);
    setDisclosureDraft((prev) => toggleAssistiveSentence(prev, checked));
    setDisclosureDirty(true);
    setDisclosureRequestId(makeClientRequestId('disc'));
  }

  function handleResetDisclosureTemplate() {
    const tplText = text(state.disclosure.template.text);
    const nextText = toggleAssistiveSentence(tplText, includeAssistiveTech);
    setDisclosureDraft(nextText);
    setDisclosureDirty(true);
    setDisclosureRequestId(makeClientRequestId('disc'));
    announceStatus(
      'Reset the editor to the local AI disclosure template. Save final wording when ready.',
    );
  }

  function handleSelectDisclosure() {
    const el = disclosureTextareaRef.current;
    if (!el) return;
    el.focus();
    el.setSelectionRange(0, el.value.length);
    announceStatus(
      'Selected AI disclosure text. You can copy it or use Speak Selection to hear it.',
    );
  }

  function handleReadDisclosureAloud() {
    if (isReadingDisclosure) {
      readAloud.stopReading(true);
      return;
    }
    readAloud.readReply('finish-disclosure', disclosureDraft, {
      isLocalOnly: true,
      label: 'AI disclosure',
    });
  }

  async function handleCopyDisclosure() {
    const content = disclosureDraft.trim();
    if (!content) {
      announceError('Enter AI disclosure wording before copying.');
      return;
    }
    const reqId = ++copyReqIdRef.current;
    try {
      if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(content);
        if (!mountedRef.current || copyReqIdRef.current !== reqId) return;
        announceStatus('Copied AI disclosure wording to your clipboard.');
        return;
      }
      throw new Error('Clipboard unavailable');
    } catch {
      if (!mountedRef.current || copyReqIdRef.current !== reqId) return;
      const el = disclosureTextareaRef.current;
      if (el) {
        el.focus();
        el.setSelectionRange(0, el.value.length);
      }
      announceStatus(
        'Selected the AI disclosure text so you can press Command+C or Control+C to copy it.',
      );
    }
  }

  async function handleSaveDisclosure(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    if (!disclosureDraft.trim()) {
      announceError('Enter your AI disclosure wording before saving.');
      return;
    }
    setErrorBanner('');
    const controller = startController();
    setBusyAction('disclosure');
    try {
      const result = await apiFinishSubmitSaveDisclosure(
        projectId,
        {
          disclosure_text: disclosureDraft,
          include_assistive_tech: includeAssistiveTech ? 'true' : 'false',
          request_id: disclosureRequestId,
        },
        controller.signal,
      );
      if (!mountedRef.current) return;
      setDisclosureDirty(false);
      setDisclosureDraft(result.state.disclosure.draft_text);
      setIncludeAssistiveTech(result.state.disclosure.include_assistive_technology_disclosure);
      setDisclosureRequestId(makeClientRequestId('disc'));
      syncState(result.state);
      announceStatus(result.message);
    } catch (err) {
      if (isAbortError(err) || !mountedRef.current) return;
      announceError(errorMessage(err, 'Could not save AI disclosure wording.'));
    } finally {
      if (mountedRef.current) setBusyAction(null);
    }
  }

  // Step 3 handlers
  async function handleCreateStamp(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    setErrorBanner('');
    const controller = startController();
    setBusyAction('stamp');
    try {
      const result = await apiFinishSubmitCreateStamp(
        projectId,
        { note: stampNote.trim() },
        controller.signal,
      );
      if (!mountedRef.current) return;
      setStampNote('');
      setStampCopiedLocal(false);
      syncState(result.state);
      announceStatus(result.message);
    } catch (err) {
      if (isAbortError(err) || !mountedRef.current) return;
      announceError(errorMessage(err, 'Could not create a Record stamp.'));
    } finally {
      if (mountedRef.current) setBusyAction(null);
    }
  }

  async function handleCopyStampLine() {
    const stamp = state.stamp.latest_pre_seal;
    if (!stamp || !stamp.copy_line) return;
    const reqId = ++copyReqIdRef.current;
    let copied = false;
    try {
      if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(stamp.copy_line);
        if (!mountedRef.current || copyReqIdRef.current !== reqId) return;
        copied = true;
        setStampCopiedLocal(true);
        announceStatus(
          'Copied the work record reference line. Paste it at the end of your AI disclosure before exporting.',
        );
      } else {
        throw new Error('Clipboard unavailable');
      }
    } catch {
      if (!mountedRef.current || copyReqIdRef.current !== reqId) return;
      const inputEl = stampLineInputRef.current;
      const active = document.activeElement;
      const focusInsideStamp = Boolean(
        active && stampSectionRef.current && stampSectionRef.current.contains(active),
      );
      if (inputEl && focusInsideStamp) {
        inputEl.focus();
        inputEl.select();
      }
      announceStatus(
        'Clipboard access was blocked. Select the work record reference field and press Command+C or Control+C.',
      );
    }
    if (copied && !state.archived && !busy) {
      const epochAtStart = stateEpochRef.current;
      try {
        const res = await apiFinishSubmitUpdateStep(projectId, {
          step_id: 'stamp',
          action: 'mark_copied',
          stamp_entry_id: stamp.entry_id,
        });
        if (mountedRef.current && stateEpochRef.current === epochAtStart) {
          syncState(res.state);
        }
      } catch {
        /* Copy already succeeded; do not disturb clipboard feedback. */
      }
    }
  }

  function handleEmailStampClick() {
    announceStatus(
      'Prepared an email draft in your mail app with your Record stamp. The Reading Room made no network request.',
    );
  }

  // Step 4 handlers
  async function handleSealFileChange(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0];
    const readId = ++sealFileReadIdRef.current;
    setSealUploadFilename('');
    setSealUploadBase64('');
    setSealFileReading(false);
    setErrorBanner('');
    if (!file) return;
    const lower = file.name.toLowerCase();
    if (!lower.endsWith('.docx') && !lower.endsWith('.pdf')) {
      announceError('Submitted work attachment must be a .docx or .pdf file.');
      event.target.value = '';
      return;
    }
    if (file.size === 0) {
      announceError('The selected submission file is empty.');
      event.target.value = '';
      return;
    }
    if (file.size > state.upload_limits.submission_bytes) {
      announceError(
        `Browser upload limit is ${formatByteSize(state.upload_limits.submission_bytes)}. Enter a local file path instead for larger files.`,
      );
      event.target.value = '';
      return;
    }
    setSealFileReading(true);
    try {
      const buf = await file.arrayBuffer();
      if (!mountedRef.current || sealFileReadIdRef.current !== readId) return;
      setSealUploadBase64(encodeBase64(new Uint8Array(buf)));
      setSealUploadFilename(file.name);
      setSealNoFile(false);
      setSealSourcePath('');
    } catch {
      if (!mountedRef.current || sealFileReadIdRef.current !== readId) return;
      announceError('Could not read the selected submission file.');
      event.target.value = '';
    } finally {
      if (mountedRef.current && sealFileReadIdRef.current === readId) {
        setSealFileReading(false);
      }
    }
  }

  async function handleSealSubmit(event: FormEvent) {
    event.preventDefault();
    if (busy || sealFileReading) return;
    setErrorBanner('');
    const resolvedDisclosure = (state.disclosure.final_text || disclosureDraft).trim();
    if (!resolvedDisclosure) {
      announceError('Save your finalized AI disclosure wording in Step 2 before sealing.');
      return;
    }
    if (!sealNoFile && !sealUploadBase64 && !sealSourcePath.trim()) {
      announceError(
        'Choose your exported .docx or .pdf file, enter a local file path, or check sealing without a file.',
      );
      return;
    }
    const fields: Fields = {
      disclosure_text: resolvedDisclosure,
      note: sealNote.trim(),
      no_file: sealNoFile ? 'true' : 'false',
    };
    if (!sealNoFile) {
      if (sealUploadBase64) {
        fields.submitted_base64 = sealUploadBase64;
        fields.submitted_filename = sealUploadFilename;
      } else if (sealSourcePath.trim()) {
        fields.source_path = sealSourcePath.trim();
      }
    }

    const controller = startController();
    setBusyAction('seal');
    try {
      const result = await apiFinishSubmitSeal(projectId, fields, controller.signal);
      if (!mountedRef.current) return;
      setSealUploadBase64('');
      setSealUploadFilename('');
      setSealSourcePath('');
      setSealNote('');
      if (sealFileInputRef.current) sealFileInputRef.current.value = '';
      syncState(result.state);
      announceStatus(result.message);
    } catch (err) {
      if (isAbortError(err) || !mountedRef.current) return;
      announceError(errorMessage(err, 'Could not seal the submission file.'));
    } finally {
      if (mountedRef.current) setBusyAction(null);
    }
  }

  // Step 5 handlers
  async function handleSavePacket() {
    if (busy) return;
    setErrorBanner('');
    const controller = startController();
    setBusyAction('packet');
    try {
      const dlHeaders = await apiDownload(
        state.packet.packet_download_url,
        { export_scope: effectiveScope },
        controller.signal,
        () => mountedRef.current,
      );
      if (!mountedRef.current) return;
      const stepFields: Fields = {
        step_id: 'packet',
        action: 'mark_packet_saved',
        export_scope: effectiveScope,
      };
      const exportedHeadSeq = dlHeaders.get('X-Reading-Room-Export-Head-Seq');
      if (exportedHeadSeq !== null && exportedHeadSeq.trim() !== '') {
        stepFields.exported_head_seq = exportedHeadSeq.trim();
      }
      const exportedSubId = dlHeaders.get('X-Reading-Room-Export-Submission-Id');
      if (exportedSubId !== null) {
        stepFields.exported_submission_id = exportedSubId.trim();
      }
      const marked = await apiFinishSubmitUpdateStep(projectId, stepFields, controller.signal);
      if (!mountedRef.current) return;
      syncState(marked.state);
      announceStatus(marked.message);
    } catch (err) {
      if (isAbortError(err) || !mountedRef.current) return;
      announceError(errorMessage(err, 'Could not save the Record packet.'));
    } finally {
      if (mountedRef.current) setBusyAction(null);
    }
  }

  // Skip / Resume step handler
  async function handleToggleSkip(step: FinishSubmitStepItem) {
    if (busy) return;
    setErrorBanner('');
    const controller = startController();
    setBusyAction('step');
    try {
      const result = await apiFinishSubmitUpdateStep(
        projectId,
        {
          step_id: step.id,
          action: step.skipped ? 'unskip' : 'skip',
        },
        controller.signal,
      );
      if (!mountedRef.current) return;
      syncState(result.state);
      announceStatus(result.message);
    } catch (err) {
      if (isAbortError(err) || !mountedRef.current) return;
      announceError(errorMessage(err, 'Could not update checklist step status.'));
    } finally {
      if (mountedRef.current) setBusyAction(null);
    }
  }

  // Derived display slices
  const qSummary = state.ready_check.quotations;
  const pSummary = state.ready_check.proofreading;
  const wNotes = state.ready_check.work_notes;
  const pChats = state.ready_check.project_chats;
  const tplFacts = object(state.disclosure.template.facts);
  const tplActivities = strings(tplFacts.activities_used);
  const latestStamp = state.stamp.latest_pre_seal;
  const latestSubmission = state.seal.latest_submission;
  const latestReportFindings = latestCheckReport ? records(latestCheckReport.findings) : [];
  const openReportFindings = latestReportFindings.filter(
    (item) => item.acknowledged !== true && item.blocking === true,
  );

  const disabledForMutations =
    state.archived || !state.work_record_valid || state.state_unavailable;
  const disclosureUnavailable =
    !state.work_record_valid || state.disclosure.template.unavailable === true;

  return (
    <div className="finish-submit-shell">
      <div className="finish-live-regions" aria-relevant="additions text">
        <p className="visually-hidden" role="status" aria-live="polite" aria-atomic="true">
          {statusMessage}
        </p>
        <p className="visually-hidden" role="alert" aria-live="assertive" aria-atomic="true">
          {errorBanner}
        </p>
      </div>

      <nav className="finish-breadcrumb" aria-label="Project navigation">
        <Link to={`/projects/${encodedId}`}>← Back to {projectTitle}</Link>
        <span aria-hidden="true">·</span>
        <Link to={`/projects/${encodedId}/chat`}>Project chats</Link>
        <span aria-hidden="true">·</span>
        <Link to={`/projects/${encodedId}/studio`}>Check &amp; Proofread Studio</Link>
        <span aria-hidden="true">·</span>
        <Link to={`/projects/${encodedId}/quotation-check`}>Quotation check</Link>
      </nav>

      <header className="finish-header">
        <h1>Finish and submit — {projectTitle}</h1>
        <p className="finish-lead">
          Work through these five steps in order. Your progress saves automatically for this project
          so you can leave and come back anytime.
        </p>
        <p className="finish-progress-summary">
          <strong>
            {state.completed_count} of {state.total_steps} steps done
          </strong>
          {state.skipped_count > 0 ? ` (${state.skipped_count} skipped)` : ''}.{' '}
          {state.work_record_enabled
            ? `Work record is on (${state.work_record_entry_count} recorded ${state.work_record_entry_count === 1 ? 'entry' : 'entries'}).`
            : 'Work record is currently off for this project.'}
        </p>
      </header>

      {statusMessage && (
        <div className="finish-notice finish-notice-success" data-testid="finish-status-banner">
          {statusMessage}
        </div>
      )}

      {errorBanner && (
        <div className="finish-notice finish-notice-error" data-testid="finish-error-banner">
          {errorBanner}
        </div>
      )}

      {state.archived && (
        <div className="finish-notice finish-notice-warning">
          This project is archived. Restore it on the{' '}
          <Link to={`/projects/${encodedId}`}>project page</Link> before editing your checklist,
          saving a disclosure, creating a Record stamp, or sealing a file.
        </div>
      )}

      {!state.work_record_valid && (
        <div className="finish-notice finish-notice-error">
          Work-record verification reported an issue:{' '}
          {state.work_record_error ||
            'Inspect the project work record before sealing or exporting.'}
        </div>
      )}

      {state.state_unavailable && (
        <div className="finish-notice finish-notice-error">
          Saved checklist state could not be read safely ({state.state_error}). Repair or remove the
          damaged state file before saving updates.
        </div>
      )}

      <div className="finish-order-callout" aria-label="Recommended submission order">
        <p>
          <strong>Recommended order:</strong> {state.order_guidance.summary}
        </p>
      </div>

      <nav className="finish-step-nav" aria-label="Finish and submit steps">
        <ol className="finish-step-nav-list">
          {state.steps.map((step) => (
            <li key={step.id} className="finish-step-nav-item">
              <a
                href={`#step-${step.id}`}
                className="finish-step-nav-link"
                onClick={() => {
                  const heading = document.getElementById(`step-${step.id}-heading`);
                  if (heading instanceof HTMLElement) {
                    requestAnimationFrame(() => heading.focus({ preventScroll: true }));
                  }
                }}
              >
                <span className="finish-step-nav-title">
                  {step.number}. {step.title}
                </span>
                <span className={statusClassName(step.status)} data-step-status={step.status}>
                  {step.status_label}
                </span>
              </a>
            </li>
          ))}
        </ol>
      </nav>

      {/* STEP 1: READY-TO-SUBMIT CHECK */}
      <section
        id="step-ready_check"
        className="finish-step-card"
        aria-labelledby="step-ready_check-heading"
        data-step-id="ready_check"
        data-step-status={step1.status}
      >
        <div className="finish-step-header">
          <h2 id="step-ready_check-heading" tabIndex={-1}>
            Step 1: {step1.title}
          </h2>
          <div className="finish-step-header-meta">
            <span className={statusClassName(step1.status)}>Status: {step1.status_label}</span>
            {!state.archived && (
              <button
                type="button"
                className="button secondary finish-step-toggle"
                disabled={busy || state.state_unavailable}
                onClick={() => void handleToggleSkip(step1)}
              >
                {step1.skipped ? 'Resume step' : 'Skip for now'}
              </button>
            )}
          </div>
        </div>
        <p className="finish-step-reason">{step1.status_reason}</p>

        <div className="finish-summary-grid">
          <article className="finish-summary-tile">
            <h3>Quotations &amp; citations</h3>
            {qSummary.checked === true ? (
              <ul>
                <li>
                  Checked draft: <strong>{text(qSummary.draft_filename, 'Draft')}</strong>
                </li>
                <li>
                  Quotations checked: <strong>{number(qSummary.quotation_count)}</strong> (open
                  discrepancies: <strong>{number(qSummary.quotation_open_discrepancies)}</strong>)
                </li>
                <li>
                  Footnotes checked: <strong>{number(qSummary.footnote_count)}</strong> (open
                  mismatches: <strong>{number(qSummary.footnote_open_mismatches)}</strong>)
                </li>
              </ul>
            ) : (
              <p>No draft has been checked yet for this project.</p>
            )}
            <p className="finish-tile-link">
              <Link to={`/projects/${encodedId}/quotation-check`}>Open full quotation check</Link>
            </p>
          </article>

          <article className="finish-summary-tile">
            <h3>AI proofreading suggestions</h3>
            <ul>
              <li>
                Passes recorded: <strong>{number(pSummary.pass_count)}</strong>
              </li>
              <li>
                Accepted: <strong>{number(pSummary.accepted)}</strong> · Rewritten:{' '}
                <strong>{number(pSummary.rewritten)}</strong> · Rejected:{' '}
                <strong>{number(pSummary.rejected)}</strong>
              </li>
              {number(pSummary.unconfirmed_diff_observations) > 0 && (
                <li>
                  Unconfirmed diff observations:{' '}
                  <strong>{number(pSummary.unconfirmed_diff_observations)}</strong>
                </li>
              )}
              <li>
                Still undecided: <strong>{number(pSummary.undecided)}</strong>
                {number(pSummary.studio_notes_unreviewed) > 0
                  ? ` · Unreviewed notes: ${number(pSummary.studio_notes_unreviewed)}`
                  : ''}
              </li>
            </ul>
            <p className="finish-tile-link">
              <Link to={`/projects/${encodedId}/studio`}>
                Review in Check &amp; Proofread Studio
              </Link>
            </p>
          </article>

          <article className="finish-summary-tile">
            <h3>Work notes</h3>
            <ul>
              <li>
                Confirmed notes: <strong>{wNotes.confirmed_count}</strong>
              </li>
              <li>
                Unconfirmed notes waiting on you: <strong>{wNotes.pending_count}</strong>
              </li>
            </ul>
            <p className="finish-tile-link">
              <Link to={`/projects/${encodedId}`}>Manage notes on project page</Link>
            </p>
          </article>

          <article className="finish-summary-tile">
            <h3>Project chats</h3>
            <ul>
              <li>
                Recorded assistant chats: <strong>{pChats.chat_count}</strong> ({pChats.total_turns}{' '}
                {pChats.total_turns === 1 ? 'turn' : 'turns'})
              </li>
              {pChats.branch_count > 0 && (
                <li>
                  Edited or regenerated branches: <strong>{pChats.branch_count}</strong>
                </li>
              )}
              {pChats.policy_decline_count > 0 && (
                <li>
                  Activity-rule declines recorded: <strong>{pChats.policy_decline_count}</strong>
                </li>
              )}
              {pChats.unrecorded_chat_count > 0 && (
                <li>
                  Unrecorded project chats (work record off):{' '}
                  <strong>{pChats.unrecorded_chat_count}</strong>
                </li>
              )}
              {pChats.providers_models_levels.length > 0 && (
                <li>
                  Providers &amp; models:{' '}
                  {pChats.providers_models_levels.map((item) => item.display).join('; ')}
                </li>
              )}
            </ul>
            <p className="finish-tile-link">
              <Link to={`/projects/${encodedId}/chat`}>Open project chats</Link>
            </p>
          </article>
        </div>

        {wNotes.pending.length > 0 && (
          <div className="finish-subpanel" aria-labelledby="finish-pending-notes-heading">
            <h3 id="finish-pending-notes-heading">Unconfirmed Work notes</h3>
            <p className="hint">
              Confirm each note you recognize as your own work, or dismiss notes that do not belong.
            </p>
            <ul className="finish-pending-notes-list">
              {wNotes.pending.map((note) => (
                <li key={note.note_id} className="finish-pending-note-item">
                  <div className="finish-pending-note-body">
                    <strong>{note.note_category_label}</strong>
                    {note.note_date ? ` (${note.note_date})` : ''}: {note.text}
                  </div>
                  {!state.archived && (
                    <div className="finish-action-row">
                      <button
                        type="button"
                        className="button secondary"
                        disabled={busy}
                        onClick={() => void handlePendingNoteAction(note.note_id, 'confirm')}
                      >
                        Confirm note
                      </button>
                      <button
                        type="button"
                        className="button secondary"
                        disabled={busy}
                        onClick={() => void handlePendingNoteAction(note.note_id, 'dismiss')}
                      >
                        Dismiss note
                      </button>
                    </div>
                  )}
                </li>
              ))}
            </ul>
          </div>
        )}

        <form className="finish-form" onSubmit={(event) => void handleRunCheck(event)}>
          <h3>Run ready-to-submit check on your exported draft</h3>
          <fieldset className="finish-radio-group">
            <legend>Draft source</legend>
            <label className="finish-radio-option">
              <input
                type="radio"
                name="finish-draft-source"
                value="upload"
                checked={draftMode === 'upload'}
                onChange={() => setDraftMode('upload')}
              />
              Upload file (.docx, .md, or .txt)
            </label>
            {latestDownloadCandidate && (
              <label className="finish-radio-option">
                <input
                  type="radio"
                  name="finish-draft-source"
                  value="downloads"
                  checked={draftMode === 'downloads'}
                  onChange={() => setDraftMode('downloads')}
                />
                Latest draft in Downloads ({text(latestDownloadCandidate.filename)})
              </label>
            )}
            <label className="finish-radio-option">
              <input
                type="radio"
                name="finish-draft-source"
                value="text"
                checked={draftMode === 'text'}
                onChange={() => setDraftMode('text')}
              />
              Paste draft text
            </label>
          </fieldset>

          {draftMode === 'upload' && (
            <div className="finish-field">
              <label htmlFor={checkFileInputId}>Exported draft file (.docx, .md, or .txt)</label>
              <input
                ref={checkFileInputRef}
                id={checkFileInputId}
                type="file"
                accept=".docx,.md,.markdown,.txt"
                disabled={busy || disabledForMutations}
                onChange={(event) => void handleCheckFileChange(event)}
              />
              {checkUploadReading && <p className="hint">Reading selected draft file…</p>}
              {checkUploadFilename && !checkUploadReading && (
                <p className="hint">Selected: {checkUploadFilename}</p>
              )}
            </div>
          )}

          {draftMode === 'downloads' && latestDownloadCandidate && (
            <p className="hint">
              Will check <strong>{text(latestDownloadCandidate.filename)}</strong> from your local
              Downloads folder.
            </p>
          )}

          {draftMode === 'text' && (
            <div className="finish-field-stack">
              <div className="finish-field">
                <label htmlFor={checkPasteFmtId}>Pasted draft format</label>
                <select
                  id={checkPasteFmtId}
                  value={checkPasteFormat}
                  disabled={busy || disabledForMutations}
                  onChange={(event) =>
                    setCheckPasteFormat(event.target.value === 'txt' ? 'txt' : 'md')
                  }
                >
                  <option value="md">Markdown (.md)</option>
                  <option value="txt">Plain text (.txt)</option>
                </select>
              </div>
              <div className="finish-field">
                <label htmlFor={checkPasteTextId}>Paste draft text</label>
                <textarea
                  id={checkPasteTextId}
                  rows={5}
                  value={checkPasteText}
                  disabled={busy || disabledForMutations}
                  onChange={(event) => setCheckPasteText(event.target.value)}
                />
              </div>
            </div>
          )}

          <div className="finish-action-row">
            <button
              type="submit"
              className="button"
              disabled={busy || checkUploadReading || disabledForMutations}
            >
              {busyAction === 'check' ? 'Running check…' : 'Run ready-to-submit check'}
            </button>
          </div>
        </form>

        {openReportFindings.length > 0 && (
          <div className="finish-subpanel">
            <h3>Open items from this check ({openReportFindings.length})</h3>
            <ul className="finish-findings-list">
              {openReportFindings.slice(0, 8).map((item, idx) => (
                <li key={text(item.finding_id, String(idx))}>
                  <strong>{text(item.title, 'Attention needed')}:</strong>{' '}
                  {text(item.summary, 'Review this item on the full quotation check page.')}
                </li>
              ))}
            </ul>
          </div>
        )}
      </section>

      {/* STEP 2: AI DISCLOSURE */}
      <section
        id="step-disclosure"
        className="finish-step-card"
        aria-labelledby="step-disclosure-heading"
        data-step-id="disclosure"
        data-step-status={step2.status}
      >
        <div className="finish-step-header">
          <h2 id="step-disclosure-heading" tabIndex={-1}>
            Step 2: {step2.title}
          </h2>
          <div className="finish-step-header-meta">
            <span className={statusClassName(step2.status)}>Status: {step2.status_label}</span>
            {!state.archived && (
              <button
                type="button"
                className="button secondary finish-step-toggle"
                disabled={busy || state.state_unavailable}
                onClick={() => void handleToggleSkip(step2)}
              >
                {step2.skipped ? 'Resume step' : 'Skip for now'}
              </button>
            )}
          </div>
        </div>
        <p className="finish-step-reason">{step2.status_reason}</p>
        <p className="hint">
          Built locally from recorded facts in this project — no AI call is made. Your own work
          comes first, followed by recorded AI assistance and the limits of what this record covers.
          Edit it into your own words before saving.
        </p>

        {disclosureUnavailable && (
          <div
            className="finish-notice finish-notice-error"
            data-testid="finish-disclosure-unavailable"
          >
            Work-record verification failed or is unavailable, so an AI disclosure draft cannot be
            generated from verified record facts. Inspect the project work record first.
          </div>
        )}

        {state.disclosure.template_changed_since_save && !disclosureUnavailable && (
          <div className="finish-notice finish-notice-warning">
            New project activity happened after you saved your AI disclosure. Review your wording or
            choose <strong>Reset to local template</strong> to pull in the latest recorded facts.
          </div>
        )}

        <form className="finish-form" onSubmit={(event) => void handleSaveDisclosure(event)}>
          <div className="finish-field">
            <label htmlFor={disclosureTextareaId}>AI disclosure wording (editable)</label>
            <textarea
              ref={disclosureTextareaRef}
              id={disclosureTextareaId}
              className="finish-disclosure-textarea"
              rows={9}
              value={disclosureUnavailable ? '' : disclosureDraft}
              disabled={busy}
              readOnly={disabledForMutations || disclosureUnavailable}
              onChange={(event) => handleDisclosureChange(event.target.value)}
            />
          </div>

          <div className="finish-checkbox-row">
            <input
              id={assistiveCheckboxId}
              type="checkbox"
              checked={includeAssistiveTech}
              disabled={busy || disabledForMutations || disclosureUnavailable}
              onChange={(event) => handleAssistiveToggle(event.target.checked)}
            />
            <label htmlFor={assistiveCheckboxId}>
              Include optional assistive-technology line (“{ASSISTIVE_TECH_SENTENCE}”)
            </label>
          </div>

          <div className="finish-action-row">
            <button
              type="submit"
              className="button"
              disabled={busy || disabledForMutations || disclosureUnavailable}
            >
              {busyAction === 'disclosure' ? 'Saving wording…' : 'Save final wording'}
            </button>
            <button
              type="button"
              className="button secondary"
              disabled={disclosureUnavailable}
              onClick={handleSelectDisclosure}
            >
              Select disclosure text
            </button>
            <button
              type="button"
              className="button secondary"
              aria-pressed={isReadingDisclosure}
              disabled={disclosureUnavailable}
              onClick={handleReadDisclosureAloud}
            >
              {isReadingDisclosure ? 'Stop reading aloud' : 'Read disclosure aloud'}
            </button>
            <button
              type="button"
              className="button secondary"
              disabled={disclosureUnavailable}
              onClick={() => void handleCopyDisclosure()}
            >
              Copy disclosure
            </button>
            <button
              type="button"
              className="button secondary"
              disabled={busy || disabledForMutations || disclosureUnavailable}
              onClick={handleResetDisclosureTemplate}
            >
              Reset to local template
            </button>
          </div>
        </form>

        {state.disclosure.saved && (
          <p className="hint">
            Final wording saved
            {state.disclosure.saved_at ? ` at ${state.disclosure.saved_at}` : ''}
            {state.disclosure.customized ? ' (author-edited).' : ' (from local template).'}
          </p>
        )}

        <details className="finish-facts-details">
          <summary>Recorded facts used to build this local template</summary>
          <ul>
            <li>
              Recorded AI activities:{' '}
              {tplActivities.length > 0 ? tplActivities.join(', ') : 'none recorded'}
            </li>
            <li>
              Recorded assistant chats: <strong>{number(tplFacts.assistant_chat_count)}</strong> (
              {number(tplFacts.assistant_chat_turn_count)}{' '}
              {number(tplFacts.assistant_chat_turn_count) === 1 ? 'turn' : 'turns'})
            </li>
            <li>
              Proofreading decisions: accepted{' '}
              <strong>{number(object(tplFacts.proofreading).accepted)}</strong>, rewritten{' '}
              <strong>{number(object(tplFacts.proofreading).rewritten)}</strong>, rejected{' '}
              <strong>{number(object(tplFacts.proofreading).rejected)}</strong>, undecided{' '}
              <strong>{number(object(tplFacts.proofreading).undecided)}</strong>
            </li>
            <li>Record limits: {text(state.disclosure.template.limits_statement)}</li>
          </ul>
        </details>
      </section>

      {/* STEP 3: PROTECT YOUR RECORD'S TIMING (OPTIONAL) */}
      <section
        ref={stampSectionRef}
        id="step-stamp"
        className="finish-step-card"
        aria-labelledby="step-stamp-heading"
        data-step-id="stamp"
        data-step-status={step3.status}
      >
        <div className="finish-step-header">
          <h2 id="step-stamp-heading" tabIndex={-1}>
            Step 3: {step3.title}
          </h2>
          <div className="finish-step-header-meta">
            <span className={statusClassName(step3.status)}>Status: {step3.status_label}</span>
            {!state.archived && (
              <button
                type="button"
                className="button secondary finish-step-toggle"
                disabled={busy || state.state_unavailable}
                onClick={() => void handleToggleSkip(step3)}
              >
                {step3.skipped ? 'Use timing step' : 'Skip timing step'}
              </button>
            )}
          </div>
        </div>
        <p className="finish-step-reason">{step3.status_reason}</p>
        <p className="finish-stamp-explanation">{state.stamp.explanation}</p>

        <form className="finish-form" onSubmit={(event) => void handleCreateStamp(event)}>
          <div className="finish-field">
            <label htmlFor={stampNoteId}>Optional short note for this Record stamp</label>
            <input
              id={stampNoteId}
              type="text"
              maxLength={300}
              value={stampNote}
              disabled={busy || !state.stamp.can_stamp || state.state_unavailable}
              onChange={(event) => setStampNote(event.target.value)}
            />
          </div>
          <div className="finish-action-row">
            <button
              type="submit"
              className="button"
              disabled={busy || !state.stamp.can_stamp || state.state_unavailable}
            >
              {busyAction === 'stamp'
                ? 'Creating Record stamp…'
                : latestStamp
                  ? 'Create fresh Record stamp'
                  : 'Create Record stamp'}
            </button>
          </div>
          {!state.stamp.can_stamp && !state.archived && (
            <p className="hint">
              {!state.work_record_enabled
                ? 'Turn on this project’s work record on the project page before creating a Record stamp.'
                : state.work_record_entry_count === 0
                  ? 'Record at least one project step (such as saving your AI disclosure in Step 2) before creating a Record stamp.'
                  : 'Resolve the work-record issue above before creating a Record stamp.'}
            </p>
          )}
        </form>

        {latestStamp && (
          <div className="finish-subpanel" data-testid="finish-stamp-result">
            <h3>Your Record stamp</h3>
            {latestStamp.newer_work_since_stamp && (
              <div className="finish-notice finish-notice-warning">
                New work was recorded after this Record stamp. Create a fresh Record stamp before
                exporting if you want that work included.
              </div>
            )}
            <p>
              <strong>Summary:</strong> {latestStamp.spoken_summary}
            </p>
            <div className="finish-field">
              <label htmlFor={stampLineInputId}>
                Single line to paste at the end of your AI disclosure
              </label>
              <input
                ref={stampLineInputRef}
                id={stampLineInputId}
                type="text"
                readOnly
                value={latestStamp.copy_line}
                className="finish-copy-input"
              />
            </div>
            <div className="finish-action-row">
              <button type="button" className="button" onClick={() => void handleCopyStampLine()}>
                Copy line for your disclosure
              </button>
              <a
                className="button secondary"
                href={latestStamp.mailto_href}
                onClick={handleEmailStampClick}
              >
                Email it to yourself
              </a>
            </div>
            {(stampCopiedLocal || latestStamp.copied_at) && (
              <p className="hint">
                Line copied. Paste it at the end of your AI disclosure in Google Docs, then export
                your final file and move to Step 4.
              </p>
            )}
            <details className="technical-details">
              <summary>Technical verification details</summary>
              <dl className="finish-tech-dl">
                <dt>Record stamp code</dt>
                <dd>
                  <code>{latestStamp.fingerprint}</code>
                </dd>
                <dt>Covered sequence</dt>
                <dd>{latestStamp.fingerprinted_seq}</dd>
                <dt>Entry ID</dt>
                <dd>
                  <code>{latestStamp.entry_id}</code>
                </dd>
              </dl>
            </details>
          </div>
        )}
      </section>

      {/* STEP 4: SEAL THE FILE YOU'RE TURNING IN */}
      <section
        id="step-seal"
        className="finish-step-card"
        aria-labelledby="step-seal-heading"
        data-step-id="seal"
        data-step-status={step4.status}
      >
        <div className="finish-step-header">
          <h2 id="step-seal-heading" tabIndex={-1}>
            Step 4: {step4.title}
          </h2>
          <div className="finish-step-header-meta">
            <span className={statusClassName(step4.status)}>Status: {step4.status_label}</span>
            {!state.archived && (
              <button
                type="button"
                className="button secondary finish-step-toggle"
                disabled={busy || state.state_unavailable}
                onClick={() => void handleToggleSkip(step4)}
              >
                {step4.skipped ? 'Resume step' : 'Skip for now'}
              </button>
            )}
          </div>
        </div>
        <p className="finish-step-reason">{step4.status_reason}</p>

        <div className="finish-exact-file-callout" data-testid="finish-exact-file-notice">
          <p>
            <strong>{state.seal.upload_exact_notice}</strong>
          </p>
          <p className="hint">
            Follow the order: stamp first (if using Step 3), paste your AI disclosure and work
            record reference into your document, export the final .docx or .pdf, then seal that
            exact file here.
          </p>
        </div>

        {state.seal.reseal_recommended && (
          <div className="finish-notice finish-notice-warning" data-testid="finish-reseal-warning">
            <strong>Reseal recommended:</strong> {state.seal.reseal_reasons.join(' ')} Export your
            updated file and seal it again below.
          </div>
        )}

        {disclosureDirty && (
          <div className="finish-notice finish-notice-warning">
            You have unsaved AI disclosure edits in Step 2. Save your final wording in Step 2 first
            if you want those edits recorded with this seal.
          </div>
        )}

        <form className="finish-form" onSubmit={(event) => void handleSealSubmit(event)}>
          <div className="finish-field">
            <label htmlFor={sealFileInputId}>Exact exported file to turn in (.docx or .pdf)</label>
            <input
              ref={sealFileInputRef}
              id={sealFileInputId}
              type="file"
              accept=".docx,.pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document,application/pdf"
              disabled={busy || sealNoFile || !state.seal.can_seal || state.state_unavailable}
              onChange={(event) => void handleSealFileChange(event)}
            />
            {sealFileReading && <p className="hint">Reading selected submission file…</p>}
            {sealUploadFilename && !sealFileReading && (
              <p className="hint">Ready to seal: {sealUploadFilename}</p>
            )}
          </div>

          <div className="finish-field">
            <label htmlFor={sealPathInputId}>
              Or enter a local .docx or .pdf path (for files larger than{' '}
              {formatByteSize(state.upload_limits.submission_bytes)})
            </label>
            <input
              id={sealPathInputId}
              type="text"
              value={sealSourcePath}
              disabled={busy || sealNoFile || !state.seal.can_seal || state.state_unavailable}
              onChange={(event) => {
                setSealSourcePath(event.target.value);
                if (event.target.value.trim()) {
                  sealFileReadIdRef.current += 1;
                  setSealFileReading(false);
                  setSealUploadBase64('');
                  setSealUploadFilename('');
                  if (sealFileInputRef.current) sealFileInputRef.current.value = '';
                }
              }}
            />
          </div>

          <div className="finish-checkbox-row">
            <input
              id={sealNoFileId}
              type="checkbox"
              checked={sealNoFile}
              disabled={busy || !state.seal.can_seal || state.state_unavailable}
              onChange={(event) => {
                const checked = event.target.checked;
                setSealNoFile(checked);
                if (checked) {
                  sealFileReadIdRef.current += 1;
                  setSealFileReading(false);
                  setSealUploadBase64('');
                  setSealUploadFilename('');
                  setSealSourcePath('');
                  if (sealFileInputRef.current) sealFileInputRef.current.value = '';
                }
              }}
            />
            <label htmlFor={sealNoFileId}>
              Seal the work record without attaching a file (for oral or unexported work)
            </label>
          </div>

          <div className="finish-field">
            <label htmlFor={sealNoteId}>Optional short note for this seal</label>
            <input
              id={sealNoteId}
              type="text"
              maxLength={500}
              value={sealNote}
              disabled={busy || !state.seal.can_seal || state.state_unavailable}
              onChange={(event) => setSealNote(event.target.value)}
            />
          </div>

          <div className="finish-action-row">
            <button
              type="submit"
              className="button"
              disabled={busy || sealFileReading || !state.seal.can_seal || state.state_unavailable}
            >
              {busyAction === 'seal'
                ? 'Sealing submission…'
                : latestSubmission
                  ? 'Reseal updated file'
                  : 'Seal this file'}
            </button>
          </div>
          {!state.seal.can_seal && !state.archived && (
            <p className="hint">
              {!state.work_record_enabled
                ? 'Turn on this project’s work record on the project page before sealing a submission.'
                : 'Resolve the work-record issue above before sealing.'}
            </p>
          )}
        </form>

        {latestSubmission && (
          <div className="finish-subpanel" data-testid="finish-seal-result">
            <h3>Latest sealed submission</h3>
            <ul>
              <li>
                Sealed file:{' '}
                <strong>
                  {latestSubmission.has_submitted_file === true
                    ? text(latestSubmission.raw_filename, 'Attached file')
                    : 'No file attached'}
                </strong>
              </li>
              <li>
                Sealed at: <strong>{text(latestSubmission.timestamp, 'Recorded')}</strong>
              </li>
              <li>
                Seals recorded on this project: <strong>{state.seal.submission_count}</strong>{' '}
                (earlier seals stay in the project timeline when you reseal)
              </li>
            </ul>
            <details className="technical-details">
              <summary>Technical verification details</summary>
              <dl className="finish-tech-dl">
                <dt>Submission ID</dt>
                <dd>
                  <code>{text(latestSubmission.submission_id)}</code>
                </dd>
                {text(latestSubmission.file_sha256) && (
                  <>
                    <dt>File SHA-256</dt>
                    <dd>
                      <code>{text(latestSubmission.file_sha256)}</code>
                    </dd>
                  </>
                )}
              </dl>
            </details>
          </div>
        )}
      </section>

      {/* STEP 5: SAVE THE RECORD PACKET */}
      <section
        id="step-packet"
        className="finish-step-card"
        aria-labelledby="step-packet-heading"
        data-step-id="packet"
        data-step-status={step5.status}
      >
        <div className="finish-step-header">
          <h2 id="step-packet-heading" tabIndex={-1}>
            Step 5: {step5.title}
          </h2>
          <div className="finish-step-header-meta">
            <span className={statusClassName(step5.status)}>Status: {step5.status_label}</span>
            {!state.archived && (
              <button
                type="button"
                className="button secondary finish-step-toggle"
                disabled={busy || state.state_unavailable}
                onClick={() => void handleToggleSkip(step5)}
              >
                {step5.skipped ? 'Resume step' : 'Skip for now'}
              </button>
            )}
          </div>
        </div>
        <p className="finish-step-reason">{step5.status_reason}</p>

        <div className="finish-subpanel">
          <h3>What your Record packet includes</h3>
          <ul>
            <li>
              A readable HTML and Markdown report of your recorded project timeline and final AI
              disclosure
            </li>
            <li>
              A plain-language <strong>How to check</strong> page (<code>how-to-check.html</code>)
              explaining the work record reference and what an instructor can verify
            </li>
            <li>Your sealed submission file and attached evidence, with zero embedded scripts</li>
          </ul>
        </div>

        {state.packet.outdated && (
          <div className="finish-notice finish-notice-warning">
            Your work record or sealed file changed since you last saved the Record packet. Save an
            updated packet so it matches your final submission.
          </div>
        )}

        {state.packet.export_scopes.length > 0 && (
          <div className="finish-field">
            <label htmlFor={packetScopeId}>Redaction scope for this Record packet</label>
            <select
              id={packetScopeId}
              value={effectiveScope}
              disabled={busy}
              onChange={(event) => setExportScope(event.target.value)}
            >
              <option value="all">All exports (global redactions only)</option>
              {state.packet.export_scopes.map((scopeName) => (
                <option key={scopeName} value={scopeName}>
                  {scopeName}
                </option>
              ))}
            </select>
          </div>
        )}

        <div className="finish-action-row">
          <button
            type="button"
            className="button"
            disabled={busy || !state.work_record_valid || state.state_unavailable}
            onClick={() => void handleSavePacket()}
          >
            {busyAction === 'packet' ? 'Saving Record packet…' : 'Save Record packet (.zip)'}
          </button>
          <a
            className="button secondary"
            href={state.packet.verifier_download_url}
            download="work-record-verifier.html"
          >
            Download no-install checker
          </a>
        </div>
        <p className="hint">
          Open <code>work-record-verifier.html</code> in any browser to check a saved Record packet
          offline without installing anything. It downloads separately so your Record packet stays
          script-free.
        </p>

        {state.packet.last_exported_at && (
          <p className="hint">
            Last saved at {state.packet.last_exported_at} (scope: {state.packet.last_export_scope}
            ).
          </p>
        )}
      </section>
    </div>
  );
}

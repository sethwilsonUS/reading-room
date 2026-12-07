import { useEffect, useId, useRef, useState, type ChangeEvent, type FormEvent } from 'react';
import { type Fields, type JsonObject, type UiPage } from '../api';
import { encodeBase64, number, object, records, strings, text } from './AdminShared';

const MAX_BROWSER_SUBMISSION_BYTES = 20 * 1024 * 1024;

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

function isPlainRecord(value: unknown): value is JsonObject {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

function defaultDisclosureFromState(
  initialReport: JsonObject | null | undefined,
  entries: JsonObject[],
  latestSubmission: JsonObject | null,
): string {
  if (isPlainRecord(initialReport)) {
    const draft = text(object(initialReport.disclosure_draft).text);
    if (draft) return draft;
  }
  for (let i = entries.length - 1; i >= 0; i -= 1) {
    const entry = entries[i];
    if (text(entry.entry_type) === 'pre_submission_check') {
      const draft = text(object(entry.details).disclosure_draft);
      if (draft) return draft;
    }
  }
  if (latestSubmission) {
    const existing = text(latestSubmission.disclosure_text);
    if (existing) return existing;
  }
  return '';
}

export function SubmissionSealSection({
  project,
  workRecord,
  initialReport = null,
  producedFingerprint = null,
  busy,
  runAction,
  runDownload,
  announceStatus,
  announceError,
}: {
  project: JsonObject;
  workRecord: JsonObject;
  initialReport?: JsonObject | null;
  producedFingerprint?: JsonObject | null;
  busy: boolean;
  runAction: RunAction;
  runDownload: RunDownload;
  announceStatus?: (message: string) => void;
  announceError?: (message: string) => void;
}) {
  const projectId = text(project.id);
  const encodedId = encodeURIComponent(projectId);
  const archived = project.archived === true;
  const enabled =
    typeof workRecord.enabled === 'boolean'
      ? workRecord.enabled
      : project.work_record_enabled === true;

  const verification = object(workRecord.verification);
  const verStatus = text(verification.status, 'empty');
  const verificationUnavailable = verStatus === 'unavailable';
  const tampered = !verificationUnavailable && verification.valid === false;

  const entries = records(workRecord.entries);
  const latestSubmissionRaw = isPlainRecord(workRecord.latest_submission)
    ? workRecord.latest_submission
    : null;
  const exportScopes = strings(workRecord.export_scopes);

  const [noFile, setNoFile] = useState(false);
  const [sourcePath, setSourcePath] = useState('');
  const [uploadedFilename, setUploadedFilename] = useState('');
  const [uploadedBase64, setUploadedBase64] = useState('');
  const [disclosureText, setDisclosureText] = useState(() =>
    defaultDisclosureFromState(initialReport, entries, latestSubmissionRaw),
  );
  const [disclosureEdited, setDisclosureEdited] = useState(false);
  const [note, setNote] = useState('');
  const [exportScope, setExportScope] = useState('all');

  const [fileReading, setFileReading] = useState(false);
  const [fileErrorPending, setFileErrorPending] = useState(false);
  const [sealingPending, setSealingPending] = useState(false);
  const [copyingFingerprint, setCopyingFingerprint] = useState(false);
  const [localError, setLocalError] = useState('');
  const [copyLiveMessage, setCopyLiveMessage] = useState('');
  const [bundleLiveMessage, setBundleLiveMessage] = useState('');

  const mountedRef = useRef(false);
  const fileReadIdRef = useRef(0);
  const copyReqIdRef = useRef(0);
  const copyFrameRef = useRef<number | null>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const sealResultHeadingRef = useRef<HTMLHeadingElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const fpInputRef = useRef<HTMLInputElement>(null);
  const copyFpBtnRef = useRef<HTMLButtonElement>(null);

  const fileInputId = useId();
  const pathInputId = useId();
  const noFileId = useId();
  const disclosureId = useId();
  const noteId = useId();
  const scopeSelectId = useId();
  const fpInputId = useId();
  const fpDescId = useId();

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      fileReadIdRef.current += 1;
      copyReqIdRef.current += 1;
      if (copyFrameRef.current !== null) cancelAnimationFrame(copyFrameRef.current);
    };
  }, []);

  useEffect(() => {
    if (!disclosureEdited) {
      const nextDefault = defaultDisclosureFromState(initialReport, entries, latestSubmissionRaw);
      if (nextDefault) setDisclosureText(nextDefault);
    }
  }, [disclosureEdited, initialReport, entries, latestSubmissionRaw]);

  const effectiveExportScope =
    exportScope === 'all' || exportScopes.includes(exportScope) ? exportScope : 'all';

  const latestPostSeal =
    latestSubmissionRaw && isPlainRecord(latestSubmissionRaw.post_seal_fingerprint)
      ? latestSubmissionRaw.post_seal_fingerprint
      : null;
  const producedFpEntry =
    producedFingerprint && isPlainRecord(producedFingerprint)
      ? object(producedFingerprint.entry)
      : {};
  const producedFpDetails = object(producedFpEntry.details);
  const producedFpSubmissionId =
    text(producedFingerprint?.submission_id) || text(producedFpDetails.submission_id);
  const producedMatchesPostSeal =
    Boolean(producedFingerprint && isPlainRecord(producedFingerprint)) &&
    Boolean(producedFpSubmissionId) &&
    (!latestSubmissionRaw ||
      !text(latestSubmissionRaw.submission_id) ||
      text(latestSubmissionRaw.submission_id) === producedFpSubmissionId);
  const producedFpLine = producedMatchesPostSeal ? text(producedFingerprint?.fingerprint) : '';
  const postSealFpLine = text(latestPostSeal?.fingerprint) || producedFpLine;
  const postSealSpoken =
    text(latestPostSeal?.spoken_summary) ||
    (producedMatchesPostSeal ? text(producedFingerprint?.spoken_summary) : '');
  const postSealUtc =
    text(latestPostSeal?.captured_at) ||
    (producedMatchesPostSeal ? text(producedFingerprint?.utc_time) : '');

  async function handleFileChange(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0];
    const readId = ++fileReadIdRef.current;
    setUploadedBase64('');
    setUploadedFilename('');
    setFileReading(false);
    setFileErrorPending(false);
    setLocalError('');
    if (!file) {
      return;
    }
    const lower = file.name.toLowerCase();
    if (!lower.endsWith('.docx') && !lower.endsWith('.pdf')) {
      const msg = 'Submitted work attachment must be a .docx or .pdf file.';
      setFileErrorPending(true);
      setLocalError(msg);
      announceError?.(msg);
      event.target.value = '';
      return;
    }
    if (file.size === 0) {
      const msg = 'The selected submitted file is empty.';
      setFileErrorPending(true);
      setLocalError(msg);
      announceError?.(msg);
      event.target.value = '';
      return;
    }
    if (file.size > MAX_BROWSER_SUBMISSION_BYTES) {
      const msg = `Browser upload limit is ${(MAX_BROWSER_SUBMISSION_BYTES / (1024 * 1024)).toFixed(0)} MiB. Enter a local file path instead for larger files.`;
      setFileErrorPending(true);
      setLocalError(msg);
      announceError?.(msg);
      event.target.value = '';
      return;
    }
    setFileReading(true);
    try {
      const buf = await file.arrayBuffer();
      if (!mountedRef.current || fileReadIdRef.current !== readId) return;
      setUploadedBase64(encodeBase64(new Uint8Array(buf)));
      setUploadedFilename(file.name);
      setFileErrorPending(false);
      setNoFile(false);
      setSourcePath('');
    } catch {
      if (!mountedRef.current || fileReadIdRef.current !== readId) return;
      const msg = 'Could not read the selected submission file.';
      setUploadedBase64('');
      setUploadedFilename('');
      setFileErrorPending(true);
      setLocalError(msg);
      announceError?.(msg);
      event.target.value = '';
    } finally {
      if (mountedRef.current && fileReadIdRef.current === readId) {
        setFileReading(false);
      }
    }
  }

  function announceCopyFeedback(message: string) {
    if (copyFrameRef.current !== null) {
      cancelAnimationFrame(copyFrameRef.current);
      copyFrameRef.current = null;
    }
    setCopyLiveMessage('');
    announceStatus?.(message);
    if (!message) return;
    copyFrameRef.current = requestAnimationFrame(() => {
      copyFrameRef.current = null;
      if (mountedRef.current) setCopyLiveMessage(message);
    });
  }

  async function handleCopyPostSealFingerprint() {
    if (!postSealFpLine || copyingFingerprint) return;
    const reqId = ++copyReqIdRef.current;
    setCopyingFingerprint(true);
    try {
      if (!navigator.clipboard?.writeText) {
        throw new Error('Clipboard write API unavailable');
      }
      await navigator.clipboard.writeText(postSealFpLine);
      if (!mountedRef.current || copyReqIdRef.current !== reqId) return;
      announceCopyFeedback('Post-seal work record reference (Record stamp) copied.');
    } catch {
      if (!mountedRef.current || copyReqIdRef.current !== reqId) return;
      const active = document.activeElement;
      if (
        (!active || active === document.body || active === copyFpBtnRef.current) &&
        fpInputRef.current
      ) {
        fpInputRef.current.focus();
        fpInputRef.current.select();
      } else {
        fpInputRef.current?.select();
      }
      announceCopyFeedback(
        'Post-seal work record reference (Record stamp) selected. Press Command+C or Control+C to copy it.',
      );
    } finally {
      if (mountedRef.current && copyReqIdRef.current === reqId) {
        setCopyingFingerprint(false);
      }
    }
  }

  function handleSealSubmit(event: FormEvent) {
    event.preventDefault();
    if (busy || sealingPending || fileReading || archived || !enabled || tampered) return;
    if (!noFile && !sourcePath.trim() && fileErrorPending && !uploadedBase64) {
      const msg =
        localError ||
        'Select a valid .docx or .pdf file, enter a local file path, or check Submitted without an attached file.';
      setLocalError(msg);
      announceError?.(msg);
      return;
    }
    if (!disclosureText.trim()) {
      const msg = 'Enter your finalized AI disclosure statement before sealing the submission.';
      setLocalError(msg);
      announceError?.(msg);
      return;
    }
    if (!noFile && uploadedBase64 && sourcePath.trim()) {
      const msg = 'Choose either an uploaded file or a local file path, not both.';
      setLocalError(msg);
      announceError?.(msg);
      return;
    }
    setLocalError('');
    setSealingPending(true);
    const fields: Fields = {
      disclosure_text: disclosureText,
      note,
      no_file: noFile ? '1' : '0',
    };
    if (!noFile) {
      if (uploadedBase64) {
        fields.submitted_base64 = uploadedBase64;
        fields.submitted_filename = uploadedFilename;
      } else if (sourcePath.trim()) {
        fields.source_path = sourcePath.trim();
      }
    }
    void runAction(`/projects/${encodedId}/work-record/seal-submission`, fields, {
      onSuccess: () => {
        if (!mountedRef.current) return;
        setNote('');
        setSourcePath('');
        setUploadedBase64('');
        setUploadedFilename('');
        setFileErrorPending(false);
        if (fileInputRef.current) fileInputRef.current.value = '';
      },
      focusFallback: () => sealResultHeadingRef.current ?? headingRef.current,
    }).finally(() => {
      if (mountedRef.current) setSealingPending(false);
    });
  }

  async function handleBundleDownload() {
    if (busy || verificationUnavailable) return;
    setBundleLiveMessage('');
    const scopeSuffix = effectiveExportScope === 'all' ? '' : ` (scope: ${effectiveExportScope})`;
    const ok = await runDownload(
      `/projects/${encodedId}/work-record/export-bundle`,
      { export_scope: effectiveExportScope },
      `Exported self-contained Record packet (.zip)${scopeSuffix}.`,
    );
    if (mountedRef.current && ok) {
      setBundleLiveMessage(`Downloaded Record packet (.zip)${scopeSuffix}.`);
    }
  }

  const submitted = project.submitted === true || latestSubmissionRaw !== null;
  const subMode = text(latestSubmissionRaw?.submission_mode);
  const hasFile = latestSubmissionRaw?.has_submitted_file === true || subMode === 'file_attached';
  const sealedFilename = text(latestSubmissionRaw?.raw_filename);
  const sealedSha = text(latestSubmissionRaw?.file_sha256);
  const sealedBytes = number(latestSubmissionRaw?.byte_size);
  const sealedId = text(latestSubmissionRaw?.submission_id);
  const sealedAt = text(latestSubmissionRaw?.timestamp);
  const sealedPreSeq = number(latestSubmissionRaw?.sealed_head_seq);
  const sealedPreHash = text(latestSubmissionRaw?.sealed_head_hash);
  const sealedDisclosure = text(latestSubmissionRaw?.disclosure_text);
  const sealedIntegrityErr = text(latestSubmissionRaw?.integrity_error);

  return (
    <section
      className="projects-section submission-seal-section"
      aria-labelledby="submission-seal-heading"
    >
      <div className="project-card-header">
        <h2 ref={headingRef} id="submission-seal-heading" tabIndex={-1}>
          Mark submitted, seal record, and export Record packet
        </h2>
        {submitted && <span className="status-badge">Submitted</span>}
      </div>
      <p className="hint">
        100% local and offline. Marking this project submitted archives a byte-identical copy of
        your optional <code>.docx</code> or <code>.pdf</code>, appends a tamper-evident{' '}
        <strong>Submission seal</strong> with your finalized AI disclosure statement, and creates a
        paste-ready <strong>Record stamp</strong> (work record reference) for a separately
        timestamped submission comment or email.
      </p>

      {localError && (
        <div className="notice review-error" role="alert">
          {localError}
        </div>
      )}

      {latestSubmissionRaw && (
        <div
          className="submission-seal-card"
          role="region"
          aria-labelledby="submission-seal-result-heading"
        >
          <div className="project-card-header">
            <h3 ref={sealResultHeadingRef} id="submission-seal-result-heading" tabIndex={-1}>
              Latest sealed submission
            </h3>
            <span className="status-badge">
              {sealedIntegrityErr ? 'Integrity warning' : 'Sealed locally'}
            </span>
          </div>
          {sealedIntegrityErr && (
            <div className="notice review-error" role="alert">
              {sealedIntegrityErr}
            </div>
          )}
          <dl className="work-record-entry-meta">
            {sealedAt && (
              <div>
                <dt>Sealed (UTC)</dt>
                <dd>
                  <time dateTime={sealedAt}>{sealedAt}</time>
                </dd>
              </div>
            )}
            <div>
              <dt>Pre-seal record position</dt>
              <dd>Sequence #{sealedPreSeq}</dd>
            </div>
            <div>
              <dt>Submitted work attachment</dt>
              <dd>
                {hasFile ? (
                  <>
                    <strong>{sealedFilename}</strong> ({sealedBytes.toLocaleString()} bytes)
                  </>
                ) : (
                  <span>Submitted without an attached file</span>
                )}
              </dd>
            </div>
            <div>
              <dt>Finalized AI disclosure statement</dt>
              <dd className="policy-text">{sealedDisclosure}</dd>
            </div>
          </dl>
          {(sealedId || sealedPreHash || (hasFile && sealedSha)) && (
            <details className="technical-details">
              <summary>Technical details</summary>
              <dl className="work-record-entry-meta">
                {sealedId && (
                  <div>
                    <dt>Submission seal ID</dt>
                    <dd>
                      <code>{sealedId}</code>
                    </dd>
                  </div>
                )}
                {sealedPreHash && (
                  <div>
                    <dt>Pre-seal head SHA-256</dt>
                    <dd>
                      <code className="work-record-hash">{sealedPreHash}</code>
                    </dd>
                  </div>
                )}
                {hasFile && sealedSha && (
                  <div>
                    <dt>Submitted file SHA-256</dt>
                    <dd>
                      <code className="work-record-hash">{sealedSha}</code>
                    </dd>
                  </div>
                )}
              </dl>
            </details>
          )}
        </div>
      )}

      {postSealFpLine && (
        <div
          className="submission-seal-fingerprint-box"
          role="region"
          aria-labelledby="submission-seal-fp-heading"
        >
          <h3 id="submission-seal-fp-heading">Post-seal Record stamp (work record reference)</h3>
          <p className="hint">
            Meant for a separately timestamped submission comment or email: paste this single-line{' '}
            <strong>work record reference</strong> (<strong>Record stamp</strong>) to establish when
            your sealed work record existed without revealing private project or source details. Do
            not edit a sealed paper after sealing to paste this in; if you want a work record
            reference inside the paper itself, create a pre-seal Record stamp first.
          </p>
          <label htmlFor={fpInputId}>Post-seal work record reference (Record stamp)</label>
          <div className="work-record-unlink-row">
            <input
              ref={fpInputRef}
              id={fpInputId}
              type="text"
              className="work-record-hash"
              readOnly
              value={postSealFpLine}
              aria-describedby={fpDescId}
            />
            <button
              ref={copyFpBtnRef}
              type="button"
              className="secondary"
              aria-disabled={copyingFingerprint}
              onClick={() => void handleCopyPostSealFingerprint()}
            >
              {copyingFingerprint ? 'Copying…' : 'Copy work record reference'}
            </button>
          </div>
          <p id={fpDescId} className="hint">
            <strong>Spoken summary:</strong> {postSealSpoken}
            {postSealUtc ? (
              <>
                {' '}
                (UTC: <time dateTime={postSealUtc}>{postSealUtc}</time>)
              </>
            ) : null}
          </p>
          {copyLiveMessage && <p className="hint">{copyLiveMessage}</p>}
        </div>
      )}

      {!announceStatus && (
        <div className="visually-hidden" role="status" aria-live="polite" aria-atomic="true">
          {copyLiveMessage || bundleLiveMessage}
        </div>
      )}

      {archived ? (
        <p className="hint">
          Restore this archived project before recording a new Submission seal. You can still export
          its Record packet below.
        </p>
      ) : !enabled ? (
        <p className="hint">
          Enable the Project work record below before marking this project submitted and sealing it.
        </p>
      ) : tampered ? (
        <p className="hint">
          Submission sealing is unavailable while work-record verification is failing.
        </p>
      ) : (
        <form className="editor-form submission-seal-form" onSubmit={handleSealSubmit}>
          <h3>Seal a submission</h3>
          <div className="submission-seal-nofile">
            <input
              id={noFileId}
              type="checkbox"
              checked={noFile}
              onChange={(event) => {
                const checked = event.target.checked;
                setNoFile(checked);
                fileReadIdRef.current += 1;
                setFileReading(false);
                setFileErrorPending(false);
                if (checked) {
                  setUploadedBase64('');
                  setUploadedFilename('');
                  setSourcePath('');
                  setLocalError('');
                  if (fileInputRef.current) fileInputRef.current.value = '';
                }
              }}
            />
            <label htmlFor={noFileId}>
              Submitted without an attached file (record seal &amp; disclosure only)
            </label>
          </div>

          {!noFile && (
            <div className="form-grid">
              <div>
                <label htmlFor={fileInputId}>
                  Attach final submitted file{' '}
                  <span className="optional">(.docx or .pdf, optional)</span>
                </label>
                <input
                  ref={fileInputRef}
                  id={fileInputId}
                  type="file"
                  accept=".docx,.pdf,application/pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                  onChange={(event) => void handleFileChange(event)}
                />
                {uploadedFilename && (
                  <p className="hint">
                    Selected upload: <strong>{uploadedFilename}</strong>
                  </p>
                )}
              </div>
              <div>
                <label htmlFor={pathInputId}>
                  Or local submitted file path{' '}
                  <span className="optional">(optional ordinary .docx or .pdf path)</span>
                </label>
                <input
                  id={pathInputId}
                  type="text"
                  name="source_path"
                  maxLength={2000}
                  value={sourcePath}
                  onChange={(event) => {
                    setSourcePath(event.target.value);
                    if (event.target.value.trim()) {
                      fileReadIdRef.current += 1;
                      setFileReading(false);
                      setFileErrorPending(false);
                      setUploadedBase64('');
                      setUploadedFilename('');
                      setLocalError('');
                      if (fileInputRef.current) fileInputRef.current.value = '';
                    }
                  }}
                  placeholder="/path/to/final-essay.docx"
                />
              </div>
            </div>
          )}

          <div>
            <label htmlFor={disclosureId}>Finalized AI disclosure statement</label>
            <textarea
              id={disclosureId}
              name="disclosure_text"
              rows={4}
              maxLength={8000}
              required
              value={disclosureText}
              onChange={(event) => {
                setDisclosureText(event.target.value);
                setDisclosureEdited(true);
              }}
              placeholder="Paste or edit your finalized AI disclosure statement from the ready-to-submit check."
            />
          </div>

          <div>
            <label htmlFor={noteId}>
              Submission note <span className="optional">(optional)</span>
            </label>
            <input
              id={noteId}
              type="text"
              name="note"
              maxLength={2000}
              value={note}
              onChange={(event) => setNote(event.target.value)}
              placeholder="e.g., Final submission uploaded to course portal"
            />
          </div>

          <div className="projects-form-actions">
            <button type="submit" aria-disabled={busy || sealingPending || fileReading}>
              {sealingPending
                ? 'Sealing submission…'
                : fileReading
                  ? 'Reading file…'
                  : 'Mark submitted & seal record'}
            </button>
          </div>
        </form>
      )}

      <div className="submission-bundle-export-box">
        <h3>Record packet</h3>
        <p className="hint">
          Downloads a self-contained offline <code>.zip</code> Record packet ordered strictly with
          your 1-page Hybrid Process Summary first (your work, then AI tallies, then disclosure)
          followed by the full Evidence Appendix, unredacted attachments, archived submitted copy,
          and a data-only <code>manifest.json</code> (zero scripts, zero external URLs).
        </p>
        {verificationUnavailable ? (
          <p className="hint">
            Reload the page to refresh the work record before exporting the Record packet.
          </p>
        ) : (
          <div className="work-record-export-controls">
            {exportScopes.length > 0 && (
              <div>
                <label htmlFor={scopeSelectId}>Record packet redaction scope</label>
                <select
                  id={scopeSelectId}
                  value={effectiveExportScope}
                  onChange={(event) => setExportScope(event.target.value)}
                >
                  <option value="all">All exports (global redactions only)</option>
                  {exportScopes.map((scope) => (
                    <option key={scope} value={scope}>
                      {scope} (global + scope redactions)
                    </option>
                  ))}
                </select>
              </div>
            )}
            <div className="work-record-export-submit">
              <button
                type="button"
                className="secondary"
                aria-disabled={busy}
                onClick={() => void handleBundleDownload()}
              >
                Export Record packet (.zip)
              </button>
            </div>
          </div>
        )}
      </div>
    </section>
  );
}

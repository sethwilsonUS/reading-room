import { useRef, useState } from 'react';
import { type Fields, type JsonObject, type UiPage } from '../api';
import { humanize, number, object, records, text } from './AdminShared';

type RunAction = (
  path: string,
  fields: Fields,
  options?: {
    onSuccess?: (page: UiPage) => void;
    focusFallback?: () => HTMLElement | null;
    focusScope?: () => HTMLElement | null;
  },
) => Promise<UiPage | undefined>;

type RunDownload = (path: string, fields: Fields, successMessage: string) => Promise<boolean>;

const CATEGORY_LABELS: Record<string, string> = {
  author_work: 'Author’s work',
  ai_assistance: 'AI assistance',
  record_event: 'Record event',
};

const ENTRY_TYPE_LABELS: Record<string, string> = {
  author_note: 'Author note',
  reading_marked: 'Marked as read',
  reading_opened: 'Reading session',
  read_aloud: 'Read-aloud session',
  selection_created: 'Selection created',
  quotation_verified: 'Quotation verified',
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
  ai_revision: 'AI revision',
  work_record_enabled: 'Project work record enabled',
  work_record_disabled: 'Project work record paused',
  redaction: 'Visible export redaction',
  submission_seal: 'Submission seal',
  record_event: 'Record event',
};

function sourceDescription(enabled: boolean, source: string): string {
  if (source === 'course_default') return 'On by default for Course projects';
  if (source === 'series_default') return 'On by Series default';
  if (source === 'project') {
    return enabled
      ? 'Enabled explicitly for this project'
      : 'Paused for this project (existing entries retained)';
  }
  return 'Off by default for standalone projects and Series without work records enabled';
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
  const typeLabel = ENTRY_TYPE_LABELS[entryType] ?? humanize(entryType);
  const actor = object(entry.actor);
  if (text(actor.kind) === 'agent') {
    return `Entry #${seq}: ${typeLabel} — ${text(actor.name, 'Agent')}`;
  }
  return `Entry #${seq}: ${typeLabel}`;
}

export function WorkRecordSection({
  project,
  workRecord,
  busy,
  runAction,
  runDownload,
}: {
  project: JsonObject;
  workRecord: JsonObject;
  busy: boolean;
  runAction: RunAction;
  runDownload: RunDownload;
}) {
  const projectId = text(project.id);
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
  const entries = records(workRecord.entries);
  const issues = records(verification.issues);

  const verificationStatus = text(verification.status, entries.length > 0 ? 'valid' : 'empty');
  const tampered = verification.valid === false;
  const verificationUnavailable =
    !tampered && (verificationStatus === 'unavailable' || verification.valid === null);
  const entryCount = number(verification.entry_count, entries.length);
  const headHash = text(verification.head_hash);

  const [manualDate, setManualDate] = useState('');
  const [manualTool, setManualTool] = useState('');
  const [manualDescription, setManualDescription] = useState('');
  const [exportFormat, setExportFormat] = useState<'html' | 'markdown'>('html');

  const toggleButtonRef = useRef<HTMLButtonElement>(null);
  const verifyButtonRef = useRef<HTMLButtonElement>(null);
  const manualSubmitRef = useRef<HTMLButtonElement>(null);

  const encodedId = encodeURIComponent(projectId);

  return (
    <section className="projects-section work-record-section" aria-labelledby="work-record-heading">
      <div className="projects-section-header">
        <div>
          <h2 id="work-record-heading">Project work record</h2>
          <p className="hint">
            Append-only, hash-chained account of the author’s own work and AI assistance, stored in
            private <code>.library</code> state and never deleted automatically.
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
          <h3 id="work-record-tamper-heading">Hash-chain verification failed</h3>
          <p>
            One or more entries in this project work record may have been altered, removed,
            inserted, or reordered.
          </p>
          {issues.length > 0 && (
            <ul>
              {issues.map((issue, idx) => (
                <li key={`${text(issue.code)}-${idx}`}>
                  <code>{text(issue.code, 'integrity_issue')}</code>: {text(issue.message)}
                </li>
              ))}
            </ul>
          )}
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
                  {number(summary.ai_assistance_count)} ({number(summary.manual_ai_count)} Manual AI{' '}
                  {number(summary.manual_ai_count) === 1 ? 'entry' : 'entries'},{' '}
                  {number(summary.agent_action_count)} agent{' '}
                  {number(summary.agent_action_count) === 1 ? 'action' : 'actions'})
                </>
              )}
            </dd>
          </div>
          <div>
            <dt>Total chained entries</dt>
            <dd>{verificationUnavailable ? 'Unavailable (refresh needed)' : entryCount}</dd>
          </div>
          {headHash && (
            <div>
              <dt>Head SHA-256 hash</dt>
              <dd>
                <code className="work-record-hash">{headHash}</code>
              </dd>
            </div>
          )}
        </dl>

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
            Verify chain
          </button>
        </div>

        <form
          className="work-record-export-form"
          onSubmit={(event) => {
            event.preventDefault();
            if (busy) return;
            const label = exportFormat === 'html' ? 'HTML' : 'Markdown';
            void runDownload(
              `/projects/${encodedId}/work-record/export`,
              { format: exportFormat },
              `Exported Project work record as ${label}.`,
            );
          }}
        >
          <label htmlFor="work-record-export-format">Export readable timeline</label>
          <div className="work-record-export-row">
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
            <button type="submit" className="secondary" aria-disabled={busy}>
              Export work record
            </button>
          </div>
          <p className="hint">
            Exports place a process summary of the author’s own work first, followed by AI
            assistance and the complete hash-chained timeline.
          </p>
        </form>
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
              const submittedDate = manualDate;
              const submittedTool = manualTool;
              const submittedDescription = manualDescription;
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
              );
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
                {busy ? 'Recording…' : 'Add Manual AI entry'}
              </button>
            </div>
          </form>
        )}
      </div>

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
              const isManual = text(entry.entry_type) === 'manual_ai_entry';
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
                          {attestation === 'user_attested'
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
                              <dt>Printed page</dt>
                              <dd>{text(details.printed_page)}</dd>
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
                      {contentHash && (
                        <div>
                          <dt>Content hash</dt>
                          <dd>
                            <code className="work-record-hash">{contentHash}</code>
                          </dd>
                        </div>
                      )}
                    </dl>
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
    </section>
  );
}

import { useRef, useState } from 'react';
import { type Fields, type JsonObject, type UiPage } from '../api';
import { humanize, number, object, records, strings, text } from './AdminShared';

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

const PROOFREAD_CATEGORY_LABELS: Record<string, string> = {
  spelling: 'Spelling',
  grammar: 'Grammar',
  punctuation: 'Punctuation',
  turabian: 'Turabian style',
};

const CLASSIFICATION_LABELS: Record<string, string> = {
  adopted: 'Adopted',
  rejected: 'Rejected',
  rewritten: 'Rewritten',
  ambiguous: 'Ambiguous (needs confirmation)',
};

function classificationBadgeClass(classification: string): string {
  if (classification === 'adopted') return 'status-badge proofread-badge-adopted';
  if (classification === 'rejected') return 'status-badge proofread-badge-rejected';
  if (classification === 'rewritten') return 'status-badge proofread-badge-rewritten';
  if (classification === 'ambiguous') return 'status-badge proofread-badge-ambiguous';
  return 'status-badge';
}

function renderDiffValue(value: string, className: string) {
  if (value === '') {
    return (
      <code className={className} aria-label="empty string">
        (empty)
      </code>
    );
  }
  if (value.trim() === '') {
    return (
      <code className={className} aria-label={`whitespace (${value.length} characters)`}>
        {JSON.stringify(value)}
      </code>
    );
  }
  return <code className={className}>{value}</code>;
}

export function ProofreadingSection({
  projectId,
  project,
  workRecord,
  linkedConversations,
  enabled,
  archived,
  isTampered,
  verificationUnavailable,
  busy,
  runAction,
  announceError,
}: {
  projectId: string;
  project: JsonObject;
  workRecord: JsonObject;
  linkedConversations: JsonObject[];
  enabled: boolean;
  archived: boolean;
  isTampered: boolean;
  verificationUnavailable: boolean;
  busy: boolean;
  runAction: RunAction;
  announceError?: (message: string) => void;
}) {
  const encodedId = encodeURIComponent(projectId);
  const proofreadingPasses = records(workRecord.proofreading_passes);
  const effectiveRestrictions = object(project.effective_ai_policy_restrictions);
  const blockedRule =
    effectiveRestrictions.forbid_all_ai === true
      ? 'forbid_all_ai'
      : effectiveRestrictions.forbid_proofreading === true
        ? 'forbid_proofreading'
        : '';

  const [agentName, setAgentName] = useState('');
  const [recordDraftPath, setRecordDraftPath] = useState('');
  const [editsJson, setEditsJson] = useState('');
  const [conversationId, setConversationId] = useState('');
  const [attachmentId, setAttachmentId] = useState('');

  const [rawReconcilePassId, setRawReconcilePassId] = useState('');
  const [reconcileDraftPath, setReconcileDraftPath] = useState('');

  const [confirmChoices, setConfirmChoices] = useState<Record<string, string>>({});
  const [confirmPassNotes, setConfirmPassNotes] = useState<Record<string, string>>({});

  const [pendingAction, setPendingAction] = useState<
    { kind: 'record' } | { kind: 'reconcile' } | { kind: 'confirm'; passId: string } | null
  >(null);

  const headingRef = useRef<HTMLHeadingElement>(null);
  const recordSubmitRef = useRef<HTMLButtonElement>(null);
  const reconcileSubmitRef = useRef<HTMLButtonElement>(null);
  const passHeadingRefs = useRef<Record<string, HTMLHeadingElement | null>>({});

  const passIds = proofreadingPasses.map((item) => text(item.pass_id)).filter(Boolean);
  const defaultPassId = passIds.length > 0 ? passIds[passIds.length - 1] : '';
  const selectedReconcilePassId =
    rawReconcilePassId && passIds.includes(rawReconcilePassId) ? rawReconcilePassId : defaultPassId;
  const activeAction = busy ? pendingAction : null;

  return (
    <div className="work-record-proofreading">
      <h3 ref={headingRef} id="work-record-proofreading-heading" tabIndex={-1}>
        Local proofreading passes and reconciliation
      </h3>
      <p className="hint">
        Archives a byte-identical <code>.docx</code>, <code>.md</code>, or <code>.txt</code> draft
        snapshot in private <code>.library</code> storage before recording structured mechanics
        edits separately from substantive comments. All verification and diff reconciliation stay
        strictly local.
      </p>

      {blockedRule && (
        <aside className="notice policy-box work-record-proofread-blocked">
          <p>
            <strong>BYO-agent proofreading blocked by Project AI policy:</strong> rule{' '}
            <code>{blockedRule}</code> is active. Author reconciliation and editorial confirmation
            of existing passes remain available; agent pass recording is refused unless an explicit
            author override is recorded above.
          </p>
        </aside>
      )}

      {verificationUnavailable ? (
        <p className="hint">
          Proofreading passes cannot be listed while full work-record verification is unavailable.
          Reload the page to view recorded passes.
        </p>
      ) : proofreadingPasses.length > 0 ? (
        <ol className="project-card-list work-record-proofread-list">
          {proofreadingPasses.map((pass, passIdx) => {
            const passId = text(pass.pass_id, `pass_${passIdx + 1}`);
            const filename = text(pass.filename, 'draft');
            const draftFormat = text(pass.draft_format);
            const snapshotId = text(pass.snapshot_id);
            const snapshotDate = text(pass.snapshot_date);
            const contentSha256 = text(pass.content_sha256);
            const sourcePath = text(pass.source_path);
            const passAgentName = text(pass.agent_name, 'Agent');
            const passConversationId = text(pass.conversation_id);
            const passAttachmentId = text(pass.attachment_id);
            const cleanPass = pass.clean_pass === true;
            const passWarnings = strings(pass.warnings);
            const edits = records(pass.edits);
            const comments = records(pass.comments);
            const latestRec = object(pass.latest_reconciliation);
            const hasReconciliation = Object.keys(latestRec).length > 0;
            const reconciliations = records(pass.reconciliations);
            const confirmScopeKey = `${passId}::${
              text(latestRec.entry_id) ||
              text(latestRec.current_sha256) ||
              text(latestRec.timestamp) ||
              String(reconciliations.length)
            }`;
            const unresolvedEdits = edits.filter(
              (edit) => edit.needs_author_confirmation === true || !text(edit.classification),
            );
            const confirmEligibleEdits = edits.filter((edit) => {
              const cls = text(edit.classification);
              return (
                edit.needs_author_confirmation === true || (cls !== '' && edit.confirmed !== true)
              );
            });
            const isConfirmBusy =
              activeAction?.kind === 'confirm' && activeAction.passId === passId;

            return (
              <li key={passId}>
                <article className="project-card work-record-proofread-card">
                  <div className="project-card-header">
                    <h4
                      id={`proofread-pass-heading-${passId}`}
                      tabIndex={-1}
                      ref={(el) => {
                        passHeadingRefs.current[passId] = el;
                      }}
                    >
                      Pass {passId}: {filename}
                    </h4>
                    {draftFormat && (
                      <span className="status-badge">{draftFormat.toUpperCase()}</span>
                    )}
                    {snapshotDate && <span className="status-badge">Snapshot {snapshotDate}</span>}
                    {cleanPass && <span className="status-badge">Clean pass</span>}
                    {pass.incomplete_batch === true && (
                      <span className="status-badge">Incomplete pass (interrupted write)</span>
                    )}
                  </div>

                  <dl className="work-record-entry-meta">
                    <div>
                      <dt>Agent</dt>
                      <dd>{passAgentName}</dd>
                    </div>
                    <div>
                      <dt>Snapshot ID</dt>
                      <dd>
                        <code>{snapshotId || 'Not recorded'}</code>
                      </dd>
                    </div>
                    <div>
                      <dt>Draft bytes / scope</dt>
                      <dd>
                        {number(pass.byte_size)} bytes ({number(pass.body_paragraph_count)}{' '}
                        paragraphs, {number(pass.footnote_count)} footnotes)
                      </dd>
                    </div>
                    {sourcePath && (
                      <div>
                        <dt>Exported draft path</dt>
                        <dd className="work-record-hash">
                          <code>{sourcePath}</code>
                        </dd>
                      </div>
                    )}
                    {(passConversationId || passAttachmentId) && (
                      <div>
                        <dt>Linked evidence</dt>
                        <dd>
                          {passConversationId ? (
                            <>
                              Conversation <code>{passConversationId}</code>
                            </>
                          ) : null}
                          {passConversationId && passAttachmentId ? '; ' : null}
                          {passAttachmentId ? (
                            <>
                              Attachment <code>{passAttachmentId}</code>
                            </>
                          ) : null}
                        </dd>
                      </div>
                    )}
                  </dl>
                  {contentSha256 && (
                    <details className="technical-details">
                      <summary>Technical details</summary>
                      <dl className="work-record-entry-meta">
                        <div>
                          <dt>Snapshot SHA-256</dt>
                          <dd className="work-record-hash">
                            <code>{contentSha256}</code>
                          </dd>
                        </div>
                      </dl>
                    </details>
                  )}

                  {cleanPass && edits.length === 0 && comments.length === 0 && (
                    <p className="hint">
                      Clean pass recorded — no mechanics edits or substantive comments were
                      proposed.
                    </p>
                  )}

                  {passWarnings.length > 0 && (
                    <aside
                      className="notice policy-box"
                      aria-labelledby={`proofread-pass-warnings-heading-${passId}`}
                    >
                      <h5 id={`proofread-pass-warnings-heading-${passId}`}>Pass notices</h5>
                      <ul className="compact-list">
                        {passWarnings.map((warning, wIdx) => (
                          <li key={`${wIdx}-${warning}`}>{warning}</li>
                        ))}
                      </ul>
                    </aside>
                  )}

                  <div className="proofread-subsection">
                    <h5>Proposed mechanics edits ({edits.length})</h5>
                    {edits.length > 0 ? (
                      <ul className="proofread-edits-list">
                        {edits.map((edit, editIdx) => {
                          const editId = text(edit.edit_id, `edit_${editIdx + 1}`);
                          const category = text(edit.category);
                          const before = text(edit.before);
                          const after = text(edit.after);
                          const anchor = text(edit.anchor);
                          const context = text(edit.context);
                          const note = text(edit.note);
                          const classification = text(edit.classification);
                          const reason = text(edit.reason);
                          const confirmed = edit.confirmed === true;
                          return (
                            <li key={editId} className="proofread-edit-item">
                              <div className="proofread-edit-header">
                                <strong>{editId}</strong>{' '}
                                <span className="status-badge">
                                  {PROOFREAD_CATEGORY_LABELS[category] ?? humanize(category)}
                                </span>{' '}
                                <span className={classificationBadgeClass(classification)}>
                                  {classification
                                    ? (CLASSIFICATION_LABELS[classification] ??
                                      humanize(classification))
                                    : 'Pending reconciliation'}
                                </span>
                                {confirmed && (
                                  <>
                                    {' '}
                                    <span className="status-badge">Author confirmed</span>
                                  </>
                                )}
                              </div>
                              <p className="proofread-diff-line">
                                <span className="proofread-diff-label">Before:</span>{' '}
                                {renderDiffValue(before, 'proofread-diff-before')}{' '}
                                <span aria-hidden="true">→</span>{' '}
                                <span className="proofread-diff-label">After:</span>{' '}
                                {renderDiffValue(after, 'proofread-diff-after')}
                              </p>
                              {(anchor || context || note) && (
                                <p className="hint">
                                  {anchor ? `Anchor: ${anchor}. ` : ''}
                                  {context ? `Context: ${context}. ` : ''}
                                  {note ? `Note: ${note}` : ''}
                                </p>
                              )}
                              {reason && (
                                <p className="hint">
                                  <strong>Reconciliation basis:</strong> {reason}
                                </p>
                              )}
                            </li>
                          );
                        })}
                      </ul>
                    ) : (
                      <p className="hint">No mechanics edits proposed in this pass.</p>
                    )}
                  </div>

                  <div className="proofread-subsection proofread-comments-subsection">
                    <h5>Substantive comments ({comments.length})</h5>
                    <p className="hint">
                      Substantive suggestions and structural notes are recorded separately from
                      mechanics edits.
                    </p>
                    {comments.length > 0 ? (
                      <ul className="proofread-comments-list">
                        {comments.map((commentItem, cIdx) => {
                          const commentId = text(commentItem.comment_id, `comment_${cIdx + 1}`);
                          const topic = text(commentItem.topic);
                          const anchor = text(commentItem.anchor);
                          const commentBody = text(commentItem.comment);
                          return (
                            <li key={commentId} className="proofread-comment-item">
                              <p>
                                <strong>{commentId}</strong>
                                {topic ? ` (${topic})` : ''}
                                {anchor ? ` — ${anchor}` : ''}: {commentBody}
                              </p>
                            </li>
                          );
                        })}
                      </ul>
                    ) : (
                      <p className="hint">No substantive comments recorded in this pass.</p>
                    )}
                  </div>

                  {hasReconciliation && (
                    <div className="proofread-reconciliation-box">
                      <h5>Latest draft reconciliation</h5>
                      <p className="hint">
                        {text(latestRec.current_sha256) ? (
                          <>
                            Compared against{' '}
                            <strong>{text(latestRec.current_filename, filename)}</strong>:{' '}
                          </>
                        ) : (
                          'Author editorial decision summary (no diff comparison recorded yet): '
                        )}
                        {number(latestRec.adopted_count)} adopted,{' '}
                        {number(latestRec.rejected_count)} rejected,{' '}
                        {number(latestRec.rewritten_count)} rewritten,{' '}
                        {number(latestRec.ambiguous_count)} ambiguous (
                        {number(latestRec.unresolved_count)} unresolved).
                      </p>
                      {text(latestRec.current_sha256) && (
                        <details className="technical-details">
                          <summary>Technical details</summary>
                          <dl className="work-record-entry-meta">
                            <div>
                              <dt>Compared draft SHA-256</dt>
                              <dd className="work-record-hash">
                                <code>{text(latestRec.current_sha256)}</code>
                              </dd>
                            </div>
                          </dl>
                        </details>
                      )}
                      <p className="hint">
                        {latestRec.provisional === true
                          ? 'Provisional reconciliation observation only: observed wording matches do not establish author intent until the author confirms.'
                          : 'Author editorial decision recorded.'}
                      </p>
                    </div>
                  )}

                  {!archived &&
                    !isTampered &&
                    enabled &&
                    pass.incomplete_batch !== true &&
                    edits.length > 0 &&
                    (unresolvedEdits.length > 0 || confirmEligibleEdits.length > 0) && (
                      <form
                        className="projects-subform proofread-confirm-form"
                        aria-labelledby={`proofread-confirm-heading-${passId}`}
                        onSubmit={(event) => {
                          event.preventDefault();
                          if (busy) return;
                          const targetEdits =
                            confirmEligibleEdits.length > 0
                              ? confirmEligibleEdits
                              : unresolvedEdits;
                          const decisionsMap: Record<string, string> = {};
                          for (let idx = 0; idx < targetEdits.length; idx += 1) {
                            const edit = targetEdits[idx];
                            const editId = text(edit.edit_id, `edit_${idx + 1}`);
                            const key = `${confirmScopeKey}::${editId}`;
                            const rawCls = text(edit.classification);
                            const defaultChoice =
                              rawCls === 'adopted' ||
                              rawCls === 'rejected' ||
                              rawCls === 'rewritten'
                                ? rawCls
                                : '';
                            const chosen = (confirmChoices[key] ?? defaultChoice).trim();
                            if (chosen) {
                              decisionsMap[editId] = chosen;
                            }
                          }
                          if (Object.keys(decisionsMap).length === 0) {
                            announceError?.(
                              'Select Adopted, Rejected, or Rewritten for at least one edit before confirming.',
                            );
                            return;
                          }
                          const submittedPassNote = confirmPassNotes[passId] ?? '';
                          setPendingAction({ kind: 'confirm', passId });
                          void runAction(
                            `/projects/${encodedId}/work-record/proofread/confirm`,
                            {
                              pass_id: passId,
                              decisions_json: JSON.stringify(decisionsMap),
                              note: submittedPassNote.trim(),
                            },
                            {
                              onSuccess: () => {
                                setConfirmChoices((prev) => {
                                  const next = { ...prev };
                                  const prefix = `${confirmScopeKey}::`;
                                  for (const k of Object.keys(next)) {
                                    if (k.startsWith(prefix)) {
                                      delete next[k];
                                    }
                                  }
                                  return next;
                                });
                                setConfirmPassNotes((prev) => {
                                  if ((prev[passId] ?? '') !== submittedPassNote) return prev;
                                  const next = { ...prev };
                                  delete next[passId];
                                  return next;
                                });
                              },
                              focusFallback: () =>
                                passHeadingRefs.current[passId] ?? headingRef.current,
                            },
                          ).finally(() => {
                            setPendingAction(null);
                          });
                        }}
                      >
                        <h5 id={`proofread-confirm-heading-${passId}`}>
                          Author confirmation for pass {passId}
                        </h5>
                        <p className="hint">
                          Confirm or classify unresolved mechanics edits to record an author-owned
                          editorial decision.
                        </p>
                        {(confirmEligibleEdits.length > 0
                          ? confirmEligibleEdits
                          : unresolvedEdits
                        ).map((edit, idx) => {
                          const editId = text(edit.edit_id, `edit_${idx + 1}`);
                          const key = `${confirmScopeKey}::${editId}`;
                          const rawCls = text(edit.classification);
                          const defaultChoice =
                            rawCls === 'adopted' || rawCls === 'rejected' || rawCls === 'rewritten'
                              ? rawCls
                              : '';
                          const currentChoice = confirmChoices[key] ?? defaultChoice;
                          const selectId = `confirm-choice-${passId}-${editId}`;
                          return (
                            <div key={key} className="proofread-confirm-row">
                              <label htmlFor={selectId}>
                                Decision for {editId} ({text(edit.before)} → {text(edit.after)})
                                <span className="visually-hidden"> in pass {passId}</span>
                              </label>
                              <select
                                id={selectId}
                                value={currentChoice}
                                onChange={(event) => {
                                  const val = event.target.value;
                                  setConfirmChoices((prev) => ({ ...prev, [key]: val }));
                                }}
                              >
                                <option value="">Leave unresolved for now</option>
                                <option value="adopted">Adopted</option>
                                <option value="rejected">Rejected</option>
                                <option value="rewritten">Rewritten</option>
                              </select>
                            </div>
                          );
                        })}
                        <label htmlFor={`confirm-pass-note-${passId}`}>
                          Confirmation summary note for pass {passId}{' '}
                          <span className="optional">(optional)</span>
                        </label>
                        <input
                          id={`confirm-pass-note-${passId}`}
                          type="text"
                          maxLength={2000}
                          value={confirmPassNotes[passId] ?? ''}
                          onChange={(event) => {
                            const val = event.target.value;
                            setConfirmPassNotes((prev) => ({ ...prev, [passId]: val }));
                          }}
                        />
                        <div className="form-actions">
                          <button type="submit" aria-disabled={busy}>
                            {isConfirmBusy
                              ? 'Recording editorial decision…'
                              : 'Confirm editorial decisions'}
                          </button>
                        </div>
                      </form>
                    )}
                </article>
              </li>
            );
          })}
        </ol>
      ) : (
        <p className="hint">No local proofreading passes recorded yet.</p>
      )}

      {!archived && !isTampered && !verificationUnavailable && enabled && (
        <div className="work-record-proofread-forms">
          {!blockedRule && (
            <form
              className="projects-subform work-record-proofread-record-form"
              onSubmit={(event) => {
                event.preventDefault();
                if (busy) return;
                const submittedAgent = agentName;
                const submittedDraft = recordDraftPath;
                const submittedEdits = editsJson;
                const submittedConv = conversationId;
                const submittedAttachment = attachmentId;
                if (!submittedAgent.trim()) {
                  announceError?.('Provide the agent name before recording a proofreading pass.');
                  return;
                }
                if (!submittedDraft.trim()) {
                  announceError?.('Provide the draft file path before recording a pass.');
                  return;
                }
                const editsPayloadText = submittedEdits.trim() || '{"edits":[],"comments":[]}';
                if (new TextEncoder().encode(editsPayloadText).length > 28000) {
                  announceError?.(
                    'Structured proofreading JSON exceeds the 28,000-byte form limit; pass larger JSON files via CLI --edits-file.',
                  );
                  return;
                }
                setPendingAction({ kind: 'record' });
                void runAction(
                  `/projects/${encodedId}/work-record/proofread/record`,
                  {
                    agent_name: submittedAgent.trim(),
                    draft_path: submittedDraft.trim(),
                    edits_json: editsPayloadText,
                    conversation_id: submittedConv.trim(),
                    attachment_id: submittedAttachment.trim(),
                  },
                  {
                    onSuccess: () => {
                      setRecordDraftPath((cur) => (cur === submittedDraft ? '' : cur));
                      setEditsJson((cur) => (cur === submittedEdits ? '' : cur));
                      setAttachmentId((cur) => (cur === submittedAttachment ? '' : cur));
                    },
                    focusFallback: () => recordSubmitRef.current ?? headingRef.current,
                  },
                ).finally(() => {
                  setPendingAction(null);
                });
              }}
            >
              <h4>Record local proofreading pass</h4>
              <p className="hint">
                Paste structured JSON from your BYO agent alongside the exported draft path. The
                draft file is snapshotted byte-identically before entries are appended.
              </p>
              <label htmlFor="proofread-agent-name">Agent name</label>
              <input
                id="proofread-agent-name"
                name="agent_name"
                type="text"
                maxLength={160}
                value={agentName}
                onChange={(event) => setAgentName(event.target.value)}
                placeholder="e.g. codex-proofreader"
              />
              <label htmlFor="proofread-draft-path">
                Exported draft path (.docx, .md, or .txt)
              </label>
              <input
                id="proofread-draft-path"
                name="draft_path"
                type="text"
                maxLength={4096}
                value={recordDraftPath}
                onChange={(event) => setRecordDraftPath(event.target.value)}
                placeholder="/path/to/exported-draft.docx"
              />
              <label htmlFor="proofread-edits-json">Structured proofreading JSON</label>
              <textarea
                id="proofread-edits-json"
                name="edits_json"
                rows={4}
                maxLength={28000}
                value={editsJson}
                onChange={(event) => setEditsJson(event.target.value)}
                placeholder='{"edits":[{"category":"spelling","before":"teh","after":"the"}],"comments":[]}'
              />
              {linkedConversations.length > 0 && (
                <>
                  <label htmlFor="proofread-conversation-id">
                    Linked conversation <span className="optional">(optional)</span>
                  </label>
                  <select
                    id="proofread-conversation-id"
                    name="conversation_id"
                    value={conversationId}
                    onChange={(event) => setConversationId(event.target.value)}
                  >
                    <option value="">None</option>
                    {linkedConversations.map((conv) => {
                      const cid = text(conv.conversation_id);
                      const title = text(conv.title) || cid;
                      return (
                        <option key={cid} value={cid}>
                          {title} ({cid})
                        </option>
                      );
                    })}
                  </select>
                </>
              )}
              <label htmlFor="proofread-attachment-id">
                Attachment ID <span className="optional">(optional)</span>
              </label>
              <input
                id="proofread-attachment-id"
                name="attachment_id"
                type="text"
                maxLength={160}
                value={attachmentId}
                onChange={(event) => setAttachmentId(event.target.value)}
              />
              <div className="form-actions">
                <button ref={recordSubmitRef} type="submit" aria-disabled={busy}>
                  {activeAction?.kind === 'record'
                    ? 'Archiving snapshot and recording pass…'
                    : 'Record proofreading pass'}
                </button>
              </div>
            </form>
          )}

          {proofreadingPasses.length > 0 && (
            <form
              className="projects-subform work-record-proofread-reconcile-form"
              onSubmit={(event) => {
                event.preventDefault();
                if (busy) return;
                const submittedPassId = selectedReconcilePassId;
                const submittedDraft = reconcileDraftPath;
                if (!submittedDraft.trim()) {
                  announceError?.('Provide the current draft file path before reconciling.');
                  return;
                }
                setPendingAction({ kind: 'reconcile' });
                void runAction(
                  `/projects/${encodedId}/work-record/proofread/reconcile`,
                  {
                    pass_id: submittedPassId,
                    draft_path: submittedDraft.trim(),
                  },
                  {
                    onSuccess: () => {
                      setReconcileDraftPath((cur) => (cur === submittedDraft ? '' : cur));
                    },
                    focusFallback: () => reconcileSubmitRef.current ?? headingRef.current,
                  },
                ).finally(() => {
                  setPendingAction(null);
                });
              }}
            >
              <h4>Reconcile draft changes against a pass</h4>
              <p className="hint">
                Compares the archived snapshot, proposed mechanics edits, and your current draft
                file, marking overlaps or multi-match wording as ambiguous for confirmation.
              </p>
              <label htmlFor="reconcile-pass-id">Proofreading pass</label>
              <select
                id="reconcile-pass-id"
                name="pass_id"
                value={selectedReconcilePassId}
                onChange={(event) => setRawReconcilePassId(event.target.value)}
              >
                {proofreadingPasses.map((pass) => {
                  const pid = text(pass.pass_id);
                  const fname = text(pass.filename, 'draft');
                  return (
                    <option key={pid} value={pid}>
                      {pid} — {fname} ({text(pass.agent_name, 'Agent')})
                    </option>
                  );
                })}
              </select>
              <label htmlFor="reconcile-draft-path">Current draft path (.docx, .md, or .txt)</label>
              <input
                id="reconcile-draft-path"
                name="draft_path"
                type="text"
                maxLength={4096}
                value={reconcileDraftPath}
                onChange={(event) => setReconcileDraftPath(event.target.value)}
                placeholder="/path/to/updated-draft.docx"
              />
              <div className="form-actions">
                <button ref={reconcileSubmitRef} type="submit" aria-disabled={busy}>
                  {activeAction?.kind === 'reconcile'
                    ? 'Reconciling draft changes…'
                    : 'Reconcile draft changes'}
                </button>
              </div>
            </form>
          )}
        </div>
      )}
    </div>
  );
}

import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { Fields, JsonObject, UiPage } from '../api';
import * as api from '../api';
import { PreSubmissionCheckSection } from './PreSubmissionCheckSection';

const ASSISTIVE_SENTENCE =
  'I used assistive technology to read and write; it did not generate content.';

function buildSampleReport(overrides: Partial<JsonObject> = {}): JsonObject {
  return {
    project_id: 'project_1',
    project_title: 'Harbor Essay',
    ready: false,
    ready_status: 'needs_review',
    soft_gate: true,
    blocks_submission: false,
    soft_gate_notice:
      'Review recommended before submission; ready status is a soft gate and never blocks export.',
    draft: {
      filename: 'draft.docx',
      format: 'docx',
      sha256: 'a'.repeat(64),
      byte_size: 1200,
    },
    counts: {
      total_findings: 4,
      blocking_count: 4,
      acknowledged_count: 0,
      expired_acknowledgment_count: 0,
      total_quotations: 2,
      quotation_open_discrepancies: 1,
      quotation_acknowledged: 0,
      proofread_pass_count: 1,
      pending_work_note_count: 1,
      agent_cli_action_count: 2,
      manual_ai_count: 0,
      linked_conversation_count: 0,
      external_chat_attachment_count: 0,
      process_evidence_attachment_count: 0,
      read_aloud_count: 1,
    },
    findings: [
      {
        finding_id: 'q_1',
        section: 'quotations',
        kind: 'mismatch',
        severity: 'critical',
        severity_rank: 10,
        blocking: true,
        acknowledged: false,
        acknowledgment: null,
        expired_acknowledgment: null,
        title: 'Quotation issue (Wording mismatch) — Body p. 1',
        summary: 'Draft says "Silver birds" while source says "Copper birds".',
        remediation: ['Fix the quotation or acknowledge with a reason.'],
        remediation_kind: 'quotation',
        target: {
          item_id: 'q1',
          draft_location: 'Body p. 1',
          quote_text: 'Silver birds',
          quote_sha256: 'b'.repeat(64),
          cited_locator: 'Chapter 1',
          locator_sha256: 'c'.repeat(64),
          issue_status: 'mismatch',
          source_work_id: 'work_1',
          source_passage_id: 'pas_1',
        },
      },
      {
        finding_id: 'pr_ambig_pass_1_ed_1',
        section: 'proofreading',
        kind: 'proofread_ambiguous_edit',
        severity: 'medium',
        severity_rank: 30,
        blocking: true,
        acknowledged: false,
        acknowledgment: null,
        expired_acknowledgment: null,
        title: 'Ambiguous proofreading outcome (pass_1, ed_1)',
        summary: 'Proposed grammar edit ed_1 is ambiguous in the current draft.',
        remediation: ['Confirm adopted, rejected, or rewritten.'],
        remediation_kind: 'proofread_confirm',
        target: {
          pass_id: 'pass_1',
          edit_id: 'ed_1',
          before: 'Repeated phrase',
          after: 'Revised phrase',
          category: 'grammar',
          finding_kind: 'proofread_ambiguous_edit',
          target_key: 'pass:pass_1:edit:ed_1',
          target_sha256: 'd'.repeat(64),
        },
      },
      {
        finding_id: 'wn_note_1',
        section: 'work_notes',
        kind: 'pending_work_note',
        severity: 'medium',
        severity_rank: 40,
        blocking: true,
        acknowledged: false,
        acknowledgment: null,
        expired_acknowledgment: null,
        title: 'Unconfirmed agent-dictated Work note (Drafting)',
        summary: 'Agent recorded provisional note requiring author confirmation.',
        remediation: ['Confirm Work note as your work or dismiss it.'],
        remediation_kind: 'work_note',
        target: {
          note_id: 'note_1',
        },
      },
      {
        finding_id: 'rec_missing_chat',
        section: 'record_completeness',
        kind: 'missing_ai_chat_evidence',
        severity: 'warning',
        severity_rank: 50,
        blocking: true,
        acknowledged: false,
        acknowledgment: null,
        expired_acknowledgment: null,
        title: 'No linked AI conversation or external chat evidence',
        summary: 'Recorded 2 Agent CLI action(s), but no conversation or external chat is linked.',
        remediation: ['Link a conversation/attachment or acknowledge with reason.'],
        remediation_kind: 'acknowledge_only',
        target: {
          finding_kind: 'missing_ai_chat_evidence',
          target_key: 'record:missing_ai_chat_evidence',
          target_sha256: 'e'.repeat(64),
        },
      },
    ],
    sections: {
      quotations: {},
      proofreading: {
        pass_count: 1,
        passes: [
          {
            pass_id: 'pass_1',
            agent_name: 'codex-cli',
            adopted_count: 1,
            rejected_count: 1,
            rewritten_count: 0,
            ambiguous_count: 1,
          },
        ],
      },
      work_notes: {
        pending_count: 1,
      },
      record_completeness: {
        agent_cli_action_count: 2,
        proofread_pass_count: 1,
        manual_ai_count: 0,
        linked_conversation_count: 0,
        external_chat_attachment_count: 0,
        read_aloud_count: 1,
        has_ai_assistance: true,
      },
    },
    disclosure_draft: {
      text: 'Recorded AI-assisted activity for this project included 2 Agent CLI actions; 1 local proofreading pass (1 adopted, 1 rejected, 0 rewritten, 1 ambiguous). Recorded tool actions and proofreading decisions appear in the project work record; no linked chat transcripts or external chat attachments are recorded. The course AI policy notes "AI Assessment Scale Level 2" (confirm or edit this wording as needed).',
      sentence_count: 3,
      has_ai_assistance: true,
      course_ai_level: 'AI Assessment Scale Level 2',
      include_assistive_technology_disclosure: false,
    },
    spoken_summary: '2 Agent CLI actions recorded; 4 blocking items flagged.',
    ...overrides,
  };
}

describe('PreSubmissionCheckSection', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('renders all five sections, course AI level echo, read-aloud exclusion note, and empty-submit guard', () => {
    const runAction = vi.fn().mockResolvedValue(undefined);
    const announceStatus = vi.fn();
    const announceError = vi.fn();

    render(
      <PreSubmissionCheckSection
        project={{
          id: 'project_1',
          title: 'Harbor Essay',
          archived: false,
          include_assistive_technology_disclosure: false,
        }}
        workRecord={{ pending_work_notes: [{ note_id: 'note_1' }] }}
        initialReport={buildSampleReport()}
        busy={false}
        runAction={runAction}
        announceStatus={announceStatus}
        announceError={announceError}
      />,
    );

    expect(screen.getByRole('heading', { name: 'Ready-to-submit check' })).toBeInTheDocument();
    expect(screen.getByText('Review recommended (soft gate)')).toBeInTheDocument();
    expect(
      screen.getByRole('heading', { name: 'Severity-ordered findings (4)' }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('heading', { name: 'Reconciled proofreading pass outcomes' }),
    ).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Record completeness' })).toBeInTheDocument();
    expect(screen.getByText(/excluded from AI tallies/i)).toBeInTheDocument();
    expect(screen.getAllByText(/AI Assessment Scale Level 2/).length).toBeGreaterThanOrEqual(1);
    expect(document.body.textContent ?? '').not.toContain('MCP');

    // Assistive tech toggle is off by default.
    const toggle = screen.getByLabelText(
      /Include optional assistive-technology disclosure sentence/i,
    );
    expect(toggle).not.toBeChecked();

    // Submitting without file/text validates client-side and calls announceError.
    fireEvent.click(screen.getByRole('button', { name: 'Run ready-to-submit check' }));
    expect(runAction).not.toHaveBeenCalled();
    expect(announceError).toHaveBeenCalledWith(
      expect.stringMatching(/Choose a \.docx, \.md, or \.txt/i),
    );
  });

  it('submits pasted draft, edits/resets/copies disclosure, and toggles assistive-technology sentence', async () => {
    const updatedReport = buildSampleReport();
    const runAction = vi.fn(
      async (path: string, _fields: Fields, options?: { onSuccess?: (page: UiPage) => void }) => {
        const page: UiPage = {
          page: 'project',
          title: 'Harbor Essay',
          nav: 'projects',
          data: {
            project: {
              id: 'project_1',
              include_assistive_technology_disclosure: path.endsWith('/assistive-tech'),
            },
            pre_submission_report: updatedReport,
            produced_fingerprint: null,
            fingerprint_verification: null,
            message: 'Saved',
            error: '',
          },
        };
        options?.onSuccess?.(page);
        return page;
      },
    );

    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });

    render(
      <PreSubmissionCheckSection
        project={{
          id: 'project_1',
          title: 'Harbor Essay',
          archived: false,
          include_assistive_technology_disclosure: false,
        }}
        workRecord={{}}
        initialReport={buildSampleReport()}
        busy={false}
        runAction={runAction}
        announceStatus={vi.fn()}
        announceError={vi.fn()}
      />,
    );

    const pasteBox = screen.getByLabelText(/Or paste Markdown \/ plain-text draft/i);
    fireEvent.change(pasteBox, { target: { value: '"Copper birds gather beside the river."' } });
    fireEvent.click(screen.getByRole('button', { name: 'Run ready-to-submit check' }));

    expect(runAction).toHaveBeenCalledWith(
      '/projects/project_1/work-record/pre-submission-check',
      expect.objectContaining({
        draft_text: '"Copper birds gather beside the river."',
        draft_filename: 'draft.md',
      }),
      expect.any(Object),
    );

    // Toggle assistive technology preference ON.
    const toggle = screen.getByLabelText(
      /Include optional assistive-technology disclosure sentence/i,
    );
    fireEvent.click(toggle);
    await waitFor(() => {
      expect(runAction).toHaveBeenCalledWith(
        '/projects/project_1/work-record/pre-submission-check/assistive-tech',
        { enabled: 'true' },
        expect.any(Object),
      );
    });

    const disclosureBox = screen.getByLabelText(/AI disclosure draft \(2–4 sentences/i);
    if (!(disclosureBox instanceof HTMLTextAreaElement)) {
      throw new Error('Expected textarea element for disclosure draft');
    }
    expect(disclosureBox.value).toContain(ASSISTIVE_SENTENCE);

    // Custom edit + copy + reset + assistive-tech sync even when disclosureEdited is true (#13).
    fireEvent.change(disclosureBox, { target: { value: 'Edited disclosure paragraph.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Copy AI disclosure' }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('Edited disclosure paragraph.'));

    // Toggling assistive-tech OFF removes sentence from custom-edited disclosure too.
    fireEvent.click(toggle);
    await waitFor(() => expect(runAction).toHaveBeenCalledTimes(3));

    fireEvent.click(screen.getByRole('button', { name: 'Reset to generated draft' }));
    expect(disclosureBox.value).toContain('Recorded AI-assisted activity');
  });

  it('remediates findings (work note confirm, proofread confirm, quotation/pre-sub ack & reopen) to ready state', async () => {
    const ackSpy = vi.spyOn(api, 'apiQuotationAck').mockImplementation(async (path: string) => ({
      ok: true,
      message: path.endsWith('/revoke') ? 'Reopened finding.' : 'Acknowledged finding.',
      acknowledgment: {
        acknowledgment_id: 'ack_99',
        reason: 'Intentional test paraphrase',
        active: !path.endsWith('/revoke'),
      },
      acknowledgments: [],
      work_record_entry: null,
    }));

    const runAction = vi.fn(
      async (_path: string, _fields: Fields, options?: { onSuccess?: (page: UiPage) => void }) => {
        const page: UiPage = {
          page: 'project',
          title: 'Harbor Essay',
          nav: 'projects',
          data: {
            project: { id: 'project_1' },
            work_record: { pending_work_notes: [] },
            pre_submission_report: null,
            produced_fingerprint: null,
            fingerprint_verification: null,
            message: 'Updated',
            error: '',
          },
        };
        options?.onSuccess?.(page);
        return page;
      },
    );

    const announceStatus = vi.fn();

    render(
      <PreSubmissionCheckSection
        project={{
          id: 'project_1',
          title: 'Harbor Essay',
          archived: false,
          include_assistive_technology_disclosure: false,
        }}
        workRecord={{ pending_work_notes: [{ note_id: 'note_1' }] }}
        initialReport={buildSampleReport()}
        busy={false}
        runAction={runAction}
        announceStatus={announceStatus}
        announceError={vi.fn()}
      />,
    );

    // 1. Confirm work note.
    fireEvent.click(screen.getByRole('button', { name: 'Confirm Work note as my work' }));
    await waitFor(() =>
      expect(runAction).toHaveBeenCalledWith(
        '/projects/project_1/work-record/notes/confirm',
        { note_id: 'note_1' },
        expect.any(Object),
      ),
    );

    // 2. Confirm ambiguous proofreading edit as rewritten (with checked_draft_sha256 bound).
    fireEvent.click(screen.getByRole('button', { name: 'Confirm rewritten' }));
    await waitFor(() =>
      expect(runAction).toHaveBeenCalledWith(
        '/projects/project_1/work-record/proofread/confirm',
        expect.objectContaining({
          pass_id: 'pass_1',
          decisions_json: JSON.stringify({ ed_1: 'rewritten' }),
          checked_draft_sha256: 'a'.repeat(64),
        }),
        expect.any(Object),
      ),
    );
    // Recomputed pass summary & spoken_summary stay up-to-date (#10).
    expect(
      screen.getByText(/1 adopted, 1 rejected, 1 rewritten, 0 ambiguous\./),
    ).toBeInTheDocument();

    // 3. Acknowledge both ackable findings (quotation mismatch + missing chat evidence) and verify focus lands on reason input (#16).
    const ackTriggers = screen.getAllByRole('button', { name: 'Acknowledge with reason' });
    expect(ackTriggers.length).toBe(2);

    fireEvent.click(ackTriggers[0]);
    const reasonInput = screen.getByLabelText(/Reason for acknowledging/i);
    expect(reasonInput).toHaveFocus();
    fireEvent.change(reasonInput, {
      target: { value: 'Intentional test paraphrase' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save acknowledgment' }));
    await waitFor(() => expect(ackSpy).toHaveBeenCalledTimes(1));

    // Second ack trigger.
    fireEvent.click(screen.getByRole('button', { name: 'Acknowledge with reason' }));
    fireEvent.change(screen.getByLabelText(/Reason for acknowledging/i), {
      target: { value: 'Reviewed local CLI notes directly' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save acknowledgment' }));
    await waitFor(() => expect(ackSpy).toHaveBeenCalledTimes(2));

    // All blocking items resolved -> Ready (soft gate)!
    await waitFor(() => expect(screen.getByText('Ready (soft gate)')).toBeInTheDocument());

    // Reopening one acknowledged finding flips ready back to review recommended.
    const reopenButtons = screen.getAllByRole('button', { name: 'Reopen finding' });
    fireEvent.click(reopenButtons[0]);
    await waitFor(() => expect(ackSpy).toHaveBeenCalledTimes(3));
    await waitFor(() =>
      expect(screen.getByText('Review recommended (soft gate)')).toBeInTheDocument(),
    );
  });

  it('hides draft upload controls when project is archived', () => {
    render(
      <PreSubmissionCheckSection
        project={{ id: 'project_1', title: 'Archived Essay', archived: true }}
        workRecord={{}}
        initialReport={null}
        busy={false}
        runAction={vi.fn()}
        announceStatus={vi.fn()}
        announceError={vi.fn()}
      />,
    );

    expect(
      screen.getByText(
        /This project is archived\. Restore it before running a new ready-to-submit check\./i,
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Run ready-to-submit check' }),
    ).not.toBeInTheDocument();
  });

  it('focuses report heading deterministically on submit and flags stale report when workRecord changes externally', async () => {
    const cleanReport = {
      ...buildSampleReport(),
      ready: true,
      findings: [],
      counts: {
        total_quotations: 1,
        quotation_open_discrepancies: 0,
        proofread_pass_count: 0,
        proofread_ambiguous_count: 0,
        pending_work_note_count: 0,
        agent_cli_action_count: 0,
        linked_conversation_count: 0,
        external_chat_attachment_count: 0,
        blocking_count: 0,
        acknowledged_count: 0,
      },
      disclosure_draft: {
        text: 'This draft reports no generative AI assistance. Only author-written prose was checked.',
        sentence_count: 2,
        course_ai_level: '',
        include_assistive_technology_disclosure: false,
      },
    };
    const nextWorkRecord = {
      entries: [{ seq: 1, content_hash: 'hash_manual_1' }],
      verification: { entry_count: 1, head_hash: 'hash_manual_1' },
      pending_work_notes: [],
      linked_conversations: [],
      evidence_attachments: [],
      proofreading_passes: [],
    };
    const baseProject = {
      id: 'project_1',
      title: 'Harbor Essay',
      archived: false,
      work_record_enabled: true,
      include_assistive_technology_disclosure: false,
    };

    const runAction = vi.fn(
      async (_path: string, _fields: Fields, options?: { onSuccess?: (page: UiPage) => void }) => {
        const page: UiPage = {
          page: 'project',
          title: 'Harbor Essay',
          nav: 'projects',
          data: {
            project: baseProject,
            work_record: nextActiveReport === cleanReport ? {} : nextWorkRecord,
            pre_submission_report: nextActiveReport,
            produced_fingerprint: null,
            fingerprint_verification: null,
            message: 'Checked',
            error: '',
          },
        };
        options?.onSuccess?.(page);
        return page;
      },
    );
    let nextActiveReport = cleanReport;

    const { rerender } = render(
      <PreSubmissionCheckSection
        project={baseProject}
        workRecord={{}}
        initialReport={null}
        busy={false}
        runAction={runAction}
        announceStatus={vi.fn()}
        announceError={vi.fn()}
      />,
    );

    fireEvent.change(screen.getByLabelText(/Or paste Markdown \/ plain-text draft/i), {
      target: { value: 'Pure author draft prose.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Run ready-to-submit check' }));

    const reportHeading = await screen.findByRole('heading', {
      name: /Ready-to-submit report:/,
      level: 3,
    });
    expect(reportHeading).toHaveFocus();
    expect(screen.getByText('Ready (soft gate)')).toBeInTheDocument();
    const copyBtn = screen.getByRole('button', { name: 'Copy AI disclosure' });
    expect(copyBtn).toBeEnabled();

    // External work-record mutation (e.g. Manual AI entry added in WorkRecordSection) drops initialReport -> null and updates workRecord.
    rerender(
      <PreSubmissionCheckSection
        project={baseProject}
        workRecord={nextWorkRecord}
        initialReport={null}
        busy={false}
        runAction={runAction}
        announceStatus={vi.fn()}
        announceError={vi.fn()}
      />,
    );

    expect(screen.getByText('Stale — re-run check')).toBeInTheDocument();
    expect(
      screen.getByText(/Work record changed since this check — re-run before exporting\./i),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Copy AI disclosure' })).toBeDisabled();

    // Re-running check with matching workRecord clears the stale warning and re-enables Copy AI disclosure.
    nextActiveReport = {
      ...cleanReport,
      disclosure_draft: {
        ...cleanReport.disclosure_draft,
        text: 'This draft records one manual AI note. Review before exporting.',
      },
    };
    fireEvent.click(screen.getByRole('button', { name: 'Re-run check' }));
    rerender(
      <PreSubmissionCheckSection
        project={baseProject}
        workRecord={nextWorkRecord}
        initialReport={null}
        busy={false}
        runAction={runAction}
        announceStatus={vi.fn()}
        announceError={vi.fn()}
      />,
    );

    await waitFor(() => expect(screen.getByText('Ready (soft gate)')).toBeInTheDocument());
    expect(screen.getByRole('button', { name: 'Copy AI disclosure' })).toBeEnabled();
  });

  it('displays footnote findings with verified metadata, acknowledges mismatches to Ready, and reopens advisory findings as non-blocking', async () => {
    const fnMismatchFinding: JsonObject = {
      finding_id: 'fn_1',
      section: 'footnotes',
      kind: 'footnote_fact_mismatch',
      severity: 'high',
      severity_rank: 20,
      blocking: true,
      blocks_when_open: true,
      acknowledged: false,
      acknowledgment: null,
      expired_acknowledgment: null,
      title: 'Footnote bibliographic mismatch — Footnote 7',
      summary: 'Note 7 says 1997; the copy you quoted is the 2nd edition, 2004 (verified).',
      remediation: ['Update the footnote or acknowledge with a reason.'],
      remediation_kind: 'acknowledge_only',
      metadata_verification: 'verified',
      metadata_verification_label: 'Verified library metadata',
      target: {
        note_text: 'Elena Vance, River Chronicles (Harbor Press, 1997), 42.',
        finding_kind: 'footnote_fact_mismatch',
        target_key: 'footnote:footnote:7',
        target_sha256: '1'.repeat(64),
        metadata_verification: 'verified',
        metadata_verification_label: 'Verified library metadata',
        field_comparisons: [
          {
            field: 'year',
            status: 'mismatch',
            library_metadata_status: 'verified',
            library_metadata_label: 'Verified',
            message: 'Note 7 says 1997; the copy you quoted is the 2nd edition, 2004 (verified).',
          },
        ],
        candidates: [],
      },
    };
    const fnUncertainFinding: JsonObject = {
      finding_id: 'fn_2',
      section: 'footnotes',
      kind: 'footnote_match_uncertain',
      severity: 'warning',
      severity_rank: 45,
      blocking: false,
      blocks_when_open: false,
      acknowledged: true,
      acknowledgment: {
        acknowledgment_id: 'psa_unc_1',
        reason: 'Reviewed edition manually.',
      },
      expired_acknowledgment: null,
      title: 'Footnote source match uncertain — Footnote 8',
      summary: 'Uncertain match (not reported as an error): multiple editions match.',
      remediation: ['Check which library copy this note cites.'],
      remediation_kind: 'acknowledge_only',
      metadata_verification: 'not_applicable',
      metadata_verification_label: '',
      target: {
        note_text: 'Elena Vance, River Chronicles, 45.',
        finding_kind: 'footnote_match_uncertain',
        target_key: 'footnote:footnote:8',
        target_sha256: '2'.repeat(64),
        candidates: [
          {
            work_id: 'w1',
            title: 'River Chronicles (1st)',
            author: 'Elena Vance',
            edition: '1st edition',
            year: '1997',
          },
          {
            work_id: 'w2',
            title: 'River Chronicles (2nd)',
            author: 'Elena Vance',
            edition: '2nd edition',
            year: '2004',
          },
        ],
      },
    };

    const reportWithFootnotes = buildSampleReport({
      counts: {
        total_findings: 2,
        blocking_count: 1,
        acknowledged_count: 1,
        expired_acknowledgment_count: 0,
        total_quotations: 1,
        quotation_open_discrepancies: 0,
        quotation_acknowledged: 0,
        total_footnotes: 3,
        footnote_open_mismatches: 1,
        footnote_uncertain_count: 0,
        footnote_not_in_library_count: 1,
        footnote_matched_verified_count: 0,
        footnote_matched_unverified_count: 0,
        footnote_acknowledged: 1,
        proofread_pass_count: 0,
        pending_work_note_count: 0,
        agent_cli_action_count: 0,
        manual_ai_count: 0,
        linked_conversation_count: 0,
        external_chat_attachment_count: 0,
        process_evidence_attachment_count: 0,
        read_aloud_count: 0,
      },
      findings: [fnMismatchFinding, fnUncertainFinding],
      sections: {
        quotations: {},
        footnotes: { total_notes: 3, receipts_unavailable: false },
        proofreading: { pass_count: 0, passes: [] },
        work_notes: { pending_count: 0 },
        record_completeness: {
          agent_cli_action_count: 0,
          proofread_pass_count: 0,
          manual_ai_count: 0,
          linked_conversation_count: 0,
          external_chat_attachment_count: 0,
          read_aloud_count: 0,
          has_ai_assistance: false,
        },
      },
    });

    vi.spyOn(api, 'apiQuotationAck').mockImplementation(async (path: string) => {
      if (path.endsWith('/acknowledge')) {
        return {
          ok: true,
          message: 'Acknowledged footnote mismatch.',
          acknowledgment: {
            acknowledgment_id: 'psa_mis_1',
            reason: 'Using 1997 pagination intentionally.',
          },
          acknowledgments: [],
          work_record_entry: null,
        };
      }
      return {
        ok: true,
        message: 'Reopened uncertain footnote finding.',
        acknowledgment: { acknowledgment_id: 'psa_unc_1' },
        acknowledgments: [],
        work_record_entry: null,
      };
    });

    render(
      <MemoryRouter>
        <PreSubmissionCheckSection
          project={{
            id: 'project_1',
            title: 'Harbor Essay',
            archived: false,
            include_assistive_technology_disclosure: false,
          }}
          workRecord={{}}
          initialReport={reportWithFootnotes}
          busy={false}
          runAction={vi.fn().mockResolvedValue(undefined)}
          announceStatus={vi.fn()}
          announceError={vi.fn()}
        />
      </MemoryRouter>,
    );

    expect(screen.getByText('Verified library metadata')).toBeInTheDocument();
    expect(screen.getByText(/Footnotes checked/i)).toBeInTheDocument();
    expect(screen.getByText(/1 not checked \(not in your library\)/i)).toBeInTheDocument();

    // Candidate library copies on uncertain footnote findings link directly to their book records
    const cand1Link = screen.getByRole('link', { name: 'River Chronicles (1st)' });
    const cand2Link = screen.getByRole('link', { name: 'River Chronicles (2nd)' });
    expect(cand1Link).toHaveAttribute('href', '/books/w1');
    expect(cand2Link).toHaveAttribute('href', '/books/w2');

    // Acknowledge the blocking footnote mismatch -> report becomes Ready (soft gate)
    fireEvent.click(screen.getByRole('button', { name: 'Acknowledge with reason' }));
    fireEvent.change(screen.getByLabelText('Reason for acknowledging'), {
      target: { value: 'Using 1997 pagination intentionally.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save acknowledgment' }));
    await waitFor(() => {
      expect(screen.getByText('Ready (soft gate)')).toBeInTheDocument();
    });

    // Reopen the acknowledged uncertain match -> MUST stay Ready (Advisory, non-blocking)!
    const reopenButtons = screen.getAllByRole('button', { name: 'Reopen finding' });
    fireEvent.click(reopenButtons[1]);
    await waitFor(() => {
      expect(screen.getByText('Advisory')).toBeInTheDocument();
    });
    expect(screen.getByText('Ready (soft gate)')).toBeInTheDocument();
  });
});

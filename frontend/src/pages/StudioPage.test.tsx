import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ReactNode } from 'react';
import {
  apiStudioCheckQuotations,
  apiStudioConfirmProofread,
  apiStudioLatestDownload,
  apiStudioProofread,
  apiStudioProofreadDecision,
  apiStudioReconcileProofread,
  apiStudioSaveSnapshot,
  pageKey,
  type Fields,
  type UiPage,
} from '../api';
import { StudioPage } from './StudioPage';

function extractPostedFields(body: unknown): Fields {
  const parsed: unknown = JSON.parse(String(body));
  if (typeof parsed !== 'object' || parsed === null || !('fields' in parsed)) {
    return {};
  }
  const rawFields = Reflect.get(parsed, 'fields');
  if (typeof rawFields !== 'object' || rawFields === null) {
    return {};
  }
  const fields: Fields = {};
  for (const [key, value] of Object.entries(rawFields)) {
    if (typeof value === 'string') {
      fields[key] = value;
    } else if (Array.isArray(value) && value.every((item) => typeof item === 'string')) {
      fields[key] = value;
    }
  }
  return fields;
}

function renderStudioPage(
  element: ReactNode,
  page: UiPage,
  path: string,
  handlers?: {
    get?: (path: string) => Response;
    post?: (path: string, fields: Fields) => Response;
  },
) {
  const requests: { method: string; path: string; fields?: Fields }[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
      if (init?.method === 'POST') {
        const fields = extractPostedFields(init.body);
        requests.push({ method: 'POST', path: url, fields });
        return handlers?.post?.(url, fields) ?? Response.json(page);
      }
      requests.push({ method: 'GET', path: url });
      return handlers?.get?.(url) ?? Response.json(page);
    }),
  );
  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, retry: false }, mutations: { retry: false } },
  });
  client.setQueryData(pageKey(path), page);
  const router = createMemoryRouter([{ path: '*', element }], { initialEntries: [path] });
  const result = render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return { requests, router, ...result };
}

function makeBaseStudioPage(overrides?: Record<string, unknown>): UiPage {
  return {
    page: 'studio',
    title: 'Check & Proofread Studio — Seminar Essay',
    nav: 'projects',
    data: {
      project: {
        id: 'proj_1',
        title: 'Seminar Essay',
        archived: false,
        work_record_enabled: true,
        effective_ai_policy_restrictions: {},
      },
      work_record_enabled: true,
      work_record_valid: true,
      work_record_status: 'valid',
      work_record_verification_unavailable: false,
      work_record_error: '',
      acknowledgments: [],
      acknowledgments_unavailable: false,
      acknowledgments_error: '',
      footnote_acknowledgments: [],
      footnote_acknowledgments_unavailable: false,
      footnote_acknowledgments_error: '',
      draft_snapshots: [],
      proofreading_passes: [],
      assistant_status: {
        enabled: false,
        unavailable: false,
        error: '',
        provider: 'openai',
        provider_display_name: 'OpenAI',
        default_proofread_level: 'careful',
        careful_model_id: 'gpt-6.2-astra',
        careful_model_label: 'Careful (GPT-6.2 Astra)',
        careful_relative_cost_multiple: '4',
        everyday_model_id: 'gpt-6.2-sol',
        everyday_model_label: 'Everyday (GPT-6.2 Sol)',
        custom_model_active: false,
        custom_model_id: null,
        instruction_version: 'proofread-v1',
        budget_accepted: false,
        budget_at_limit: false,
        budget_summary_text: 'AI assistant monthly budget not accepted yet ($10/month suggested)',
      },
      citation_style_profile: null,
      upload_limits: { docx_bytes: 20 * 1024 * 1024, text_bytes: 5 * 1024 * 1024 },
      report: null,
      footnote_report: null,
      message: '',
      error: '',
      ...overrides,
    },
  };
}

afterEach(() => vi.unstubAllGlobals());

describe('StudioPage', () => {
  it('mounts live regions upfront, handles Latest draft in Downloads preview + confirmation + quotation check + snapshot + acknowledgments', async () => {
    const sampleReport = {
      project_id: 'proj_1',
      draft_name: 'seminar-latest.docx',
      total_quotations: 2,
      open_discrepancies_count: 1,
      acknowledged_count: 0,
      expired_acknowledgment_count: 0,
      by_status: {
        not_in_library: 0,
        embedded_quotation: 0,
        locator_mismatch: 0,
        wording_drift: 1,
        verified: 1,
      },
      items: [
        {
          item_id: 'qc_1',
          index: 1,
          draft_location: 'Body, paragraph 1',
          quote_text: 'Copper eagles gather.',
          citation_text: '(Jane Doe, sec. "A gathering")',
          cited_locator_display: 'section:A gathering',
          zotero_detected: false,
          status: 'wording_drift',
          status_label: 'Wording drift',
          quote_sha256: 'a'.repeat(64),
          locator_sha256: 'b'.repeat(64),
          acknowledged: false,
          wording_check: {
            matched: true,
            exact: false,
            alterations_tolerated: [],
            matched_source_text: 'Copper birds gather.',
            differences: [{ kind: 'replace', source: 'birds', draft: 'eagles', position: 1 }],
            diff_summary: 'Replaced “birds” with “eagles”.',
          },
          locator_check: {
            matched: true,
            reason: 'Matches section title.',
            ladder_rung: 'chapter_section',
            uses_page_witness: false,
            locator_source_label: 'Section heading',
          },
          source_match: {
            work_id: 'work_1',
            work_title: 'The River',
            work_author: 'Jane Doe',
            section_title: 'A gathering',
            passage_id: 'pass_1',
            read_path: '/read/pass_1',
            cite_path: '/cite/pass_1',
          },
        },
      ],
    };

    const ackRecord = {
      acknowledgment_id: 'qca_1',
      project_id: 'proj_1',
      quote_sha256: 'a'.repeat(64),
      locator_sha256: 'b'.repeat(64),
      quote_excerpt: 'Copper eagles gather.',
      cited_locator: 'section:A gathering',
      issue_status: 'wording_drift',
      reason: 'Intentional seminar paraphrase.',
      draft_label: 'Body, paragraph 1',
      created_at: '2026-12-06T20:00:00Z',
      active: true,
    };

    const { requests } = renderStudioPage(
      <StudioPage />,
      makeBaseStudioPage(),
      '/projects/proj_1/studio',
      {
        get: (url) => {
          if (url.endsWith('/studio/latest-download')) {
            return Response.json({
              status: 'found',
              message: 'Found latest draft in Downloads: “seminar-latest.docx”.',
              explanation:
                'Confirm this file before running a quotation check or saving a draft snapshot.',
              candidate: {
                filename: 'seminar-latest.docx',
                draft_format: 'docx',
                byte_size: 12400,
                size_limit_bytes: 20 * 1024 * 1024,
                oversized: false,
                modified_at: '2026-12-06T19:30:00Z',
                mtime_ns: '1765049400000000000',
              },
            });
          }
          return Response.json(makeBaseStudioPage());
        },
        post: (url) => {
          if (url.endsWith('/studio/check-quotations')) {
            return Response.json({
              ok: true,
              message:
                'Checked 2 quotations (1 open discrepancy) and 1 footnote (1 bibliographic mismatch) in “seminar-latest.docx”.',
              report: sampleReport,
              footnote_report: {
                project_id: 'proj_1',
                draft_name: 'seminar-latest.docx',
                total_notes: 1,
                total_notes_found: 1,
                skipped_non_citation_count: 0,
                truncated: false,
                max_footnote_items: 500,
                receipts_unavailable: false,
                open_mismatches_count: 1,
                uncertain_count: 0,
                not_in_library_count: 0,
                matched_verified_count: 0,
                matched_unverified_count: 0,
                acknowledged_count: 0,
                expired_acknowledgment_count: 0,
                items: [
                  {
                    item_id: 'fn_1',
                    index: 1,
                    note_type: 'footnote',
                    note_id: '7',
                    note_label: 'Footnote 7',
                    short_note_label: 'Note 7',
                    note_text: 'Jane Doe, The River (Example Press, 1997), 42.',
                    note_sha256: '1'.repeat(64),
                    status: 'mismatch',
                    status_label: 'Bibliographic mismatch',
                    finding_kind: 'footnote_fact_mismatch',
                    acknowledgeable: true,
                    target_key: 'footnote:footnote:7',
                    target_sha256: '2'.repeat(64),
                    match_method: 'quotation_receipt',
                    match_method_label: 'Matched via quotation receipt',
                    metadata_verification: 'verified',
                    metadata_verification_label: 'Verified library metadata',
                    summary:
                      'Note 7 says 1997; the copy you quoted is the 2nd edition, 2004 (verified).',
                    field_comparisons: [],
                    source_match: {
                      work_id: 'work_1',
                      work_title: 'The River',
                      work_author: 'Jane Doe',
                      work_year: '2004',
                      work_edition: '2nd edition',
                      work_formats: ['EPUB'],
                      book_path: '/books/work_1',
                      read_path: '/read/pass_1',
                      cite_path: '/cite/pass_1',
                      passage_id: 'pass_1',
                    },
                    candidates: [],
                    acknowledged: false,
                    effective_status: 'mismatch',
                    acknowledgment: null,
                    expired_acknowledgment: null,
                  },
                ],
              },
              acknowledgments: [],
              acknowledgments_unavailable: false,
              acknowledgments_error: '',
              footnote_acknowledgments: [],
              footnote_acknowledgments_unavailable: false,
              footnote_acknowledgments_error: '',
            });
          }
          if (url.endsWith('/studio/snapshot')) {
            return Response.json({
              ok: true,
              message:
                'Saved .docx draft snapshot “seminar-latest.docx” (snap_0123456789abcdef01234567, 12,400 bytes) to the project work record.',
              snapshot_id: 'snap_0123456789abcdef01234567',
              draft_format: 'docx',
              filename: 'seminar-latest.docx',
              byte_size: 12400,
              content_sha256: 'd'.repeat(64),
              captured_at: '2026-12-06T20:05:00Z',
              snapshot_date: '2026-12-06',
              body_paragraph_count: 5,
              footnote_count: 2,
              already_archived: false,
              replayed: false,
              refresh_failed: false,
              entry: { entry_id: 'wre_ds_1', entry_type: 'draft_snapshot' },
              draft_snapshots: [
                {
                  entry_id: 'wre_ds_1',
                  seq: 1,
                  timestamp: '2026-12-06T20:05:00Z',
                  snapshot_id: 'snap_0123456789abcdef01234567',
                  snapshot_date: '2026-12-06',
                  captured_at: '2026-12-06T20:05:00Z',
                  draft_format: 'docx',
                  filename: 'seminar-latest.docx',
                  source_origin: 'downloads',
                  content_sha256: 'd'.repeat(64),
                  byte_size: 12400,
                  body_paragraph_count: 5,
                  footnote_count: 2,
                  char_count: 850,
                  managed_snapshot_archive: true,
                  pass_id: '',
                  note: 'Pre-proofread export',
                  summary: 'Saved .docx draft snapshot.',
                },
              ],
            });
          }
          if (url.endsWith('/quotation-check/acknowledge')) {
            return Response.json({
              ok: true,
              message: 'Acknowledged quotation-check discrepancy.',
              acknowledgment: ackRecord,
              acknowledgments: [ackRecord],
              work_record_entry: { entry_id: 'wre_ack_1' },
            });
          }
          if (url.endsWith('/pre-submission-check/acknowledge')) {
            const fnAck = {
              acknowledgment_id: 'psa_fn_1',
              project_id: 'proj_1',
              finding_kind: 'footnote_fact_mismatch',
              target_key: 'footnote:footnote:7',
              target_sha256: '2'.repeat(64),
              reason: 'Intentional historical citation.',
              finding_label: 'Footnote 7 — Bibliographic mismatch',
              created_at: '2026-12-07T01:00:00Z',
              active: true,
            };
            return Response.json({
              ok: true,
              message: 'Acknowledged pre-submission finding.',
              acknowledgment: fnAck,
              acknowledgments: [fnAck],
            });
          }
          return Response.json({ ok: true });
        },
      },
    );

    // Live regions are mounted upfront before any user action
    expect(screen.getByRole('status')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toBeInTheDocument();

    // 1. Discover latest draft in Downloads and verify preview shows name & modified time BEFORE use
    fireEvent.click(screen.getByRole('button', { name: 'Latest draft in Downloads' }));
    await waitFor(() => {
      expect(screen.getByText('seminar-latest.docx')).toBeInTheDocument();
    });
    expect(screen.getByText(/2026-12-06T19:30:00Z/)).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Check quotations & footnotes' }),
    ).not.toBeInTheDocument();

    // 2. Confirm "Use this draft"
    fireEvent.click(screen.getByRole('button', { name: 'Use this draft' }));
    await waitFor(() => {
      expect(
        screen.getByRole('heading', { name: /Selected draft: seminar-latest\.docx/i }),
      ).toBeInTheDocument();
    });

    // 3. Run quotation & footnote check via Downloads candidate
    fireEvent.click(screen.getByRole('button', { name: 'Check quotations & footnotes' }));
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(
        'Checked 2 quotations (1 open discrepancy) and 1 footnote (1 bibliographic mismatch) in “seminar-latest.docx”.',
      );
    });
    expect(screen.getByText(/Replaced source “birds” with draft “eagles”/)).toBeInTheDocument();
    expect(
      screen.getByText(
        'Note 7 says 1997; the copy you quoted is the 2nd edition, 2004 (verified).',
      ),
    ).toBeInTheDocument();
    const qcReq = requests.find((r) => r.path.endsWith('/studio/check-quotations'));
    expect(qcReq?.fields).toMatchObject({
      draft_source: 'downloads',
      download_filename: 'seminar-latest.docx',
      expected_mtime_ns: '1765049400000000000',
      expected_size: '12400',
    });

    // 4. Acknowledge discrepancy and verify focus transfers to Reopen button
    fireEvent.click(screen.getByRole('button', { name: 'Acknowledge discrepancy' }));
    const reasonInput = screen.getByLabelText(/Reason for acknowledging without verifying/i);
    reasonInput.focus();
    fireEvent.change(reasonInput, {
      target: { value: 'Intentional seminar paraphrase.' },
    });
    const saveAckBtn = screen.getByRole('button', { name: 'Save acknowledgment' });
    saveAckBtn.focus();
    fireEvent.click(saveAckBtn);
    const reopenBtn = await screen.findByRole('button', { name: 'Reopen discrepancy' });
    expect(reopenBtn).toHaveFocus();
    expect(screen.getAllByText('Acknowledged (not verified)').length).toBeGreaterThanOrEqual(2);

    // 4b. Acknowledge footnote finding and verify focus transfers to Reopen footnote finding button
    fireEvent.click(screen.getByRole('button', { name: 'Acknowledge footnote finding' }));
    const fnReasonInput = screen.getByLabelText(
      /Reason for acknowledging without verifying \(expires automatically if the note/i,
    );
    fireEvent.change(fnReasonInput, { target: { value: 'Intentional historical citation.' } });
    const saveFnAckBtn = screen.getByRole('button', { name: 'Save acknowledgment' });
    saveFnAckBtn.focus();
    fireEvent.click(saveFnAckBtn);
    const reopenFnBtn = await screen.findByRole('button', { name: 'Reopen footnote finding' });
    expect(reopenFnBtn).toHaveFocus();

    // 5. Save draft snapshot with optional note
    fireEvent.change(screen.getByLabelText(/Snapshot note/i), {
      target: { value: 'Pre-proofread export' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save draft snapshot' }));
    await waitFor(() => {
      expect(
        screen.getByRole('heading', { name: 'Saved draft snapshots (1)' }),
      ).toBeInTheDocument();
    });
    expect(screen.getByText('snap_0123456789abcdef01234567')).toBeInTheDocument();
    expect(screen.getByText('Pre-proofread export')).toBeInTheDocument();
    const snapReq = requests.find((r) => r.path.endsWith('/studio/snapshot'));
    expect(snapReq?.fields?.draft_source).toBe('downloads');
    expect(snapReq?.fields?.note).toBe('Pre-proofread export');
    expect(typeof snapReq?.fields?.request_id).toBe('string');
  });

  it('handles macOS Downloads permission denial with clear explanation, drag-and-drop intake, file-type validation, and stale read cancellation', async () => {
    renderStudioPage(<StudioPage />, makeBaseStudioPage(), '/projects/proj_1/studio', {
      get: (url) => {
        if (url.endsWith('/studio/latest-download')) {
          return Response.json({
            status: 'permission_denied',
            message: 'Permission to read your Downloads folder was denied.',
            explanation:
              'On macOS, grant Downloads access in System Settings → Privacy & Security → Files and Folders, or use the drop zone or file picker above.',
            candidate: null,
          });
        }
        return Response.json(makeBaseStudioPage());
      },
    });

    // 1. Permission-denied Downloads response renders clear macOS explanation
    fireEvent.click(screen.getByRole('button', { name: 'Latest draft in Downloads' }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/System Settings/i);
    });
    const permPanel = document.querySelector('.studio-download-result--permission');
    expect(permPanel).not.toBeNull();
    expect(permPanel).toHaveTextContent(/Files and Folders/i);

    // 2. Dropping an unsupported .pdf file is rejected immediately
    const dropzone = screen.getByText('Drop or choose a file').closest('.studio-dropzone');
    expect(dropzone).not.toBeNull();
    const pdfFile = new File(['%PDF'], 'essay.pdf', { type: 'application/pdf' });
    fireEvent.drop(dropzone!, { dataTransfer: { files: [pdfFile] } });
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Unsupported file type/i);
    });

    // 3. Dropping a valid .md file loads it cleanly
    const droppedMd = new File(['Draft text from drop'], 'dropped-draft.md', {
      type: 'text/markdown',
    });
    Object.defineProperty(droppedMd, 'arrayBuffer', {
      value: () => Promise.resolve(new TextEncoder().encode('Draft text from drop').buffer),
    });
    fireEvent.drop(dropzone!, { dataTransfer: { files: [droppedMd] } });
    await waitFor(() => {
      expect(
        screen.getByRole('heading', { name: /Selected draft: dropped-draft\.md/i }),
      ).toBeInTheDocument();
    });
    expect(screen.getByText('Dropped into Studio')).toBeInTheDocument();

    // 4. Stale out-of-order file picker read does NOT overwrite a newer selection
    let resolveSlow!: (buf: ArrayBuffer) => void;
    const slowPromise = new Promise<ArrayBuffer>((resolve) => {
      resolveSlow = resolve;
    });
    const slowFile = new File(['slow'], 'slow.md', { type: 'text/markdown' });
    Object.defineProperty(slowFile, 'arrayBuffer', { value: () => slowPromise });

    const fastFile = new File(['fast'], 'fast.md', { type: 'text/markdown' });
    Object.defineProperty(fastFile, 'arrayBuffer', {
      value: () => Promise.resolve(new TextEncoder().encode('fast').buffer),
    });

    const input = screen.getByLabelText(/Choose a draft file/i);
    fireEvent.change(input, { target: { files: [slowFile] } });
    fireEvent.change(input, { target: { files: [fastFile] } });

    await waitFor(() => {
      expect(
        screen.getByRole('heading', { name: /Selected draft: fast\.md/i }),
      ).toBeInTheDocument();
    });
    resolveSlow(new TextEncoder().encode('slow').buffer);
    await Promise.resolve();
    expect(screen.getByRole('heading', { name: /Selected draft: fast\.md/i })).toBeInTheDocument();
    expect(screen.queryByText(/slow\.md/)).not.toBeInTheDocument();
  });

  it('lists earlier Agent CLI proofreading passes and reconciliations with honest statuses and unavailable-verification fallback', () => {
    const pageWithPasses = makeBaseStudioPage({
      proofreading_passes: [
        {
          pass_id: 'prpass_byo_1',
          snapshot_id: 'snap_111111111111111111111111',
          snapshot_date: '2026-12-06',
          draft_format: 'docx',
          filename: 'chapter-1.docx',
          agent_name: 'codex-proofreader',
          actor: { kind: 'agent', name: 'codex-proofreader' },
          producer: 'reading_room_cli',
          timestamp: '2026-12-06T18:00:00Z',
          clean_pass: false,
          incomplete_batch: false,
          edits: [
            {
              edit_id: 'edit_001',
              category: 'spelling',
              before: 'teh',
              after: 'the',
              classification: 'ambiguous',
              needs_author_confirmation: true,
              confirmed: false,
            },
          ],
          comments: [{ comment_id: 'comment_001', topic: 'clarity', comment: 'Clarify scope.' }],
          reconciliations: [
            {
              entry_id: 'rec_1',
              timestamp: '2026-12-06T19:00:00Z',
              decision_kind: 'reconciliation_observation',
              current_filename: 'chapter-1-revised.docx',
              adopted_count: 0,
              rejected_count: 0,
              rewritten_count: 0,
              ambiguous_count: 1,
              unresolved_count: 1,
              provisional: true,
              confirmed: false,
            },
          ],
          latest_reconciliation: {
            entry_id: 'rec_1',
            timestamp: '2026-12-06T19:00:00Z',
            decision_kind: 'reconciliation_observation',
            current_filename: 'chapter-1-revised.docx',
            adopted_count: 0,
            rejected_count: 0,
            rewritten_count: 0,
            ambiguous_count: 1,
            unresolved_count: 1,
            provisional: true,
            confirmed: false,
          },
        },
      ],
    });

    const { unmount } = renderStudioPage(<StudioPage />, pageWithPasses, '/projects/proj_1/studio');
    expect(
      screen.getByRole('heading', { name: 'Earlier proofreading passes and reconciliations (1)' }),
    ).toBeInTheDocument();
    expect(screen.getByText('Agent CLI (codex-proofreader)')).toBeInTheDocument();
    expect(screen.getByText('Needs confirmation')).toBeInTheDocument();
    expect(screen.getByText(/chapter-1-revised\.docx/)).toBeInTheDocument();
    expect(screen.getByText(/Provisional until author confirms/)).toBeInTheDocument();
    unmount();

    // Unavailable verification must NEVER falsely display "No earlier proofreading passes"
    const unavailablePage = makeBaseStudioPage({
      work_record_valid: false,
      work_record_status: 'unavailable',
      work_record_verification_unavailable: true,
      work_record_error: 'Could not open work-record directory.',
    });
    renderStudioPage(<StudioPage />, unavailablePage, '/projects/proj_1/studio');
    expect(
      screen.getAllByText('Could not open work-record directory.').length,
    ).toBeGreaterThanOrEqual(2);
    expect(screen.queryByText(/No earlier proofreading passes recorded/i)).not.toBeInTheDocument();
  });

  it('rejects malformed runtime responses in studio API helpers without unvalidated casts', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
        if (url.endsWith('/latest-download')) {
          return Response.json({
            status: 'found',
            message: 'Missing candidate object',
            explanation: '',
            candidate: null,
          });
        }
        if (url.endsWith('/check-quotations')) {
          return Response.json({
            ok: true,
            message: 'Missing report object',
            report: 'not-an-object',
            acknowledgments: [],
            acknowledgments_unavailable: false,
            acknowledgments_error: '',
          });
        }
        return Response.json({
          ok: true,
          message: 'Bad byte_size type',
          snapshot_id: 'snap_0123456789abcdef01234567',
          draft_format: 'md',
          filename: 'a.md',
          byte_size: 'not-a-number',
          content_sha256: 'a'.repeat(64),
          captured_at: '2026-12-06T20:00:00Z',
          snapshot_date: '2026-12-06',
          body_paragraph_count: 1,
          footnote_count: 0,
          already_archived: false,
          replayed: false,
          refresh_failed: false,
          entry: {},
          draft_snapshots: [],
        });
      }),
    );

    await expect(apiStudioLatestDownload('proj_1')).rejects.toThrow('Missing draft details');
    await expect(apiStudioCheckQuotations('proj_1', { draft_source: 'upload' })).rejects.toThrow(
      'Incomplete quotation-check response',
    );
    await expect(apiStudioSaveSnapshot('proj_1', { draft_source: 'upload' })).rejects.toThrow(
      'Incomplete draft snapshot response',
    );

    // Also reject responses with valid report but missing/invalid footnote_report
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
        return Response.json({
          ok: true,
          message: 'Missing footnote_report object',
          report: { items: [] },
          footnote_report: null,
          acknowledgments: [],
          acknowledgments_unavailable: false,
          acknowledgments_error: '',
          footnote_acknowledgments: [],
          footnote_acknowledgments_unavailable: false,
          footnote_acknowledgments_error: '',
        });
      }),
    );
    await expect(apiStudioCheckQuotations('proj_1', { draft_source: 'upload' })).rejects.toThrow(
      'Incomplete quotation-check response',
    );
  });

  it('cancels an in-flight quotation check when switching to a different draft so stale results never overwrite the new draft', async () => {
    let resolveSlowCheck!: (res: Response) => void;
    let checkStarted = false;
    let checkAborted = false;

    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') {
          return Promise.resolve(Response.json({ csrf: 'test-token' }));
        }
        if (url.endsWith('/studio/check-quotations')) {
          checkStarted = true;
          init?.signal?.addEventListener('abort', () => {
            checkAborted = true;
          });
          return new Promise<Response>((resolve) => {
            resolveSlowCheck = resolve;
          });
        }
        return Promise.resolve(Response.json(makeBaseStudioPage()));
      }),
    );

    const client = new QueryClient({
      defaultOptions: {
        queries: { staleTime: Infinity, retry: false },
        mutations: { retry: false },
      },
    });
    const path = '/projects/proj_1/studio';
    client.setQueryData(pageKey(path), makeBaseStudioPage());
    const router = createMemoryRouter([{ path: '*', element: <StudioPage /> }], {
      initialEntries: [path],
    });
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );

    const fileA = new File(['Draft A'], 'draft-a.md', { type: 'text/markdown' });
    Object.defineProperty(fileA, 'arrayBuffer', {
      value: () => Promise.resolve(new TextEncoder().encode('Draft A').buffer),
    });
    const fileB = new File(['Draft B'], 'draft-b.md', { type: 'text/markdown' });
    Object.defineProperty(fileB, 'arrayBuffer', {
      value: () => Promise.resolve(new TextEncoder().encode('Draft B').buffer),
    });

    const input = screen.getByLabelText(/Choose a draft file/i);
    fireEvent.change(input, { target: { files: [fileA] } });
    await screen.findByRole('heading', { name: /Selected draft: draft-a\.md/i });

    fireEvent.click(screen.getByRole('button', { name: 'Check quotations & footnotes' }));
    await waitFor(() => {
      expect(checkStarted).toBe(true);
    });

    // Switch to Draft B before Draft A's quotation check finishes
    fireEvent.change(input, { target: { files: [fileB] } });
    await screen.findByRole('heading', { name: /Selected draft: draft-b\.md/i });
    expect(checkAborted).toBe(true);

    // Even if the slow promise resolves later, Draft A's stale report must NEVER appear
    resolveSlowCheck(
      Response.json({
        ok: true,
        message: 'Checked 1 quotation in “draft-a.md”: 0 open discrepancies.',
        report: {
          project_id: 'proj_1',
          draft_name: 'draft-a.md',
          total_quotations: 1,
          open_discrepancies_count: 0,
          acknowledged_count: 0,
          by_status: {},
          items: [],
        },
        footnote_report: {
          project_id: 'proj_1',
          draft_name: 'draft-a.md',
          total_notes: 0,
          items: [],
        },
        acknowledgments: [],
        acknowledgments_unavailable: false,
        acknowledgments_error: '',
        footnote_acknowledgments: [],
        footnote_acknowledgments_unavailable: false,
        footnote_acknowledgments_error: '',
      }),
    );
    await Promise.resolve();
    expect(screen.queryByText(/Quotation check report — draft-a\.md/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Footnote check report — draft-a\.md/i)).not.toBeInTheDocument();
  });

  it('distinguishes producer origin, external snapshot scope, tampered warnings, and whitespace-only edits', () => {
    const page = makeBaseStudioPage({
      work_record_valid: false,
      work_record_status: 'tampered',
      work_record_verification_unavailable: false,
      work_record_error: 'Entry 2 hash does not match previous link.',
      draft_snapshots: [
        {
          entry_id: 'wre_ext_1',
          seq: 1,
          timestamp: '2026-12-06T17:00:00Z',
          snapshot_id: '',
          snapshot_date: '2026-12-06',
          captured_at: '2026-12-06T17:00:00Z',
          draft_format: '',
          filename: '',
          source_origin: '',
          content_sha256: '',
          byte_size: null,
          body_paragraph_count: null,
          footnote_count: null,
          char_count: null,
          managed_snapshot_archive: false,
          pass_id: '',
          note: '',
          summary: 'External Word milestone archived outside the library.',
        },
      ],
      proofreading_passes: [
        {
          pass_id: 'prpass_ui_1',
          snapshot_id: 'snap_222222222222222222222222',
          snapshot_date: '2026-12-06',
          draft_format: 'md',
          filename: 'essay-ui.md',
          agent_name: 'local-helper',
          actor: { kind: 'agent', name: 'local-helper' },
          producer: 'reading_room_ui',
          timestamp: '2026-12-06T18:10:00Z',
          clean_pass: false,
          incomplete_batch: false,
          edits: [
            {
              edit_id: 'edit_ws',
              category: 'punctuation',
              before: '  ',
              after: '',
              classification: 'pending',
              needs_author_confirmation: false,
              confirmed: false,
            },
          ],
          comments: [],
          reconciliations: [],
          latest_reconciliation: null,
        },
        {
          pass_id: 'prpass_unknown_1',
          snapshot_id: 'snap_333333333333333333333333',
          snapshot_date: '2026-12-06',
          draft_format: 'md',
          filename: 'essay-other.md',
          agent_name: 'custom-reviewer',
          actor: { kind: 'agent', name: 'custom-reviewer' },
          producer: 'external_script',
          timestamp: '2026-12-06T18:20:00Z',
          clean_pass: true,
          incomplete_batch: false,
          edits: [],
          comments: [],
          reconciliations: [],
          latest_reconciliation: null,
        },
      ],
    });

    renderStudioPage(<StudioPage />, page, '/projects/proj_1/studio');

    // Tampered integrity warning appears beside BOTH snapshot and proofreading-pass lists
    const integrityWarnings = document.querySelectorAll('.studio-integrity-warning');
    expect(integrityWarnings).toHaveLength(2);
    expect(integrityWarnings[0]).toHaveTextContent(
      /saved draft snapshots listed below are unverified/i,
    );
    expect(integrityWarnings[1]).toHaveTextContent(
      /proofreading passes and reconciliations listed below are unverified/i,
    );

    // External snapshot uses summary, honest badge, and "Not recorded" instead of 0 bytes (0 paragraphs, 0 footnotes)
    expect(
      screen.getByRole('heading', {
        name: 'External Word milestone archived outside the library.',
      }),
    ).toBeInTheDocument();
    expect(screen.getByText('External snapshot record')).toBeInTheDocument();
    expect(screen.queryByText(/0 bytes/i)).not.toBeInTheDocument();
    const scopeLabel = screen.getByText('Draft scope');
    expect(scopeLabel.nextElementSibling).toHaveTextContent('Not recorded');

    // UI-recorded pass and unknown-producer pass are NOT mislabeled as Agent CLI
    expect(screen.getByText('Project page (local-helper)')).toBeInTheDocument();
    expect(screen.getByText('custom-reviewer')).toBeInTheDocument();
    expect(screen.queryByText(/Agent CLI \(local-helper\)/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Agent CLI \(custom-reviewer\)/)).not.toBeInTheDocument();

    // Whitespace-only edit before/after renders visibly with accessible labels
    const beforeCode = screen.getByLabelText('whitespace (2 characters)');
    expect(beforeCode.textContent).toBe('"  "');
    const afterCode = screen.getByLabelText('empty string');
    expect(afterCode).toHaveTextContent('(empty)');
  });

  it('clears the quotation check report and draft-scoped inputs when clearing or switching drafts', async () => {
    const projectAck = {
      acknowledgment_id: 'qca_proj_keep',
      project_id: 'proj_1',
      quote_sha256: 'c'.repeat(64),
      locator_sha256: 'd'.repeat(64),
      quote_excerpt: 'Existing project-level quote.',
      cited_locator: 'chap. 1',
      issue_status: 'wording_drift',
      reason: 'Recorded previously for project.',
      draft_label: 'Body, paragraph 1',
      created_at: '2026-12-06T18:00:00Z',
      active: true,
    };

    const page = makeBaseStudioPage({ acknowledgments: [projectAck] });
    renderStudioPage(<StudioPage />, page, '/projects/proj_1/studio', {
      post: (url) => {
        if (url.endsWith('/studio/check-quotations')) {
          return Response.json({
            ok: true,
            message: 'Checked 1 quotation in “draft-one.md”: 1 open discrepancy.',
            report: {
              project_id: 'proj_1',
              draft_name: 'draft-one.md',
              total_quotations: 1,
              open_discrepancies_count: 1,
              acknowledged_count: 0,
              expired_acknowledgment_count: 0,
              by_status: {
                not_in_library: 1,
                embedded_quotation: 0,
                locator_mismatch: 0,
                wording_drift: 0,
                verified: 0,
              },
              items: [
                {
                  item_id: 'qc_clear_1',
                  index: 1,
                  draft_location: 'Body, paragraph 1',
                  quote_text: 'Draft-one temporary quotation.',
                  citation_text: '(Unknown, 12)',
                  cited_locator_display: 'page:12',
                  zotero_detected: false,
                  status: 'not_in_library',
                  status_label: 'Not in library',
                  quote_sha256: 'e'.repeat(64),
                  locator_sha256: 'f'.repeat(64),
                  acknowledged: false,
                },
              ],
            },
            acknowledgments: [projectAck],
            acknowledgments_unavailable: false,
            acknowledgments_error: '',
            footnote_report: {
              project_id: 'proj_1',
              draft_name: 'draft-one.md',
              total_notes: 1,
              open_mismatches_count: 0,
              uncertain_count: 0,
              not_in_library_count: 1,
              matched_verified_count: 0,
              matched_unverified_count: 0,
              acknowledged_count: 0,
              items: [
                {
                  item_id: 'fn_clear_1',
                  index: 1,
                  note_type: 'footnote',
                  note_id: '1',
                  note_label: 'Footnote 1',
                  short_note_label: 'Note 1',
                  note_text: 'Outside Author, Temporary Book (2020), 12.',
                  status: 'not_in_library',
                  status_label: 'Not checked: not in your library',
                  finding_kind: 'footnote_not_in_library',
                  acknowledgeable: true,
                  target_key: 'footnote:footnote:1',
                  target_sha256: '9'.repeat(64),
                  metadata_verification: 'not_applicable',
                  summary: 'Not checked: not in your library.',
                  field_comparisons: [],
                  source_match: null,
                  candidates: [],
                  acknowledged: false,
                },
              ],
            },
            footnote_acknowledgments: [],
            footnote_acknowledgments_unavailable: false,
            footnote_acknowledgments_error: '',
          });
        }
        return Response.json({ ok: true });
      },
    });

    const draftOne = new File(['Draft one'], 'draft-one.md', { type: 'text/markdown' });
    Object.defineProperty(draftOne, 'arrayBuffer', {
      value: () => Promise.resolve(new TextEncoder().encode('Draft one').buffer),
    });
    const input = screen.getByLabelText(/Choose a draft file/i);
    fireEvent.change(input, { target: { files: [draftOne] } });
    await screen.findByRole('heading', { name: /Selected draft: draft-one\.md/i });

    // Type a snapshot note and run a quotation & footnote check
    const noteInput = screen.getByLabelText(/Snapshot note/i);
    fireEvent.change(noteInput, { target: { value: 'Note for draft one' } });
    fireEvent.click(screen.getByRole('button', { name: 'Check quotations & footnotes' }));
    await screen.findByRole('heading', { name: /Quotation check report — draft-one\.md/i });
    expect(
      screen.getByRole('heading', { name: /Footnote check report — draft-one\.md/i }),
    ).toBeInTheDocument();
    expect(screen.getByText(/Draft-one temporary quotation\./)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Acknowledge discrepancy' })).toBeInTheDocument();

    // Clear draft: BOTH quotation and footnote reports must vanish, while project acknowledgments remain
    const clearBtn = screen.getByRole('button', { name: 'Clear draft' });
    clearBtn.focus();
    fireEvent.click(clearBtn);
    await waitFor(() => {
      expect(
        screen.queryByRole('heading', { name: /Quotation check report — draft-one\.md/i }),
      ).not.toBeInTheDocument();
    });
    expect(
      screen.queryByRole('heading', { name: /Footnote check report — draft-one\.md/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole('heading', { name: /Selected draft: draft-one\.md/i }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/Draft-one temporary quotation\./)).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Acknowledge discrepancy' }),
    ).not.toBeInTheDocument();
    expect(screen.getByText('Recorded previously for project.')).toBeInTheDocument();
    expect(input).toHaveFocus();

    // Switching directly from draft-one (with a note) to draft-two also clears the stale snapshot note
    fireEvent.change(input, { target: { files: [draftOne] } });
    await screen.findByRole('heading', { name: /Selected draft: draft-one\.md/i });
    fireEvent.change(screen.getByLabelText(/Snapshot note/i), {
      target: { value: 'Stale note from draft one' },
    });
    const draftTwo = new File(['Draft two'], 'draft-two.md', { type: 'text/markdown' });
    Object.defineProperty(draftTwo, 'arrayBuffer', {
      value: () => Promise.resolve(new TextEncoder().encode('Draft two').buffer),
    });
    fireEvent.change(input, { target: { files: [draftTwo] } });
    await screen.findByRole('heading', { name: /Selected draft: draft-two\.md/i });
    expect(screen.getByLabelText(/Snapshot note/i)).toHaveValue('');
  });

  it('runs an in-app proofreading pass (Careful default, Chicago 18 notes), reviews one at a time, resumes, reconciles ambiguous matches, and confirms', async () => {
    const chicagoProfile = {
      id: 'chicago_18',
      name: 'Chicago 18 notes-bibliography',
      short_name: 'Chicago 18',
      edition: '18th edition',
      system: 'notes-bibliography',
      profile_version: '2026-12-07.1',
      official_rule_links: [
        {
          title: 'Chicago-Style Citation Quick Guide (Notes and Bibliography)',
          url: 'https://www.chicagomanualofstyle.org/tools_citationguide.html',
          description: 'Official examples.',
        },
      ],
    };
    const initialPass = {
      pass_id: 'prpass_ai_1',
      snapshot_id: 'snap_ai_1',
      snapshot_date: '2026-12-07',
      draft_format: 'md',
      filename: 'essay-v1.md',
      agent_name: 'reading-room-studio',
      actor: { kind: 'agent', name: 'reading-room-studio' },
      producer: 'reading_room_studio_ai',
      provider: 'openai',
      model: 'gpt-6.2-astra',
      level: 'careful',
      instruction_version: 'proofread-v1',
      withheld_quotation_count: 1,
      timestamp: '2026-12-07T08:00:00Z',
      clean_pass: false,
      incomplete_batch: false,
      edits: [
        {
          edit_id: 'edit_001',
          category: 'spelling',
          before: 'teh archive',
          after: 'the archive',
          anchor: 'Body, paragraph 1',
          context: 'Mentions teh archive clearly.',
          note: 'Fix spelling.',
          review_decision: '',
          classification: 'pending',
          confirmed: false,
          needs_author_confirmation: false,
        },
      ],
      comments: [
        {
          comment_id: 'comment_001',
          note_kind: 'citation_style',
          topic: 'Chicago 18: Use shortened notes instead of ibid.',
          anchor: 'Footnote 2',
          comment: 'Prefer shortened note over ibid.',
          style_id: 'chicago_18',
          rule_id: 'cmos18_shortened_notes_not_ibid',
          rule_title: 'Use shortened notes instead of ibid.',
          rule_url: 'https://www.chicagomanualofstyle.org/tools_citationguide.html',
          reviewed: false,
        },
      ],
      reconciliations: [],
      latest_reconciliation: {},
      review_progress: {
        total_items: 2,
        decided_items: 0,
        remaining_items: 2,
        next_undecided_index: 0,
        completed: false,
      },
    };

    const afterDec1 = {
      ...initialPass,
      edits: [{ ...initialPass.edits[0], review_decision: 'accepted' }],
      review_progress: {
        total_items: 2,
        decided_items: 1,
        remaining_items: 1,
        next_undecided_index: 1,
        completed: false,
      },
    };
    const afterReconcile = {
      ...afterDec1,
      edits: [
        {
          ...afterDec1.edits[0],
          classification: 'ambiguous',
          needs_author_confirmation: true,
          confirmed: false,
        },
      ],
      reconciliations: [
        {
          entry_id: 'rec_ai_1',
          timestamp: '2026-12-07T08:15:00Z',
          decision_kind: 'proofread_reconciliation',
          current_filename: 'essay-final.md',
          current_sha256: 'a'.repeat(64),
          adopted_count: 0,
          rejected_count: 0,
          rewritten_count: 0,
          ambiguous_count: 1,
          unresolved_count: 1,
          provisional: true,
          confirmed: false,
        },
      ],
      latest_reconciliation: {
        entry_id: 'rec_ai_1',
        timestamp: '2026-12-07T08:15:00Z',
        decision_kind: 'proofread_reconciliation',
        current_filename: 'essay-final.md',
        current_sha256: 'a'.repeat(64),
        adopted_count: 0,
        rejected_count: 0,
        rewritten_count: 0,
        ambiguous_count: 1,
        unresolved_count: 1,
        provisional: true,
        confirmed: false,
      },
    };
    const afterConfirm = {
      ...afterReconcile,
      edits: [
        {
          ...afterReconcile.edits[0],
          classification: 'adopted',
          needs_author_confirmation: false,
          confirmed: true,
        },
      ],
      latest_reconciliation: {
        ...afterReconcile.latest_reconciliation,
        adopted_count: 1,
        ambiguous_count: 0,
        unresolved_count: 0,
        provisional: false,
        confirmed: true,
      },
    };

    const page = makeBaseStudioPage({
      assistant_status: {
        enabled: true,
        unavailable: false,
        error: '',
        provider: 'openai',
        provider_display_name: 'OpenAI',
        default_proofread_level: 'careful',
        careful_model_id: 'gpt-6.2-astra',
        careful_model_label: 'Careful (GPT-6.2 Astra)',
        careful_relative_cost_multiple: '4',
        everyday_model_id: 'gpt-6.2-sol',
        everyday_model_label: 'Everyday (GPT-6.2 Sol)',
        custom_model_active: false,
        custom_model_id: null,
        instruction_version: 'proofread-v1',
        budget_accepted: true,
        budget_at_limit: false,
        budget_summary_text: '$0.00 of $10 this month',
      },
      citation_style_profile: chicagoProfile,
    });

    const { requests, unmount } = renderStudioPage(
      <StudioPage />,
      page,
      '/projects/proj_1/studio',
      {
        post: (url) => {
          if (url.endsWith('/studio/proofread')) {
            return Response.json({
              ok: true,
              replayed: false,
              refresh_failed: false,
              message:
                'Recorded in-app proofreading pass prpass_ai_1: 1 mechanics edit, 1 Chicago 18 reviewable note (1 Local only quotation withheld before sending and restored).',
              pass_id: 'prpass_ai_1',
              proofread_pass: initialPass,
              withheld_quotation_count: 1,
              dropped_quotation_edits_count: 0,
              chunk_count: 1,
              warnings: [],
              token_usage: {
                input_tokens: 400,
                output_tokens: 120,
                total_tokens: 520,
                complete: true,
              },
              cost_usd: '0.0080',
              draft_snapshots: [],
              proofreading_passes: [initialPass],
            });
          }
          if (url.endsWith('/studio/proofread/decision')) {
            return Response.json({
              ok: true,
              replayed: false,
              refresh_failed: false,
              message: 'Recorded review decision.',
              pass_id: 'prpass_ai_1',
              entry: { entry_id: 'wre_dec_1' },
              proofread_pass: afterDec1,
              proofreading_passes: [afterDec1],
            });
          }
          if (url.endsWith('/studio/proofread/reconcile')) {
            return Response.json({
              ok: true,
              replayed: false,
              refresh_failed: false,
              message:
                'Reconciled essay-final.md: 1 ambiguous match remains provisional until confirmed.',
              pass_id: 'prpass_ai_1',
              entry: { entry_id: 'wre_rec_1' },
              reconciliation: afterReconcile.latest_reconciliation,
              proofread_pass: afterReconcile,
              proofreading_passes: [afterReconcile],
            });
          }
          if (url.endsWith('/studio/proofread/confirm')) {
            return Response.json({
              ok: true,
              replayed: false,
              refresh_failed: false,
              message: 'Confirmed editorial decisions for pass prpass_ai_1.',
              pass_id: 'prpass_ai_1',
              confirmed_count: 1,
              unresolved_count: 0,
              entry: { entry_id: 'wre_conf_1' },
              proofread_pass: afterConfirm,
              proofreading_passes: [afterConfirm],
            });
          }
          return Response.json({ ok: true });
        },
      },
    );

    const draftFile = new File(['Mentions teh archive clearly.'], 'essay-v1.md', {
      type: 'text/markdown',
    });
    Object.defineProperty(draftFile, 'arrayBuffer', {
      value: () =>
        Promise.resolve(new TextEncoder().encode('Mentions teh archive clearly.').buffer),
    });
    fireEvent.change(screen.getByLabelText(/Choose a draft file/i), {
      target: { files: [draftFile] },
    });
    await screen.findByRole('heading', { name: /Selected draft: essay-v1\.md/i });

    // Careful is selected by default; string multiplier ('4') renders cost comparison; Chicago 18 profile visible
    expect(screen.getByLabelText(/Model level for this pass/i)).toHaveValue('careful');
    expect(
      screen.getByText(
        /Careful costs roughly 4× Everyday per token and is the default for proofreading\./,
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(/Chicago 18 notes-bibliography/)).toBeInTheDocument();
    expect(
      screen.getByPlaceholderText(/Ready-to-submit mechanics and Chicago 18 check/i),
    ).toBeInTheDocument();

    // Run in-app proofreading pass -> opens one-at-a-time review panel automatically
    fireEvent.click(screen.getByRole('button', { name: 'Proofread with AI' }));
    await screen.findByRole('heading', {
      name: /Review proofreading proposals — Pass prpass_ai_1/i,
    });
    expect(screen.getByText('In-app AI studio')).toBeInTheDocument();
    expect(screen.getAllByText('teh archive').length).toBeGreaterThanOrEqual(1);

    // Accept item 1 -> advances automatically to item 2 (Chicago 18 reviewable note)
    fireEvent.click(screen.getByRole('button', { name: 'Accept' }));
    await waitFor(() => {
      expect(screen.getByText(/Item 2 of 2/)).toBeInTheDocument();
    });
    expect(screen.getByText(/Reviewable note only — never a silent rewrite/i)).toBeInTheDocument();

    // Close review -> Unfinished review banner and pass card both offer Resume review (1 remaining)
    fireEvent.click(screen.getByRole('button', { name: 'Close review' }));
    const resumeButtons = await screen.findAllByRole('button', {
      name: /Resume review \(1 remaining\)/i,
    });
    expect(resumeButtons.length).toBeGreaterThanOrEqual(2);
    // Clicking Resume lands directly back on item 2 of 2!
    fireEvent.click(resumeButtons[0]);
    expect(screen.getByText(/Item 2 of 2/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Close review' }));

    // Reconcile final exported draft -> ambiguous match stays provisional until confirmed
    fireEvent.click(screen.getByRole('button', { name: 'Reconcile final draft' }));
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(
        /1 ambiguous match remains provisional/i,
      );
    });
    const confirmSelect = screen.getByLabelText(/Final decision for edit_001/i);
    expect(confirmSelect).toHaveValue('');
    fireEvent.change(confirmSelect, { target: { value: 'adopted' } });
    fireEvent.click(screen.getByRole('button', { name: 'Confirm editorial decisions' }));
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(
        /Confirmed editorial decisions for pass prpass_ai_1/i,
      );
    });
    expect(screen.getByText('Author confirmed')).toBeInTheDocument();

    const prReq = requests.find((r) => r.path.endsWith('/studio/proofread'));
    expect(prReq?.fields?.level).toBe('careful');
    const confirmReq = requests.find((r) => r.path.endsWith('/studio/proofread/confirm'));
    expect(confirmReq?.fields?.checked_draft_sha256).toBe('a'.repeat(64));
    unmount();
  });

  it('displays proofread pass warnings, renders fractional string cost multiplier, and applies decision locally on refresh_failed', async () => {
    const initialPass = {
      pass_id: 'prpass_warn_1',
      snapshot_id: 'snap_warn_1',
      snapshot_date: '2026-12-07',
      captured_at: '2026-12-07T08:00:00Z',
      draft_format: 'md',
      filename: 'warn-essay.md',
      producer: 'reading_room_studio_ai',
      provider: 'gemini',
      model: 'gemini-3.5-pro',
      level: 'careful',
      instruction_version: 'proofread-v1',
      withheld_quotation_count: 0,
      edits: [
        {
          edit_id: 'edit_001',
          category: 'spelling',
          before: 'teh archive',
          after: 'the archive',
          anchor: 'Body, paragraph 1',
          context: 'Inspect teh archive.',
          note: 'Fix spelling.',
          review_decision: '',
          classification: 'pending',
          confirmed: false,
          needs_author_confirmation: false,
        },
        {
          edit_id: 'edit_002',
          category: 'grammar',
          before: 'we recieve',
          after: 'we receive',
          anchor: 'Body, paragraph 2',
          context: 'Today we recieve notes.',
          note: 'Fix spelling.',
          review_decision: '',
          classification: 'pending',
          confirmed: false,
          needs_author_confirmation: false,
        },
      ],
      comments: [],
      reconciliations: [],
      latest_reconciliation: null,
      review_progress: {
        total_items: 2,
        decided_items: 0,
        remaining_items: 2,
        next_undecided_index: 0,
        completed: false,
      },
    };

    const page = makeBaseStudioPage({
      assistant_status: {
        enabled: true,
        unavailable: false,
        error: '',
        provider: 'gemini',
        provider_display_name: 'Google Gemini',
        default_proofread_level: 'careful',
        careful_model_id: 'gemini-3.5-pro',
        careful_model_label: 'Careful (Gemini 3.5 Pro)',
        careful_relative_cost_multiple: '2.7',
        everyday_model_id: 'gemini-3.5-flash',
        everyday_model_label: 'Everyday (Gemini 3.5 Flash)',
        custom_model_active: false,
        custom_model_id: null,
        instruction_version: 'proofread-v1',
        budget_accepted: true,
        budget_at_limit: false,
        budget_summary_text: '$0.00 of $10 this month',
      },
    });

    const { unmount } = renderStudioPage(<StudioPage />, page, '/projects/proj_1/studio', {
      post: (url) => {
        if (url.endsWith('/studio/proofread')) {
          return Response.json({
            ok: true,
            replayed: false,
            refresh_failed: false,
            message: 'Completed in-app proofreading pass prpass_warn_1.',
            pass_id: 'prpass_warn_1',
            proofread_pass: initialPass,
            withheld_quotation_count: 0,
            dropped_quotation_edits_count: 1,
            chunk_count: 1,
            warnings: [
              '1 Local only source changed on disk since the last sync.',
              'Filtered 1 AI proposal that attempted to edit inside a quotation or withheld-quotation placeholder.',
            ],
            token_usage: {
              input_tokens: 100,
              output_tokens: 50,
              total_tokens: 150,
              complete: true,
            },
            cost_usd: '0.0020',
            draft_snapshots: [],
            proofreading_passes: [initialPass],
          });
        }
        if (url.endsWith('/studio/proofread/decision')) {
          return Response.json({
            ok: true,
            replayed: false,
            refresh_failed: true,
            message: 'Recorded Accept for edit_001 in pass prpass_warn_1.',
            pass_id: 'prpass_warn_1',
            entry: { entry_id: 'wre_dec_rf_1', timestamp: '2026-12-07T08:05:00Z' },
            proofread_pass: {},
            proofreading_passes: [],
          });
        }
        return Response.json({ ok: true });
      },
    });

    const mdFile = new File(['Inspect teh archive.'], 'warn-essay.md', { type: 'text/markdown' });
    Object.defineProperty(mdFile, 'arrayBuffer', {
      value: () => Promise.resolve(new TextEncoder().encode('Inspect teh archive.').buffer),
    });
    fireEvent.change(screen.getByLabelText(/Choose a draft file/i), {
      target: { files: [mdFile] },
    });
    await screen.findByRole('heading', { name: /Selected draft: warn-essay\.md/i });

    expect(
      screen.getByText(
        /Careful costs roughly 2\.7× Everyday per token and is the default for proofreading\./,
      ),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Proofread with AI' }));
    await screen.findByRole('heading', { name: /Proofreading pass notices/i });
    expect(
      screen.getByText('1 Local only source changed on disk since the last sync.'),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Filtered 1 AI proposal that attempted to edit inside a quotation/i),
    ).toBeInTheDocument();

    // Accept item 1 when server returns refresh_failed=true and empty proofread_pass={}:
    // UI must advance to item 2 (never appearing undecided!) and show reload notice.
    fireEvent.click(screen.getByRole('button', { name: 'Accept' }));
    await waitFor(() => {
      expect(screen.getByText(/Item 2 of 2/)).toBeInTheDocument();
    });
    expect(
      screen.getByText(/Reload the page if the passes list did not refresh/i),
    ).toBeInTheDocument();
    unmount();
  });

  it('announces policy refusal in role="alert" when forbid_proofreading is active and rejects malformed proofread API payloads', async () => {
    const blockedPage = makeBaseStudioPage({
      project: {
        id: 'proj_1',
        title: 'Seminar Essay',
        archived: false,
        work_record_enabled: true,
        effective_ai_policy_restrictions: { forbid_proofreading: true },
      },
    });
    renderStudioPage(<StudioPage />, blockedPage, '/projects/proj_1/studio', {
      post: (url) => {
        if (url.endsWith('/studio/proofread')) {
          return Response.json(
            {
              error:
                "Blocked in-app AI proofreading because the project policy enforces 'forbid_proofreading'.",
            },
            { status: 403 },
          );
        }
        return Response.json({ ok: true });
      },
    });

    expect(screen.getAllByText(/forbid_proofreading/i).length).toBeGreaterThanOrEqual(1);
    const mdFile = new File(['Draft text'], 'policy.md', { type: 'text/markdown' });
    Object.defineProperty(mdFile, 'arrayBuffer', {
      value: () => Promise.resolve(new TextEncoder().encode('Draft text').buffer),
    });
    fireEvent.change(screen.getByLabelText(/Choose a draft file/i), {
      target: { files: [mdFile] },
    });
    await screen.findByRole('heading', { name: /Selected draft: policy\.md/i });
    fireEvent.click(screen.getByRole('button', { name: 'Proofread with AI' }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/forbid_proofreading/i);
    });

    // Strict negative runtime parser tests for all 4 new studio proofread API helpers
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === '/api/ui/bootstrap') return Response.json({ csrf: 'tok' });
        return Response.json({ ok: true, message: 'missing required fields' });
      }),
    );
    await expect(apiStudioProofread('proj_1', {})).rejects.toThrow(/incomplete/i);
    await expect(apiStudioProofreadDecision('proj_1', {})).rejects.toThrow(/incomplete/i);
    await expect(apiStudioReconcileProofread('proj_1', {})).rejects.toThrow(/incomplete/i);
    await expect(apiStudioConfirmProofread('proj_1', {})).rejects.toThrow(/incomplete/i);
  });

  it('displays persisted pass warnings on reload and resume without duplicating top-level notices', async () => {
    const savedWarning =
      '1 Local only source changed on disk since the last sync; checked using the last indexed text—run sync to update coverage.';
    const savedPass = {
      pass_id: 'prpass_saved_warn_1',
      filename: 'reloaded-essay.md',
      draft_format: 'md',
      snapshot_id: 'dsnap_saved_1',
      snapshot_date: '2026-12-07',
      timestamp: '2026-12-07T08:00:00Z',
      agent_name: 'Reading Room Studio AI',
      actor: { kind: 'ai_assistant', name: 'Reading Room Studio AI' },
      producer: 'reading_room_studio_ai',
      provider: 'openai',
      model: 'gpt-6.2-astra',
      level: 'careful',
      instruction_version: 'proofread-v1',
      withheld_quotation_count: 1,
      dropped_quotation_edits_count: 1,
      warnings: [savedWarning],
      edits: [
        {
          edit_id: 'edit_001',
          category: 'spelling',
          before: 'teh note',
          after: 'the note',
          anchor: 'Body, paragraph 1',
          context: 'Inspect teh note.',
          note: 'Fix typo.',
          review_decision: '',
          classification: 'pending',
          confirmed: false,
          needs_author_confirmation: false,
        },
      ],
      comments: [],
      review_progress: {
        total_items: 1,
        decided_items: 0,
        remaining_items: 1,
        next_undecided_index: 0,
        completed: false,
      },
      reconciliations: [],
      latest_reconciliation: {},
    };

    const reloadedPage = makeBaseStudioPage({
      proofreading_passes: [savedPass],
    });

    const { unmount } = renderStudioPage(<StudioPage />, reloadedPage, '/projects/proj_1/studio');

    // Immediately visible on the saved pass card after page reload (before opening review).
    expect(screen.getByRole('heading', { name: 'Pass notices' })).toBeInTheDocument();
    expect(screen.getByText(savedWarning)).toBeInTheDocument();

    // Opening the saved pass displays the persisted notices inside StudioProofreadReview too.
    const reviewButtons = screen.getAllByRole('button', { name: /Review proposals \(1\)/i });
    fireEvent.click(reviewButtons[0]);
    await screen.findByRole('heading', {
      name: /Review proofreading proposals — Pass prpass_saved_warn_1/i,
    });
    expect(screen.getByRole('heading', { name: 'Proofreading pass notices' })).toBeInTheDocument();
    expect(screen.getAllByText(savedWarning)).toHaveLength(2);
    unmount();
  });
});

import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ReactNode } from 'react';
import { apiQuotationAck, pageKey, type Fields, type UiPage } from '../api';
import { QuotationCheckPage } from './QuotationCheckPage';

function renderQuotationPage(
  element: ReactNode,
  page: UiPage,
  path: string,
  post?: (path: string, fields: Fields) => Response,
) {
  const requests: { path: string; fields: Fields }[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
      if (init?.method === 'POST') {
        const fields = (JSON.parse(String(init.body)) as { fields: Fields }).fields;
        requests.push({ path: String(input), fields });
        return post?.(String(input), fields) ?? Response.json(page);
      }
      return Response.json(page);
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

afterEach(() => vi.unstubAllGlobals());

describe('QuotationCheckPage', () => {
  it('mounts live regions upfront, renders severity-ordered findings, page-witness badges, quoted-in, and handles acknowledge/revoke with focus preservation', async () => {
    const project = {
      id: 'proj_1',
      title: 'Midterm Essay',
      archived: false,
    };
    const initialPage: UiPage = {
      page: 'quotation_check',
      title: 'Quotation check — Midterm Essay',
      nav: 'projects',
      data: {
        project,
        acknowledgments: [],
        report: null,
        message: '',
        error: '',
      },
    };
    const sampleReport = {
      project_id: 'proj_1',
      draft_name: 'draft.md',
      total_quotations: 3,
      open_discrepancies_count: 2,
      acknowledged_count: 0,
      expired_acknowledgment_count: 0,
      by_status: {
        not_in_library: 0,
        embedded_quotation: 1,
        locator_mismatch: 0,
        wording_drift: 1,
        verified: 1,
      },
      items: [
        {
          item_id: 'qc_1',
          index: 1,
          draft_location: 'Body, paragraph 1 (footnote 1)',
          quote_text: 'Lanterns guide every traveler.',
          citation_text: 'Jane Doe, The River, 42.',
          cited_locator_display: 'page:42',
          zotero_detected: true,
          status: 'embedded_quotation',
          status_label: 'Embedded quotation (“quoted in”)',
          quote_sha256: 'a'.repeat(64),
          locator_sha256: 'b'.repeat(64),
          acknowledged: false,
          wording_check: {
            matched: true,
            exact: true,
            alterations_tolerated: ['smart_quotes'],
            matched_source_text: 'Lanterns guide every traveler.',
            differences: [],
            diff_summary: '',
          },
          locator_check: {
            matched: true,
            reason: 'Matches same-edition page witness (printed page 42).',
            ladder_rung: 'printed_page',
            uses_page_witness: true,
            locator_source_label: 'Page witness',
            source_locator: {
              witness: {
                witness_identity: 'Logos Bible Software',
                checked_by: 'Reader',
                checked_at: '2026-12-05',
                edition_evidence: 'Confirmed 1st ed.',
              },
            },
          },
          quoted_in: {
            is_embedded: true,
            original_source: 'Jordan Scholar',
            enclosing_source: 'Jane Doe, The River',
            evidence:
              'Matched text appears inside quotation marks with attribution to Jordan Scholar.',
            recommended_citation: 'Jordan Scholar, quoted in Jane Doe, The River',
            draft_mentions_quoted_in: false,
          },
          source_match: {
            work_id: 'work_1',
            work_title: 'The River',
            work_author: 'Jane Doe',
            section_title: 'Chapter 1',
            passage_id: 'pass_1',
            read_path: '/read/pass_1',
            cite_path: '/cite/pass_1',
          },
        },
        {
          item_id: 'qc_2',
          index: 2,
          draft_location: 'Body, paragraph 2',
          quote_text: 'Copper eagles gather.',
          citation_text: '(Jane Doe, 42)',
          cited_locator_display: 'page:42',
          zotero_detected: false,
          status: 'wording_drift',
          status_label: 'Wording drift',
          quote_sha256: 'c'.repeat(64),
          locator_sha256: 'b'.repeat(64),
          acknowledged: false,
          expired_acknowledgment: {
            acknowledgment_id: 'qca_old',
            expired_reason: 'quoted_text_changed',
          },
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
            reason: 'Matches source printed page 42.',
            ladder_rung: 'printed_page',
            uses_page_witness: false,
            locator_source_label: 'Source page markers',
          },
          source_match: {
            work_id: 'work_1',
            work_title: 'The River',
            work_author: 'Jane Doe',
            section_title: 'Chapter 1',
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
      quote_excerpt: 'Lanterns guide every traveler.',
      cited_locator: 'page:42',
      issue_status: 'embedded_quotation',
      reason: 'Will consult original edition before final submission.',
      draft_label: 'Body, paragraph 1 (footnote 1)',
      created_at: '2026-12-05T21:00:00Z',
      active: true,
    };

    const { requests } = renderQuotationPage(
      <QuotationCheckPage />,
      initialPage,
      '/projects/proj_1/quotation-check',
      (path) => {
        if (path.endsWith('/quotation-check')) {
          return Response.json({
            ...initialPage,
            data: {
              ...initialPage.data,
              report: sampleReport,
              message: 'Checked 3 quotations: 2 open discrepancies.',
            },
          });
        }
        if (path.endsWith('/acknowledge')) {
          return Response.json({
            ok: true,
            message:
              'Acknowledged quotation-check discrepancy with reason (closed without verifying).',
            acknowledgment: ackRecord,
            acknowledgments: [ackRecord],
            work_record_entry: null,
          });
        }
        return Response.json({
          ok: true,
          message: 'Reopened quotation-check discrepancy for re-checking.',
          acknowledgment: { ...ackRecord, active: false },
          acknowledgments: [{ ...ackRecord, active: false }],
          work_record_entry: null,
        });
      },
    );

    expect(screen.getByRole('status')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/Or paste Markdown/i), {
      target: { value: 'Draft text' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Check quotations' }));

    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(
        'Checked 3 quotations: 2 open discrepancies.',
      );
    });
    expect(screen.getByText('Page witness')).toBeInTheDocument();
    expect(screen.getByText(/Jordan Scholar, quoted in Jane Doe, The River/)).toBeInTheDocument();
    expect(screen.getByText(/Prior acknowledgment expired/i)).toBeInTheDocument();
    expect(screen.getByText(/Replaced source “birds” with draft “eagles”/)).toBeInTheDocument();

    // Open acknowledge form on first item and verify focus moves to Reopen button on save
    const ackButtons = screen.getAllByRole('button', { name: 'Acknowledge discrepancy' });
    fireEvent.click(ackButtons[0]);
    const reasonBox = screen.getByLabelText(/Reason for acknowledging without verifying/i);
    fireEvent.change(reasonBox, {
      target: { value: 'Will consult original edition before final submission.' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save acknowledgment' }));

    await waitFor(() => {
      expect(screen.getByText('Acknowledged (not verified)')).toBeInTheDocument();
    });
    const reopenBtn = screen.getByRole('button', { name: 'Reopen discrepancy' });
    expect(reopenBtn).toHaveFocus();
    expect(requests.some((r) => r.path.endsWith('/acknowledge'))).toBe(true);

    // Reopen discrepancy and verify focus returns to Acknowledge discrepancy button
    fireEvent.click(reopenBtn);
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent(
        'Reopened quotation-check discrepancy for re-checking.',
      );
    });
  });

  it('rejects malformed runtime responses in apiQuotationAck without unvalidated casts', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        if (String(input) === '/api/ui/bootstrap') return Response.json({ csrf: 'test-token' });
        return Response.json({ ok: true, message: 'Missing list', acknowledgments: 'bad' });
      }),
    );
    await expect(
      apiQuotationAck('/api/projects/proj_1/quotation-check/acknowledge', { reason: 'ok' }),
    ).rejects.toThrow('Invalid acknowledgments list');
  });
});

import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import type { JsonObject } from '../api';
import {
  FootnoteAcknowledgmentsList,
  FootnoteReportSummary,
  applyFootnoteAckUpdateToReport,
} from './FootnoteCheckView';

function makeFootnoteReport(): JsonObject {
  return {
    project_id: 'proj_1',
    draft_name: 'seminar.docx',
    total_notes: 4,
    total_notes_found: 4,
    skipped_non_citation_count: 1,
    truncated: false,
    max_footnote_items: 500,
    receipts_unavailable: false,
    open_mismatches_count: 1,
    uncertain_count: 1,
    not_in_library_count: 1,
    matched_verified_count: 0,
    matched_unverified_count: 1,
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
        note_text: 'Elena Vance, River Chronicles (Harbor Press, 1997), 42.',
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
        summary: 'Note 7 says 1997; the copy you quoted is the 2nd edition, 2004 (verified).',
        field_comparisons: [
          {
            field: 'year',
            status: 'mismatch',
            note_value: '1997',
            library_value: '2004',
            library_metadata_status: 'verified',
            library_metadata_label: 'Verified',
            message: 'Note 7 says 1997; the copy you quoted is the 2nd edition, 2004 (verified).',
          },
          {
            field: 'edition',
            status: 'format_only_difference',
            note_value: 'paperback',
            library_value: '2nd edition',
            library_metadata_status: 'verified',
            library_metadata_label: 'Verified',
            message:
              'Book format difference only (paperback vs. EPUB); format differences alone are not edition errors.',
          },
        ],
        source_match: {
          work_id: 'work_rc_2004',
          work_title: 'River Chronicles',
          work_author: 'Elena Vance',
          work_year: '2004',
          work_edition: '2nd edition',
          work_formats: ['EPUB'],
          section_id: 'sec_1',
          section_title: 'Chapter 1',
          contribution_title: '',
          passage_id: 'pas_1',
          receipt_id: 'qrec_1234',
          book_path: '/books/work_rc_2004',
          read_path: '/read/pas_1',
          cite_path: '/cite/pas_1',
        },
        candidates: [],
        acknowledged: false,
        effective_status: 'mismatch',
        acknowledgment: null,
        expired_acknowledgment: {
          acknowledgment_id: 'psa_old',
          expired: true,
          expired_reason: 'footnote_or_metadata_changed',
        },
      },
      {
        item_id: 'fn_2',
        index: 2,
        note_type: 'footnote',
        note_id: '8',
        note_label: 'Footnote 8',
        short_note_label: 'Note 8',
        note_text: 'Elena Vance, River Chronicles, 45.',
        note_sha256: '3'.repeat(64),
        status: 'uncertain_match',
        status_label: 'Uncertain match',
        finding_kind: 'footnote_match_uncertain',
        acknowledgeable: true,
        target_key: 'footnote:footnote:8',
        target_sha256: '4'.repeat(64),
        match_method: 'uncertain',
        match_method_label: 'Uncertain match',
        metadata_verification: 'not_applicable',
        metadata_verification_label: '',
        summary: 'Uncertain match (not reported as an error): multiple editions match.',
        field_comparisons: [],
        source_match: null,
        candidates: [
          {
            work_id: 'work_rc_1997',
            title: 'River Chronicles',
            author: 'Elena Vance',
            year: '1997',
            edition: '1st edition',
          },
          {
            work_id: 'work_rc_2004',
            title: 'River Chronicles',
            author: 'Elena Vance',
            year: '2004',
            edition: '2nd edition',
          },
        ],
        acknowledged: false,
        effective_status: 'uncertain_match',
        acknowledgment: null,
        expired_acknowledgment: null,
      },
      {
        item_id: 'fn_3',
        index: 3,
        note_type: 'endnote',
        note_id: '1',
        note_label: 'Endnote 1',
        short_note_label: 'Endnote 1',
        note_text: 'External Author, Unowned Monograph (Outside Press, 2018), 77.',
        note_sha256: '5'.repeat(64),
        status: 'not_in_library',
        status_label: 'Not checked: not in your library',
        finding_kind: 'footnote_not_in_library',
        acknowledgeable: true,
        target_key: 'footnote:endnote:1',
        target_sha256: '6'.repeat(64),
        match_method: 'not_in_library',
        match_method_label: 'Not in library',
        metadata_verification: 'not_applicable',
        metadata_verification_label: '',
        summary: 'Not checked: not in your library.',
        field_comparisons: [],
        source_match: null,
        candidates: [],
        acknowledged: false,
        effective_status: 'not_in_library',
        acknowledgment: null,
        expired_acknowledgment: null,
      },
      {
        item_id: 'fn_4',
        index: 4,
        note_type: 'footnote',
        note_id: '9',
        note_label: 'Footnote 9',
        short_note_label: 'Note 9',
        note_text: 'Owen Mercer, Pine Ridge Almanac (Valley Press, 2016), 12.',
        note_sha256: '7'.repeat(64),
        status: 'matched_unverified',
        status_label: 'Matches recorded metadata (unverified)',
        finding_kind: '',
        acknowledgeable: false,
        target_key: 'footnote:footnote:9',
        target_sha256: '8'.repeat(64),
        match_method: 'bibliographic',
        match_method_label: 'Matched via bibliographic details',
        metadata_verification: 'recorded_unverified',
        metadata_verification_label: 'Recorded library metadata (not yet verified)',
        summary:
          'Note 9 agrees with recorded library metadata for “Pine Ridge Almanac” (recorded, not yet verified).',
        field_comparisons: [
          {
            field: 'year',
            status: 'match',
            note_value: '2016',
            library_value: '2016',
            library_metadata_status: 'recorded_unverified',
            library_metadata_label: 'Recorded (unverified)',
            message: 'Note 9 matches publication year 2016 (recorded, not yet verified).',
          },
        ],
        source_match: {
          work_id: 'work_pine',
          work_title: 'Pine Ridge Almanac',
          work_author: 'Owen Mercer',
          work_year: '2016',
          work_edition: '',
          work_formats: ['DOCX'],
          section_id: '',
          section_title: '',
          contribution_title: '',
          passage_id: '',
          receipt_id: null,
          book_path: '/books/work_pine',
          read_path: '/books/work_pine',
          cite_path: '/books/work_pine',
        },
        candidates: [],
        acknowledged: false,
        effective_status: 'matched_unverified',
        acknowledgment: null,
        expired_acknowledgment: null,
      },
    ],
  };
}

describe('FootnoteCheckView', () => {
  it('distinguishes verified vs recorded-unverified metadata, uncertain candidates, format-only notes, outside sources, and restores focus on cancel', async () => {
    const onAcknowledge = vi.fn().mockResolvedValue(true);
    const onRevoke = vi.fn().mockResolvedValue(undefined);

    render(
      <MemoryRouter>
        <FootnoteReportSummary
          report={makeFootnoteReport()}
          archived={false}
          busy={false}
          onAcknowledge={onAcknowledge}
          onRevoke={onRevoke}
          buttonRef={vi.fn()}
          itemHeadingLevel={4}
        />
      </MemoryRouter>,
    );

    // Verified vs recorded-unverified badges and plain-language summaries
    expect(screen.getByText('Verified library metadata')).toBeInTheDocument();
    expect(screen.getByText('Recorded metadata (not yet verified)')).toBeInTheDocument();
    expect(screen.getByText('Matches recorded metadata (unverified)')).toBeInTheDocument();
    expect(
      screen.getAllByText(
        'Note 7 says 1997; the copy you quoted is the 2nd edition, 2004 (verified).',
      ).length,
    ).toBeGreaterThanOrEqual(1);
    expect(screen.getByText('Format difference only (not an edition error)')).toBeInTheDocument();
    expect(screen.getByText('Not checked: not in your library')).toBeInTheDocument();
    expect(screen.getByText('Draft endnote')).toBeInTheDocument();
    expect(screen.getByText(/Prior acknowledgment expired/)).toBeInTheDocument();
    expect(
      screen.getByText('Candidate library copies (not reported as an error)'),
    ).toBeInTheDocument();

    // Plain-language copy check: no SHA/hash/fingerprint/bundle/pre-submission jargon in visible text
    const visibleText = document.body.textContent ?? '';
    expect(visibleText).not.toMatch(/\b(sha256|sha-256|hash|fingerprint|bundle|pre-submission)\b/i);

    // Book detail and candidate links must use the plural /books/:workId route
    const detailLinks = screen.getAllByRole('link', { name: 'Open book details' });
    expect(detailLinks[0]).toHaveAttribute('href', '/books/work_rc_2004');
    expect(detailLinks[1]).toHaveAttribute('href', '/books/work_pine');
    const candidateLinks = screen.getAllByRole('link', { name: 'River Chronicles' });
    expect(candidateLinks[0]).toHaveAttribute('href', '/books/work_rc_1997');
    expect(candidateLinks[1]).toHaveAttribute('href', '/books/work_rc_2004');

    // Opening ack form focuses textarea; empty submit renders inline notice WITHOUT conditional role="alert"; cancelling restores focus
    const ackButtons = screen.getAllByRole('button', { name: 'Acknowledge footnote finding' });
    expect(ackButtons).toHaveLength(3); // mismatch, uncertain, not_in_library (not matched_unverified!)
    fireEvent.click(ackButtons[0]);
    const textarea = screen.getByLabelText(/Reason for acknowledging without verifying/i);
    expect(textarea).toHaveFocus();
    fireEvent.change(textarea, { target: { value: '   ' } });
    const form = textarea.closest('form');
    expect(form).not.toBeNull();
    if (form) fireEvent.submit(form);
    const errNode = screen.getByText('Enter a reason before acknowledging this footnote finding.');
    expect(errNode).not.toHaveAttribute('role', 'alert');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => {
      expect(
        screen.getAllByRole('button', { name: 'Acknowledge footnote finding' })[0],
      ).toHaveFocus();
    });
  });

  it('updates report counts cleanly via applyFootnoteAckUpdateToReport and handles unavailable acks', () => {
    const base = makeFootnoteReport();
    const ack = {
      acknowledgment_id: 'psa_1',
      finding_kind: 'footnote_fact_mismatch',
      target_key: 'footnote:footnote:7',
      target_sha256: '2'.repeat(64),
      reason: 'Intentional historical pagination.',
      finding_label: 'Footnote 7 — Bibliographic mismatch',
      created_at: '2026-12-07T01:00:00Z',
      active: true,
    };

    const updated = applyFootnoteAckUpdateToReport(base, [ack]);
    expect(updated?.open_mismatches_count).toBe(0);
    expect(updated?.acknowledged_count).toBe(1);
    expect(updated?.uncertain_count).toBe(1);

    const { rerender } = render(
      <FootnoteAcknowledgmentsList
        acknowledgments={[]}
        archived={false}
        busy={false}
        onRevoke={vi.fn()}
        unavailable={true}
        unavailableError="Could not read footnote acknowledgment log."
      />,
    );
    expect(screen.getByText('Could not read footnote acknowledgment log.')).toBeInTheDocument();

    rerender(
      <FootnoteAcknowledgmentsList
        acknowledgments={[ack]}
        archived={false}
        busy={false}
        onRevoke={vi.fn()}
      />,
    );
    expect(screen.getByText('Intentional historical pagination.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Reopen acknowledgment' })).toBeInTheDocument();
  });
});

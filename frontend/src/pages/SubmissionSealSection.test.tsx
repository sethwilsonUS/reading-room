import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { Fields, JsonObject, UiPage } from '../api';
import { SubmissionSealSection } from './SubmissionSealSection';

function buildBaseProject(overrides: Partial<JsonObject> = {}): JsonObject {
  return {
    id: 'project_1',
    title: 'Harbor Essay',
    archived: false,
    work_record_enabled: true,
    submitted: false,
    ...overrides,
  };
}

function buildBaseWorkRecord(overrides: Partial<JsonObject> = {}): JsonObject {
  return {
    project_id: 'project_1',
    enabled: true,
    verification: {
      valid: true,
      status: 'valid',
      entry_count: 2,
      head_seq: 2,
      head_hash: 'a'.repeat(64),
      issues: [],
    },
    export_scopes: ['instructor-share'],
    entries: [
      {
        entry_id: 'entry_ps1',
        seq: 2,
        entry_type: 'pre_submission_check',
        details: {
          disclosure_draft: 'I used local library lookup tools; all prose is mine.',
        },
      },
    ],
    latest_submission: null,
    ...overrides,
  };
}

describe('SubmissionSealSection', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('pre-populates finalized disclosure from pre-submission check and submits without a file cleanly', async () => {
    const capturedCalls: Array<{ path: string; fields: Fields }> = [];
    const runAction = vi.fn(async (path: string, fields: Fields): Promise<UiPage | undefined> => {
      capturedCalls.push({ path, fields });
      return undefined;
    });
    const runDownload = vi.fn(async () => true);

    render(
      <SubmissionSealSection
        project={buildBaseProject()}
        workRecord={buildBaseWorkRecord()}
        busy={false}
        runAction={runAction}
        runDownload={runDownload}
      />,
    );

    const textarea = screen.getByLabelText(/Finalized AI disclosure statement/i);
    expect(textarea).toHaveValue('I used local library lookup tools; all prose is mine.');

    const noFileCheckbox = screen.getByLabelText(/Submitted without an attached file/i);
    fireEvent.click(noFileCheckbox);
    expect(screen.queryByLabelText(/Attach final submitted file/i)).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Mark submitted & seal record' }));

    await waitFor(() => expect(capturedCalls).toHaveLength(1));
    expect(capturedCalls[0].path).toBe('/projects/project_1/work-record/seal-submission');
    expect(capturedCalls[0].fields.no_file).toBe('1');
    expect(capturedCalls[0].fields.disclosure_text).toBe(
      'I used local library lookup tools; all prose is mine.',
    );
  });

  it('renders sealed submission, LMS comment instruction, copies post-seal fingerprint via permanently mounted live region, and exports bundle', async () => {
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });
    const runAction = vi.fn(async () => undefined);
    const runDownload = vi.fn(async () => true);

    const fp =
      'RRFP1 rec=0123456789abcdef seq=5 sha256=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb utc=2026-12-06T03:00:00Z';

    render(
      <SubmissionSealSection
        project={buildBaseProject({ submitted: true })}
        workRecord={buildBaseWorkRecord({
          latest_submission: {
            submission_id: 'sub_1234567890abcdef12345678',
            seq: 5,
            timestamp: '2026-12-06T03:00:00Z',
            sealed_head_seq: 4,
            sealed_head_hash: 'c'.repeat(64),
            has_submitted_file: true,
            submission_mode: 'file_attached',
            raw_filename: 'final-essay.docx',
            file_sha256: 'd'.repeat(64),
            byte_size: 4096,
            disclosure_text: 'Finalized disclosure text.',
            integrity_error: '',
            post_seal_fingerprint: {
              fingerprint: fp,
              spoken_summary: 'Record sequence 5 captured December 6, 2026.',
              captured_at: '2026-12-06T03:00:00Z',
            },
          },
        })}
        busy={false}
        runAction={runAction}
        runDownload={runDownload}
      />,
    );

    expect(screen.getByText('Submitted')).toBeInTheDocument();
    expect(screen.getByText('final-essay.docx')).toBeInTheDocument();
    expect(
      screen.getByText(/Meant for a separately timestamped submission comment or email/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/create a pre-seal Record stamp first/i)).toBeInTheDocument();

    const statusRegion = screen.getByRole('status');
    expect(statusRegion).toHaveAttribute('aria-live', 'polite');

    fireEvent.click(screen.getByRole('button', { name: 'Copy work record reference' }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(fp));
    await waitFor(() =>
      expect(statusRegion).toHaveTextContent(
        'Post-seal work record reference (Record stamp) copied.',
      ),
    );

    fireEvent.change(screen.getByLabelText(/Record packet redaction scope/i), {
      target: { value: 'instructor-share' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Export Record packet (.zip)' }));
    await waitFor(() =>
      expect(runDownload).toHaveBeenCalledWith(
        '/projects/project_1/work-record/export-bundle',
        { export_scope: 'instructor-share' },
        'Exported self-contained Record packet (.zip) (scope: instructor-share).',
      ),
    );
  });

  it('clears stale upload state on invalid/empty selection or mode switch and refuses broken file submit', async () => {
    const runAction = vi.fn(async () => undefined);
    const runDownload = vi.fn(async () => true);

    render(
      <SubmissionSealSection
        project={buildBaseProject()}
        workRecord={buildBaseWorkRecord()}
        busy={false}
        runAction={runAction}
        runDownload={runDownload}
      />,
    );

    const fileInput = screen.getByLabelText(/Attach final submitted file/i) as HTMLInputElement;
    const validFile = new File(['valid-docx-bytes'], 'good-essay.docx', {
      type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    });
    Object.defineProperty(validFile, 'arrayBuffer', {
      value: async () => new TextEncoder().encode('valid-docx-bytes').buffer,
    });
    fireEvent.change(fileInput, { target: { files: [validFile] } });
    await waitFor(() => expect(screen.getByText('good-essay.docx')).toBeInTheDocument());

    // Selecting an empty file must clear good-essay.docx and block submission with error alert.
    const emptyFile = new File([], 'empty.docx', {
      type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    });
    fireEvent.change(fileInput, { target: { files: [emptyFile] } });
    expect(screen.queryByText('good-essay.docx')).toBeNull();
    expect(screen.getByRole('alert')).toHaveTextContent('The selected submitted file is empty.');

    fireEvent.click(screen.getByRole('button', { name: 'Mark submitted & seal record' }));
    expect(runAction).not.toHaveBeenCalled();

    // Selecting a valid file, then switching to sourcePath must clear uploaded file state.
    fireEvent.change(fileInput, { target: { files: [validFile] } });
    await waitFor(() => expect(screen.getByText('good-essay.docx')).toBeInTheDocument());

    const pathInput = screen.getByLabelText(/Or local submitted file path/i);
    fireEvent.change(pathInput, { target: { value: 'submission-draft.docx' } });
    expect(screen.queryByText('good-essay.docx')).toBeNull();

    // In-flight arrayBuffer read must be discarded when switching to noFile before read resolves.
    let resolveDelayed!: (buf: ArrayBuffer) => void;
    const delayedFile = new File(['delayed'], 'delayed.pdf', { type: 'application/pdf' });
    Object.defineProperty(delayedFile, 'arrayBuffer', {
      value: () =>
        new Promise<ArrayBuffer>((resolve) => {
          resolveDelayed = resolve;
        }),
    });
    fireEvent.change(pathInput, { target: { value: '' } });
    fireEvent.change(fileInput, { target: { files: [delayedFile] } });
    fireEvent.click(screen.getByLabelText(/Submitted without an attached file/i));
    resolveDelayed(new TextEncoder().encode('delayed').buffer);
    await Promise.resolve();
    expect(screen.queryByText('delayed.pdf')).toBeNull();
  });

  it('does not render an ordinary pre-seal WorkRecordSection fingerprint as a post-seal LMS fingerprint', () => {
    const runAction = vi.fn(async () => undefined);
    const runDownload = vi.fn(async () => true);

    const { rerender } = render(
      <SubmissionSealSection
        project={buildBaseProject({ submitted: false })}
        workRecord={buildBaseWorkRecord({ latest_submission: null })}
        producedFingerprint={{
          fingerprint:
            'RRFP1 rec=0123456789abcdef seq=2 sha256=' +
            'e'.repeat(64) +
            ' utc=2026-12-06T02:00:00Z',
          spoken_summary: 'Ordinary pre-seal fingerprint.',
          utc_time: '2026-12-06T02:00:00Z',
          entry: { entry_id: 'wre_plain', seq: 2, details: { fingerprinted_seq: 1 } },
        }}
        busy={false}
        runAction={runAction}
        runDownload={runDownload}
      />,
    );

    expect(
      screen.queryByRole('heading', { name: 'Post-seal Record stamp (work record reference)' }),
    ).toBeNull();
    expect(
      screen.queryByText(/Meant for a separately timestamped submission comment or email/i),
    ).toBeNull();

    rerender(
      <SubmissionSealSection
        project={buildBaseProject({ submitted: true })}
        workRecord={buildBaseWorkRecord({
          latest_submission: {
            submission_id: 'sub_aaaaaaaaaaaaaaaaaaaaaaaa',
            seq: 3,
            sealed_head_seq: 2,
            sealed_head_hash: 'f'.repeat(64),
            has_submitted_file: false,
            submission_mode: 'no_file_attached',
            disclosure_text: 'Sealed.',
          },
        })}
        producedFingerprint={{
          fingerprint:
            'RRFP1 rec=0123456789abcdef seq=3 sha256=' +
            '1'.repeat(64) +
            ' utc=2026-12-06T02:05:00Z',
          spoken_summary: 'Post-seal fingerprint.',
          utc_time: '2026-12-06T02:05:00Z',
          entry: {
            entry_id: 'wre_postseal',
            seq: 4,
            details: { submission_id: 'sub_aaaaaaaaaaaaaaaaaaaaaaaa' },
          },
        }}
        busy={false}
        runAction={runAction}
        runDownload={runDownload}
      />,
    );

    expect(
      screen.getByRole('heading', { name: 'Post-seal Record stamp (work record reference)' }),
    ).toBeInTheDocument();
  });
});

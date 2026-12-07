import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fireEvent, render } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import { PreSubmissionCheckSection } from '../src/pages/PreSubmissionCheckSection';
import { ProofreadingSection } from '../src/pages/ProofreadingSection';
import { SubmissionSealSection } from '../src/pages/SubmissionSealSection';
import { WorkRecordSection } from '../src/pages/WorkRecordSection';

const FORBIDDEN_EVERYDAY_RE = /\b(fingerprint\w*|bundle\w*|sha-?256|sha|hash\w*|pre-submission)\b/i;

function extractEverydayText(root: HTMLElement): string[] {
  const cloned = root.cloneNode(true);
  if (!(cloned instanceof HTMLElement)) {
    throw new Error('Expected cloned HTMLElement');
  }
  // Remove optional technical-details disclosures — technical terms belong inside them.
  for (const el of cloned.querySelectorAll('details.technical-details')) {
    el.remove();
  }
  const chunks: string[] = [];
  // Inspect visible text nodes, skipping opaque wire RRFP1 values (wire format does not change).
  const walker = document.createTreeWalker(cloned, NodeFilter.SHOW_TEXT);
  let node = walker.nextNode();
  while (node) {
    const raw = (node.textContent ?? '').trim();
    if (raw && !raw.startsWith('RRFP1 ')) {
      chunks.push(raw);
    }
    node = walker.nextNode();
  }
  // Also check everyday placeholders and aria-labels on interactive elements.
  for (const el of cloned.querySelectorAll('[placeholder], [aria-label]')) {
    const ph = el.getAttribute('placeholder');
    if (ph) chunks.push(ph);
    const aria = el.getAttribute('aria-label');
    if (aria) chunks.push(aria);
  }
  return chunks;
}

interface VerifierDomApi {
  verifyBundleFiles: (
    files: Map<string, Uint8Array>,
    opts?: { fingerprint?: string | null },
  ) => Promise<unknown>;
  renderReportDom: (rootEl: HTMLElement, result: unknown) => void;
}

interface BundleVectorsSubset {
  base_bundles: Record<string, Record<string, string>>;
  bundle_vectors: Array<{
    id: string;
    base: string;
    omit: string[];
    override_files_b64: Record<string, string>;
    fingerprint: string | null;
  }>;
}

function isVerifierDomApi(val: unknown): val is VerifierDomApi {
  return (
    typeof val === 'object' &&
    val !== null &&
    'verifyBundleFiles' in val &&
    typeof val.verifyBundleFiles === 'function' &&
    'renderReportDom' in val &&
    typeof val.renderReportDom === 'function'
  );
}

function isBundleVectorsSubset(val: unknown): val is BundleVectorsSubset {
  return (
    typeof val === 'object' &&
    val !== null &&
    'base_bundles' in val &&
    typeof val.base_bundles === 'object' &&
    val.base_bundles !== null &&
    'bundle_vectors' in val &&
    Array.isArray(val.bundle_vectors)
  );
}

function assertZeroForbiddenEverydayTerms(root: HTMLElement, contextLabel: string): void {
  const violations: string[] = [];
  for (const chunk of extractEverydayText(root)) {
    const m = chunk.match(FORBIDDEN_EVERYDAY_RE);
    if (m) {
      violations.push(`${contextLabel}: matched "${m[0]}" in "${chunk}"`);
    }
  }
  expect(violations).toEqual([]);
}

describe('plain-language everyday UI copy hygiene', () => {
  it('has zero fingerprint, bundle, SHA, hash, or pre-submission in everyday UI outside technical details', () => {
    const sampleStamp =
      'RRFP1 rec=0123456789abcdef seq=5 sha256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa utc=2026-12-06T03:00:00Z';

    const { container: preSubEl } = render(
      <PreSubmissionCheckSection
        project={{
          id: 'project_1',
          title: 'Harbor Essay',
          archived: false,
          include_assistive_technology_disclosure: false,
        }}
        workRecord={{ pending_work_notes: [] }}
        initialReport={{
          project_id: 'project_1',
          project_title: 'Harbor Essay',
          ready: true,
          ready_status: 'ready',
          soft_gate: true,
          blocks_submission: false,
          soft_gate_notice: 'Ready (soft gate; never blocks export).',
          draft: { filename: 'essay.docx', format: 'docx', sha256: 'a'.repeat(64), byte_size: 400 },
          counts: {
            total_findings: 0,
            blocking_count: 0,
            acknowledged_count: 0,
            total_quotations: 1,
            quotation_open_discrepancies: 0,
            proofread_pass_count: 0,
            pending_work_note_count: 0,
            agent_cli_action_count: 0,
            linked_conversation_count: 0,
            external_chat_attachment_count: 0,
          },
          findings: [],
          sections: {
            quotations: {},
            proofreading: { pass_count: 0, passes: [] },
            work_notes: { pending_count: 0 },
            record_completeness: {
              agent_cli_action_count: 0,
              proofread_pass_count: 0,
              manual_ai_count: 0,
              linked_conversation_count: 0,
              external_chat_attachment_count: 0,
              read_aloud_count: 0,
            },
          },
          disclosure_draft: { text: 'No generative AI was used.', sentence_count: 1 },
          spoken_summary: 'Ready-to-submit check for essay.docx: Ready.',
        }}
        busy={false}
        runAction={vi.fn(async () => undefined)}
        announceStatus={vi.fn()}
        announceError={vi.fn()}
      />,
    );
    assertZeroForbiddenEverydayTerms(preSubEl, 'PreSubmissionCheckSection');

    const { container: sealEl } = render(
      <SubmissionSealSection
        project={{
          id: 'project_1',
          title: 'Harbor Essay',
          archived: false,
          work_record_enabled: true,
          submitted: true,
        }}
        workRecord={{
          project_id: 'project_1',
          enabled: true,
          verification: { valid: true, status: 'valid', entry_count: 5, head_seq: 5, issues: [] },
          export_scopes: ['instructor-share'],
          entries: [],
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
            disclosure_text: 'Finalized synthetic disclosure.',
            integrity_error: '',
            post_seal_fingerprint: {
              fingerprint: sampleStamp,
              spoken_summary: 'Sequence 5, December 6, 2026 at 03:00:00 UTC',
              captured_at: '2026-12-06T03:00:00Z',
            },
          },
        }}
        busy={false}
        runAction={vi.fn(async () => undefined)}
        runDownload={vi.fn(async () => true)}
      />,
    );
    assertZeroForbiddenEverydayTerms(sealEl, 'SubmissionSealSection');
    const sealTech = sealEl.querySelectorAll('details.technical-details');
    expect(sealTech.length).toBeGreaterThanOrEqual(1);
    for (const d of sealTech) {
      expect(d.hasAttribute('open')).toBe(false);
    }

    const { container: wrEl } = render(
      <MemoryRouter>
        <WorkRecordSection
          project={{
            id: 'project_1',
            title: 'Harbor Essay',
            archived: false,
            work_record_enabled: true,
          }}
          workRecord={{
            project_id: 'project_1',
            enabled: true,
            source: 'course_default',
            verification: {
              valid: true,
              status: 'valid',
              entry_count: 3,
              head_seq: 3,
              head_hash: 'a'.repeat(64),
              issues: [],
            },
            summary: {
              author_work_count: 1,
              ai_assistance_count: 1,
              manual_ai_count: 0,
              agent_action_count: 1,
              record_event_count: 1,
            },
            latest_fingerprint: {
              fingerprint: sampleStamp,
              spoken_summary: 'Sequence 2, December 6, 2026 at 03:00:00 UTC',
              captured_at: '2026-12-06T03:00:00Z',
              fingerprinted_seq: 2,
              fingerprinted_hash: 'a'.repeat(64),
            },
            evidence_attachments: [
              {
                attachment_id: 'att_000000000000000000000001',
                kind: 'process_evidence',
                source_label: 'Outline PDF',
                raw_filename: 'outline.pdf',
                extension: '.pdf',
                event_date: '2026-12-01',
                byte_size: 1024,
                content_sha256: 'e'.repeat(64),
                integrity_valid: true,
              },
            ],
            linked_conversations: [
              {
                conversation_id: 'conv_000000000000000000000001',
                format: 'codex',
                title: 'Research session',
                content_sha256: 'f'.repeat(64),
                byte_size: 512,
                source_path: '/synthetic/session.jsonl',
                integrity_valid: true,
              },
            ],
            active_redactions: [
              {
                redaction_id: 'wre_red_1',
                seq: 2,
                target_kind: 'entry',
                entry_id: 'wre_1',
                field: 'summary',
                export_scope: 'instructor-share',
                reason: 'Private note',
                span_sha256: '1'.repeat(64),
                actor: { kind: 'user', name: 'Author' },
              },
            ],
            entries: [
              {
                entry_id: 'wre_1',
                seq: 1,
                entry_type: 'record_fingerprint_shared',
                category: 'record_event',
                attestation: 'user_attested',
                timestamp: '2026-12-06T03:00:00Z',
                actor: { kind: 'user', name: 'Author' },
                summary: 'Produced Record stamp for sequence #1.',
                content_hash: '2'.repeat(64),
                details: {
                  fingerprint: sampleStamp,
                  spoken_summary: 'Sequence 1, December 6, 2026 at 03:00:00 UTC',
                  fingerprinted_seq: 1,
                  fingerprinted_hash: 'a'.repeat(64),
                },
              },
              {
                entry_id: 'wre_2',
                seq: 2,
                entry_type: 'pre_submission_check',
                category: 'record_event',
                attestation: 'system_recorded',
                timestamp: '2026-12-06T03:05:00Z',
                actor: { kind: 'user', name: 'Author' },
                summary: 'Ran ready-to-submit check on essay.docx.',
                content_hash: '3'.repeat(64),
                details: {},
              },
            ],
            export_scopes: ['instructor-share'],
            available_conversations: [],
            work_notes: [],
            pending_work_notes: [],
            proofreading_passes: [],
          }}
          fingerprintVerification={{
            valid: false,
            failure_code: 'hash_mismatch',
            chain_valid: true,
            submitted_fingerprint: sampleStamp,
            message:
              'Record mismatch at sequence #1: the entry in this record does not match the Record stamp (the record was rebuilt or altered).',
            fingerprinted_seq: 1,
            current_head_seq: 3,
          }}
          busy={false}
          runAction={vi.fn(async () => undefined)}
          runDownload={vi.fn(async () => true)}
        />
      </MemoryRouter>,
    );
    assertZeroForbiddenEverydayTerms(wrEl, 'WorkRecordSection');
    const wrTech = wrEl.querySelectorAll('details.technical-details');
    expect(wrTech.length).toBeGreaterThanOrEqual(4);
    for (const d of wrTech) {
      expect(d.hasAttribute('open')).toBe(false);
    }

    const { container: proofEl } = render(
      <ProofreadingSection
        projectId="project_1"
        project={{ id: 'project_1', title: 'Harbor Essay', archived: false }}
        workRecord={{
          enabled: true,
          verification: { valid: true, status: 'valid', issues: [] },
          proofreading_passes: [
            {
              pass_id: 'pass_1',
              snapshot_id: 'snap_1',
              filename: 'essay.docx',
              draft_format: 'docx',
              snapshot_date: '2026-12-01',
              agent_name: 'codex',
              byte_size: 1024,
              body_paragraph_count: 4,
              footnote_count: 1,
              content_sha256: '4'.repeat(64),
              edits: [],
              comments: [],
              latest_reconciliation: {
                current_filename: 'essay-v2.docx',
                current_sha256: '5'.repeat(64),
                adopted_count: 1,
                rejected_count: 0,
                rewritten_count: 0,
                ambiguous_count: 0,
                unresolved_count: 0,
                provisional: false,
              },
            },
          ],
        }}
        linkedConversations={[]}
        enabled={true}
        archived={false}
        isTampered={false}
        verificationUnavailable={false}
        busy={false}
        runAction={vi.fn(async () => undefined)}
      />,
    );
    assertZeroForbiddenEverydayTerms(proofEl, 'ProofreadingSection');
    const proofSummary = proofEl.querySelector('details.technical-details > summary');
    expect(proofSummary).not.toBeNull();
    if (proofSummary) {
      fireEvent.click(proofSummary);
      expect(proofEl.textContent).toContain('Snapshot SHA-256');
    }
  });

  it('has zero fingerprint, bundle, SHA, or hash in standalone verifier visible HTML outside technical details', async () => {
    const htmlPath = path.resolve(__dirname, '../../examples/work-record-verifier.html');
    const html = fs.readFileSync(htmlPath, 'utf-8');
    const bodyMatch = html.match(/<body>([\s\S]*?)<script>/);
    expect(bodyMatch).not.toBeNull();
    const wrapper = document.createElement('div');
    wrapper.innerHTML = bodyMatch?.[1] ?? '';
    assertZeroForbiddenEverydayTerms(wrapper, 'verifier-static-html');

    // Run verifier JS against real shared vectors and inspect rendered report DOM!
    const scriptMatch = html.match(/<script>([\s\S]*?)<\/script>/);
    expect(scriptMatch).not.toBeNull();
    const sandbox: Record<string, unknown> = {
      document,
      TextEncoder,
      TextDecoder,
      Uint8Array,
      Uint32Array,
      DataView,
      BigInt,
      Object,
      Array,
      Map,
      Set,
      Date,
      Number,
      String,
      Boolean,
      Error,
      RegExp,
      Promise,
      JSON,
      Math,
      parseInt,
      crypto: globalThis.crypto,
    };
    sandbox.globalThis = sandbox;
    vm.runInNewContext(scriptMatch?.[1] ?? '', sandbox, { filename: 'work-record-verifier.html' });
    const apiRaw = sandbox.__WORK_RECORD_VERIFIER__;
    if (!isVerifierDomApi(apiRaw)) {
      throw new Error('Expected WorkRecordVerifier API with renderReportDom');
    }
    const api = apiRaw;

    const vecPath = path.resolve(__dirname, '../../tests/vectors/work_record_bundle_vectors.json');
    const vectorsRaw: unknown = JSON.parse(fs.readFileSync(vecPath, 'utf-8'));
    if (!isBundleVectorsSubset(vectorsRaw)) {
      throw new Error('Expected bundle vectors JSON');
    }
    const vectors = vectorsRaw;

    const checkedIds = new Set([
      'valid_multi_entry_with_seal_att_and_earlier_fp',
      'valid_redacted_entry_and_attachment',
      'fingerprint_other_record',
      'tampered_entry_content',
      'missing_attachment_file',
    ]);

    for (const vec of vectors.bundle_vectors) {
      if (!checkedIds.has(vec.id)) continue;
      const base = vectors.base_bundles[vec.base];
      const omit = new Set(vec.omit || []);
      const files = new Map<string, Uint8Array>();
      for (const [rel, b64] of Object.entries(base)) {
        if (!omit.has(rel)) {
          files.set(rel, new Uint8Array(Buffer.from(b64, 'base64')));
        }
      }
      for (const [rel, b64] of Object.entries(vec.override_files_b64 || {})) {
        files.set(rel, new Uint8Array(Buffer.from(b64, 'base64')));
      }
      const res = await api.verifyBundleFiles(files, { fingerprint: vec.fingerprint });
      const resultsRoot = document.createElement('div');
      api.renderReportDom(resultsRoot, res);
      assertZeroForbiddenEverydayTerms(resultsRoot, `verifier-report-${vec.id}`);
      const techBlocks = resultsRoot.querySelectorAll('details.technical-details');
      expect(techBlocks.length).toBeGreaterThanOrEqual(1);
      for (const d of techBlocks) {
        expect(d.hasAttribute('open')).toBe(false);
      }
    }
  });
});

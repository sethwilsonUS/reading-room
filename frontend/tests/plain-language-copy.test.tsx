import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import { FinishSubmitWorkspace } from '../src/pages/FinishSubmitPage';
import { HelpWorkspace } from '../src/pages/HelpPage';
import { PreSubmissionCheckSection } from '../src/pages/PreSubmissionCheckSection';
import { ProofreadingSection } from '../src/pages/ProofreadingSection';
import { SubmissionSealSection } from '../src/pages/SubmissionSealSection';
import { WelcomeWorkspace } from '../src/pages/WelcomePage';
import { WorkRecordSection } from '../src/pages/WorkRecordSection';
import { WELCOME_STEP_IDS, type WelcomeData } from '../src/welcomeApi';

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

interface VerifierDomResult {
  valid: boolean;
  issues: Array<{ code: string; cause: string; message: string }>;
  report: {
    overall: { verdict: string; headline: string };
  } | null;
}

interface VerifierDomApi {
  verifyBundleFiles: (
    files: Map<string, Uint8Array>,
    opts?: { fingerprint?: string | null },
  ) => Promise<VerifierDomResult>;
  verifyBundleManifest: (
    manifest: unknown,
    opts?: { fingerprint?: string | null },
  ) => Promise<VerifierDomResult>;
  renderReportDom: (rootEl: HTMLElement, result: VerifierDomResult) => void;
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
    'verifyBundleManifest' in val &&
    typeof val.verifyBundleManifest === 'function' &&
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

    // Run ALL shared vectors through verifyBundleFiles + renderReportDom and assert zero everyday jargon
    // both in the rendered DOM (outside technical details) and in report.overall.headline (live announcement).
    for (const vec of vectors.bundle_vectors) {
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
      if (res.report) {
        expect(res.report.overall.headline, `verifier-headline-${vec.id}`).not.toMatch(
          FORBIDDEN_EVERYDAY_RE,
        );
      }
      const resultsRoot = document.createElement('div');
      api.renderReportDom(resultsRoot, res);
      assertZeroForbiddenEverydayTerms(resultsRoot, `verifier-report-${vec.id}`);
      const techBlocks = resultsRoot.querySelectorAll('details.technical-details');
      expect(techBlocks.length).toBeGreaterThanOrEqual(1);
      for (const d of techBlocks) {
        expect(d.hasAttribute('open')).toBe(false);
      }
    }

    // Explicit synthetic broken-link (chain_link_broken), checkpoint failure (checkpoint_hash_mismatch),
    // post_seal_fingerprint_mismatch, and non-object manifest (!report) diagnostics stay plain-language
    // in visible report copy while keeping raw technical diagnostics inside <details class="technical-details">.
    const defaultFiles = () => {
      const files = new Map<string, Uint8Array>();
      for (const [rel, b64] of Object.entries(vectors.base_bundles.default)) {
        files.set(rel, new Uint8Array(Buffer.from(b64, 'base64')));
      }
      return files;
    };
    const defaultManifestText = Buffer.from(
      vectors.base_bundles.default['manifest.json'],
      'base64',
    ).toString('utf-8');

    // 1. Broken link on entry #3 (chain_link_broken with prev_hash/content_hash wire diagnostic).
    const brokenManifest = JSON.parse(defaultManifestText);
    brokenManifest.chain.entries[2].prev_hash = '0'.repeat(64);
    brokenManifest.chain.entries[2].entry.prev_hash = '0'.repeat(64);
    const brokenFiles = defaultFiles();
    brokenFiles.set('manifest.json', new TextEncoder().encode(JSON.stringify(brokenManifest)));
    const brokenRes = await api.verifyBundleFiles(brokenFiles);
    expect(brokenRes.valid).toBe(false);
    expect(brokenRes.issues.some((i) => i.code === 'chain_link_broken')).toBe(true);
    expect(brokenRes.report?.overall.headline).not.toMatch(FORBIDDEN_EVERYDAY_RE);
    const brokenRoot = document.createElement('div');
    api.renderReportDom(brokenRoot, brokenRes);
    assertZeroForbiddenEverydayTerms(brokenRoot, 'verifier-broken-link');
    expect(extractEverydayText(brokenRoot).join(' ')).toContain(
      'Entry #3 no longer matches the entry before it.',
    );
    const brokenTechText = Array.from(brokenRoot.querySelectorAll('details.technical-details'))
      .map((d) => d.textContent ?? '')
      .join(' ');
    expect(brokenTechText).toContain('chain_link_broken');
    expect(brokenTechText).toContain('prev_hash');

    // 2. Checkpoint hash failure (checkpoint_hash_mismatch).
    const cpManifest = JSON.parse(defaultManifestText);
    cpManifest.chain.head.checkpoint_hash = 'f'.repeat(64);
    const cpFiles = defaultFiles();
    cpFiles.set('manifest.json', new TextEncoder().encode(JSON.stringify(cpManifest)));
    const cpRes = await api.verifyBundleFiles(cpFiles);
    expect(cpRes.valid).toBe(false);
    expect(cpRes.issues.some((i) => i.code === 'checkpoint_hash_mismatch')).toBe(true);
    expect(cpRes.report?.overall.headline).not.toMatch(FORBIDDEN_EVERYDAY_RE);
    const cpRoot = document.createElement('div');
    api.renderReportDom(cpRoot, cpRes);
    assertZeroForbiddenEverydayTerms(cpRoot, 'verifier-checkpoint-failure');
    const cpTechText = Array.from(cpRoot.querySelectorAll('details.technical-details'))
      .map((d) => d.textContent ?? '')
      .join(' ');
    expect(cpTechText).toContain('checkpoint_hash_mismatch');
    expect(cpTechText).toContain('checkpoint_hash');

    // 3. Post-seal stamp mismatch (post_seal_fingerprint_mismatch).
    const postSealManifest = JSON.parse(defaultManifestText);
    if (Array.isArray(postSealManifest.submission_seals) && postSealManifest.submission_seals[0]) {
      postSealManifest.submission_seals[0].post_seal_fingerprint = {
        ...postSealManifest.submission_seals[0].post_seal_fingerprint,
        fingerprint: 'tampered',
      };
      postSealManifest.submission_seal = postSealManifest.submission_seals[0];
    }
    const postSealFiles = defaultFiles();
    postSealFiles.set('manifest.json', new TextEncoder().encode(JSON.stringify(postSealManifest)));
    const postSealRes = await api.verifyBundleFiles(postSealFiles);
    expect(postSealRes.valid).toBe(false);
    expect(postSealRes.issues.some((i) => i.code === 'post_seal_fingerprint_mismatch')).toBe(true);
    expect(postSealRes.report?.overall.headline).not.toMatch(FORBIDDEN_EVERYDAY_RE);
    const postSealRoot = document.createElement('div');
    api.renderReportDom(postSealRoot, postSealRes);
    assertZeroForbiddenEverydayTerms(postSealRoot, 'verifier-post-seal-mismatch');
    const postSealTechText = Array.from(postSealRoot.querySelectorAll('details.technical-details'))
      .map((d) => d.textContent ?? '')
      .join(' ');
    expect(postSealTechText).toContain('post_seal_fingerprint_mismatch');
    expect(postSealTechText).toContain('post_seal_fingerprint');

    // 4. Non-object manifest (!report fallback card with "Bundle manifest" wire message).
    const nonObjRes = await api.verifyBundleManifest([]);
    expect(nonObjRes.valid).toBe(false);
    expect(nonObjRes.report).toBeNull();
    const nonObjRoot = document.createElement('div');
    api.renderReportDom(nonObjRoot, nonObjRes);
    assertZeroForbiddenEverydayTerms(nonObjRoot, 'verifier-non-object-manifest');
    const nonObjTechText = Array.from(nonObjRoot.querySelectorAll('details.technical-details'))
      .map((d) => d.textContent ?? '')
      .join(' ');
    expect(nonObjTechText).toContain('invalid_manifest');
    expect(nonObjTechText).toContain('Bundle manifest');
  });

  it('hardens attachment integrity labels and redaction field labels against prototype keys, collisions, and technical keys', () => {
    const protoDetails: Record<string, string> = JSON.parse(
      JSON.stringify({
        summary: 'Custom details summary value',
        entry_summary: 'Custom entry_summary detail',
        constructor: 'Custom constructor detail',
        toString: 'Custom toString detail',
        request_fingerprint: 'req-fp-1',
        quotation_sha256: '1'.repeat(64),
        extracted_text_sha256: '2'.repeat(64),
        current_sha256: '3'.repeat(64),
        confirmed_draft_sha256: '4'.repeat(64),
        target_sha256: '5'.repeat(64),
        quote_sha256: '6'.repeat(64),
        locator_sha256: '7'.repeat(64),
        custom_sha256: '8'.repeat(64),
        custom_hash: '9'.repeat(64),
        custom_fingerprint: 'custom-fp',
        'custom_verification_code (1)': 'Pre-existing numbered label',
        'custom_verification_code (2)': 'Pre-existing second numbered label',
      }),
    );
    Object.defineProperty(protoDetails, '__proto__', {
      value: 'Custom proto detail',
      enumerable: true,
      configurable: true,
      writable: true,
    });

    const { container } = render(
      <MemoryRouter>
        <WorkRecordSection
          project={{
            id: 'project_hardening',
            title: 'Hardening Essay',
            archived: false,
            work_record_enabled: true,
          }}
          workRecord={{
            project_id: 'project_hardening',
            enabled: true,
            source: 'project',
            verification: { valid: true, status: 'valid', entry_count: 1, head_seq: 1, issues: [] },
            evidence_attachments: [
              {
                attachment_id: 'att_000000000000000000000010',
                kind: 'process_evidence',
                source_label: 'Valid PDF',
                raw_filename: 'valid.pdf',
                extension: '.pdf',
                event_date: '2026-12-01',
                byte_size: 100,
                content_sha256: 'a'.repeat(64),
                integrity_valid: true,
              },
              {
                attachment_id: 'att_000000000000000000000011',
                kind: 'process_evidence',
                source_label: 'Damaged PDF',
                raw_filename: 'damaged.pdf',
                extension: '.pdf',
                event_date: '2026-12-01',
                byte_size: 100,
                content_sha256: 'b'.repeat(64),
                integrity_valid: false,
                integrity_error: 'Archived file missing from disk.',
              },
            ],
            entries: [
              {
                entry_id: 'wre_hardening_1',
                seq: 1,
                entry_type: 'author_note',
                category: 'author_work',
                attestation: 'user_attested',
                timestamp: '2026-12-06T03:00:00Z',
                actor: { kind: 'user', name: 'Author' },
                summary: 'Top-level entry summary text.',
                content_hash: 'c'.repeat(64),
                details: protoDetails,
              },
            ],
            linked_conversations: [],
            active_redactions: [],
            export_scopes: [],
            available_conversations: [],
            work_notes: [],
            pending_work_notes: [],
            proofreading_passes: [],
          }}
          busy={false}
          runAction={vi.fn(async () => undefined)}
          runDownload={vi.fn(async () => true)}
        />
      </MemoryRouter>,
    );

    // Non-inline attachment badges: Verified only when integrity_valid !== false.
    const cards = Array.from(container.querySelectorAll('article.work-record-attachment'));
    expect(cards).toHaveLength(2);
    expect(cards[0]?.textContent).toContain('.pdf · Verified file reference');
    expect(cards[1]?.textContent).toContain('.pdf · File reference');
    expect(cards[1]?.textContent).not.toContain('Verified file reference');
    expect(cards[1]?.textContent).toContain('Integrity issue');

    // Redaction field picker options: prototype-safe, collision-free, zero technical jargon.
    const fieldSelect = container.querySelector('select#redaction-entry-field');
    expect(fieldSelect).not.toBeNull();
    const options = Array.from(fieldSelect?.querySelectorAll('option') ?? []);
    const labels = options.map((opt) => (opt.textContent ?? '').trim());
    const values = options.map((opt) => opt.getAttribute('value') ?? '');

    // Top-level summary vs details.summary vs details.entry_summary stay distinct.
    expect(values).toContain('summary');
    expect(values).toContain('details.summary');
    expect(values).toContain('details.entry_summary');
    expect(labels[values.indexOf('summary')]).toBe('Entry summary');
    expect(labels[values.indexOf('details.summary')]).toBe('Details: summary');
    expect(labels[values.indexOf('details.entry_summary')]).toBe('Details: Entry summary');

    // Prototype keys never resolve to Object.prototype functions/objects.
    expect(labels[values.indexOf('details.constructor')]).toBe('Constructor');
    expect(labels[values.indexOf('details.__proto__')]).toBe('Proto');
    expect(labels[values.indexOf('details.toString')]).toBe('ToString');
    for (const label of labels) {
      expect(label).not.toContain('function ');
      expect(label).not.toContain('[object');
    }

    // Pre-existing numbered suffix labels stay intact and disambiguated siblings skip reserved suffixes.
    expect(labels[values.indexOf('details.custom_verification_code (1)')]).toBe(
      'Custom verification code (1)',
    );
    expect(labels[values.indexOf('details.custom_verification_code (2)')]).toBe(
      'Custom verification code (2)',
    );
    expect(labels[values.indexOf('details.custom_fingerprint')]).toBe(
      'Custom verification code (3)',
    );
    expect(labels[values.indexOf('details.custom_hash')]).toBe('Custom verification code (4)');
    expect(labels[values.indexOf('details.custom_sha256')]).toBe('Custom verification code (5)');

    // Zero duplicate labels and zero forbidden technical words across all options and everyday UI.
    expect(new Set(labels.map((l) => l.toLowerCase())).size).toBe(labels.length);
    assertZeroForbiddenEverydayTerms(container, 'WorkRecordSection-hardened');
  });

  it('has zero forbidden technical jargon on the Finish and submit page outside technical details', () => {
    const sampleStamp =
      'RRFP1 rec=0123456789abcdef seq=5 sha256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa utc=2026-12-06T03:00:00Z';
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { container } = render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={['/projects/project_1/finish']}>
          <FinishSubmitWorkspace
            pageAddress="/projects/project_1/finish"
            pageTitle="Finish and submit — Harbor Essay"
            initialState={{
              project: { id: 'project_1', title: 'Harbor Essay', archived: false },
              work_record_enabled: true,
              work_record_valid: true,
              work_record_status: 'verified',
              work_record_entry_count: 5,
              work_record_head_seq: 5,
              work_record_verification_unavailable: false,
              work_record_error: '',
              state_unavailable: false,
              state_error: '',
              archived: false,
              steps: [
                {
                  id: 'ready_check',
                  number: 1,
                  title: 'Ready-to-submit check',
                  optional: false,
                  status: 'done',
                  status_label: 'done',
                  status_reason: 'Checked essay.docx.',
                  skipped: false,
                },
                {
                  id: 'disclosure',
                  number: 2,
                  title: 'AI disclosure',
                  optional: false,
                  status: 'done',
                  status_label: 'done',
                  status_reason: 'Final AI disclosure wording is saved.',
                  skipped: false,
                },
                {
                  id: 'stamp',
                  number: 3,
                  title: "Protect your record's timing (optional)",
                  optional: true,
                  status: 'done',
                  status_label: 'done',
                  status_reason: 'Record stamp created.',
                  skipped: false,
                },
                {
                  id: 'seal',
                  number: 4,
                  title: "Seal the file you're turning in",
                  optional: false,
                  status: 'done',
                  status_label: 'done',
                  status_reason: 'Sealed essay.docx.',
                  skipped: false,
                },
                {
                  id: 'packet',
                  number: 5,
                  title: 'Save the Record packet',
                  optional: false,
                  status: 'needs_attention',
                  status_label: 'needs attention',
                  status_reason: 'Save your Record packet (.zip).',
                  skipped: false,
                },
              ],
              completed_count: 4,
              skipped_count: 0,
              total_steps: 5,
              resume_step: 'packet',
              last_active_step: 'seal',
              order_guidance: {
                sequence: ['stamp', 'paste', 'export', 'seal'],
                summary:
                  'Order when protecting timing: (1) create your Record stamp in Step 3, (2) paste the Work record reference line, (3) export, and (4) seal in Step 4.',
                seal_notice: 'Upload this exact file. If you change it, seal it again.',
                stamp_explanation:
                  'This protects you if the timing of your work is ever questioned, and instructors need do nothing unless they choose to check it later.',
              },
              ready_check: {
                quotations: {
                  checked: true,
                  draft_filename: 'essay.docx',
                  quotation_count: 1,
                  quotation_open_discrepancies: 0,
                  footnote_count: 1,
                  footnote_open_mismatches: 0,
                },
                proofreading: {
                  pass_count: 1,
                  accepted: 1,
                  rewritten: 0,
                  rejected: 0,
                  undecided: 0,
                  studio_notes_unreviewed: 0,
                  incomplete_passes: 0,
                },
                work_notes: {
                  confirmed_count: 1,
                  pending_count: 0,
                  dismissed_count: 0,
                  pending: [],
                },
                project_chats: {
                  chat_count: 1,
                  total_turns: 2,
                  user_turn_count: 1,
                  assistant_turn_count: 1,
                  branch_count: 0,
                  interrupted_or_failed_count: 0,
                  policy_decline_count: 0,
                  unrecorded_chat_count: 0,
                  unrecorded_chats_unavailable: false,
                  linked_conversation_count: 0,
                  external_chat_attachment_count: 0,
                  providers_models_levels: [],
                },
                latest_download: { candidate: null },
              },
              disclosure: {
                template: {
                  text: 'My recorded work includes 1 confirmed work note.',
                  template_sha256: 'b'.repeat(64),
                  limits_statement: 'Record limits: reflects only this project work record.',
                  facts: {
                    activities_used: ['in-app assistant chats'],
                    assistant_chat_count: 1,
                    assistant_chat_turn_count: 2,
                    proofreading: { accepted: 1, rewritten: 0, rejected: 0, undecided: 0 },
                  },
                },
                final_text: 'My recorded work includes 1 confirmed work note.',
                draft_text: 'My recorded work includes 1 confirmed work note.',
                saved: true,
                saved_at: '2026-12-06T03:00:00Z',
                saved_entry_id: 'wre_1',
                saved_seq: 4,
                customized: false,
                template_changed_since_save: false,
                include_assistive_technology_disclosure: false,
              },
              stamp: {
                explanation:
                  'This protects you if the timing of your work is ever questioned, and instructors need do nothing unless they choose to check it later.',
                reference_prefix: 'Work record reference: ',
                can_stamp: true,
                latest_pre_seal: {
                  entry_id: 'wre_2',
                  seq: 5,
                  timestamp: '2026-12-06T03:00:00Z',
                  captured_at: '2026-12-06T03:00:00Z',
                  fingerprinted_seq: 4,
                  fingerprinted_hash: 'a'.repeat(64),
                  record_tag: '0123456789abcdef',
                  fingerprint: sampleStamp,
                  copy_line: `Work record reference: ${sampleStamp}`,
                  mailto_href: 'mailto:?subject=Record%20stamp&body=test',
                  spoken_summary: 'Sequence 4, December 6, 2026 at 03:00:00 UTC',
                  note: '',
                  copied_at: null,
                  emailed_at: null,
                  newer_work_since_stamp: false,
                },
                pre_seal_count: 1,
                post_seal_count: 0,
              },
              seal: {
                upload_exact_notice: 'Upload this exact file. If you change it, seal it again.',
                can_seal: true,
                latest_submission: {
                  submission_id: 'sub_000000000000000000000001',
                  has_submitted_file: true,
                  raw_filename: 'essay.docx',
                  timestamp: '2026-12-06T03:05:00Z',
                  file_sha256: 'c'.repeat(64),
                },
                submission_count: 1,
                reseal_recommended: false,
                reseal_reasons: [],
              },
              packet: {
                last_exported_at: null,
                last_export_scope: 'all',
                last_export_submission_id: null,
                last_export_head_seq: null,
                outdated: false,
                export_scopes: [],
                verifier_download_url: '/projects/project_1/finish/verifier',
                packet_download_url: '/projects/project_1/work-record/export-bundle',
              },
              upload_limits: {
                docx_bytes: 20 * 1024 * 1024,
                text_bytes: 5 * 1024 * 1024,
                submission_bytes: 50 * 1024 * 1024,
              },
              message: '',
              error: '',
            }}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    assertZeroForbiddenEverydayTerms(container, 'FinishSubmitWorkspace');
  });

  it('has zero forbidden technical jargon across all Welcome tour steps and Help', () => {
    const sampleWelcome: WelcomeData = {
      status: 'pending',
      first_run_settled: false,
      should_auto_open: true,
      existing_library: false,
      is_demo: false,
      current_step: 'books-folder',
      step_number: 1,
      total_steps: 5,
      completed_steps: [],
      steps: [
        {
          id: 'books-folder',
          number: 1,
          title: 'Choose your books folder',
          short_title: 'Books folder',
          summary: 'Confirm where your books live on this Mac.',
          completed: false,
          current: true,
        },
        {
          id: 'display',
          number: 2,
          title: 'Pick a theme and text size',
          short_title: 'Theme & text size',
          summary: 'Choose colors and reading text size.',
          completed: false,
          current: false,
        },
        {
          id: 'tour',
          number: 3,
          title: 'Tour the main places',
          short_title: 'Main places',
          summary: 'See the main places in The Reading Room.',
          completed: false,
          current: false,
        },
        {
          id: 'demo',
          number: 4,
          title: 'Try the demo library',
          short_title: 'Demo library',
          summary: 'Try a fictional demonstration book.',
          completed: false,
          current: false,
        },
        {
          id: 'ai-assistant',
          number: 5,
          title: 'Set up the AI assistant (optional)',
          short_title: 'AI assistant',
          summary: 'Keep AI off or open AI assistant settings.',
          completed: false,
          current: false,
        },
      ],
      completed_at: null,
      skipped_at: null,
      state_unavailable: false,
      state_error: '',
      books_folder: {
        current_path: '/tmp/synthetic-books',
        chosen_path: '/tmp/synthetic-books',
        pending_switch: false,
        exists: true,
        writable: true,
        confirmed: false,
        book_count: 0,
        root_source: 'default',
        binding_available: true,
        env_override_active: false,
      },
      assistant: {
        enabled: false,
        provider: 'openai',
        budget_accepted: false,
        unavailable: false,
        all_paid_features_off: true,
        settings_url: '/settings/ai',
      },
    };

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    for (const stepId of WELCOME_STEP_IDS) {
      const { container, unmount } = render(
        <QueryClientProvider client={queryClient}>
          <MemoryRouter>
            <WelcomeWorkspace
              initialWelcome={sampleWelcome}
              reopenRequested={false}
              requestedStep={stepId}
            />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      assertZeroForbiddenEverydayTerms(container, `WelcomeWorkspace:${stepId}`);
      unmount();
    }

    const { container: helpContainer } = render(
      <MemoryRouter>
        <HelpWorkspace
          data={{
            welcome: {
              ...sampleWelcome,
              status: 'completed',
              first_run_settled: true,
              should_auto_open: false,
            },
            books_folder_path: '/tmp/synthetic-books',
            book_count: 1,
            assistant_enabled: false,
            all_paid_features_off: true,
          }}
        />
      </MemoryRouter>,
    );
    assertZeroForbiddenEverydayTerms(helpContainer, 'HelpWorkspace');
  });
});

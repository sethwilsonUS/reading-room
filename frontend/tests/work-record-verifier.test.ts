import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { describe, expect, it } from 'vitest';

interface VerifierApi {
  FIXED_CANNOT_PROVE_STATEMENT: string;
  REDACTED_BUNDLE_NOTICE: string;
  sha256PureJs: (bytes: Uint8Array) => string;
  sha256Hex: (bytes: Uint8Array, options?: { forceFallback?: boolean }) => Promise<string>;
  parseStrictJson: (raw: string) => unknown;
  canonicalJson: (value: unknown) => string;
  parseRecordFingerprint: (raw: string) => {
    record_tag: string;
    head_seq: number;
    head_hash: string;
    utc_time: string;
    spoken_summary: string;
  };
  validateBundleHtml: (htmlText: string) => string | null;
  verifyBundleManifest: (
    manifest: unknown,
    options?: {
      fingerprint?: string | null;
      hashOptions?: { forceFallback?: boolean };
    },
  ) => Promise<{
    valid: boolean;
    issues: Array<{ code: string; cause: string; message: string }>;
    report: {
      overall: { verdict: string; headline: string; causes: string[]; files_checked?: boolean };
      chain: { verified_unredacted_count: number };
      seals: Array<{ status: string }>;
      cannot_prove: string;
    } | null;
  }>;
  verifyBundleFiles: (
    filesMap: Map<string, Uint8Array>,
    options?: { fingerprint?: string | null; hashOptions?: { forceFallback?: boolean } },
  ) => Promise<{
    valid: boolean;
    status: string;
    bundle_integrity_valid: boolean;
    source_record_valid: boolean;
    record_id: string;
    entry_count: number;
    verified_file_count: number;
    redacted_gaps: Array<Record<string, unknown>>;
    fingerprint_verification: {
      valid: boolean;
      append_only: boolean;
      entries_added_since: number | null;
      crossed_redacted_gaps?: boolean;
      crossed_redacted_count?: number;
      cause: string | null;
      message: string;
    } | null;
    issues: Array<{ code: string; cause: string; message: string }>;
    limitations_statement: string;
    report: {
      overall: { verdict: string; headline: string; causes: string[]; files_checked?: boolean };
      chain: { verified_unredacted_count: number };
      seals: Array<{ status: string }>;
      attachments: Array<{ status: string }>;
      fingerprint: { summary: string; crossed_redacted_gaps?: boolean | null };
      cannot_prove: string;
    } | null;
  }>;
  verifyBundleHandles: (
    entriesMap: Map<string, { size: number; arrayBuffer: () => Promise<ArrayBuffer> }>,
    options?: { fingerprint?: string | null; hashOptions?: { forceFallback?: boolean } },
  ) => Promise<{ valid: boolean; issues: Array<{ code: string; cause: string }> }>;
  normalizeDroppedOrPickedEntries: (
    items: Array<{ rawPath: string; file: File }>,
  ) => Map<string, File>;
}

interface CanonicalVector {
  id: string;
  raw_json: string;
  expected_canonical_json: string;
  expected_sha256: string;
}

interface NegativeVector {
  id: string;
  raw_json: string;
  stage: string;
}

interface BundleVector {
  id: string;
  description: string;
  base: string;
  omit: string[];
  override_files_b64: Record<string, string>;
  fingerprint: string | null;
  expected_valid: boolean;
  expected_status: string;
  expected_bundle_integrity_valid: boolean;
  expected_source_record_valid: boolean;
  expected_fingerprint_valid: boolean | null;
  expected_entries_added_since: number | null;
  expected_crossed_redacted_gaps?: boolean;
  expected_redacted_gap_count: number;
  expected_causes: string[];
}

interface VectorsFile {
  canonical_json_vectors: CanonicalVector[];
  negative_json_vectors: NegativeVector[];
  base_bundles: Record<string, Record<string, string>>;
  bundle_vectors: BundleVector[];
}

function isVerifierApi(val: unknown): val is VerifierApi {
  return (
    typeof val === 'object' &&
    val !== null &&
    'sha256PureJs' in val &&
    'verifyBundleFiles' in val &&
    'canonicalJson' in val &&
    'parseStrictJson' in val
  );
}

function loadVerifierFromHtml(): VerifierApi {
  const htmlPath = path.resolve(__dirname, '../../examples/work-record-verifier.html');
  const html = fs.readFileSync(htmlPath, 'utf-8');
  const match = html.match(/<script>([\s\S]*?)<\/script>/);
  if (!match) {
    throw new Error('Could not find inline <script> in work-record-verifier.html');
  }
  const sandbox: Record<string, unknown> = {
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
  vm.runInNewContext(match[1], sandbox, { filename: 'work-record-verifier.html' });
  const api = sandbox.__WORK_RECORD_VERIFIER__;
  if (!isVerifierApi(api)) {
    throw new Error('Verifier API failed to initialize from HTML script');
  }
  return api;
}

function isVectorsFile(val: unknown): val is VectorsFile {
  if (typeof val !== 'object' || val === null) return false;
  return (
    'canonical_json_vectors' in val &&
    Array.isArray(val.canonical_json_vectors) &&
    'negative_json_vectors' in val &&
    Array.isArray(val.negative_json_vectors) &&
    'base_bundles' in val &&
    typeof val.base_bundles === 'object' &&
    val.base_bundles !== null &&
    'bundle_vectors' in val &&
    Array.isArray(val.bundle_vectors)
  );
}

function loadVectors(): VectorsFile {
  const vecPath = path.resolve(__dirname, '../../tests/vectors/work_record_bundle_vectors.json');
  const parsed: unknown = JSON.parse(fs.readFileSync(vecPath, 'utf-8'));
  if (!isVectorsFile(parsed)) {
    throw new Error('Invalid vectors JSON structure');
  }
  return parsed;
}

function materializeBundleMap(vectors: VectorsFile, vec: BundleVector): Map<string, Uint8Array> {
  const base = vectors.base_bundles[vec.base];
  const omit = new Set(vec.omit || []);
  const overrides = vec.override_files_b64 || {};
  const merged: Record<string, string> = {};
  for (const [k, v] of Object.entries(base)) {
    if (!omit.has(k)) {
      merged[k] = v;
    }
  }
  for (const [k, v] of Object.entries(overrides)) {
    merged[k] = v;
  }
  const out = new Map<string, Uint8Array>();
  for (const [rel, b64] of Object.entries(merged)) {
    out.set(rel, new Uint8Array(Buffer.from(b64, 'base64')));
  }
  return out;
}

const verifier = loadVerifierFromHtml();
const vectors = loadVectors();

describe('standalone HTML verifier shared vectors and parity', () => {
  it('matches Python canonical JSON and SHA-256 on all shared canonical vectors (WebCrypto + pure-JS fallback)', async () => {
    const encoder = new TextEncoder();
    for (const vec of vectors.canonical_json_vectors) {
      const parsed = verifier.parseStrictJson(vec.raw_json);
      const canon = verifier.canonicalJson(parsed);
      expect(canon, vec.id).toBe(vec.expected_canonical_json);

      const bytes = encoder.encode(canon);
      const webDigest = await verifier.sha256Hex(bytes, { forceFallback: false });
      const jsDigest = await verifier.sha256Hex(bytes, { forceFallback: true });
      expect(webDigest, `${vec.id}-webcrypto`).toBe(vec.expected_sha256);
      expect(jsDigest, `${vec.id}-purejs`).toBe(vec.expected_sha256);
    }
  });

  it('rejects all shared negative JSON vectors identically to Python', () => {
    for (const vec of vectors.negative_json_vectors) {
      expect(() => {
        const parsed = verifier.parseStrictJson(vec.raw_json);
        verifier.canonicalJson(parsed);
      }, vec.id).toThrow();
    }
  });

  it.each(vectors.bundle_vectors)(
    'verifies shared bundle vector $id identically via default and pure-JS SHA-256',
    async (vec) => {
      const fileMap = materializeBundleMap(vectors, vec);
      for (const forceFallback of [false, true]) {
        const res = await verifier.verifyBundleFiles(fileMap, {
          fingerprint: vec.fingerprint,
          hashOptions: { forceFallback },
        });
        expect(res.valid, `${vec.id} fallback=${String(forceFallback)}`).toBe(vec.expected_valid);
        expect(res.status).toBe(vec.expected_status);
        expect(res.bundle_integrity_valid).toBe(vec.expected_bundle_integrity_valid);
        expect(res.source_record_valid).toBe(vec.expected_source_record_valid);
        expect(res.redacted_gaps.length).toBe(vec.expected_redacted_gap_count);
        expect(res.limitations_statement).toBe(verifier.FIXED_CANNOT_PROVE_STATEMENT);

        if (vec.expected_fingerprint_valid === null) {
          expect(res.fingerprint_verification).toBeNull();
        } else {
          expect(res.fingerprint_verification).not.toBeNull();
          expect(res.fingerprint_verification?.valid).toBe(vec.expected_fingerprint_valid);
          if (vec.expected_entries_added_since !== null) {
            expect(res.fingerprint_verification?.entries_added_since).toBe(
              vec.expected_entries_added_since,
            );
            expect(res.fingerprint_verification?.append_only).toBe(true);
          }
          if (vec.expected_crossed_redacted_gaps) {
            expect(res.fingerprint_verification?.crossed_redacted_gaps).toBe(true);
            expect(res.fingerprint_verification?.crossed_redacted_count).toBeGreaterThanOrEqual(1);
            expect(res.report?.fingerprint.summary).toContain('across');
          } else if (res.fingerprint_verification?.valid) {
            expect(res.fingerprint_verification.crossed_redacted_gaps).toBe(false);
          }
        }
        if (vec.id === 'tampered_seal_seq_card_fail') {
          expect(res.report?.seals[0]?.status).toBe('fail');
        }
        if (vec.id === 'tampered_seal_and_att_backing_entries') {
          expect(res.report?.seals[0]?.status).toBe('fail');
          expect(res.report?.attachments[0]?.status).toBe('fail');
          expect(res.issues.length).toBeGreaterThanOrEqual(2);
        }
        if (vec.id === 'tampered_entry_content') {
          expect(res.report?.chain.verified_unredacted_count).toBe(4);
        }

        if (vec.expected_causes.length > 0) {
          const causes = new Set(res.issues.map((i) => i.cause));
          for (const expectedCause of vec.expected_causes) {
            expect(causes.has(expectedCause), `${vec.id} missing cause ${expectedCause}`).toBe(
              true,
            );
          }
        }
      }
    },
  );

  it('treats bundle contents as untrusted and rejects unsafe paths, invalid UTF-8, zip drops, and missing manifests', async () => {
    const emptyMap = new Map<string, Uint8Array>();
    const missingRes = await verifier.verifyBundleFiles(emptyMap);
    expect(missingRes.valid).toBe(false);
    expect(missingRes.issues[0].code).toBe('missing_manifest');
    expect(missingRes.issues[0].cause).toBe('missing');

    const badUtf8Map = new Map<string, Uint8Array>([
      ['manifest.json', new Uint8Array([0xff, 0xfe, 0x00])],
    ]);
    await expect(verifier.verifyBundleFiles(badUtf8Map)).rejects.toThrow('not valid UTF-8');

    const dummyFile = new File(['x'], 'manifest.json', { type: 'application/json' });
    expect(() =>
      verifier.normalizeDroppedOrPickedEntries([{ rawPath: '../manifest.json', file: dummyFile }]),
    ).toThrow('traversal');
    expect(() =>
      verifier.normalizeDroppedOrPickedEntries([
        { rawPath: 'bundle/manifest.json', file: dummyFile },
        { rawPath: 'bundle/manifest.json', file: dummyFile },
      ]),
    ).toThrow('Duplicate relative path');
    expect(() =>
      verifier.normalizeDroppedOrPickedEntries([
        { rawPath: 'bundle.zip', file: new File(['PK'], 'bundle.zip') },
      ]),
    ).toThrow('unzip');
  });

  it('handles pure-JS SHA-256 edge block boundaries', () => {
    const encoder = new TextEncoder();
    expect(verifier.sha256PureJs(new Uint8Array(0))).toBe(
      'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
    );
    expect(verifier.sha256PureJs(encoder.encode('abc'))).toBe(
      'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad',
    );
    expect(verifier.sha256PureJs(encoder.encode('a'.repeat(56)))).toBe(
      'b35439a4ac6f0948b6d6f9e3c6af0f5f590ce20f1bde7090ef7970686ec6738a',
    );
  });

  it('validates bundle HTML via offline tokenizer, distinguishes manifest-only runs, and reads handles on demand', async () => {
    const validBaseHtml = new TextDecoder().decode(
      Buffer.from(vectors.base_bundles.default['index.html'], 'base64'),
    );
    expect(verifier.validateBundleHtml(validBaseHtml)).toBeNull();

    const safeGtHtml = validBaseHtml.replace(
      '</body>',
      '<p class="lead"><a href="#sec-1" aria-label="1 > 0">ok</a></p></body>',
    );
    expect(verifier.validateBundleHtml(safeGtHtml)).toBeNull();

    const hiddenOnClickAfterGt = validBaseHtml.replace(
      '</body>',
      '<p aria-label="1 > 0" onclick="alert(1)">bad</p></body>',
    );
    expect(verifier.validateBundleHtml(hiddenOnClickAfterGt)).toContain('onclick');

    const encodedColonUrl = validBaseHtml.replace(
      '</body>',
      '<p><a href="https&colon;//evil.example/payload">bad</a></p></body>',
    );
    expect(verifier.validateBundleHtml(encodedColonUrl)).toContain('disallowed href');

    const defaultManifest = verifier.parseStrictJson(
      new TextDecoder().decode(
        Buffer.from(vectors.base_bundles.default['manifest.json'], 'base64'),
      ),
    );
    const manifestOnly = await verifier.verifyBundleManifest(defaultManifest);
    expect(manifestOnly.valid).toBe(true);
    expect(manifestOnly.report?.overall.files_checked).toBe(false);
    expect(manifestOnly.report?.overall.headline).toContain('manifest and record only');

    // verifyBundleHandles reads missing-manifest without touching any binary payload handles
    let binaryReadCount = 0;
    const handlesWithoutManifest = new Map([
      [
        'submitted/sub_000000000000000000000001/paper.pdf',
        {
          size: 51,
          arrayBuffer: async () => {
            binaryReadCount += 1;
            return new ArrayBuffer(51);
          },
        },
      ],
    ]);
    const noManifestRes = await verifier.verifyBundleHandles(handlesWithoutManifest);
    expect(noManifestRes.valid).toBe(false);
    expect(noManifestRes.issues[0].code).toBe('missing_manifest');
    expect(binaryReadCount).toBe(0);
  });

  it('validates optional how-to-check.html in Record packets and rejects script injection even when hashes match', async () => {
    const encoder = new TextEncoder();
    const baseFiles = new Map<string, Uint8Array>();
    for (const [rel, b64] of Object.entries(vectors.base_bundles.default)) {
      baseFiles.set(rel, new Uint8Array(Buffer.from(b64, 'base64')));
    }
    const safeGuideHtml = [
      '<!DOCTYPE html>',
      '<html lang="en">',
      '<head>',
      '<meta charset="utf-8">',
      `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">`,
      '<title>How to check</title>',
      '</head>',
      '<body><h1>How to check this Record packet</h1><p>Paste the work record reference into the offline checker.</p></body>',
      '</html>',
    ].join('\n');
    const safeBytes = encoder.encode(safeGuideHtml);
    const safeHash = verifier.sha256PureJs(safeBytes);

    const rawManifestText = new TextDecoder().decode(baseFiles.get('manifest.json'));
    const appendFileToManifestText = (fileObj: Record<string, unknown>): Uint8Array => {
      const parsed = verifier.parseStrictJson(rawManifestText) as {
        files: Array<Record<string, unknown>>;
      };
      const next = {
        ...parsed,
        files: [
          ...parsed.files,
          {
            ...fileObj,
            byte_size: BigInt(Number(fileObj.byte_size)),
          },
        ],
      };
      return encoder.encode(verifier.canonicalJson(next));
    };

    const validFiles = new Map(baseFiles);
    validFiles.set('how-to-check.html', safeBytes);
    validFiles.set(
      'manifest.json',
      appendFileToManifestText({
        path: 'how-to-check.html',
        role: 'how_to_check',
        media_type: 'text/html; charset=utf-8',
        byte_size: safeBytes.byteLength,
        sha256: safeHash,
      }),
    );
    const okRes = await verifier.verifyBundleFiles(validFiles);
    expect(okRes.issues).toEqual([]);
    expect(okRes.valid).toBe(true);

    // Inject <script> AND recompute size/hash in manifest -> MUST still fail unsafe HTML check
    const badGuideBytes = encoder.encode(
      safeGuideHtml.replace('</body>', '<script>alert(1)</script></body>'),
    );
    const badFiles = new Map(baseFiles);
    badFiles.set('how-to-check.html', badGuideBytes);
    badFiles.set(
      'manifest.json',
      appendFileToManifestText({
        path: 'how-to-check.html',
        role: 'how_to_check',
        media_type: 'text/html; charset=utf-8',
        byte_size: badGuideBytes.byteLength,
        sha256: verifier.sha256PureJs(badGuideBytes),
      }),
    );
    const badRes = await verifier.verifyBundleFiles(badFiles);
    expect(badRes.valid).toBe(false);
    expect(
      badRes.issues.some(
        (i) => i.code === 'unsafe_bundle_html' || i.message.toLowerCase().includes('script'),
      ),
    ).toBe(true);
  });

  it('accepts opaque assistant turn referencing redacted tool entry and rejects unapproved dependent_on_entry_ids gaps', async () => {
    const enc = new TextEncoder();
    const recordId = 'wr_opaque_redaction_test';
    const genesis = '0'.repeat(64);

    async function hashEntry(body: Record<string, unknown>): Promise<Record<string, unknown>> {
      const strictBody = verifier.parseStrictJson(JSON.stringify(body));
      const canonical = verifier.canonicalJson(strictBody);
      const digest = await verifier.sha256Hex(enc.encode(canonical));
      return { ...body, content_hash: digest };
    }

    const e1 = await hashEntry({
      schema_version: 1,
      record_id: recordId,
      seq: 1,
      entry_id: 'wre_search00000000000001',
      timestamp: '2026-12-07T12:00:00Z',
      actor: { kind: 'agent', id: 'assistant', name: 'In-app AI assistant' },
      producer: 'reading_room_ui',
      category: 'reading_research',
      entry_type: 'agent_search',
      attestation: 'system_recorded',
      summary: 'Assistant searched library for "secret".',
      details: { query: 'secret', cli_command: 'search' },
      prev_hash: genesis,
    });
    const e2 = await hashEntry({
      schema_version: 1,
      record_id: recordId,
      seq: 2,
      entry_id: 'wre_asst0000000000000002',
      timestamp: '2026-12-07T12:00:05Z',
      actor: { kind: 'agent', id: 'assistant', name: 'In-app AI assistant' },
      producer: 'reading_room_ui',
      category: 'ai_assistance',
      entry_type: 'assistant_chat_assistant_turn',
      attestation: 'system_recorded',
      summary: 'Assistant reply in chat.',
      details: {
        chat_id: 'chat_a1b2c3d4e5f6a1b2c3d4',
        chat_title: 'Research Chat',
        turn_id: 'turn_a1b2c3d4e5f6a1b2c3d4',
        parent_turn_id: 'turn_11111111111111111111',
        turn_index: 2,
        role: 'assistant',
        status: 'completed',
        reply_received: true,
        content: 'Reviewed.',
        provider: 'openai',
        model: 'gpt-6.2-sol',
        requested_model: 'gpt-6.2-sol',
        level: 'everyday',
        instruction_version: 'reading-room-project-v3',
        request_id: 'chat_req_1',
        tool_calls: [
          {
            step_number: 1,
            tool_name: 'search_library',
            status: 'completed',
            pointer_count: 1,
            work_record_entry_id: 'wre_search00000000000001',
            work_record_seq: 1,
          },
        ],
      },
      prev_hash: e1.content_hash,
    });
    const e3Note = await hashEntry({
      schema_version: 1,
      record_id: recordId,
      seq: 3,
      entry_id: 'wre_note0000000000000003',
      timestamp: '2026-12-07T12:00:08Z',
      actor: { kind: 'user', id: 'author', name: 'Author' },
      producer: 'reading_room_ui',
      category: 'author_work',
      entry_type: 'user_note',
      attestation: 'user_attested',
      summary: 'Unredacted author note that must never be silently omitted.',
      details: { note: 'Must remain visible unless directly redacted.' },
      prev_hash: e2.content_hash,
    });
    const redId = 'wre_red00000000000000004';
    const e4 = await hashEntry({
      schema_version: 1,
      record_id: recordId,
      seq: 4,
      entry_id: redId,
      timestamp: '2026-12-07T12:00:10Z',
      actor: { kind: 'user', id: 'author', name: 'Author' },
      producer: 'reading_room_ui',
      category: 'record_event',
      entry_type: 'redaction',
      attestation: 'user_attested',
      summary: 'Redacted details.query on entry wre_search00000000000001.',
      details: {
        target_kind: 'entry',
        entry_id: 'wre_search00000000000001',
        field: 'details.query',
        start: 0,
        end: 6,
        span_length: 6,
        span_sha256: await verifier.sha256Hex(enc.encode('secret')),
        export_scope: 'global',
        reason: 'Hide private query',
      },
      prev_hash: e3Note.content_hash,
    });

    const headBody = {
      schema_version: 1,
      record_id: recordId,
      entry_count: 4,
      head_seq: 4,
      head_hash: e4.content_hash,
      updated_at: '2026-12-07T12:00:10Z',
    };
    const headCheckpoint = await verifier.sha256Hex(
      enc.encode(verifier.canonicalJson(verifier.parseStrictJson(JSON.stringify(headBody)))),
    );
    const headObj = { ...headBody, checkpoint_hash: headCheckpoint };

    const baseManifest = (chainEntries: Array<Record<string, unknown>>) =>
      verifier.parseStrictJson(
        JSON.stringify({
          schema_version: 1,
          bundle_format_version: 1,
          record_id: recordId,
          project_id: 'proj_1',
          project_title: 'Opaque Redaction Test',
          parent_label: '',
          author_label: 'Author',
          ai_policy: '',
          generated_at: '2026-12-07T12:01:00Z',
          export_scope: 'global',
          redaction_notice_label: verifier.REDACTED_BUNDLE_NOTICE,
          content_withheld: false,
          redacted_entry_count: chainEntries.filter((x) => x.redacted === true).length,
          redacted_attachment_count: 0,
          chain: {
            genesis_hash: genesis,
            entry_count: 4,
            head_seq: 4,
            head_hash: e4.content_hash,
            head: headObj,
            entries: chainEntries,
          },
          submission_seal: null,
          submission_seals: [],
          attachments: [],
          redactions: [],
          files: [
            {
              path: 'index.html',
              role: 'bundle_html',
              media_type: 'text/html; charset=utf-8',
              byte_size: 10,
              sha256: 'a'.repeat(64),
            },
            {
              path: 'index.md',
              role: 'bundle_markdown',
              media_type: 'text/markdown; charset=utf-8',
              byte_size: 10,
              sha256: 'b'.repeat(64),
            },
          ],
        }),
      );

    // 1. Opaque assistant turn remains unredacted and verified when only the tool entry is redacted.
    const validRes = await verifier.verifyBundleManifest(
      baseManifest([
        {
          seq: 1,
          entry_id: e1.entry_id,
          redacted: true,
          prev_hash: e1.prev_hash,
          content_hash: e1.content_hash,
          redaction_notice: verifier.REDACTED_BUNDLE_NOTICE,
          redaction_ids: [redId],
        },
        {
          seq: 2,
          entry_id: e2.entry_id,
          redacted: false,
          prev_hash: e2.prev_hash,
          content_hash: e2.content_hash,
          entry: e2,
        },
        {
          seq: 3,
          entry_id: e3Note.entry_id,
          redacted: false,
          prev_hash: e3Note.prev_hash,
          content_hash: e3Note.content_hash,
          entry: e3Note,
        },
        {
          seq: 4,
          entry_id: e4.entry_id,
          redacted: false,
          prev_hash: e4.prev_hash,
          content_hash: e4.content_hash,
          entry: e4,
        },
      ]),
    );
    expect(validRes).toMatchObject({
      valid: true,
      issues: [],
      redacted_gaps: [expect.objectContaining({ entry_id: e1.entry_id })],
    });

    // 2. Omitting ANY unredacted entry (even referencing a real earlier redacted entry via dependent_on_entry_ids) MUST fail.
    for (const targetEntry of [e2, e3Note]) {
      const tamperedEntries = [
        {
          seq: 1,
          entry_id: e1.entry_id,
          redacted: true,
          prev_hash: e1.prev_hash,
          content_hash: e1.content_hash,
          redaction_notice: verifier.REDACTED_BUNDLE_NOTICE,
          redaction_ids: [redId],
        },
        targetEntry === e2
          ? {
              seq: 2,
              entry_id: e2.entry_id,
              redacted: true,
              prev_hash: e2.prev_hash,
              content_hash: e2.content_hash,
              redaction_notice: verifier.REDACTED_BUNDLE_NOTICE,
              redaction_ids: [redId],
              dependent_on_entry_ids: [e1.entry_id],
            }
          : {
              seq: 2,
              entry_id: e2.entry_id,
              redacted: false,
              prev_hash: e2.prev_hash,
              content_hash: e2.content_hash,
              entry: e2,
            },
        targetEntry === e3Note
          ? {
              seq: 3,
              entry_id: e3Note.entry_id,
              redacted: true,
              prev_hash: e3Note.prev_hash,
              content_hash: e3Note.content_hash,
              redaction_notice: verifier.REDACTED_BUNDLE_NOTICE,
              redaction_ids: [redId],
              dependent_on_entry_ids: [e1.entry_id],
            }
          : {
              seq: 3,
              entry_id: e3Note.entry_id,
              redacted: false,
              prev_hash: e3Note.prev_hash,
              content_hash: e3Note.content_hash,
              entry: e3Note,
            },
        {
          seq: 4,
          entry_id: e4.entry_id,
          redacted: false,
          prev_hash: e4.prev_hash,
          content_hash: e4.content_hash,
          entry: e4,
        },
      ];
      const forgedRes = await verifier.verifyBundleManifest(baseManifest(tamperedEntries));
      expect(forgedRes.valid).toBe(false);
      expect(forgedRes.issues.some((i) => i.code === 'unjustified_redaction_gap')).toBe(true);
    }
  });
});

import { expect, test } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const REPO_ROOT = fs.existsSync(path.join(process.cwd(), 'examples', 'work-record-verifier.html'))
  ? process.cwd()
  : path.resolve(process.cwd(), '..');
const VERIFIER_HTML_PATH = path.join(REPO_ROOT, 'examples', 'work-record-verifier.html');
const VECTORS_PATH = path.join(REPO_ROOT, 'tests', 'vectors', 'work_record_bundle_vectors.json');

function getPythonBin(): string {
  if (process.env.READING_ROOM_PYTHON) return process.env.READING_ROOM_PYTHON;
  const venvPy = path.join(REPO_ROOT, '.venv', 'bin', 'python');
  return fs.existsSync(venvPy) ? venvPy : 'python3';
}

function runPythonSnippet(script: string, args: string[]): string {
  return execFileSync(getPythonBin(), ['-c', script, ...args], {
    cwd: REPO_ROOT,
    env: { ...process.env, PYTHONPATH: path.join(REPO_ROOT, 'src') },
    encoding: 'utf-8',
  });
}

function buildSyntheticExportedBundles(workDir: string): {
  validDir: string;
  redactedDir: string;
  tamperedDir: string;
  missingFileDir: string;
  rebuiltDir: string;
  postSealFingerprint: string;
  earlyFingerprint: string;
  otherRecordFingerprint: string;
} {
  const pyScript = `
import json, shutil, sys
from pathlib import Path
from book_library.cli import main as cli_main
from book_library.service import Library
from book_library.work_record import Actor, build_entry, build_head, canonical_json, verify_chain
from book_library.work_record.fingerprint import compute_record_tag, format_record_fingerprint
from book_library.work_record.models import GENESIS_HASH

work_dir = Path(sys.argv[1])
lib_root = work_dir / 'books'
lib = Library(lib_root)
lib._initialize()
course = lib.create_course(term='Spring 2027', title='Playwright Seminar', ai_policy='Disclose AI.')
proj = lib.create_project(title='Playwright Parity Paper', course_id=course['id'])
pid = proj['id']

wr = lib.work_record_store()
note_entry = wr.add_work_note(
    pid,
    note_category='reading',
    note_date='2026-12-01',
    source='Bookshare Web Reader',
    text='Synthetic reading note with secret-redacted-span and <img src=x onerror=alert(1)>.',
)
early_fp = lib.produce_work_record_fingerprint(pid, note='Milestone 1')['fingerprint']

att_path = work_dir / 'outline.md'
att_path.write_text('# Outline\\nSynthetic outline evidence.\\n', encoding='utf-8')
lib.attach_work_record_evidence(
    pid,
    att_path,
    kind='process_evidence',
    source_label='Outline export',
    event_date='2026-12-01',
)

sub_pdf = work_dir / 'submitted.pdf'
sub_pdf.write_bytes(b'%PDF-1.4\\n1 0 obj\\n<< /Type /Catalog >>\\nendobj\\n%%EOF\\n')
sealed = lib.seal_work_record_submission(
    pid,
    disclosure_text='Synthetic finalized AI disclosure with <script>untrusted</script> text.',
    source_path=sub_pdf,
    note='Submitted to LMS',
)

valid_dir = work_dir / 'bundle-valid'
lib_bundle = lib.export_submission_bundle(pid, fmt='dir')
for rel, raw in lib_bundle['files'].items():
    dest = valid_dir / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(raw)

# Redacted export variant
note_txt = note_entry.details['text']
idx = note_txt.index('secret-redacted-span')
lib.redact_work_record_entry(
    pid,
    entry_id=note_entry.entry_id,
    field='details.text',
    start=idx,
    end=idx + len('secret-redacted-span'),
    reason='Synthetic redaction',
    export_scope='instructor-share',
)
redacted_dir = work_dir / 'bundle-redacted'
red_bundle = lib.export_submission_bundle(pid, fmt='dir', export_scope='instructor-share')
for rel, raw in red_bundle['files'].items():
    dest = redacted_dir / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(raw)

# Tampered manifest entry variant
tampered_dir = work_dir / 'bundle-tampered'
shutil.copytree(valid_dir, tampered_dir)
m_path = tampered_dir / 'manifest.json'
m_obj = json.loads(m_path.read_text(encoding='utf-8'))
m_obj['chain']['entries'][0]['entry']['summary'] = 'Tampered summary in Playwright test.'
m_path.write_text(json.dumps(m_obj, indent=2, ensure_ascii=False, sort_keys=True) + '\\n', encoding='utf-8')

# Missing attachment file variant
missing_dir = work_dir / 'bundle-missing'
shutil.copytree(valid_dir, missing_dir)
for p in (missing_dir / 'attachments').rglob('*'):
    if p.is_file():
        p.unlink()

# Rebuilt chain variant (valid internally, fails against early_fp)
rebuilt_dir = work_dir / 'bundle-rebuilt'
shutil.copytree(valid_dir, rebuilt_dir)
rm_path = rebuilt_dir / 'manifest.json'
rm_obj = json.loads(rm_path.read_text(encoding='utf-8'))
prev_h = GENESIS_HASH
rebuilt_entries = []
for item in rm_obj['chain']['entries']:
    raw_e = dict(item['entry'])
    if raw_e['seq'] == 1:
        raw_e['summary'] = 'Rebuilt from scratch summary.'
    e_built = build_entry(
        record_id=raw_e['record_id'],
        seq=raw_e['seq'],
        prev_hash=prev_h,
        actor=raw_e['actor'],
        entry_type=raw_e['entry_type'],
        category=raw_e['category'],
        attestation=raw_e['attestation'],
        timestamp=raw_e['timestamp'],
        entry_id=raw_e['entry_id'],
        summary=raw_e['summary'],
        details=raw_e['details'],
        producer=raw_e['producer'],
    )
    rebuilt_entries.append(e_built)
    prev_h = e_built.content_hash
    item['prev_hash'] = e_built.prev_hash
    item['content_hash'] = e_built.content_hash
    item['entry'] = e_built.to_dict()
rm_obj['chain']['head_hash'] = prev_h
rm_obj['chain']['head'] = build_head(
    record_id=rm_obj['record_id'],
    entry_count=len(rebuilt_entries),
    head_seq=len(rebuilt_entries),
    head_hash=prev_h,
    updated_at=rebuilt_entries[-1].timestamp,
)
# Update seals/attachments minimal mismatch isn't needed if we keep seal/att hashes matching,
# or simply rebuild without changing seal/att entries: seq 1 is work_record_enabled so only chain hashes shift.
# Update sealed_head_hash inside seal entry seq 6? No, rebuild a clean standalone 2-entry chain!
other_fp = format_record_fingerprint(
    record_tag=compute_record_tag('other_project_id'),
    head_seq=1,
    head_hash='b' * 64,
    timestamp='2026-12-01T10:00:00+00:00',
)
rm_path.write_text(json.dumps(rm_obj, indent=2, ensure_ascii=False, sort_keys=True) + '\\n', encoding='utf-8')

print(json.dumps({
    'validDir': str(valid_dir),
    'redactedDir': str(redacted_dir),
    'tamperedDir': str(tampered_dir),
    'missingFileDir': str(missing_dir),
    'rebuiltDir': str(rebuilt_dir),
    'postSealFingerprint': sealed['fingerprint'],
    'earlyFingerprint': early_fp,
    'otherRecordFingerprint': other_fp,
}))
`;
  const raw = runPythonSnippet(pyScript, [workDir]);
  return JSON.parse(raw);
}

function runCliVerifyBundle(
  bundleDir: string,
  fingerprint?: string,
): { exitCode: number; valid: boolean; status: string } {
  const pyScript = `
import json, sys
from book_library.cli import main as cli_main
import io, contextlib

argv = ['library', '--root', '/tmp/unused-root', 'work-record', 'verify-bundle', sys.argv[1], '--json']
if len(sys.argv) > 2 and sys.argv[2]:
    argv.extend(['--against', sys.argv[2]])
sys.argv = argv
out = io.StringIO()
err = io.StringIO()
with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
    code = cli_main()
data = json.loads(out.getvalue())
print(json.dumps({'exitCode': code, 'valid': data['valid'], 'status': data['status']}))
`;
  const raw = runPythonSnippet(pyScript, [bundleDir, fingerprint || '']);
  return JSON.parse(raw);
}

test('file:// bundle verifier HTML passes CSP, accessibility, pure-JS SHA-256 fallback, and CLI parity', async ({
  page,
  context,
}, testInfo) => {
  test.slow();
  const workDir = testInfo.outputPath('bundles');
  fs.mkdirSync(workDir, { recursive: true });
  const bundles = buildSyntheticExportedBundles(workDir);

  const fileUrl = pathToFileURL(VERIFIER_HTML_PATH).href;
  const pageErrors: string[] = [];
  const consoleErrors: string[] = [];
  const networkRequests: string[] = [];

  page.on('pageerror', (err) => pageErrors.push(err.message));
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });
  page.on('request', (req) => {
    const u = req.url();
    if (!u.startsWith('file://')) {
      networkRequests.push(u);
    }
  });

  await page.goto(fileUrl, { waitUntil: 'load' });
  expect(pageErrors).toEqual([]);
  expect(consoleErrors).toEqual([]);
  expect(networkRequests).toEqual([]);

  // Initial DOM checks: single h1, permanently mounted live region, light & dark axe checks.
  await expect(page.locator('h1')).toHaveCount(1);
  const liveRegion = page.locator('#status-banner[role="status"][aria-live="polite"]');
  await expect(liveRegion).toBeVisible();
  await expect(liveRegion).toContainText('No Record packet loaded yet');

  for (const colorScheme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme });
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(axe.violations, `verifier-initial-${colorScheme}`).toEqual([]);
  }
  await page.emulateMedia({ colorScheme: 'light' });

  // 1. Valid synthetic exported bundle + early Record fingerprint -> PASS + exact CLI parity.
  const folderInput = page.locator('#bundle-folder-input');
  const fpInput = page.locator('#fingerprint-input');
  await fpInput.fill(bundles.earlyFingerprint);
  await folderInput.setInputFiles(bundles.validDir);

  await expect(liveRegion).toContainText('PASS — Record packet verified intact');
  const resultsText = await page.locator('#results-root').innerText();
  const expectedHeadings = [
    '1. Overall result',
    '2. Record integrity',
    '3. Seal and submitted file',
    '4. Each attachment',
    '5. Optional pasted Record stamp',
    '6. What could not be checked',
    '7. What this Record packet cannot prove',
  ];
  let prevIdx = -1;
  for (const heading of expectedHeadings) {
    const idx = resultsText.indexOf(heading);
    expect(idx, `Missing heading ${heading}`).toBeGreaterThan(prevIdx);
    prevIdx = idx;
  }
  expect(resultsText).toContain('Append-only since sequence #');
  expect(resultsText).toContain('Entries added since then');
  expect(resultsText).toContain(
    'Synthetic finalized AI disclosure with <script>untrusted</script> text.',
  );

  const cliValid = runCliVerifyBundle(bundles.validDir, bundles.earlyFingerprint);
  expect(cliValid.valid).toBe(true);
  expect(cliValid.exitCode).toBe(0);

  // Heading hierarchy and axe-core checks after verification in light & dark themes + 320px/200% reflow + reduced motion.
  const headingLevels = await page.evaluate(() =>
    Array.from(document.querySelectorAll('h1, h2, h3, h4, h5, h6')).map((el) =>
      Number(el.tagName.slice(1)),
    ),
  );
  for (let i = 1; i < headingLevels.length; i += 1) {
    expect(headingLevels[i]).toBeLessThanOrEqual(headingLevels[i - 1] + 1);
  }
  for (const colorScheme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme });
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(axe.violations, `verifier-valid-${colorScheme}`).toEqual([]);
  }
  await page.emulateMedia({ colorScheme: 'light', reducedMotion: 'reduce' });
  await page.setViewportSize({ width: 320, height: 800 });
  await page.evaluate(() => {
    document.documentElement.style.fontSize = '200%';
  });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  );
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.evaluate(() => {
    document.documentElement.style.fontSize = '';
  });

  // 2. Keyboard re-check with wrong-record fingerprint -> FAIL ('not in this bundle') matching CLI!
  await fpInput.fill(bundles.otherRecordFingerprint);
  await fpInput.press('Enter');
  await expect(liveRegion).toContainText('FAIL');
  await expect(page.locator('#results-root')).toContainText('not in this Record packet');
  const cliWrongFp = runCliVerifyBundle(bundles.validDir, bundles.otherRecordFingerprint);
  expect(cliWrongFp.valid).toBe(false);

  // 3. Redacted bundle -> PASS with withheld notice in Section 6 matching CLI!
  await fpInput.fill('');
  await folderInput.setInputFiles(bundles.redactedDir);
  await expect(liveRegion).toContainText('PASS');
  await expect(page.locator('#results-root')).toContainText(
    'present in the record; content withheld in this Record packet; not checkable here',
  );
  await expect(page.locator('#results-root')).not.toContainText('secret-redacted-span');
  const cliRed = runCliVerifyBundle(bundles.redactedDir);
  expect(cliRed.valid).toBe(true);

  // 4. Tampered bundle -> FAIL ('altered') + axe check on FAIL theme!
  await folderInput.setInputFiles(bundles.tamperedDir);
  await expect(liveRegion).toContainText('FAIL');
  await expect(page.locator('#results-root')).toContainText('altered');
  const cliTampered = runCliVerifyBundle(bundles.tamperedDir);
  expect(cliTampered.valid).toBe(false);
  for (const colorScheme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme });
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(axe.violations, `verifier-fail-${colorScheme}`).toEqual([]);
  }
  await page.emulateMedia({ colorScheme: 'light' });

  // 5. Missing file bundle -> FAIL ('missing') matching CLI!
  await folderInput.setInputFiles(bundles.missingFileDir);
  await expect(liveRegion).toContainText('FAIL');
  await expect(page.locator('#results-root')).toContainText('missing');
  const cliMissing = runCliVerifyBundle(bundles.missingFileDir);
  expect(cliMissing.valid).toBe(false);

  // 6. Test ALL shared bundle_vectors materialized to disk in the browser vs CLI verify-bundle!
  const vectorsRaw = JSON.parse(fs.readFileSync(VECTORS_PATH, 'utf-8'));
  for (const vec of vectorsRaw.bundle_vectors) {
    const vecDir = path.join(workDir, `vec-${vec.id}`);
    const baseFiles = vectorsRaw.base_bundles[vec.base];
    const omit = new Set<string>(vec.omit || []);
    const overrides: Record<string, string> = vec.override_files_b64 || {};
    for (const [rel, b64] of Object.entries(baseFiles)) {
      if (omit.has(rel)) continue;
      const dest = path.join(vecDir, rel);
      fs.mkdirSync(path.dirname(dest), { recursive: true });
      fs.writeFileSync(dest, Buffer.from(overrides[rel] || String(b64), 'base64'));
    }
    for (const [rel, b64] of Object.entries(overrides)) {
      if (rel in baseFiles) continue;
      const dest = path.join(vecDir, rel);
      fs.mkdirSync(path.dirname(dest), { recursive: true });
      fs.writeFileSync(dest, Buffer.from(b64, 'base64'));
    }
    await fpInput.fill(vec.fingerprint || '');
    await folderInput.setInputFiles(vecDir);
    const expectedVerdict = vec.expected_valid ? 'PASS' : 'FAIL';
    await expect(liveRegion, vec.id).toContainText(expectedVerdict);
    for (const expectedCause of vec.expected_causes || []) {
      await expect(page.locator('#results-root'), `${vec.id}-${expectedCause}`).toContainText(
        expectedCause,
      );
    }
    const cliVec = runCliVerifyBundle(vecDir, vec.fingerprint || '');
    expect(cliVec.valid, `cli-parity-${vec.id}`).toBe(vec.expected_valid);
  }

  // 6b. Selecting a corrupt/non-UTF-8 manifest after a valid bundle clears stale results and rejects verify button bypass.
  await fpInput.fill('');
  await folderInput.setInputFiles(bundles.validDir);
  await expect(liveRegion).toContainText('PASS — Record packet verified intact');
  const badUtf8Dir = path.join(workDir, 'bad-utf8-bundle');
  fs.mkdirSync(badUtf8Dir, { recursive: true });
  fs.writeFileSync(path.join(badUtf8Dir, 'manifest.json'), Buffer.from([0xff, 0xfe, 0x00]));
  await folderInput.setInputFiles(badUtf8Dir);
  await expect(liveRegion).toContainText('Verification error:');
  await expect(page.locator('#results-root')).not.toContainText(
    'PASS — Record packet verified intact',
  );
  await expect(page.locator('#files-hint')).toContainText('flat Record packets');

  // 6c. Stale drag-and-drop interrupted by Clear aborts cleanly on both success and failure paths.
  for (const shouldReject of [false, true]) {
    await page.evaluate((rejectDrop) => {
      const dz = document.getElementById('bundle-dropzone');
      const clearBtn = document.getElementById('clear-button');
      if (!dz || !clearBtn) throw new Error('Missing verifier DOM elements');
      const dropEvt = new Event('drop', { bubbles: true, cancelable: true });
      const entryStub = {
        isFile: true,
        isDirectory: false,
        name: 'manifest.json',
        file: (onSuccess: (f: File) => void, onError: (err: Error) => void) => {
          setTimeout(() => {
            clearBtn.click();
            if (rejectDrop) {
              onError(new Error('Simulated late drop read failure'));
            } else {
              onSuccess(new File(['{}'], 'manifest.json', { type: 'application/json' }));
            }
          }, 40);
        },
      };
      Object.defineProperty(dropEvt, 'dataTransfer', {
        value: {
          items: [
            {
              webkitGetAsEntry: () => entryStub,
            },
          ],
        },
      });
      dz.dispatchEvent(dropEvt);
    }, shouldReject);
    await expect(liveRegion).toContainText(
      'Cleared. Choose an unzipped Record packet folder to verify it offline.',
    );
    await page.waitForTimeout(80);
    await expect(liveRegion).toContainText(
      'Cleared. Choose an unzipped Record packet folder to verify it offline.',
    );
    await expect(page.locator('#verify-button')).toBeEnabled();
  }

  // 7. Pure-JS SHA-256 fallback in a second file:// page where crypto.subtle is withheld!
  const fallbackPage = await context.newPage();
  await fallbackPage.addInitScript(() => {
    Object.defineProperty(window, 'crypto', {
      value: { subtle: undefined },
      configurable: true,
    });
  });
  const fbErrors: string[] = [];
  fallbackPage.on('pageerror', (err) => fbErrors.push(err.message));
  await fallbackPage.goto(fileUrl, { waitUntil: 'load' });
  await fallbackPage.locator('#fingerprint-input').fill(bundles.earlyFingerprint);
  await fallbackPage.locator('#bundle-folder-input').setInputFiles(bundles.validDir);
  await expect(fallbackPage.locator('#status-banner')).toContainText(
    'PASS — Record packet verified intact',
  );
  expect(fbErrors).toEqual([]);
  await fallbackPage.close();

  expect(pageErrors).toEqual([]);
  expect(consoleErrors).toEqual([]);
  expect(networkRequests).toEqual([]);
});

test('file:// verifier HTML verifies checked-in synthetic sample Record packet and tampered copy', async ({
  page,
}, testInfo) => {
  const sampleDir = path.join(REPO_ROOT, 'examples', 'work-record-sample-packet');
  const guideText = fs.readFileSync(path.join(REPO_ROOT, 'docs', 'work-record-guide.md'), 'utf-8');
  const stampMatches = guideText.match(
    /RRFP1 rec=[0-9a-f]{16} seq=[1-9][0-9]* sha256=[0-9a-f]{64} utc=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z/g,
  );
  const sampleStamps = Array.from(new Set(stampMatches || []));
  expect(sampleStamps.length).toBe(2);
  const [earlyStamp, disclosureStamp] = sampleStamps;

  const fileUrl = pathToFileURL(VERIFIER_HTML_PATH).href;
  const pageErrors: string[] = [];
  const consoleErrors: string[] = [];
  const networkRequests: string[] = [];
  page.on('pageerror', (err) => pageErrors.push(err.message));
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });
  page.on('request', (req) => {
    const u = req.url();
    if (!u.startsWith('file://')) {
      networkRequests.push(u);
    }
  });

  await page.goto(fileUrl, { waitUntil: 'load' });
  const liveRegion = page.locator('#status-banner[role="status"][aria-live="polite"]');
  const folderInput = page.locator('#bundle-folder-input');
  const fpInput = page.locator('#fingerprint-input');

  // 1. Earlier milestone Record stamp -> clean append-only PASS with withheld items listed in Section 6.
  await fpInput.fill(earlyStamp);
  await folderInput.setInputFiles(sampleDir);
  await expect(liveRegion).toContainText('PASS — Record packet verified intact');
  await expect(page.locator('#results-root')).toContainText('Append-only since sequence #');
  await expect(page.locator('#results-root')).toContainText(
    'present in the record; content withheld in this Record packet; not checkable here',
  );

  // 2. Paper AI disclosure work record reference -> qualified PASS across 1 redacted gap.
  await fpInput.fill(disclosureStamp);
  await page.locator('#verify-button').click();
  await expect(liveRegion).toContainText('PASS — Record packet verified intact');
  await expect(page.locator('#results-root')).toContainText('across 1 redacted');

  // 3. Tampered copy of checked-in sample Record packet -> FAIL (altered).
  const tamperedDir = testInfo.outputPath('sample-packet-tampered');
  fs.cpSync(sampleDir, tamperedDir, { recursive: true });
  const manifestPath = path.join(tamperedDir, 'manifest.json');
  const manifestObj = JSON.parse(fs.readFileSync(manifestPath, 'utf-8'));
  manifestObj.chain.entries[0].entry.summary += ' (tampered)';
  fs.writeFileSync(manifestPath, `${JSON.stringify(manifestObj, null, 2)}\n`, 'utf-8');

  await fpInput.fill(earlyStamp);
  await folderInput.setInputFiles(tamperedDir);
  await expect(liveRegion).toContainText('FAIL');
  await expect(page.locator('#results-root')).toContainText('altered');

  // 4. Verified sample report (index.html) and how-to-check.html open cleanly with zero scripts/network and pass axe-core.
  for (const rel of ['index.html', 'how-to-check.html'] as const) {
    await page.goto(pathToFileURL(path.join(sampleDir, rel)).href, { waitUntil: 'load' });
    await expect(page.locator('h1')).toHaveCount(1);
    await expect(page.locator('script')).toHaveCount(0);
    const axe = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21aa'])
      .analyze();
    expect(axe.violations, `sample-packet-${rel}`).toEqual([]);
  }
  await page.goto(pathToFileURL(path.join(sampleDir, 'index.html')).href, { waitUntil: 'load' });
  await expect(page.locator('body')).toContainText('Linked after the fact');
  await expect(page.locator('body')).toContainText(
    'suggested by the assistant, accepted by the author',
  );

  expect(pageErrors).toEqual([]);
  expect(consoleErrors).toEqual([]);
  expect(networkRequests).toEqual([]);
});

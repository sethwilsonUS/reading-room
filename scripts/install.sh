#!/bin/sh
# One-paste guided installer for The Reading Room (macOS).
#
# Shows everything it will download and asks for confirmation before downloading
# a single byte. Uses uv for a pinned supported Python (avoiding source builds
# and Xcode Command Line Tools prompts) and verifies GitHub release archives
# (application source + prebuilt web interface) by SHA-256 checksum.
# Re-running preserves existing libraries, settings, and Reading Room.app.
set -eu

# Keep DEFAULT_RELEASE_TAG and PINNED_PYTHON in sync with pyproject.toml and
# src/book_library/install_defaults.py (enforced by tests/test_guided_install.py).
DEFAULT_RELEASE_TAG="v0.1.0"
PINNED_PYTHON="3.12"
RELEASE_REPO="sethwilsonUS/reading-room"
UV_INSTALLER_URL="https://astral.sh/uv/install.sh"

APP_DIR="$HOME/Applications/Reading Room"
APP_DIR_EXPLICIT=0
BOOKS_DIR=""
BOOKS_DIR_EXPLICIT=0
RELEASE_TAG="$DEFAULT_RELEASE_TAG"
RELEASE_BASE_URL=""
RELEASE_DIR=""
UV_INSTALLER_FILE=""
NON_INTERACTIVE=0
CONFIRM_DOWNLOADS=0
NO_OPEN=0
ALLOW_EXPERIMENTAL_PLATFORM=0

if [ "${READING_ROOM_NO_OPEN:-0}" = "1" ]; then
  NO_OPEN=1
fi

usage() {
  cat <<'EOF'
The Reading Room — Guided Installer

Usage:
  sh -c "$(curl -fsSL https://raw.githubusercontent.com/sethwilsonUS/reading-room/main/scripts/install.sh)"

Options:
  --app-dir PATH                  Folder for the Reading Room app (default: ~/Applications/Reading Room)
  --books-dir PATH                Folder for your books and private .library records (default: ~/Documents/Reading Room)
  --version TAG                   Release tag to install (default: v0.1.0)
  --release-base-url URL          Override HTTPS base URL for release archives and SHA256SUMS.txt
  --release-dir PATH              Install from a local directory of release archives (offline)
  --uv-installer-file PATH        Use a local uv installer script instead of downloading from astral.sh
  --yes, --confirm-downloads      Confirm planned downloads without an interactive prompt
  --non-interactive               Accept default or supplied paths without prompting (still requires --yes)
  --no-open                       Do not open Reading Room.app automatically when finished
  --allow-experimental-platform   Allow running on non-macOS platforms (skips Reading Room.app)
  -h, --help                      Show this help text
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --app-dir)
      [ "$#" -ge 2 ] || { echo 'Error: --app-dir requires a path.' >&2; exit 1; }
      APP_DIR="$2"; APP_DIR_EXPLICIT=1; shift 2 ;;
    --app-dir=*)
      APP_DIR=${1#--app-dir=}; APP_DIR_EXPLICIT=1; shift ;;
    --books-dir)
      [ "$#" -ge 2 ] || { echo 'Error: --books-dir requires a path.' >&2; exit 1; }
      BOOKS_DIR="$2"; BOOKS_DIR_EXPLICIT=1; shift 2 ;;
    --books-dir=*)
      BOOKS_DIR=${1#--books-dir=}; BOOKS_DIR_EXPLICIT=1; shift ;;
    --version)
      [ "$#" -ge 2 ] || { echo 'Error: --version requires a release tag.' >&2; exit 1; }
      RELEASE_TAG="$2"; shift 2 ;;
    --version=*)
      RELEASE_TAG=${1#--version=}; shift ;;
    --release-base-url)
      [ "$#" -ge 2 ] || { echo 'Error: --release-base-url requires an HTTPS URL.' >&2; exit 1; }
      RELEASE_BASE_URL="$2"; shift 2 ;;
    --release-base-url=*)
      RELEASE_BASE_URL=${1#--release-base-url=}; shift ;;
    --release-dir)
      [ "$#" -ge 2 ] || { echo 'Error: --release-dir requires a directory path.' >&2; exit 1; }
      RELEASE_DIR="$2"; shift 2 ;;
    --release-dir=*)
      RELEASE_DIR=${1#--release-dir=}; shift ;;
    --uv-installer-file)
      [ "$#" -ge 2 ] || { echo 'Error: --uv-installer-file requires a file path.' >&2; exit 1; }
      UV_INSTALLER_FILE="$2"; shift 2 ;;
    --uv-installer-file=*)
      UV_INSTALLER_FILE=${1#--uv-installer-file=}; shift ;;
    --yes|--confirm-downloads)
      CONFIRM_DOWNLOADS=1; shift ;;
    --non-interactive)
      NON_INTERACTIVE=1; shift ;;
    --no-open)
      NO_OPEN=1; shift ;;
    --allow-experimental-platform)
      ALLOW_EXPERIMENTAL_PLATFORM=1; shift ;;
    -h|--help)
      usage; exit 0 ;;
    *)
      printf 'Error: unknown option: %s\n' "$1" >&2
      usage >&2
      exit 1 ;;
  esac
done

OS_NAME=$(uname -s)
if [ "$OS_NAME" != "Darwin" ] && [ "$ALLOW_EXPERIMENTAL_PLATFORM" -eq 0 ]; then
  echo 'The Reading Room guided installer supports macOS. Pass --allow-experimental-platform on other Unix systems.' >&2
  exit 1
fi

case "$RELEASE_TAG" in
  v*) ;;
  *) RELEASE_TAG="v$RELEASE_TAG" ;;
esac
case "$RELEASE_TAG" in
  *..*|*/*|*\\*)
    printf 'Error: invalid release tag: %s\n' "$RELEASE_TAG" >&2
    exit 1 ;;
esac
if ! printf '%s' "$RELEASE_TAG" | grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$'; then
  printf 'Error: invalid release tag: %s\n' "$RELEASE_TAG" >&2
  exit 1
fi

if [ -z "$RELEASE_BASE_URL" ]; then
  RELEASE_BASE_URL="https://github.com/$RELEASE_REPO/releases/download/$RELEASE_TAG"
fi
case "$RELEASE_BASE_URL" in
  https://*) ;;
  *)
    printf 'Error: --release-base-url must start with https:// (got %s)\n' "$RELEASE_BASE_URL" >&2
    exit 1 ;;
esac
RELEASE_BASE_URL=${RELEASE_BASE_URL%/}

expand_path() {
  raw="$1"
  case "$raw" in
    "~") raw="$HOME" ;;
    "~/"*) raw="$HOME/${raw#\~/}" ;;
  esac
  case "$raw" in
    /*) ;;
    *) raw="$PWD/$raw" ;;
  esac
  # Strip trailing slashes except root '/'.
  while [ "$raw" != "/" ]; do
    case "$raw" in
      */) raw=${raw%/} ;;
      *) break ;;
    esac
  done
  printf '%s\n' "$raw"
}

find_uv() {
  if [ -n "${READING_ROOM_UV_BIN:-}" ]; then
    if [ -x "$READING_ROOM_UV_BIN" ]; then
      printf '%s\n' "$READING_ROOM_UV_BIN"
      return 0
    fi
    return 1
  fi
  if command -v uv >/dev/null 2>&1; then
    command -v uv
    return 0
  fi
  for candidate in "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv"; do
    if [ -x "$candidate" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}

if [ -n "$RELEASE_DIR" ]; then
  RELEASE_DIR=$(expand_path "$RELEASE_DIR")
  if [ -L "$RELEASE_DIR" ] || [ ! -d "$RELEASE_DIR" ]; then
    printf 'Error: --release-dir must be an existing directory (not a symlink): %s\n' "$RELEASE_DIR" >&2
    exit 1
  fi
fi

if [ -n "$UV_INSTALLER_FILE" ]; then
  UV_INSTALLER_FILE=$(expand_path "$UV_INSTALLER_FILE")
  if [ -L "$UV_INSTALLER_FILE" ] || [ ! -f "$UV_INSTALLER_FILE" ]; then
    printf 'Error: --uv-installer-file must be a regular file (not a symlink): %s\n' "$UV_INSTALLER_FILE" >&2
    exit 1
  fi
fi

UV_BIN=$(find_uv 2>/dev/null || true)
UV_PY=""
if [ -n "$UV_BIN" ]; then
  UV_PY=$("$UV_BIN" python find --no-python-downloads "$PINNED_PYTHON" 2>/dev/null || true)
fi

printf '\n=== The Reading Room — Guided Installer (%s) ===\n' "$RELEASE_TAG"
printf 'Your books, notes, and work records stay on this computer.\n'
printf 'No Python installer, Node.js, Git, or Xcode tools are needed.\n\n'

if [ "$NON_INTERACTIVE" -eq 0 ] && [ "$APP_DIR_EXPLICIT" -eq 0 ]; then
  printf 'Where should the Reading Room app live? [%s]: ' "$APP_DIR"
  IFS= read -r answer || answer=""
  if [ -n "$answer" ]; then
    APP_DIR="$answer"
  fi
fi
APP_DIR=$(expand_path "$APP_DIR")

if [ -L "$APP_DIR" ]; then
  printf 'Error: application folder must not be a symlink: %s\n' "$APP_DIR" >&2
  exit 1
fi
if [ -e "$APP_DIR" ] && [ ! -d "$APP_DIR" ]; then
  printf 'Error: application path exists and is not a folder: %s\n' "$APP_DIR" >&2
  exit 1
fi
if [ -e "$APP_DIR/.git" ]; then
  printf 'Error: %s looks like a Git developer checkout (.git exists).\n' "$APP_DIR" >&2
  printf 'To avoid overwriting local work, update it with: git pull --ff-only && ./bin/setup --frontend build\n' >&2
  exit 1
fi

EXISTING_BINDING="$APP_DIR/.reading-room/local.json"
SAVED_BOOKS_DIR=""
KEEP_SAVED_BOOKS=0
if [ -L "$APP_DIR/.reading-room" ] || [ -L "$EXISTING_BINDING" ]; then
  printf 'Error: existing checkout state in %s/.reading-room must not be a symlink.\n' "$APP_DIR" >&2
  exit 1
fi
if [ -f "$EXISTING_BINDING" ]; then
  printf 'Existing Reading Room installation found at %s.\n' "$APP_DIR"
  printf 'Re-running setup will preserve your existing books, settings, notes, and work records.\n\n'
  HELPER_PY=""
  if [ -x "$APP_DIR/.venv/bin/python" ]; then
    HELPER_PY="$APP_DIR/.venv/bin/python"
  elif [ -n "$UV_PY" ] && [ -x "$UV_PY" ]; then
    HELPER_PY="$UV_PY"
  fi
  if [ -n "$HELPER_PY" ]; then
    SAVED_BOOKS_DIR=$("$HELPER_PY" -c '
import json, sys
try:
    data = json.loads(open(sys.argv[1], encoding="utf-8").read())
    root = data.get("library_root")
    if isinstance(root, str) and root.startswith("/"):
        print(root)
except Exception:
    pass
' "$EXISTING_BINDING" 2>/dev/null || true)
  fi
fi

if [ "$BOOKS_DIR_EXPLICIT" -eq 0 ]; then
  if [ -n "$SAVED_BOOKS_DIR" ]; then
    DEFAULT_BOOKS_DISPLAY="$SAVED_BOOKS_DIR"
    DEFAULT_BOOKS_VALUE="$SAVED_BOOKS_DIR"
  elif [ -f "$EXISTING_BINDING" ]; then
    DEFAULT_BOOKS_DISPLAY="keep saved books folder from existing installation"
    DEFAULT_BOOKS_VALUE=""
    KEEP_SAVED_BOOKS=1
  else
    DEFAULT_BOOKS_DISPLAY="$HOME/Documents/Reading Room"
    DEFAULT_BOOKS_VALUE="$HOME/Documents/Reading Room"
  fi
  if [ "$NON_INTERACTIVE" -eq 0 ]; then
    printf 'Where should your books folder live? [%s]: ' "$DEFAULT_BOOKS_DISPLAY"
    IFS= read -r answer || answer=""
    if [ -n "$answer" ]; then
      BOOKS_DIR="$answer"
      KEEP_SAVED_BOOKS=0
    else
      BOOKS_DIR="$DEFAULT_BOOKS_VALUE"
    fi
  else
    BOOKS_DIR="$DEFAULT_BOOKS_VALUE"
  fi
fi

if [ -n "$BOOKS_DIR" ]; then
  BOOKS_DIR=$(expand_path "$BOOKS_DIR")
  case "$BOOKS_DIR/" in
    "$APP_DIR/"*)
      echo 'Error: choose a books folder outside the Reading Room app folder.' >&2
      exit 1 ;;
  esac
  case "$APP_DIR/" in
    "$BOOKS_DIR/"*)
      echo 'Error: choose an app folder outside your books folder.' >&2
      exit 1 ;;
  esac
fi

SOURCE_ARCHIVE="reading-room-${RELEASE_TAG}-source.tar.gz"
FRONTEND_ARCHIVE="reading-room-frontend-${RELEASE_TAG}.tar.gz"

printf '\nPlanned installation:\n'
printf '  App folder:   %s\n' "$APP_DIR"
if [ -n "$BOOKS_DIR" ]; then
  printf '  Books folder: %s\n' "$BOOKS_DIR"
else
  printf '  Books folder: (preserved from %s)\n' "$EXISTING_BINDING"
fi
printf '\nWhat will be downloaded before anything is installed:\n'
if [ -n "$RELEASE_DIR" ]; then
  printf '  1. Reading Room %s app files from local release folder (%s, verified by SHA-256)\n' "$RELEASE_TAG" "$RELEASE_DIR/$SOURCE_ARCHIVE"
else
  printf '  1. Reading Room %s app files from %s/%s (verified by SHA-256)\n' "$RELEASE_TAG" "$RELEASE_BASE_URL" "$SOURCE_ARCHIVE"
fi
if [ -n "$UV_BIN" ]; then
  printf '  2. uv Python manager: already installed at %s (no download needed)\n' "$UV_BIN"
elif [ -n "$UV_INSTALLER_FILE" ]; then
  printf '  2. uv Python manager: local installer script %s -> %s/.local/bin/uv (shell profiles untouched)\n' "$UV_INSTALLER_FILE" "$HOME"
else
  printf '  2. uv Python manager from %s -> %s/.local/bin/uv (no sudo; shell profiles untouched)\n' "$UV_INSTALLER_URL" "$HOME"
fi
if [ -n "$UV_PY" ]; then
  printf '  3. Python %s runtime: already installed at %s (no download needed)\n' "$PINNED_PYTHON" "$UV_PY"
else
  printf '  3. Standalone Python %s via uv -> %s/.local/share/uv (avoids Python 3.15 source builds and Xcode prompts)\n' "$PINNED_PYTHON" "$HOME"
fi
printf '  4. Locked Python packages for The Reading Room (inside %s/.venv)\n' "$APP_DIR"
if [ -n "$RELEASE_DIR" ]; then
  printf '  5. Prebuilt web interface from local release folder (%s, verified by SHA-256; no Node.js needed)\n' "$RELEASE_DIR/$FRONTEND_ARCHIVE"
else
  printf '  5. Prebuilt web interface from %s/%s (verified by SHA-256; no Node.js needed)\n' "$RELEASE_BASE_URL" "$FRONTEND_ARCHIVE"
fi
printf '\nNothing is installed system-wide, no books are moved or scanned, and paid AI features stay off.\n'

if [ "$CONFIRM_DOWNLOADS" -eq 0 ]; then
  if [ "$NON_INTERACTIVE" -eq 1 ]; then
    echo 'Installation stopped: --non-interactive requires --yes (or --confirm-downloads) before downloading.' >&2
    exit 1
  fi
  printf 'Download these files and install The Reading Room? [y/N]: '
  IFS= read -r confirm || confirm=""
  case "$confirm" in
    y|Y|yes|YES) ;;
    *)
      echo 'Installation cancelled. Nothing was downloaded or changed.'
      exit 1 ;;
  esac
fi

WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/reading-room-install.XXXXXX")
cleanup() {
  rm -rf "$WORK_DIR"
}
trap cleanup EXIT INT TERM

# Step 1: Ensure uv is installed (into ~/.local/bin without modifying shell profiles).
if [ -z "$UV_BIN" ]; then
  mkdir -p "$HOME/.local/bin"
  if [ -n "$UV_INSTALLER_FILE" ]; then
    printf '\nInstalling uv from local installer script...\n'
    UV_INSTALL_DIR="$HOME/.local/bin" UV_NO_MODIFY_PATH=1 sh "$UV_INSTALLER_FILE"
  else
    printf '\nDownloading and installing uv into %s/.local/bin...\n' "$HOME"
    CURL_BIN="/usr/bin/curl"
    [ -x "$CURL_BIN" ] || CURL_BIN=$(command -v curl || true)
    if [ -z "$CURL_BIN" ]; then
      echo 'Error: curl is required to download uv.' >&2
      exit 1
    fi
    UV_SCRIPT="$WORK_DIR/uv-install.sh"
    "$CURL_BIN" -fsSL --proto '=https' --tlsv1.2 "$UV_INSTALLER_URL" -o "$UV_SCRIPT"
    UV_INSTALL_DIR="$HOME/.local/bin" UV_NO_MODIFY_PATH=1 sh "$UV_SCRIPT"
  fi
  UV_BIN=$(find_uv 2>/dev/null || true)
  if [ -z "$UV_BIN" ]; then
    echo 'Error: uv installation finished, but the uv executable could not be found.' >&2
    exit 1
  fi
fi

# Step 2: Ensure pinned supported Python is installed via uv (no Xcode prompt).
if [ -z "$UV_PY" ]; then
  printf '\nInstalling standalone Python %s with uv...\n' "$PINNED_PYTHON"
  "$UV_BIN" python install "$PINNED_PYTHON"
  UV_PY=$("$UV_BIN" python find --no-python-downloads "$PINNED_PYTHON")
fi
if [ -z "$UV_PY" ] || [ ! -x "$UV_PY" ]; then
  printf 'Error: could not locate uv-managed Python %s.\n' "$PINNED_PYTHON" >&2
  exit 1
fi

# Step 3: Download (or read local), verify SHA-256, and safely install the release source files
# using the pinned Python 3.12 runtime (never /usr/bin/python3 or /usr/bin/git).
printf '\nVerifying and installing Reading Room %s into %s...\n' "$RELEASE_TAG" "$APP_DIR"
"$UV_PY" - "$APP_DIR" "$RELEASE_TAG" "$SOURCE_ARCHIVE" "$RELEASE_BASE_URL" "$RELEASE_DIR" "$WORK_DIR" "$BOOKS_DIR" <<'PY'
import gzip
import hashlib
import hmac
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request

app_dir = Path(sys.argv[1])
release_tag = sys.argv[2]
archive_name = sys.argv[3]
release_base_url = sys.argv[4]
release_dir_arg = sys.argv[5]
work_dir = Path(sys.argv[6])
books_dir_arg = sys.argv[7]

if books_dir_arg:
    app_resolved = app_dir.expanduser().resolve()
    books_resolved = Path(books_dir_arg).expanduser().resolve()
    if books_resolved == app_resolved or app_resolved in books_resolved.parents or books_resolved in app_resolved.parents:
        print('Install stopped: choose a books folder separate from the Reading Room app folder.', file=sys.stderr)
        raise SystemExit(1)

CHECKSUMS_NAME = 'SHA256SUMS.txt'
MAX_CHECKSUMS_BYTES = 1024 * 1024
MAX_SOURCE_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_SOURCE_UNCOMPRESSED_BYTES = 250 * 1024 * 1024
MAX_SOURCE_MEMBERS = 5000
PRESERVED_TOP_LEVEL = frozenset({'.reading-room', '.venv', '.agents', 'Reading Room.app', '.git'})
CHECKSUM_LINE_RE = re.compile(r'^([0-9a-f]{64})  ([^\s/\\][^\r\n/\\]*)$')


def reject_symlink(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f'{label} must not be a symlink: {path}')


def read_regular_bounded(path: Path, max_bytes: int, label: str) -> bytes:
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f'{label} must be a regular file: {path}')
    if st.st_size > max_bytes:
        raise ValueError(f'{label} exceeds maximum permitted size ({max_bytes} bytes).')
    chunks = []
    total = 0
    with path.open('rb') as stream:
        while chunk := stream.read(65536):
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f'{label} exceeded maximum permitted size ({max_bytes} bytes).')
            chunks.append(chunk)
    return b''.join(chunks)


class HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        parsed = urllib.parse.urlsplit(target)
        if parsed.scheme != 'https' or not parsed.netloc:
            raise ValueError(f'Refusing redirect to non-HTTPS URL: {target!r}')
        return super().redirect_request(req, fp, code, msg, headers, target)


def fetch_https(url: str, max_bytes: int) -> bytes:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != 'https' or not parsed.netloc or any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError(f'Download URL must use HTTPS: {url!r}')
    opener = urllib.request.build_opener(HttpsOnlyRedirectHandler())
    req = urllib.request.Request(url, headers={'User-Agent': 'reading-room-installer'})
    with opener.open(req, timeout=60) as resp:
        chunks = []
        total = 0
        while chunk := resp.read(65536):
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f'Downloaded file from {url} exceeded {max_bytes} bytes.')
            chunks.append(chunk)
        return b''.join(chunks)


def parse_checksums(text: str) -> dict[str, str]:
    entries: dict[str, str] = {}
    for line_no, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip():
            continue
        m = CHECKSUM_LINE_RE.fullmatch(raw)
        if not m:
            raise ValueError(f'Malformed line {line_no} in {CHECKSUMS_NAME}.')
        digest, filename = m.groups()
        if filename in {'.', '..'} or '..' in PurePosixPath(filename).parts:
            raise ValueError(f'Unsafe filename in {CHECKSUMS_NAME}: {filename!r}')
        if filename in entries:
            raise ValueError(f'Duplicate filename in {CHECKSUMS_NAME}: {filename!r}')
        entries[filename] = digest
    if not entries:
        raise ValueError(f'{CHECKSUMS_NAME} is empty.')
    return entries


try:
    if release_dir_arg:
        rdir = Path(release_dir_arg)
        reject_symlink(rdir, 'Release directory')
        checksums_bytes = read_regular_bounded(rdir / CHECKSUMS_NAME, MAX_CHECKSUMS_BYTES, CHECKSUMS_NAME)
        archive_bytes = read_regular_bounded(rdir / archive_name, MAX_SOURCE_ARCHIVE_BYTES, archive_name)
    else:
        checksums_bytes = fetch_https(f'{release_base_url}/{CHECKSUMS_NAME}', MAX_CHECKSUMS_BYTES)
        archive_bytes = fetch_https(f'{release_base_url}/{archive_name}', MAX_SOURCE_ARCHIVE_BYTES)

    checksums = parse_checksums(checksums_bytes.decode('utf-8'))
    expected = checksums.get(archive_name)
    if expected is None:
        raise ValueError(f'{CHECKSUMS_NAME} does not contain an entry for {archive_name}.')
    actual = hashlib.sha256(archive_bytes).hexdigest()
    if not hmac.compare_digest(actual, expected):
        raise ValueError(
            f'SHA-256 verification failed for {archive_name}: expected {expected}, got {actual}.'
        )
    print(f'Verified {archive_name} (SHA-256 {actual[:12]}...).', flush=True)

    tar_path = work_dir / 'source.tar'
    total = 0
    with gzip.GzipFile(fileobj=io.BytesIO(archive_bytes), mode='rb') as gz_in, tar_path.open('wb') as tar_out:
        while chunk := gz_in.read(65536):
            total += len(chunk)
            if total > MAX_SOURCE_UNCOMPRESSED_BYTES:
                raise ValueError('Source archive exceeded uncompressed size limit.')
            tar_out.write(chunk)

    extract_root = work_dir / 'extracted'
    extract_root.mkdir()
    with tarfile.open(tar_path, mode='r:') as tar:
        members = tar.getmembers()
        if not members:
            raise ValueError('Source archive is empty.')
        if len(members) > MAX_SOURCE_MEMBERS:
            raise ValueError(f'Source archive has too many members ({len(members)}).')
        roots: set[str] = set()
        rel_files: list[tuple[str, bool]] = []
        seen: set[str] = set()
        for member in members:
            name = member.name
            if not name or '\\' in name or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
                raise ValueError(f'Unsafe archive member name: {name!r}')
            path = PurePosixPath(name)
            if path.is_absolute() or '..' in path.parts or not path.parts:
                raise ValueError(f'Archive member escapes root: {name!r}')
            roots.add(path.parts[0])
            if member.isdir():
                continue
            if not member.isfile():
                raise ValueError(f'Non-regular entry in source archive (links are forbidden): {name!r}')
            if len(path.parts) < 2:
                raise ValueError(f'Top-level file without archive root directory: {name!r}')
            rel = '/'.join(path.parts[1:])
            if path.parts[1] in PRESERVED_TOP_LEVEL:
                raise ValueError(f'Source archive may not overwrite preserved directory: {rel!r}')
            if rel in seen:
                raise ValueError(f'Duplicate source archive entry: {rel!r}')
            seen.add(rel)
            rel_files.append((rel, bool(member.mode & 0o111)))
        if len(roots) != 1:
            raise ValueError(f'Source archive must contain exactly one root directory; found {sorted(roots)}.')
        if 'bin/setup' not in seen or 'pyproject.toml' not in seen:
            raise ValueError('Source archive is missing bin/setup or pyproject.toml.')
        tar.extractall(extract_root, members=members, filter='data')

    src_root = extract_root / next(iter(roots))

    # Validate destination ancestry is not a symlink and create app_dir cleanly.
    reject_symlink(app_dir, 'Application directory')
    if (app_dir / '.git').exists():
        raise ValueError(f'Refusing to overwrite Git checkout at {app_dir}.')
    app_dir.mkdir(parents=True, exist_ok=True)
    state_dir = app_dir / '.reading-room'
    reject_symlink(state_dir, 'Application state directory')
    state_dir.mkdir(exist_ok=True)
    manifest_path = state_dir / 'release-manifest.json'
    reject_symlink(manifest_path, 'Release manifest')

    previous_files: set[str] = set()
    if manifest_path.exists():
        old_data = json.loads(manifest_path.read_text(encoding='utf-8'))
        if isinstance(old_data, dict) and isinstance(old_data.get('files'), list):
            for entry in old_data['files']:
                if isinstance(entry, str):
                    p = PurePosixPath(entry)
                    if not p.is_absolute() and '..' not in p.parts and p.parts and p.parts[0] not in PRESERVED_TOP_LEVEL:
                        previous_files.add(p.as_posix())

    new_files: set[str] = set()
    for rel, executable in sorted(rel_files):
        dest = app_dir / rel
        # Verify no path component inside app_dir is a symlink.
        cur = app_dir
        for part in PurePosixPath(rel).parts[:-1]:
            cur = cur / part
            reject_symlink(cur, 'Application subdirectory')
            cur.mkdir(exist_ok=True)
        reject_symlink(dest, 'Application file')
        fd, tmp_name = tempfile.mkstemp(prefix='.install-', dir=dest.parent)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, 'wb') as out_stream:
                out_stream.write((src_root / rel).read_bytes())
            tmp_path.chmod(0o755 if executable else 0o644)
            os.replace(tmp_path, dest)
        finally:
            if tmp_path.exists():
                tmp_path.unlink()
        new_files.add(rel)

    # Remove obsolete files that belonged solely to an earlier release archive.
    for stale in sorted(previous_files - new_files, reverse=True):
        cur = app_dir
        safe_parent = True
        for part in PurePosixPath(stale).parts[:-1]:
            cur = cur / part
            try:
                if stat.S_ISLNK(os.lstat(cur).st_mode):
                    safe_parent = False
                    break
            except FileNotFoundError:
                safe_parent = False
                break
        if not safe_parent:
            continue
        target = app_dir / stale
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(st.st_mode):
            target.unlink()
            parent = target.parent
            while parent != app_dir:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent

    fd, tmp_manifest = tempfile.mkstemp(prefix='.manifest-', dir=state_dir)
    tmp_manifest_path = Path(tmp_manifest)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(
                {'schema_version': 1, 'release_tag': release_tag, 'source_sha256': actual, 'files': sorted(new_files)},
                stream,
                indent=2,
            )
            stream.write('\n')
        os.replace(tmp_manifest_path, manifest_path)
    finally:
        if tmp_manifest_path.exists():
            tmp_manifest_path.unlink()
except (OSError, ValueError, urllib.error.URLError, tarfile.TarError, gzip.BadGzipFile) as exc:
    print(f'Install stopped: {exc}', file=sys.stderr)
    raise SystemExit(1)
PY

# Step 4: Run setup using uv, pinned Python, and SHA-256 verified prebuilt frontend assets.
printf '\nFinishing Reading Room setup...\n'
set -- --use-uv --confirm-downloads --non-interactive --python "$PINNED_PYTHON" --frontend auto --release-version "$RELEASE_TAG"
if [ -n "$BOOKS_DIR" ]; then
  set -- "$@" --root "$BOOKS_DIR"
fi
if [ -n "$RELEASE_DIR" ]; then
  set -- "$@" --frontend-release-dir "$RELEASE_DIR"
else
  set -- "$@" --release-base-url "$RELEASE_BASE_URL"
fi
if [ "$ALLOW_EXPERIMENTAL_PLATFORM" -eq 1 ]; then
  set -- "$@" --allow-experimental-platform
fi
if [ "$NO_OPEN" -eq 0 ] && [ "$OS_NAME" = "Darwin" ]; then
  set -- "$@" --open-app
fi

unset PYTHONPATH
READING_ROOM_UV_BIN="$UV_BIN" "$APP_DIR/bin/setup" "$@"

if [ "$OS_NAME" = "Darwin" ]; then
  printf '\nThe Reading Room is installed in:\n  %s\n' "$APP_DIR"
  printf 'Open it anytime by double-clicking Reading Room.app inside that folder.\n'
  printf '(Keep Reading Room.app inside that folder; you can drag it to your Dock for quick access.)\n'
fi

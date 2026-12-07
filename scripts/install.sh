#!/bin/sh
# One-paste guided installer for The Reading Room (macOS).
#
# Shows everything it will download and asks for confirmation before downloading
# a single byte. Uses uv for a pinned supported Python (avoiding source builds
# and Xcode Command Line Tools prompts) and verifies GitHub release archives
# (application source + prebuilt web interface) by SHA-256 checksum before
# modifying any live installation files.
# Re-running preserves existing libraries, settings, and Reading Room.app.
set -eu

# Keep PINNED_PYTHON in sync with src/book_library/install_defaults.py
# (enforced by tests/test_onboarding.py).
PINNED_PYTHON="3.12"
RELEASE_REPO="sethwilsonUS/reading-room"
RELEASE_LATEST_URL="https://github.com/$RELEASE_REPO/releases/latest"
UV_INSTALLER_URL="https://astral.sh/uv/install.sh"

APP_DIR="$HOME/Applications/Reading Room"
APP_DIR_EXPLICIT=0
BOOKS_DIR=""
BOOKS_DIR_EXPLICIT=0
RELEASE_TAG=""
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
  --version TAG                   Specific release tag to install (default: latest published GitHub release)
  --release-base-url URL          Override HTTPS base URL for release archives and SHA256SUMS.txt (requires --version)
  --release-latest-url URL        Override HTTPS URL used to resolve the latest release redirect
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
    --release-latest-url)
      [ "$#" -ge 2 ] || { echo 'Error: --release-latest-url requires an HTTPS URL.' >&2; exit 1; }
      RELEASE_LATEST_URL="$2"; shift 2 ;;
    --release-latest-url=*)
      RELEASE_LATEST_URL=${1#--release-latest-url=}; shift ;;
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

validate_release_tag() {
  tag="$1"
  case "$tag" in
    v*) ;;
    *) tag="v$tag" ;;
  esac
  case "$tag" in
    *..*|*/*|*\\*)
      printf 'Error: invalid release tag: %s\n' "$1" >&2
      return 1 ;;
  esac
  if ! printf '%s' "$tag" | grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$'; then
    printf 'Error: invalid release tag: %s\n' "$1" >&2
    return 1
  fi
  printf '%s\n' "$tag"
}

if [ -n "$RELEASE_TAG" ]; then
  RELEASE_TAG=$(validate_release_tag "$RELEASE_TAG")
fi

case "$RELEASE_LATEST_URL" in
  https://*) ;;
  *)
    printf 'Error: --release-latest-url must start with https:// (got %s)\n' "$RELEASE_LATEST_URL" >&2
    exit 1 ;;
esac

if [ -n "$RELEASE_BASE_URL" ]; then
  if [ -z "$RELEASE_TAG" ]; then
    echo 'Error: --release-base-url requires --version TAG so archive filenames are unambiguous.' >&2
    exit 1
  fi
  case "$RELEASE_BASE_URL" in
    https://*) ;;
    *)
      printf 'Error: --release-base-url must start with https:// (got %s)\n' "$RELEASE_BASE_URL" >&2
      exit 1 ;;
  esac
  RELEASE_BASE_URL=${RELEASE_BASE_URL%/}
elif [ -n "$RELEASE_TAG" ]; then
  RELEASE_BASE_URL="https://github.com/$RELEASE_REPO/releases/download/$RELEASE_TAG"
fi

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
  # Normalize '.', '..', and redundant '/' lexically in POSIX sh.
  old_ifs=$IFS
  IFS='/'
  set -f
  # shellcheck disable=SC2086
  set -- $raw
  set +f
  IFS=$old_ifs
  norm=""
  for part in "$@"; do
    case "$part" in
      ""|".") continue ;;
      "..")
        if [ -n "$norm" ]; then
          norm=${norm%/*}
        fi
        ;;
      *) norm="$norm/$part" ;;
    esac
  done
  printf '%s\n' "${norm:-/}"
}

paths_overlap_lexical() {
  a="$1"
  b="$2"
  if [ "$OS_NAME" = "Darwin" ]; then
    a=$(printf '%s' "$a" | tr '[:upper:]' '[:lower:]')
    b=$(printf '%s' "$b" | tr '[:upper:]' '[:lower:]')
  fi
  case "$a/" in
    "$b/"*) return 0 ;;
  esac
  case "$b/" in
    "$a/"*) return 0 ;;
  esac
  return 1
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
  if [ -z "$RELEASE_TAG" ]; then
    if [ -L "$RELEASE_DIR/SHA256SUMS.txt" ] || [ ! -f "$RELEASE_DIR/SHA256SUMS.txt" ]; then
      printf 'Error: %s is missing SHA256SUMS.txt.\n' "$RELEASE_DIR" >&2
      exit 1
    fi
    FOUND_TAGS=$(sed -n 's/^[0-9a-f]\{64\}  reading-room-\(v[^/\\ ]*\)-source\.tar\.gz$/\1/p' "$RELEASE_DIR/SHA256SUMS.txt" | sort -u)
    TAG_COUNT=$(printf '%s\n' "$FOUND_TAGS" | sed '/^$/d' | wc -l | tr -d ' ')
    if [ "$TAG_COUNT" -ne 1 ]; then
      echo 'Error: could not uniquely determine the release tag from SHA256SUMS.txt; pass --version TAG.' >&2
      exit 1
    fi
    RELEASE_TAG=$(validate_release_tag "$FOUND_TAGS")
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
  # Pass --no-cache so pre-confirmation probes write nothing to ~/.cache/uv.
  UV_PY=$("$UV_BIN" python find --no-cache --no-python-downloads "$PINNED_PYTHON" 2>/dev/null || true)
fi

HEADER_VERSION="${RELEASE_TAG:-latest release}"
printf '\n=== The Reading Room — Guided Installer (%s) ===\n' "$HEADER_VERSION"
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
EXISTING_MANIFEST="$APP_DIR/.reading-room/release-manifest.json"
if [ -L "$APP_DIR/.reading-room" ] || [ -L "$EXISTING_BINDING" ] || [ -L "$EXISTING_MANIFEST" ]; then
  printf 'Error: existing checkout state in %s/.reading-room must not be a symlink.\n' "$APP_DIR" >&2
  exit 1
fi
if [ -d "$APP_DIR" ]; then
  APP_ENTRIES=$(ls -A "$APP_DIR" 2>/dev/null || true)
  if [ -n "$APP_ENTRIES" ] && [ ! -f "$EXISTING_MANIFEST" ]; then
    printf 'Error: %s already exists and is not empty (and is not a managed Reading Room installation).\n' "$APP_DIR" >&2
    printf 'Choose a new or empty app folder so existing files are not overwritten.\n' >&2
    exit 1
  fi
fi

SAVED_BOOKS_DIR=""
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
  else
    DEFAULT_BOOKS_DISPLAY="$HOME/Documents/Reading Room"
    DEFAULT_BOOKS_VALUE="$HOME/Documents/Reading Room"
  fi
  if [ "$NON_INTERACTIVE" -eq 0 ]; then
    printf 'Where should your books folder live? [%s]: ' "$DEFAULT_BOOKS_DISPLAY"
    IFS= read -r answer || answer=""
    if [ -n "$answer" ]; then
      BOOKS_DIR="$answer"
    else
      BOOKS_DIR="$DEFAULT_BOOKS_VALUE"
    fi
  else
    BOOKS_DIR="$DEFAULT_BOOKS_VALUE"
  fi
fi

if [ -n "$BOOKS_DIR" ]; then
  BOOKS_DIR=$(expand_path "$BOOKS_DIR")
  if paths_overlap_lexical "$BOOKS_DIR" "$APP_DIR"; then
    echo 'Error: choose a books folder separate from the Reading Room app folder.' >&2
    exit 1
  fi
fi

printf '\nPlanned installation:\n'
printf '  App folder:   %s\n' "$APP_DIR"
if [ -n "$BOOKS_DIR" ]; then
  printf '  Books folder: %s\n' "$BOOKS_DIR"
else
  printf '  Books folder: (preserved from %s)\n' "$EXISTING_BINDING"
fi
printf '\nWhat will be downloaded before anything is installed:\n'
if [ -n "$RELEASE_DIR" ]; then
  printf '  1. Reading Room %s app files from local release folder (%s/reading-room-%s-source.tar.gz, verified by SHA-256)\n' "$RELEASE_TAG" "$RELEASE_DIR" "$RELEASE_TAG"
elif [ -n "$RELEASE_TAG" ]; then
  printf '  1. Reading Room %s app files from %s/reading-room-%s-source.tar.gz (verified by SHA-256)\n' "$RELEASE_TAG" "$RELEASE_BASE_URL" "$RELEASE_TAG"
else
  printf '  1. Latest published Reading Room release from %s (resolved over HTTPS and verified by SHA-256)\n' "$RELEASE_LATEST_URL"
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
  printf '  5. Prebuilt web interface from local release folder (%s/reading-room-frontend-%s.tar.gz, verified by SHA-256; no Node.js needed)\n' "$RELEASE_DIR" "$RELEASE_TAG"
elif [ -n "$RELEASE_TAG" ]; then
  printf '  5. Prebuilt web interface from %s/reading-room-frontend-%s.tar.gz (verified by SHA-256; no Node.js needed)\n' "$RELEASE_BASE_URL" "$RELEASE_TAG"
else
  printf '  5. Prebuilt web interface from the same GitHub release (verified by SHA-256; no Node.js needed)\n'
fi
printf '\nNothing is installed system-wide, no books are moved or scanned, fresh libraries start with paid AI features off, and existing library permissions and settings are preserved.\n'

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
    "$CURL_BIN" -fsSL --proto '=https' --proto-redir '=https' --tlsv1.2 "$UV_INSTALLER_URL" -o "$UV_SCRIPT"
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
  UV_PY=$("$UV_BIN" python find --no-cache --no-python-downloads "$PINNED_PYTHON")
fi
if [ -z "$UV_PY" ] || [ ! -x "$UV_PY" ]; then
  printf 'Error: could not locate uv-managed Python %s.\n' "$PINNED_PYTHON" >&2
  exit 1
fi

# Step 3: Resolve tag (if latest), download/read & SHA-256-verify BOTH source and
# prebuilt frontend archives + validate archive safety + check destination ownership
# BEFORE modifying a single file inside APP_DIR.
printf '\nVerifying release archives and installing into %s...\n' "$APP_DIR"
"$UV_PY" - \
  "$APP_DIR" \
  "$RELEASE_TAG" \
  "$RELEASE_BASE_URL" \
  "$RELEASE_LATEST_URL" \
  "$RELEASE_REPO" \
  "$RELEASE_DIR" \
  "$WORK_DIR" \
  "$BOOKS_DIR" <<'PY'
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
release_tag_arg = sys.argv[2]
release_base_url_arg = sys.argv[3]
release_latest_url = sys.argv[4]
release_repo = sys.argv[5]
release_dir_arg = sys.argv[6]
work_dir = Path(sys.argv[7])
books_dir_arg = sys.argv[8]

CHECKSUMS_NAME = 'SHA256SUMS.txt'
MAX_CHECKSUMS_BYTES = 1024 * 1024
MAX_SOURCE_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_SOURCE_UNCOMPRESSED_BYTES = 250 * 1024 * 1024
MAX_SOURCE_MEMBERS = 5000
MAX_FRONTEND_ARCHIVE_BYTES = 50 * 1024 * 1024
MAX_FRONTEND_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
MAX_FRONTEND_MEMBERS = 2000
PRESERVED_TOP_LEVEL = frozenset({'.reading-room', '.venv', '.agents', 'Reading Room.app', '.git'})
CHECKSUM_LINE_RE = re.compile(r'^([0-9a-f]{64})  ([^\s/\\][^\r\n/\\]*)$')
RELEASE_TAG_RE = re.compile(r'^v[0-9]+\.[0-9]+\.[0-9]+(?:[.-][0-9A-Za-z.-]+)?$')
FRONTEND_ASSET_SUFFIXES = frozenset({
    '.html', '.js', '.mjs', '.css', '.svg', '.txt', '.json',
    '.woff', '.woff2', '.png', '.ico', '.webp', '.webmanifest',
})
FRONTEND_EXCLUDED_PARTS = frozenset({
    '__pycache__', '.pytest_cache', 'node_modules', 'test-results', 'playwright-report',
    '.DS_Store', '.library', '.catalog', '.reading-room', '_work', 'reports', 'books', '.venv', '.git',
})


def reject_symlink(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f'{label} must not be a symlink: {path}')


def split_existing_prefix(path: Path) -> tuple[Path, tuple[str, ...]]:
    normalized = Path(os.path.abspath(os.path.expanduser(str(path))))
    tail: list[str] = []
    cur = normalized
    while not cur.exists():
        parent = cur.parent
        if parent == cur:
            break
        tail.append(cur.name)
        cur = parent
    tail.reverse()
    return cur.resolve(), tuple(tail)


def is_case_insensitive_dir(directory: Path) -> bool:
    cur = directory
    while True:
        name = cur.name
        if name and name.swapcase() != name:
            swapped = cur.parent / name.swapcase()
            try:
                if swapped.exists() and os.path.samefile(cur, swapped):
                    return True
                return False
            except OSError:
                pass
        if cur.parent == cur:
            break
        cur = cur.parent
    return sys.platform == 'darwin'


def is_same_or_ancestor(anc_a: Path, tail_a: tuple[str, ...], anc_b: Path, tail_b: tuple[str, ...]) -> bool:
    if not tail_a:
        cur = anc_b
        while True:
            try:
                if os.path.samefile(anc_a, cur):
                    return True
            except OSError:
                pass
            if cur.parent == cur:
                return False
            cur = cur.parent
    try:
        if not os.path.samefile(anc_a, anc_b):
            return False
    except OSError:
        return False
    if len(tail_a) > len(tail_b):
        return False
    if is_case_insensitive_dir(anc_a):
        return tuple(p.casefold() for p in tail_a) == tuple(p.casefold() for p in tail_b[:len(tail_a)])
    return tail_a == tail_b[:len(tail_a)]


def paths_overlap(path_a: Path, path_b: Path) -> bool:
    anc_a, tail_a = split_existing_prefix(path_a)
    anc_b, tail_b = split_existing_prefix(path_b)
    return is_same_or_ancestor(anc_a, tail_a, anc_b, tail_b) or is_same_or_ancestor(anc_b, tail_b, anc_a, tail_a)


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
        if parsed.scheme != 'https' or not parsed.netloc or any(ord(ch) < 32 or ord(ch) == 127 for ch in target):
            raise ValueError(f'Refusing redirect to non-HTTPS URL: {target!r}')
        return super().redirect_request(req, fp, code, msg, headers, target)


def validate_https_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != 'https' or not parsed.netloc or any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError(f'Download URL must use HTTPS: {url!r}')
    return url


def resolve_latest_release_tag(latest_url: str) -> str:
    validate_https_url(latest_url)
    opener = urllib.request.build_opener(HttpsOnlyRedirectHandler())
    req = urllib.request.Request(latest_url, headers={'User-Agent': 'reading-room-installer'}, method='HEAD')
    try:
        with opener.open(req, timeout=60) as resp:
            final_url = resp.geturl()
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        if code == 405:
            req_get = urllib.request.Request(latest_url, headers={'User-Agent': 'reading-room-installer'})
            with opener.open(req_get, timeout=60) as resp:
                final_url = resp.geturl()
        else:
            raise ValueError(f'Could not resolve latest release from {latest_url} (HTTP {code}).') from exc
    validate_https_url(final_url)
    parsed = urllib.parse.urlsplit(final_url)
    marker = '/releases/tag/'
    if marker not in parsed.path:
        raise ValueError(f'Latest release redirect did not resolve to a release tag URL: {final_url!r}')
    tag = urllib.parse.unquote(parsed.path.split(marker, 1)[1].strip('/'))
    if not tag or '/' in tag or '..' in tag or not RELEASE_TAG_RE.fullmatch(tag):
        raise ValueError(f'Invalid release tag returned by latest release redirect: {tag!r}')
    return tag


def fetch_https(url: str, max_bytes: int) -> bytes:
    validate_https_url(url)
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


def decompress_bounded(gz_bytes: bytes, dest_tar: Path, max_bytes: int, label: str) -> None:
    total = 0
    with gzip.GzipFile(fileobj=io.BytesIO(gz_bytes), mode='rb') as gz_in, dest_tar.open('wb') as tar_out:
        while chunk := gz_in.read(65536):
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f'{label} exceeded uncompressed size limit ({max_bytes} bytes).')
            tar_out.write(chunk)


def validate_frontend_tar(tar_path: Path) -> None:
    with tarfile.open(tar_path, mode='r:') as tar:
        members = tar.getmembers()
        if not members:
            raise ValueError('Prebuilt frontend archive is empty.')
        if len(members) > MAX_FRONTEND_MEMBERS:
            raise ValueError(f'Prebuilt frontend archive contains too many entries ({len(members)}).')
        seen: set[str] = set()
        total_bytes = 0
        for member in members:
            name = member.name
            if not name or '\\' in name or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
                raise ValueError(f'Unsafe entry name in frontend archive: {name!r}')
            path = PurePosixPath(name)
            if path.is_absolute() or '..' in path.parts or not path.parts or path.parts[0] != 'frontend_dist':
                raise ValueError(f'Frontend archive entry escapes frontend_dist/: {name!r}')
            if member.isdir():
                if any(part in FRONTEND_EXCLUDED_PARTS for part in path.parts[1:]):
                    raise ValueError(f'Disallowed directory in frontend archive: {name!r}')
                continue
            if not member.isfile():
                raise ValueError(f'Non-regular entry in frontend archive: {name!r}')
            if member.size < 0:
                raise ValueError(f'Invalid size in frontend archive: {name!r}')
            total_bytes += member.size
            if total_bytes > MAX_FRONTEND_UNCOMPRESSED_BYTES:
                raise ValueError('Prebuilt frontend archive exceeds maximum uncompressed size.')
            normalized = path.as_posix()
            if normalized in seen:
                raise ValueError(f'Duplicate entry in frontend archive: {normalized!r}')
            seen.add(normalized)
            rel_parts = path.parts[1:]
            if not rel_parts:
                raise ValueError(f'Invalid frontend file path: {name!r}')
            if path.name == '.env' or path.name.startswith('.env.'):
                raise ValueError(f'Disallowed file in frontend archive: {normalized!r}')
            if any(part in FRONTEND_EXCLUDED_PARTS for part in rel_parts):
                raise ValueError(f'Disallowed path in frontend archive: {normalized!r}')
            if path.suffix.lower() not in FRONTEND_ASSET_SUFFIXES:
                raise ValueError(f'Unexpected file type in frontend archive: {normalized!r}')
        if 'frontend_dist/index.html' not in seen:
            raise ValueError('Prebuilt frontend archive is missing frontend_dist/index.html.')


try:
    if books_dir_arg and paths_overlap(app_dir, Path(books_dir_arg)):
        raise ValueError('Choose a books folder separate from the Reading Room app folder.')

    # Validate existing destination BEFORE any network download or mutation.
    reject_symlink(app_dir, 'Application directory')
    if app_dir.exists() and not app_dir.is_dir():
        raise ValueError(f'Application path exists and is not a folder: {app_dir}')
    if (app_dir / '.git').exists():
        raise ValueError(f'Refusing to overwrite Git checkout at {app_dir}.')
    state_dir = app_dir / '.reading-room'
    reject_symlink(state_dir, 'Application state directory')
    manifest_path = state_dir / 'release-manifest.json'
    reject_symlink(manifest_path, 'Release manifest')

    previous_files: set[str] = set()
    existing_non_empty = app_dir.is_dir() and any(app_dir.iterdir())
    if existing_non_empty:
        if not manifest_path.is_file():
            raise ValueError(
                f'{app_dir} already exists and is not empty (and is not a managed Reading Room installation). '
                'Choose a new or empty folder so existing files are not overwritten.'
            )
        old_data = json.loads(manifest_path.read_text(encoding='utf-8'))
        if (
            not isinstance(old_data, dict)
            or old_data.get('schema_version') != 1
            or not isinstance(old_data.get('files'), list)
        ):
            raise ValueError(f'Existing release manifest is invalid: {manifest_path}')
        for entry in old_data['files']:
            if not isinstance(entry, str):
                raise ValueError(f'Existing release manifest has a non-string entry: {manifest_path}')
            p = PurePosixPath(entry)
            if p.is_absolute() or '..' in p.parts or not p.parts or p.parts[0] in PRESERVED_TOP_LEVEL:
                raise ValueError(f'Existing release manifest has an unsafe path: {entry!r}')
            previous_files.add(p.as_posix())

    # Resolve tag (after confirmation!) when installing latest GitHub release.
    release_tag = release_tag_arg
    release_base_url = release_base_url_arg
    if not release_tag:
        if release_dir_arg:
            raise ValueError('Release tag could not be determined for local release directory.')
        release_tag = resolve_latest_release_tag(release_latest_url)
        release_base_url = f'https://github.com/{release_repo}/releases/download/{release_tag}'
        print(f'Resolved latest release: {release_tag}', flush=True)
    elif not release_base_url and not release_dir_arg:
        release_base_url = f'https://github.com/{release_repo}/releases/download/{release_tag}'

    source_archive_name = f'reading-room-{release_tag}-source.tar.gz'
    frontend_archive_name = f'reading-room-frontend-{release_tag}.tar.gz'

    # Fetch/read SHA256SUMS.txt + BOTH source and frontend archives BEFORE mutating app_dir.
    if release_dir_arg:
        rdir = Path(release_dir_arg)
        reject_symlink(rdir, 'Release directory')
        checksums_bytes = read_regular_bounded(rdir / CHECKSUMS_NAME, MAX_CHECKSUMS_BYTES, CHECKSUMS_NAME)
        source_bytes = read_regular_bounded(rdir / source_archive_name, MAX_SOURCE_ARCHIVE_BYTES, source_archive_name)
        frontend_bytes = read_regular_bounded(rdir / frontend_archive_name, MAX_FRONTEND_ARCHIVE_BYTES, frontend_archive_name)
    else:
        try:
            checksums_bytes = fetch_https(f'{release_base_url}/{CHECKSUMS_NAME}', MAX_CHECKSUMS_BYTES)
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code == 404:
                raise ValueError(
                    f'Release {release_tag} does not include guided-install assets ({CHECKSUMS_NAME}). '
                    'Wait for a release with prebuilt assets or specify --version TAG.'
                ) from exc
            raise
        source_bytes = fetch_https(f'{release_base_url}/{source_archive_name}', MAX_SOURCE_ARCHIVE_BYTES)
        frontend_bytes = fetch_https(f'{release_base_url}/{frontend_archive_name}', MAX_FRONTEND_ARCHIVE_BYTES)

    checksums = parse_checksums(checksums_bytes.decode('utf-8'))
    for filename, payload in ((source_archive_name, source_bytes), (frontend_archive_name, frontend_bytes)):
        expected = checksums.get(filename)
        if expected is None:
            raise ValueError(f'{CHECKSUMS_NAME} does not contain an entry for {filename}.')
        actual_hash = hashlib.sha256(payload).hexdigest()
        if not hmac.compare_digest(actual_hash, expected):
            raise ValueError(
                f'SHA-256 verification failed for {filename}: expected {expected}, got {actual_hash}.'
            )
    source_sha256 = hashlib.sha256(source_bytes).hexdigest()
    frontend_sha256 = hashlib.sha256(frontend_bytes).hexdigest()
    print(f'Verified {source_archive_name} (SHA-256 {source_sha256[:12]}...).', flush=True)
    print(f'Verified {frontend_archive_name} (SHA-256 {frontend_sha256[:12]}...).', flush=True)

    # Structurally validate BOTH archives before extracting or modifying app_dir.
    frontend_tar_path = work_dir / 'frontend.tar'
    decompress_bounded(frontend_bytes, frontend_tar_path, MAX_FRONTEND_UNCOMPRESSED_BYTES, 'Prebuilt frontend archive')
    validate_frontend_tar(frontend_tar_path)

    source_tar_path = work_dir / 'source.tar'
    decompress_bounded(source_bytes, source_tar_path, MAX_SOURCE_UNCOMPRESSED_BYTES, 'Source archive')

    extract_root = work_dir / 'extracted'
    extract_root.mkdir()
    with tarfile.open(source_tar_path, mode='r:') as tar:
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

    # Preflight EVERY destination path before modifying a single file inside app_dir.
    if app_dir.exists():
        for rel, _ in sorted(rel_files):
            cur = app_dir
            for part in PurePosixPath(rel).parts[:-1]:
                cur = cur / part
                reject_symlink(cur, 'Application subdirectory')
            dest = app_dir / rel
            reject_symlink(dest, 'Application file')
            try:
                os.lstat(dest)
                dest_exists = True
            except FileNotFoundError:
                dest_exists = False
            if dest_exists and rel not in previous_files:
                raise ValueError(
                    f'Refusing to overwrite unowned existing file in {app_dir}: {rel}. '
                    'Move it aside or choose a new application folder.'
                )

    # Persist verified frontend + checksums into work_dir/verified-release for bin/setup.
    verified_dir = work_dir / 'verified-release'
    verified_dir.mkdir()
    (verified_dir / CHECKSUMS_NAME).write_bytes(checksums_bytes)
    (verified_dir / frontend_archive_name).write_bytes(frontend_bytes)
    (work_dir / 'resolved-tag.txt').write_text(release_tag, encoding='utf-8')

    # Snapshot existing managed files, frontend_dist, and release-manifest.json BEFORE
    # modifying app_dir so any failure in extraction or bin/setup rolls back cleanly.
    rollback_dir = work_dir / 'rollback'
    rollback_files_dir = rollback_dir / 'files'
    rollback_dir.mkdir()
    rollback_files_dir.mkdir()
    existed_before = app_dir.exists()
    was_existing_install = manifest_path.is_file()
    restored_files: list[list[object]] = []
    if was_existing_install:
        (rollback_dir / 'release-manifest.json').write_bytes(manifest_path.read_bytes())
        for prev_rel in sorted(previous_files):
            prev_path = app_dir / prev_rel
            try:
                st = os.lstat(prev_path)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(st.st_mode):
                backup_target = rollback_files_dir / prev_rel
                backup_target.parent.mkdir(parents=True, exist_ok=True)
                backup_target.write_bytes(prev_path.read_bytes())
                restored_files.append([prev_rel, stat.S_IMODE(st.st_mode)])
        prev_frontend = app_dir / 'src' / 'book_library' / 'frontend_dist'
        if prev_frontend.is_dir() and not prev_frontend.is_symlink():
            shutil.copytree(prev_frontend, rollback_dir / 'frontend_dist', symlinks=False)

    new_rel_set = {rel for rel, _ in rel_files}
    rollback_plan = {
        'app_dir': str(app_dir),
        'existed_before': existed_before,
        'was_existing_install': was_existing_install,
        'restored_files': restored_files,
        'added_files': sorted(new_rel_set - previous_files),
        'has_frontend_backup': (rollback_dir / 'frontend_dist').is_dir(),
    }
    (rollback_dir / 'plan.json').write_text(json.dumps(rollback_plan, indent=2) + '\n', encoding='utf-8')

    def rollback_live_files() -> None:
        # Remove newly added files from the failed update.
        for added_rel in sorted(rollback_plan['added_files'], reverse=True):
            cur = app_dir
            safe_parent = True
            for part in PurePosixPath(added_rel).parts[:-1]:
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
            target = app_dir / added_rel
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

        if was_existing_install:
            for prev_rel, mode in restored_files:
                dest = app_dir / str(prev_rel)
                cur = app_dir
                for part in PurePosixPath(str(prev_rel)).parts[:-1]:
                    cur = cur / part
                    reject_symlink(cur, 'Application subdirectory')
                    cur.mkdir(exist_ok=True)
                reject_symlink(dest, 'Application file')
                fd_rb, tmp_rb = tempfile.mkstemp(prefix='.rollback-', dir=dest.parent)
                tmp_rb_path = Path(tmp_rb)
                try:
                    with os.fdopen(fd_rb, 'wb') as out_stream:
                        out_stream.write((rollback_files_dir / str(prev_rel)).read_bytes())
                    tmp_rb_path.chmod(int(mode))
                    os.replace(tmp_rb_path, dest)
                finally:
                    if tmp_rb_path.exists():
                        tmp_rb_path.unlink()
            backup_fe = rollback_dir / 'frontend_dist'
            if backup_fe.is_dir():
                pkg_dir = app_dir / 'src' / 'book_library'
                pkg_dir.mkdir(parents=True, exist_ok=True)
                live_fe = pkg_dir / 'frontend_dist'
                reject_symlink(live_fe, 'frontend_dist')
                stage_fe = Path(tempfile.mkdtemp(prefix='.frontend-rb-', dir=pkg_dir))
                try:
                    restored_fe = stage_fe / 'frontend_dist'
                    shutil.copytree(backup_fe, restored_fe, symlinks=False)
                    if live_fe.exists():
                        os.replace(live_fe, stage_fe / 'replaced_frontend_dist')
                    os.replace(restored_fe, live_fe)
                finally:
                    shutil.rmtree(stage_fe, ignore_errors=True)
            backup_manifest = rollback_dir / 'release-manifest.json'
            if backup_manifest.is_file():
                state_dir.mkdir(exist_ok=True)
                fd_m, tmp_m = tempfile.mkstemp(prefix='.manifest-rb-', dir=state_dir)
                tmp_m_path = Path(tmp_m)
                try:
                    with os.fdopen(fd_m, 'wb') as out_stream:
                        out_stream.write(backup_manifest.read_bytes())
                    os.replace(tmp_m_path, manifest_path)
                finally:
                    if tmp_m_path.exists():
                        tmp_m_path.unlink()
        else:
            # Since app_dir was nonexistent or empty before this fresh install started,
            # every entry now inside app_dir was created by this failed attempt (including
            # Python __pycache__, .egg-info, .venv, frontend_dist, .agents, Reading Room.app,
            # and .reading-room). Remove them cleanly without following symlinks so retries
            # are never blocked by leftover files.
            reject_symlink(app_dir, 'Application directory')
            if app_dir.is_dir():
                for child in list(app_dir.iterdir()):
                    st = os.lstat(child)
                    if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                        shutil.rmtree(child)
                    else:
                        child.unlink()
                if not existed_before:
                    try:
                        app_dir.rmdir()
                    except OSError:
                        pass

    # Commit validated source files into app_dir (rolling back on any partial write failure).
    app_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(exist_ok=True)

    new_files: set[str] = set()
    try:
        for rel, executable in sorted(rel_files):
            dest = app_dir / rel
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
                    {
                        'schema_version': 1,
                        'release_tag': release_tag,
                        'source_sha256': source_sha256,
                        'frontend_sha256': frontend_sha256,
                        'files': sorted(new_files),
                    },
                    stream,
                    indent=2,
                )
                stream.write('\n')
            os.replace(tmp_manifest_path, manifest_path)
        finally:
            if tmp_manifest_path.exists():
                tmp_manifest_path.unlink()
    except Exception:
        rollback_live_files()
        raise
except urllib.error.HTTPError as exc:
    code = exc.code
    exc.close()
    print(f'Install stopped: HTTP {code} while downloading release files.', file=sys.stderr)
    raise SystemExit(1)
except (OSError, ValueError, urllib.error.URLError, tarfile.TarError, gzip.BadGzipFile) as exc:
    print(f'Install stopped: {exc}', file=sys.stderr)
    raise SystemExit(1)
PY

RESOLVED_TAG=$(cat "$WORK_DIR/resolved-tag.txt")

# Step 4: Run setup using uv, pinned Python, and the already-verified prebuilt frontend assets.
# If bin/setup fails during an update, roll back the managed source files, frontend_dist,
# and release-manifest.json so the previous working installation remains intact.
printf '\nFinishing Reading Room setup (%s)...\n' "$RESOLVED_TAG"
set -- --use-uv --confirm-downloads --non-interactive --python "$PINNED_PYTHON" \
  --frontend prebuilt --release-version "$RESOLVED_TAG" \
  --frontend-release-dir "$WORK_DIR/verified-release"
if [ -n "$BOOKS_DIR" ]; then
  set -- "$@" --root "$BOOKS_DIR"
fi
if [ "$ALLOW_EXPERIMENTAL_PLATFORM" -eq 1 ]; then
  set -- "$@" --allow-experimental-platform
fi
if [ "$NO_OPEN" -eq 0 ] && [ "$OS_NAME" = "Darwin" ]; then
  set -- "$@" --open-app
fi

unset PYTHONPATH
SETUP_RC=0
READING_ROOM_UV_BIN="$UV_BIN" "$APP_DIR/bin/setup" "$@" || SETUP_RC=$?
if [ "$SETUP_RC" -ne 0 ]; then
  printf '\nSetup failed (exit %s); restoring previous Reading Room installation files...\n' "$SETUP_RC" >&2
  "$UV_PY" - "$WORK_DIR/rollback" <<'ROLLBACK_PY'
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import sys
import tempfile

rollback_dir = Path(sys.argv[1])
plan = json.loads((rollback_dir / 'plan.json').read_text(encoding='utf-8'))
app_dir = Path(plan['app_dir'])
state_dir = app_dir / '.reading-room'
manifest_path = state_dir / 'release-manifest.json'
rollback_files_dir = rollback_dir / 'files'


def reject_symlink(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f'{label} must not be a symlink: {path}')


for added_rel in sorted(plan.get('added_files', []), reverse=True):
    cur = app_dir
    safe_parent = True
    for part in PurePosixPath(added_rel).parts[:-1]:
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
    target = app_dir / added_rel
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

if plan.get('was_existing_install'):
    for prev_rel, mode in plan.get('restored_files', []):
        dest = app_dir / str(prev_rel)
        cur = app_dir
        for part in PurePosixPath(str(prev_rel)).parts[:-1]:
            cur = cur / part
            reject_symlink(cur, 'Application subdirectory')
            cur.mkdir(exist_ok=True)
        reject_symlink(dest, 'Application file')
        fd_rb, tmp_rb = tempfile.mkstemp(prefix='.rollback-', dir=dest.parent)
        tmp_rb_path = Path(tmp_rb)
        try:
            with os.fdopen(fd_rb, 'wb') as out_stream:
                out_stream.write((rollback_files_dir / str(prev_rel)).read_bytes())
            tmp_rb_path.chmod(int(mode))
            os.replace(tmp_rb_path, dest)
        finally:
            if tmp_rb_path.exists():
                tmp_rb_path.unlink()
    backup_fe = rollback_dir / 'frontend_dist'
    if plan.get('has_frontend_backup') and backup_fe.is_dir():
        pkg_dir = app_dir / 'src' / 'book_library'
        pkg_dir.mkdir(parents=True, exist_ok=True)
        live_fe = pkg_dir / 'frontend_dist'
        reject_symlink(live_fe, 'frontend_dist')
        stage_fe = Path(tempfile.mkdtemp(prefix='.frontend-rb-', dir=pkg_dir))
        try:
            restored_fe = stage_fe / 'frontend_dist'
            shutil.copytree(backup_fe, restored_fe, symlinks=False)
            if live_fe.exists():
                os.replace(live_fe, stage_fe / 'replaced_frontend_dist')
            os.replace(restored_fe, live_fe)
        finally:
            shutil.rmtree(stage_fe, ignore_errors=True)
    backup_manifest = rollback_dir / 'release-manifest.json'
    if backup_manifest.is_file():
        state_dir.mkdir(exist_ok=True)
        fd_m, tmp_m = tempfile.mkstemp(prefix='.manifest-rb-', dir=state_dir)
        tmp_m_path = Path(tmp_m)
        try:
            with os.fdopen(fd_m, 'wb') as out_stream:
                out_stream.write(backup_manifest.read_bytes())
            os.replace(tmp_m_path, manifest_path)
        finally:
            if tmp_m_path.exists():
                tmp_m_path.unlink()
else:
    # Since app_dir was nonexistent or empty before this fresh install started,
    # remove every entry created by this failed attempt (including __pycache__,
    # .egg-info, .venv, frontend_dist, .agents, Reading Room.app, and .reading-room)
    # without following symlinks so retrying the same install command succeeds cleanly.
    reject_symlink(app_dir, 'Application directory')
    if app_dir.is_dir():
        for child in list(app_dir.iterdir()):
            st = os.lstat(child)
            if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                shutil.rmtree(child)
            else:
                child.unlink()
        if not plan.get('existed_before'):
            try:
                app_dir.rmdir()
            except OSError:
                pass
ROLLBACK_PY
  exit "$SETUP_RC"
fi

if [ "$OS_NAME" = "Darwin" ]; then
  printf '\nThe Reading Room is installed in:\n  %s\n' "$APP_DIR"
  printf 'Open it anytime by double-clicking Reading Room.app inside that folder.\n'
  printf '(Keep Reading Room.app inside that folder; you can drag it to your Dock for quick access.)\n'
fi

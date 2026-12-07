"""macOS Keychain storage and power-user fallback credential resolution.

Security invariants:
- One Keychain item per provider (service ``com.reading-room.ai-provider``,
  account ``<provider_id>``).
- Secrets NEVER appear in process arguments (``argv``), logs, API responses,
  exports, work records, error messages, or serialized status dicts.
- On macOS, writes pass the hex-encoded secret to ``/usr/bin/security -i`` on
  stdin so the credential is never exposed in process arguments.
- Public APIs expose only presence, active source, and last four characters
  (only when the key is at least 8 characters long).
"""
from __future__ import annotations

import contextlib
import contextvars
from dataclasses import dataclass, field
import errno
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import threading
from typing import Any, Literal, Protocol

from ..public_config import read_settings
from .catalog import get_provider_info

KEYCHAIN_SERVICE = 'com.reading-room.ai-provider'
_PROVIDER_RE = re.compile(r'^[a-z][a-z0-9_-]{0,31}$')
_MIN_KEY_LEN = 8
_MAX_KEY_LEN = 512
_MAX_ENV_FILE_BYTES = 65_536
_ERR_SEC_ITEM_NOT_FOUND = 44

CredentialSource = Literal['keychain', 'env', 'env_file_override', 'config_env_file', 'none']


class KeychainError(RuntimeError):
    """Raised when the macOS Keychain cannot be accessed or updated."""


class KeychainBackend(Protocol):
    def is_available(self) -> bool: ...
    def get_key(self, provider: str) -> str | None: ...
    def set_key(self, provider: str, secret: str) -> None: ...
    def delete_key(self, provider: str) -> bool: ...


def validate_provider_account(provider: str) -> str:
    if not isinstance(provider, str) or not _PROVIDER_RE.fullmatch(provider):
        raise ValueError('Choose a valid AI provider identifier.')
    return provider


def validate_api_key(raw: Any) -> str:
    """Validate an API key entered by the user without echoing it in errors."""
    if not isinstance(raw, str):
        raise ValueError('Enter an API key as plain text.')
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError('Enter an API key before saving.')
    if len(cleaned) < _MIN_KEY_LEN:
        raise ValueError(f'API keys must be at least {_MIN_KEY_LEN} characters long.')
    if len(cleaned) > _MAX_KEY_LEN:
        raise ValueError(f'API keys must be {_MAX_KEY_LEN} characters or fewer.')
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in cleaned):
        raise ValueError(
            'API keys must contain only printable ASCII characters without spaces or line breaks.'
        )
    return cleaned


def key_last_four(secret: str | None) -> str | None:
    """Return only the last four characters when long enough not to reveal the key."""
    if not isinstance(secret, str):
        return None
    cleaned = secret.strip()
    if len(cleaned) < _MIN_KEY_LEN:
        return None
    return cleaned[-4:]


def redact_secret(text: str, secret: str | None) -> str:
    """Remove any accidental occurrence of a credential value from text."""
    if not text or not secret:
        return text
    cleaned = secret.strip()
    if not cleaned:
        return text
    return text.replace(cleaned, '[REDACTED]')


class MacOSKeychainBackend:
    """macOS Keychain adapter via ``/usr/bin/security`` with zero secrets in argv."""

    def __init__(
        self,
        *,
        service: str = KEYCHAIN_SERVICE,
        security_bin: str = '/usr/bin/security',
        keychain_path: str | Path | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        if not isinstance(service, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,120}', service):
            raise ValueError('Invalid Keychain service identifier.')
        self.service = service
        self.security_bin = security_bin
        if keychain_path is not None:
            kp = str(keychain_path)
            if not kp or any(ord(ch) < 32 or ord(ch) == 127 for ch in kp):
                raise ValueError('Invalid Keychain file path.')
            self.keychain_path: str | None = kp
        else:
            self.keychain_path = None
        self.timeout_seconds = float(timeout_seconds)

    def is_available(self) -> bool:
        return sys.platform == 'darwin' and Path(self.security_bin).is_file()

    def _keychain_args(self) -> list[str]:
        return [self.keychain_path] if self.keychain_path is not None else []

    def _ensure_explicit_keychain_exists(self) -> None:
        # Never invoke /usr/bin/security against a missing explicit keychain path:
        # macOS security(1) may trigger SecurityAgent GUI prompts or fall back to
        # the user's login keychain.
        if self.keychain_path is not None and not Path(self.keychain_path).is_file():
            raise KeychainError(
                'Configured macOS Keychain file was not found. Unlock or recreate the keychain and try again.'
            )

    def _quote_interactive(self, value: str) -> str:
        # Strict escaping for /usr/bin/security -i command lines (never used for secrets;
        # secrets are passed as pure lowercase hex via -X).
        escaped = value.replace('\\', '\\\\').replace('"', '\\"')
        return f'"{escaped}"'

    def get_key(self, provider: str) -> str | None:
        account = validate_provider_account(provider)
        if not self.is_available():
            return None
        self._ensure_explicit_keychain_exists()
        cmd = [
            self.security_bin,
            'find-generic-password',
            '-s',
            self.service,
            '-a',
            account,
            '-w',
            *self._keychain_args(),
        ]
        try:
            proc = subprocess.run(
                cmd,
                text=True,
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise KeychainError(
                'Reading the API key from macOS Keychain timed out. Unlock your login keychain and try again.'
            ) from None
        except OSError:
            raise KeychainError(
                'macOS Keychain could not be reached right now. Unlock your login keychain or use an environment fallback.'
            ) from None
        if proc.returncode == _ERR_SEC_ITEM_NOT_FOUND:
            return None
        if proc.returncode != 0:
            raise KeychainError(
                'Could not read the saved API key from macOS Keychain. Ensure your login keychain is unlocked and allow access.'
            )
        value = proc.stdout.rstrip('\r\n')
        return value if value else None

    def set_key(self, provider: str, secret: str) -> None:
        account = validate_provider_account(provider)
        cleaned = validate_api_key(secret)
        if not self.is_available():
            raise KeychainError(
                'macOS Keychain is not available on this platform. Configure an environment variable or credential file fallback instead.'
            )
        self._ensure_explicit_keychain_exists()
        label = f'The Reading Room AI provider ({account})'
        # Pass the secret strictly via stdin as lowercase hexadecimal (-X) so it
        # NEVER appears in argv or shell-quoting edge cases.
        hex_secret = cleaned.encode('utf-8').hex()
        parts = [
            'add-generic-password',
            '-U',
            '-s',
            self._quote_interactive(self.service),
            '-a',
            self._quote_interactive(account),
            '-l',
            self._quote_interactive(label),
            '-X',
            hex_secret,
        ]
        if self.keychain_path is not None:
            parts.append(self._quote_interactive(self.keychain_path))
        stdin_command = ' '.join(parts) + '\n'
        try:
            proc = subprocess.run(
                [self.security_bin, '-i'],
                input=stdin_command,
                text=True,
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise KeychainError(
                'Saving the API key to macOS Keychain timed out. Unlock your login keychain and try again.'
            ) from None
        except OSError:
            raise KeychainError(
                'Could not run macOS Keychain to save the API key.'
            ) from None
        if proc.returncode != 0:
            raise KeychainError(
                'Could not save the API key to macOS Keychain. Ensure your login keychain is unlocked and try again.'
            )

    def delete_key(self, provider: str) -> bool:
        account = validate_provider_account(provider)
        if not self.is_available():
            raise KeychainError('macOS Keychain is not available on this platform.')
        self._ensure_explicit_keychain_exists()
        cmd = [
            self.security_bin,
            'delete-generic-password',
            '-s',
            self.service,
            '-a',
            account,
            *self._keychain_args(),
        ]
        try:
            proc = subprocess.run(
                cmd,
                text=True,
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise KeychainError(
                'Removing the API key from macOS Keychain timed out. Unlock your login keychain and try again.'
            ) from None
        except OSError:
            raise KeychainError('Could not run macOS Keychain to remove the API key.') from None
        if proc.returncode == _ERR_SEC_ITEM_NOT_FOUND:
            return False
        if proc.returncode != 0:
            raise KeychainError(
                'Could not remove the API key from macOS Keychain. Ensure your login keychain is unlocked and try again.'
            )
        return True


class UnavailableKeychainBackend:
    """Fail-closed Keychain backend used on platforms without macOS Keychain."""

    def is_available(self) -> bool:
        return False

    def get_key(self, provider: str) -> str | None:
        validate_provider_account(provider)
        return None

    def set_key(self, provider: str, secret: str) -> None:
        validate_provider_account(provider)
        validate_api_key(secret)
        raise KeychainError(
            'macOS Keychain is not available on this platform. Configure an environment variable or credential file fallback instead.'
        )

    def delete_key(self, provider: str) -> bool:
        validate_provider_account(provider)
        raise KeychainError('macOS Keychain is not available on this platform.')


class MemoryKeychainBackend:
    """Thread-safe in-memory Keychain stand-in for deterministic tests."""

    def __init__(
        self,
        initial: dict[str, str] | None = None,
        *,
        available: bool = True,
        fail_on_get: str | None = None,
        fail_on_set: str | None = None,
        fail_on_delete: str | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, str] = {}
        self.available = bool(available)
        self.fail_on_get = fail_on_get
        self.fail_on_set = fail_on_set
        self.fail_on_delete = fail_on_delete
        if initial:
            for provider, secret in initial.items():
                self._items[validate_provider_account(provider)] = validate_api_key(secret)

    def is_available(self) -> bool:
        return self.available

    def get_key(self, provider: str) -> str | None:
        account = validate_provider_account(provider)
        if not self.available:
            return None
        if self.fail_on_get:
            raise KeychainError(self.fail_on_get)
        with self._lock:
            return self._items.get(account)

    def set_key(self, provider: str, secret: str) -> None:
        account = validate_provider_account(provider)
        cleaned = validate_api_key(secret)
        if not self.available:
            raise KeychainError('Keychain is not available.')
        if self.fail_on_set:
            raise KeychainError(self.fail_on_set)
        with self._lock:
            self._items[account] = cleaned

    def delete_key(self, provider: str) -> bool:
        account = validate_provider_account(provider)
        if not self.available:
            raise KeychainError('Keychain is not available.')
        if self.fail_on_delete:
            raise KeychainError(self.fail_on_delete)
        with self._lock:
            return self._items.pop(account, None) is not None


_KEYCHAIN_OVERRIDE: contextvars.ContextVar[KeychainBackend | None] = contextvars.ContextVar(
    'assistant_keychain_override',
    default=None,
)


@contextlib.contextmanager
def use_keychain_backend(backend: KeychainBackend | None):
    """Override the active Keychain backend within the current execution context."""
    token = _KEYCHAIN_OVERRIDE.set(backend)
    try:
        yield backend
    finally:
        _KEYCHAIN_OVERRIDE.reset(token)


def default_keychain_backend() -> KeychainBackend:
    override = _KEYCHAIN_OVERRIDE.get()
    if override is not None:
        return override
    if sys.platform == 'darwin':
        return MacOSKeychainBackend()
    return UnavailableKeychainBackend()


def _read_env_file_key(env_path: str | Path, var_name: str, *, provider_label: str) -> str | None:
    """Safely read one KEY=value assignment from a private credential file without executing it."""
    path = Path(env_path).expanduser()
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except ValueError:
        raise ValueError(
            f'The configured {provider_label} credential file path is invalid.'
        ) from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(
                f'The configured {provider_label} credential file must not be a symbolic link.'
            ) from None
        if exc.errno == errno.ENXIO:
            raise ValueError(
                f'The configured {provider_label} credential file must be an ordinary file.'
            ) from None
        raise ValueError(
            f'The configured {provider_label} credential file cannot be read.'
        ) from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(
                f'The configured {provider_label} credential file must be an ordinary file.'
            )
        chunks: list[bytes] = []
        total = 0
        with os.fdopen(fd, 'rb') as fh:
            fd = -1
            while True:
                chunk = fh.read(8192)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_ENV_FILE_BYTES:
                    raise ValueError(
                        f'The configured {provider_label} credential file is too large to read safely.'
                    )
                chunks.append(chunk)
    except OSError:
        raise ValueError(
            f'The configured {provider_label} credential file cannot be read.'
        ) from None
    finally:
        if fd >= 0:
            os.close(fd)
    try:
        text = b''.join(chunks).decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError(
            f'The configured {provider_label} credential file must be valid UTF-8 text.'
        ) from None
    for raw_line in text.split('\n'):
        line = raw_line.rstrip('\r').strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[7:].lstrip()
        name, sep, val = line.partition('=')
        if sep and name.strip() == var_name:
            try:
                values = shlex.split(val, comments=True, posix=True)
            except ValueError:
                raise ValueError(
                    f'The configured {provider_label} credential assignment is malformed.'
                ) from None
            if len(values) == 1 and values[0].strip():
                return values[0].strip()
            raise ValueError(
                f'The configured {provider_label} credential assignment is empty or malformed.'
            )
    return None


@dataclass(frozen=True)
class CredentialResolution:
    provider: str
    present: bool
    active_source: CredentialSource
    active_source_label: str
    last_four: str | None
    keychain_available: bool
    keychain_present: bool
    keychain_last_four: str | None
    keychain_error: str | None
    fallback_present: bool
    fallback_source: CredentialSource
    fallback_source_label: str
    fallback_last_four: str | None
    fallback_error: str | None
    _secret: str | None = field(default=None, repr=False, compare=False)

    def secret_value(self) -> str | None:
        return self._secret

    def to_public_dict(self) -> dict[str, Any]:
        return {
            'provider': self.provider,
            'present': self.present,
            'active_source': self.active_source,
            'active_source_label': self.active_source_label,
            'last_four': self.last_four,
            'keychain_available': self.keychain_available,
            'keychain_present': self.keychain_present,
            'keychain_last_four': self.keychain_last_four,
            'keychain_error': self.keychain_error,
            'fallback_present': self.fallback_present,
            'fallback_source': self.fallback_source,
            'fallback_source_label': self.fallback_source_label,
            'fallback_last_four': self.fallback_last_four,
            'fallback_error': self.fallback_error,
        }


def resolve_provider_credential(
    provider_id: str,
    state: Path | None = None,
    *,
    keychain: KeychainBackend | None = None,
) -> CredentialResolution:
    """Resolve the active credential for a provider without ever exposing it in metadata.

    Precedence:
      1. macOS Keychain entry for this provider
      2. Direct provider environment variable (e.g. ``OPENAI_API_KEY``)
      3. Credential file from environment variable (e.g. ``LIBRARY_OPENAI_ENV``)
      4. Credential file path in private ``.library/config.json`` (e.g. ``openai_env_file``)
    """
    info = get_provider_info(provider_id)
    backend = keychain if keychain is not None else default_keychain_backend()
    keychain_available = backend.is_available()
    keychain_secret: str | None = None
    keychain_error: str | None = None
    if keychain_available:
        try:
            keychain_secret = backend.get_key(info.id)
        except KeychainError as exc:
            keychain_error = str(exc)

    fallback_secret: str | None = None
    fallback_source: CredentialSource = 'none'
    fallback_source_label = 'Not configured'
    fallback_error: str | None = None

    env_val = os.environ.get(info.env_var, '').strip()
    if env_val:
        fallback_secret = env_val
        fallback_source = 'env'
        fallback_source_label = f'{info.env_var} environment variable'
    else:
        env_file_override = os.environ.get(info.env_file_var, '').strip() if info.env_file_var else ''
        config_env_file = ''
        if not env_file_override and state is not None and info.config_env_file_key:
            try:
                cfg = read_settings(state)
                raw_cfg_path = cfg.get(info.config_env_file_key)
                if raw_cfg_path is None:
                    config_env_file = ''
                elif isinstance(raw_cfg_path, str):
                    config_env_file = raw_cfg_path.strip()
                else:
                    fallback_error = (
                        f'The configured {info.config_env_file_key} setting in library config must be a file path string.'
                    )
            except ValueError:
                config_env_file = ''
        chosen_path = env_file_override or config_env_file
        if chosen_path:
            source_kind: CredentialSource = (
                'env_file_override' if env_file_override else 'config_env_file'
            )
            source_label = (
                f'{info.env_file_var} credential file'
                if env_file_override and info.env_file_var
                else f'{info.config_env_file_key} credential file in library config'
            )
            try:
                loaded = _read_env_file_key(chosen_path, info.env_var, provider_label=info.display_name)
                if loaded:
                    fallback_secret = loaded
                    fallback_source = source_kind
                    fallback_source_label = source_label
                else:
                    fallback_error = (
                        f'The configured {source_label} does not contain a {info.env_var} assignment.'
                    )
            except ValueError as exc:
                fallback_error = str(exc)

    # Fail closed on Keychain read errors: never silently switch to an env/file
    # fallback (which may belong to a different provider project or billing account).
    if keychain_error:
        active_secret: str | None = None
        active_source: CredentialSource = 'none'
        active_source_label = 'macOS Keychain unavailable'
    elif keychain_secret:
        active_secret = keychain_secret
        active_source = 'keychain'
        active_source_label = 'macOS Keychain'
    elif fallback_secret:
        active_secret = fallback_secret
        active_source = fallback_source
        active_source_label = fallback_source_label
    else:
        active_secret = None
        active_source = 'none'
        active_source_label = 'Not configured'

    return CredentialResolution(
        provider=info.id,
        present=bool(active_secret),
        active_source=active_source,
        active_source_label=active_source_label,
        last_four=key_last_four(active_secret),
        keychain_available=keychain_available,
        keychain_present=bool(keychain_secret),
        keychain_last_four=key_last_four(keychain_secret),
        keychain_error=keychain_error,
        fallback_present=bool(fallback_secret),
        fallback_source=fallback_source,
        fallback_source_label=fallback_source_label,
        fallback_last_four=key_last_four(fallback_secret),
        fallback_error=fallback_error,
        _secret=active_secret,
    )

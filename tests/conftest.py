"""Shared pytest isolation so tests never touch the developer's macOS Keychain."""
from __future__ import annotations

import pytest

from book_library.assistant.keychain import MemoryKeychainBackend, use_keychain_backend


@pytest.fixture(autouse=True)
def _isolate_assistant_keychain():
    with use_keychain_backend(MemoryKeychainBackend()):
        yield

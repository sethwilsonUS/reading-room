"""Disposable browser-test library. No real books, worker, or paid providers."""
from __future__ import annotations

import atexit
import json
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import threading
from zipfile import ZipFile

# Isolate the disposable browser fixture from any developer provider credentials
# in the host environment before loading library state or starting the server.
for _provider_env_var in (
    "OPENAI_API_KEY",
    "LIBRARY_OPENAI_ENV",
    "ANTHROPIC_API_KEY",
    "LIBRARY_ANTHROPIC_ENV",
    "GEMINI_API_KEY",
    "LIBRARY_GEMINI_ENV",
):
    os.environ.pop(_provider_env_var, None)

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

from book_library.service import Library
from book_library.web import create_app
from book_library import ai_permissions, review_ai, studio as studio_module
from book_library.assistant import (
    ChatRequestCancelledError,
    CompletionResponse,
    FakeAssistantProvider,
    MemoryKeychainBackend,
    PRIVATE_CHAT_DB_FILENAME,
    PRIVATE_CHAT_LOCK_FILENAME,
    ToolCall,
    accept_assistant_budget,
    configure_tool_step_cap,
    get_provider_info,
    save_provider_key,
    set_assistant_enabled,
    supported_providers,
)
from test_service import docx

for _provider_id in supported_providers():
    _provider_info = get_provider_info(_provider_id)
    os.environ.pop(_provider_info.env_var, None)
    if _provider_info.env_file_var:
        os.environ.pop(_provider_info.env_file_var, None)

directory = TemporaryDirectory(prefix="reading-room-browser-")
atexit.register(directory.cleanup)
root = Path(directory.name)
source = docx(root / "The River" / "Source.docx", [
    ("Heading1", "Publication"), "The River and the Thread", "Jane Doe", "Example Press, 2024",
    ("Heading1", "A gathering"), "Copper birds gather beside the river. A thread connects their stories.",
    "A second line of poetry\ncontinues quietly.",
    '<script>window.sourceWasExecuted = true</script>',
    ("Heading1", "Another chapter"), "Silver bells mark the morning.",
])
bks_epub = root / "Harbor Lanterns" / "Harbor.epub"
bks_epub.parent.mkdir(parents=True, exist_ok=True)
with ZipFile(bks_epub, "w") as zf:
    zf.writestr("mimetype", "application/epub+zip")
    zf.writestr(
        "META-INF/container.xml",
        '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
        "</container>",
    )
    zf.writestr(
        "OEBPS/content.opf",
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>Harbor Lanterns</dc:title><dc:creator>Jordan Vale</dc:creator>"
        "</metadata>"
        '<manifest><item id="ch4" href="xhtml/chapter004.xhtml" media-type="application/xhtml+xml"/></manifest>'
        '<spine><itemref idref="ch4"/></spine>'
        "</package>",
    )
    zf.writestr(
        "OEBPS/xhtml/chapter004.xhtml",
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        "<head><title>Harbor Lanterns</title></head>"
        '<body><h1 id="ch4">Chapter Four</h1>'
        '<p><span epub:type="pagebreak" id="p100" title="100"/>'
        "Lantern harbor beacons shine across the quiet channel.</p></body></html>",
    )
bks_docx = docx(root / "Cedar Bridge" / "Cedar.docx", [
    ("Heading1", "Cedar Bridge"), "Cedar bridge archives preserve local ferry schedules.",
])
scripture_epub = root / "Romans Reflections" / "Romans.epub"
scripture_epub.parent.mkdir(parents=True, exist_ok=True)
with ZipFile(scripture_epub, "w") as zf:
    zf.writestr("mimetype", "application/epub+zip")
    zf.writestr(
        "META-INF/container.xml",
        '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
        "</container>",
    )
    zf.writestr(
        "OEBPS/content.opf",
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>Romans Reflections</dc:title><dc:creator>Hannah Mercer</dc:creator>"
        "</metadata>"
        '<manifest><item id="ch1" href="xhtml/rom08.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="ch2" href="xhtml/civic.xhtml" media-type="application/xhtml+xml"/></manifest>'
        '<spine><itemref idref="ch1"/><itemref idref="ch2"/></spine>'
        "</package>",
    )
    zf.writestr(
        "OEBPS/xhtml/rom08.xhtml",
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/ops">'
        "<head><title>Romans Reflections</title></head>"
        '<body><h1 id="rom8">Romans 8</h1>'
        '<p id="p_exp"><span epub:type="pagebreak" id="p88" title="88"/>'
        "Paul opens Rom 8:1 with assurance of grace.</p>"
        '<h2 id="sub_hope">Waiting in Hope</h2>'
        '<p id="p_inf">In v. 25 we wait with patience; see also vv. 19–31.</p></body></html>',
    )
    zf.writestr(
        "OEBPS/xhtml/civic.xhtml",
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/ops">'
        "<head><title>Romans Reflections</title></head>"
        '<body><h1 id="civ">Chapter 2: Civic Notes</h1>'
        "<p>In v. 25 of the civic bylaws, no biblical anchor applies.</p></body></html>",
    )
local_homilies = docx(root / "Local Homilies" / "Homilies.docx", [
    ("Heading1", "Sermon on Patience"), "Compare Rom 8:25 on patient hope.",
])
restricted_canal = docx(root / "Quiet Canal Notes" / "Canal.docx", [
    ("Heading1", "Chapter One"),
    "Velvet lanterns drift slowly across the quiet northern canal before dawn breaks.",
])
(root / ".catalog").mkdir()
(root / ".catalog" / "library.json").write_text(json.dumps({"books": [
    {"title": "The River and the Thread", "author": "Jane Doe", "folder": str(source.parent), "files": [{"path": str(source), "name": source.name, "format": "docx"}]},
    {"title": "Harbor Lanterns", "author": "Jordan Vale", "bookshare_id": "5551234", "folder": str(bks_epub.parent), "files": [{"path": str(bks_epub), "name": bks_epub.name, "format": "epub"}]},
    {"title": "Cedar Bridge", "author": "Morgan Reed", "bookshare_id": "5559876", "folder": str(bks_docx.parent), "files": [{"path": str(bks_docx), "name": bks_docx.name, "format": "docx"}]},
    {"title": "Romans Reflections", "author": "Hannah Mercer", "bookshare_id": "5554321", "folder": str(scripture_epub.parent), "files": [{"path": str(scripture_epub), "name": scripture_epub.name, "format": "epub"}]},
    {"title": "Local Homilies", "author": "Samuel Hart", "folder": str(local_homilies.parent), "files": [{"path": str(local_homilies), "name": local_homilies.name, "format": "docx"}]},
    {"title": "Quiet Canal Notes", "author": "Mira Vance", "folder": str(restricted_canal.parent), "files": [{"path": str(restricted_canal), "name": restricted_canal.name, "format": "docx"}]},
]}))
library = Library(root)
library.sync(semantic=False)
_canal_work = next(b for b in library.books() if b["title"] == "Quiet Canal Notes")
ai_permissions.set_work_permission(
    library,
    _canal_work["id"],
    permission="local_only",
    origin="institutional_license",
    reason="Synthetic restricted book for browser outgoing-text check tests.",
)
_romans_work = next(b for b in library.books() if b["title"] == "Romans Reflections")
with library._db() as _db:
    for _pid, _ptext in _db.shard_for_work(_romans_work["id"]).execute(
        "SELECT id, text FROM passages WHERE work_id=?", (_romans_work["id"],)
    ):
        if "Rom 8:1" in _ptext:
            library.annotate(_pid, {"field": "text_type", "value": "scripture", "evidence": "Primary Scripture heading and verse.", "status": "confirmed"})
        elif "v. 25 we wait" in _ptext:
            library.annotate(_pid, {"field": "text_type", "value": "commentary", "evidence": "Commentary exposition.", "status": "confirmed"})
library.sync(semantic=False)
_cedar_work = next(b for b in library.books() if b["title"] == "Cedar Bridge")
library.annotate(
    _cedar_work["id"],
    {
        "field": "bibliography",
        "value": {
            "title": "Cedar Bridge",
            "authors": [{"given": "Morgan", "family": "Reed"}],
            "year": "2004",
            "edition": "2nd edition",
            "publisher": "Harbor Press",
            "format": "Bookshare Word edition",
        },
        "verified_fields": ["title", "authors", "year", "edition"],
        "evidence": "Synthetic title page for Cedar Bridge (2nd edition, 2004).",
        "status": "confirmed",
    },
)
sample_intake = library.intake(source.parent, review_metadata=False)
from book_library import intake as intake_module
for _ in range(10):
    if not intake_module.run_next(library):
        break
TEST_PORT = int(os.environ.get("READING_ROOM_TEST_PORT", "18767"))
library._local_base_url = f"http://127.0.0.1:{TEST_PORT}"
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as _probe:
    _probe.bind(("127.0.0.1", 0))
    library._zotero_url = f"http://127.0.0.1:{_probe.getsockname()[1]}"
searches: list[dict] = []
original_search = library.search
original_sync = library.sync


def search(query, **kwargs):
    searches.append({"query": query, "requested_engine": kwargs.get("engine", "combined")})
    return original_search(query, **{**kwargs, "engine": "exact"})


def disabled_ai(*args, **kwargs):
    raise ValueError("Paid providers are disabled in the browser fixture.")


library.search = search
library.sync = lambda *args, **kwargs: original_sync(*args, **{**kwargs, "semantic": False})
review_ai.suggest = disabled_ai
assistant_keychain = MemoryKeychainBackend()
_DEFAULT_TEST_MODELS: dict[str, set[str]] = {
    "openai": {"gpt-6.2-sol", "gpt-6.2-astra", "gpt-6-luna"},
    "claude": {"claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"},
    "gemini": {"gemini-4-hydrogen", "gemini-4-carbon", "gemini-4-neon"},
}
_CAREFUL_ONLY_TEST_MODELS: dict[str, set[str]] = {
    "openai": {"gpt-6.2-astra"},
    "claude": {"claude-opus-5-5"},
    "gemini": {"gemini-4-carbon"},
}


class _BrowserFakeAssistantProvider(FakeAssistantProvider):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.stream_chunks: list[str] = []
        self.hold_after_first_chunk: bool = False
        self.stream_held_event = threading.Event()
        self.stream_release_event = threading.Event()
        self.last_request_messages: list[str] = []
        self.all_request_payloads: list[str] = []
        self.tool_script: list[dict] = []

    def _record_request(self, request) -> None:
        self.last_request_messages = [m.content for m in request.messages]
        parts = [request.system_prompt or ""]
        for m in request.messages:
            parts.append(m.content)
        self.all_request_payloads.append("\n".join(parts))

    def _pop_scripted_response(self, request):
        if not self.tool_script:
            return None
        step = self.tool_script.pop(0)
        import re as _re

        handles: list[str] = []
        for m in request.messages:
            if m.role == "tool":
                for h in _re.findall(r"\bpp_[0-9a-f]{24}\b", m.content):
                    if h not in handles:
                        handles.append(h)

        def _subst(val: str) -> str:
            out = val
            if handles:
                out = out.replace("{{FIRST_HANDLE}}", handles[0])
                out = out.replace("{{SECOND_HANDLE}}", handles[1] if len(handles) > 1 else handles[0])
            return out

        raw_calls = step.get("tool_calls")
        if isinstance(raw_calls, list) and raw_calls:
            tcs = []
            for idx, tc in enumerate(raw_calls):
                raw_args = tc.get("arguments") if isinstance(tc.get("arguments"), dict) else {}
                args = {
                    str(k): (_subst(v) if isinstance(v, str) else v)
                    for k, v in raw_args.items()
                }
                tcs.append(
                    ToolCall(
                        id=str(tc.get("id") or f"call_browser_{idx + 1}"),
                        name=str(tc["name"]),
                        arguments=args,
                    )
                )
            return CompletionResponse(
                provider=self.provider_id,
                model=request.model,
                requested_model=request.model,
                text="",
                finish_reason="tool_calls",
                usage=self.default_usage,
                tool_calls=tuple(tcs),
            )
        text = _subst(str(step.get("text") or self.default_reply_text))
        return CompletionResponse(
            provider=self.provider_id,
            model=request.model,
            requested_model=request.model,
            text=text,
            finish_reason="stop",
            usage=self.default_usage,
        )

    def complete(self, request, *, api_key: str):
        self._record_request(request)
        if not (
            self.timeout_on_connect
            or self.network_unavailable
            or self.reject_all_keys
            or self.rate_limited
            or request.model not in self._default_available_models()
        ):
            scripted = self._pop_scripted_response(request)
            if scripted is not None:
                return scripted
        return super().complete(request, api_key=api_key)

    def stream_complete(self, request, *, api_key: str, on_delta, cancel_event):
        self._record_request(request)
        if self.scripted_responses:
            return super().stream_complete(
                request,
                api_key=api_key,
                on_delta=on_delta,
                cancel_event=cancel_event,
            )
        # Reuse normal error checks when any failure mode is active.
        if (
            self.timeout_on_connect
            or self.network_unavailable
            or self.reject_all_keys
            or self.rate_limited
            or request.model not in self._default_available_models()
        ):
            return super().complete(request, api_key=api_key)
        scripted = self._pop_scripted_response(request)
        if scripted is not None:
            if scripted.text and not scripted.tool_calls:
                on_delta(scripted.text)
            return scripted
        chunks = list(self.stream_chunks) if self.stream_chunks else [self.default_reply_text]
        collected: list[str] = []
        for idx, chunk in enumerate(chunks):
            if cancel_event.is_set():
                raise ChatRequestCancelledError(
                    "Stopped mid-stream.",
                    dispatched=True,
                    partial_text="".join(collected),
                    usage=None,
                    reported_model=request.model,
                )
            collected.append(chunk)
            on_delta(chunk)
            if self.hold_after_first_chunk and idx == 0:
                self.stream_held_event.set()
                while not cancel_event.is_set() and not self.stream_release_event.is_set():
                    cancel_event.wait(timeout=0.02)
                if cancel_event.is_set():
                    raise ChatRequestCancelledError(
                        "Stopped mid-stream.",
                        dispatched=True,
                        partial_text="".join(collected),
                        usage=None,
                        reported_model=request.model,
                    )
        return CompletionResponse(
            provider=self.provider_id,
            model=request.model,
            requested_model=request.model,
            text="".join(collected),
            finish_reason="stop",
            usage=self.default_usage,
        )


assistant_fake_providers: dict[str, _BrowserFakeAssistantProvider] = {
    pid: _BrowserFakeAssistantProvider(
        provider_id=pid,
        available_models=set(models),
        default_reply_text="Synthetic reply paragraph one.\n\nSynthetic reply paragraph two.",
    )
    for pid, models in _DEFAULT_TEST_MODELS.items()
}
assistant_fake_provider = assistant_fake_providers["openai"]
library._assistant_keychain = assistant_keychain
library._assistant_adapters = assistant_fake_providers

test_downloads_dir = root / "_test_downloads"
test_downloads_dir.mkdir(parents=True, exist_ok=True)
older_draft = test_downloads_dir / "earlier-outline.md"
older_draft.write_text('Older outline draft without quotations.\n', encoding="utf-8")
os.utime(older_draft, (1_760_000_000, 1_760_000_000))
latest_draft = test_downloads_dir / "seminar-draft-latest.md"
latest_draft.write_text(
    'Verified quote: "Silver bells mark the morning." (Jane Doe, sec. "Another chapter").\n\n'
    'Wording drift: "Copper eagles gather beside the river." (Jane Doe, sec. "A gathering").\n\n'
    'River context.[^1] Cedar ferry note.[^2] External citation.[^3]\n\n'
    '[^1]: Jane Doe, *The River and the Thread* (Example Press, 2024), 10.\n'
    '[^2]: Morgan Reed, *Cedar Bridge* (Harbor Press, 1997), 12.\n'
    '[^3]: External Author, *Unowned Monograph* (Outside Press, 2018), 44.\n',
    encoding="utf-8",
)
os.utime(latest_draft, (1_765_000_000, 1_765_000_000))
library._downloads_dir = test_downloads_dir
_deny_downloads_flag = [False]
_real_scandir = studio_module.os.scandir


def _testing_scandir(path):
    if _deny_downloads_flag[0] and Path(path) == test_downloads_dir:
        raise PermissionError(13, "Operation not permitted", str(path))
    return _real_scandir(path)


studio_module.os.scandir = _testing_scandir

app = create_app(library, enable_intake_worker=False)


@app.post("/__testing/assistant")
async def configure_testing_assistant(request_body: dict):
    """Configure deterministic fake provider outcomes for browser tests (zero network)."""
    mode = str(request_body.get("mode", "ok"))
    target_provider = request_body.get("provider")
    targets = (
        [target_provider]
        if isinstance(target_provider, str) and target_provider in assistant_fake_providers
        else list(assistant_fake_providers.keys())
    )
    for pid in targets:
        fake = assistant_fake_providers[pid]
        fake.reject_all_keys = mode == "key_rejected"
        fake.network_unavailable = mode == "network_unavailable"
        fake.timeout_on_connect = mode == "timeout"
        fake.rate_limited = mode == "rate_limited"
        if mode == "model_unavailable":
            fake.available_models = set(_CAREFUL_ONLY_TEST_MODELS[pid])
        else:
            fake.available_models = set(_DEFAULT_TEST_MODELS[pid])
        if "reply_text" in request_body and isinstance(request_body["reply_text"], str):
            fake.default_reply_text = request_body["reply_text"]
        if "stream_chunks" in request_body and isinstance(request_body["stream_chunks"], list):
            fake.stream_chunks = [str(c) for c in request_body["stream_chunks"]]
        if "hold_after_first_chunk" in request_body:
            fake.hold_after_first_chunk = bool(request_body["hold_after_first_chunk"])
            fake.stream_held_event.clear()
            fake.stream_release_event.clear()
        if request_body.get("release_stream"):
            fake.stream_release_event.set()
        if "tool_script" in request_body and isinstance(request_body["tool_script"], list):
            fake.tool_script = [dict(item) for item in request_body["tool_script"] if isinstance(item, dict)]
            fake.all_request_payloads = []
    if request_body.get("reset_keychain") or request_body.get("reset"):
        for pid in assistant_fake_providers:
            assistant_keychain.delete_key(pid)
    if request_body.get("reset") or request_body.get("reset_chats"):
        for fname in (
            PRIVATE_CHAT_DB_FILENAME,
            PRIVATE_CHAT_LOCK_FILENAME,
            f"{PRIVATE_CHAT_DB_FILENAME}-journal",
            f"{PRIVATE_CHAT_DB_FILENAME}-wal",
            f"{PRIVATE_CHAT_DB_FILENAME}-shm",
        ):
            target = library.state / fname
            if target.exists():
                target.unlink()
        for fake in assistant_fake_providers.values():
            fake.scripted_responses.clear()
            fake.stream_chunks = []
            fake.hold_after_first_chunk = False
            fake.stream_held_event.clear()
            fake.stream_release_event.clear()
            fake.default_reply_text = (
                "Synthetic reply paragraph one.\n\nSynthetic reply paragraph two."
            )
            fake.last_request_messages = []
            fake.all_request_payloads = []
            fake.tool_script = []
    if request_body.get("reset"):
        from book_library.assistant.budget import ASSISTANT_COSTS_FILENAME, default_assistant_budget_config
        from book_library.assistant.settings import default_assistant_config
        from book_library.public_config import read_settings
        from book_library.storage import atomic_json, writer

        with writer(library.state):
            cfg = read_settings(library.state)
            cfg["assistant"] = default_assistant_config()
            cfg["assistant_budget"] = default_assistant_budget_config()
            atomic_json(library.state / "config.json", cfg)
            ledger = library.state / ASSISTANT_COSTS_FILENAME
            if ledger.exists():
                ledger.unlink()
    if request_body.get("enable_ready"):
        save_provider_key(library, "openai", "synthetic-browser-chat-key-4321")
        set_assistant_enabled(library, True, consent_evidence="Browser chat fixture consent")
        accept_assistant_budget(
            library,
            monthly_usd=str(request_body.get("monthly_usd", "10")),
            timezone="UTC",
            approval_evidence="Browser chat fixture budget",
        )
    queue_decline = request_body.get("queue_decline")
    if isinstance(queue_decline, dict):
        from book_library.assistant import CompletionResponse, TokenUsage, ToolCall
        from book_library.assistant.chat_policy import DECLINE_ACTIVITY_TOOL_NAME

        rule_key = str(queue_decline.get("rule") or "outlining")
        reason_text = str(queue_decline.get("reason") or f"Declined under {rule_key}.")
        alt_text = str(
            queue_decline.get("offered_alternative")
            or "We can brainstorm questions or discuss your thesis instead."
        )
        quoted_syl = bool(queue_decline.get("quoted_syllabus_statement", True))
        reply_text = str(
            queue_decline.get("reply_text")
            or f"I cannot help with {rule_key} under the effective chat activity rules."
        )
        model_id = str(queue_decline.get("model") or "gpt-6.2-sol")
        fake_openai = assistant_fake_providers["openai"]
        fake_openai.scripted_responses.clear()
        fake_openai.queue_response(
            CompletionResponse(
                provider="openai",
                model=model_id,
                requested_model=model_id,
                text="",
                tool_calls=(
                    ToolCall(
                        id="call_e2e_decline_01",
                        name=DECLINE_ACTIVITY_TOOL_NAME,
                        arguments={
                            "rule": rule_key,
                            "reason": reason_text,
                            "offered_alternative": alt_text,
                            "quoted_syllabus_statement": quoted_syl,
                        },
                    ),
                ),
                finish_reason="tool_calls",
                usage=TokenUsage(input_tokens=160, output_tokens=40, total_tokens=200),
            )
        )
        fake_openai.queue_response(
            CompletionResponse(
                provider="openai",
                model=model_id,
                requested_model=model_id,
                text=reply_text,
                finish_reason="stop",
                usage=TokenUsage(input_tokens=220, output_tokens=70, total_tokens=290),
            )
        )
    if "tool_step_cap" in request_body and isinstance(request_body["tool_step_cap"], int):
        configure_tool_step_cap(library, request_body["tool_step_cap"])
    project_policy = request_body.get("project_policy")
    if isinstance(project_policy, dict) and isinstance(project_policy.get("project_id"), str):
        library.update_project(
            project_policy["project_id"],
            ai_policy_restrictions=project_policy.get("restrictions") or {},
        )
    spend_usd = request_body.get("record_spend_usd")
    if spend_usd is not None:
        from decimal import Decimal
        from book_library.assistant.budget import (
            AssistantBudget,
            _append_ledger_event,
        )
        from book_library.storage import now, uid, writer

        dollars = Decimal(str(spend_usd))
        budget = AssistantBudget(library.state)
        period = budget.current_period()
        rid = uid("asst_synth")
        ts = now()
        with writer(library.state):
            _append_ledger_event(
                library.state,
                {
                    "kind": "reserve",
                    "request_id": rid,
                    "period": period,
                    "provider": "openai",
                    "level": "everyday",
                    "model": "gpt-6.2-sol",
                    "pricing_mode": "curated",
                    "estimated_input_tokens": 100,
                    "max_output_tokens": 100,
                    "dollars": format(dollars, "f"),
                    "created_at": ts,
                },
            )
            _append_ledger_event(
                library.state,
                {
                    "kind": "settle",
                    "request_id": rid,
                    "period": period,
                    "provider": "openai",
                    "level": "everyday",
                    "model": "gpt-6.2-sol",
                    "dollars": format(dollars, "f"),
                    "reserved_dollars": format(dollars, "f"),
                    "cost_basis": "actual",
                    "uncertain": False,
                    "estimated": False,
                    "tokens": 100,
                    "usage": {
                        "input_tokens": 60,
                        "output_tokens": 40,
                        "total_tokens": 100,
                        "cached_input_tokens": 0,
                        "reasoning_tokens": 0,
                        "complete": True,
                    },
                    "note": "Synthetic browser meter fixture",
                    "created_at": ts,
                },
            )
    return {
        "mode": mode,
        "stream_held": assistant_fake_provider.stream_held_event.is_set(),
        "last_request_messages": list(assistant_fake_provider.last_request_messages),
    }


@app.get("/__testing/assistant/state")
async def testing_assistant_state():
    return {
        "stream_held": assistant_fake_provider.stream_held_event.is_set(),
        "last_request_messages": list(assistant_fake_provider.last_request_messages),
        "all_request_payloads": list(assistant_fake_provider.all_request_payloads),
    }


@app.post("/__testing/studio-downloads-mode")
async def testing_studio_downloads_mode(payload: dict):
    _deny_downloads_flag[0] = bool(payload.get("permission_denied", False))
    return {"permission_denied": _deny_downloads_flag[0]}


@app.post("/__testing/studio-seed-pass")
async def testing_studio_seed_pass(payload: dict):
    project_id = str(payload.get("project_id") or "")
    seed_dir = root / "_test_studio_passes"
    seed_dir.mkdir(parents=True, exist_ok=True)
    before_draft = seed_dir / "byo-before.md"
    before_draft.write_text("Teh river carries lantern reflections at dusk.\n", encoding="utf-8")
    after_draft = seed_dir / "byo-after.md"
    after_draft.write_text("The river carries lantern reflections at dusk.\n", encoding="utf-8")
    recorded = library.record_proofread_pass(
        project_id,
        agent_name="codex-proofreader",
        draft_path=before_draft,
        edits_payload={
            "edits": [
                {"edit_id": "edit_001", "category": "spelling", "before": "Teh", "after": "The"},
            ],
            "comments": [
                {"comment_id": "comment_001", "topic": "clarity", "comment": "Tighten opening transition."},
            ],
        },
        producer="agent_cli",
    )
    reconciled = library.reconcile_proofread_pass(
        project_id,
        draft_path=after_draft,
        pass_id=recorded["pass_id"],
        agent_name="codex-proofreader",
        producer="agent_cli",
    )
    return {"pass_id": recorded["pass_id"], "reconciled": reconciled["entry"]["entry_id"]}


_captured_proofread_prompts: list[dict] = []
_orig_openai_complete = assistant_fake_providers["openai"].complete


def _recording_openai_complete(request, *, api_key):
    _captured_proofread_prompts.append(
        {
            "model": request.model,
            "system_prompt": request.system_prompt or "",
            "messages": [m.content for m in request.messages],
        }
    )
    return _orig_openai_complete(request, api_key=api_key)


assistant_fake_providers["openai"].complete = _recording_openai_complete  # type: ignore[method-assign]


@app.post("/__testing/studio-proofread-setup")
async def testing_studio_proofread_setup(payload: dict):
    """Enable synthetic assistant + budget and queue deterministic proofreading output (zero network)."""
    from book_library.assistant import (
        CompletionResponse,
        TokenUsage,
        accept_assistant_budget,
        configure_assistant_model,
        save_provider_key,
        set_assistant_enabled,
    )

    if payload.get("clear_prompts"):
        _captured_proofread_prompts.clear()

    if payload.get("enable_assistant", True):
        save_provider_key(library, "openai", "synthetic-e2e-key-5678", keychain=assistant_keychain)
        configure_assistant_model(
            library,
            provider="openai",
            default_level="everyday",
            keychain=assistant_keychain,
        )
        set_assistant_enabled(
            library,
            enabled=True,
            expected_provider="openai",
            keychain=assistant_keychain,
        )
        accept_assistant_budget(library, monthly_usd="10", timezone="UTC")

    fake = assistant_fake_providers["openai"]
    if payload.get("clear_queue"):
        fake.scripted_responses.clear()

    structured = payload.get("structured_data")
    if isinstance(structured, dict):
        model = str(payload.get("model") or "gpt-6.2-astra")
        fake.queue_response(
            CompletionResponse(
                provider="openai",
                model=model,
                requested_model=model,
                text=json.dumps(structured),
                structured_data=structured,
                usage=TokenUsage(input_tokens=500, output_tokens=180, total_tokens=680, complete=True),
            )
        )

    policy_project_id = payload.get("set_policy_project_id")
    policy_restrictions = payload.get("policy_restrictions")
    if isinstance(policy_project_id, str) and policy_project_id and isinstance(policy_restrictions, dict):
        library.update_project(policy_project_id, ai_policy_restrictions=policy_restrictions)

    book_perm_title = payload.get("set_book_permission_title")
    book_perm_val = payload.get("set_book_permission_value")
    if isinstance(book_perm_title, str) and book_perm_title and isinstance(book_perm_val, str):
        target_work = next((b for b in library.books() if b["title"] == book_perm_title), None)
        if target_work is not None:
            library.set_ai_permission(
                target_work["id"],
                book_perm_val,
                reason="Browser test fixture permission toggle",
                confirm_less_restrictive=(book_perm_val == "external-allowed"),
            )

    return {"ok": True, "queued": len(fake.scripted_responses)}


@app.get("/__testing/studio-proofread-prompts")
async def testing_studio_proofread_prompts():
    return {"prompts": list(_captured_proofread_prompts)}


_zotero_mock_lock = threading.Lock()
_zotero_mock_server = None
_zotero_mock_thread = None
_zotero_mock_items: list[dict] = []
_zotero_closed_url = library._zotero_url


@app.post("/__testing/zotero")
async def testing_configure_zotero(payload: dict):
    """Toggle a local loopback Zotero Connector stub for browser tests (zero external network)."""
    global _zotero_mock_server, _zotero_mock_thread
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    running = bool(payload.get("running", False))
    clear = bool(payload.get("clear", False))

    with _zotero_mock_lock:
        if clear:
            _zotero_mock_items.clear()
        if not running:
            if _zotero_mock_server is not None:
                _zotero_mock_server.shutdown()
                _zotero_mock_server.server_close()
                _zotero_mock_server = None
                _zotero_mock_thread = None
            library._zotero_url = _zotero_closed_url
            return {"ok": True, "running": False, "url": library._zotero_url}

        if _zotero_mock_server is None:
            class _ZoteroStubHandler(BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    return

                def do_GET(self):
                    if self.path.startswith("/connector/ping"):
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.end_headers()
                        self.wfile.write(b"Zotero is running")
                        return
                    self.send_response(404)
                    self.end_headers()

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    body = self.rfile.read(length) if length > 0 else b""
                    if self.path.startswith("/connector/saveItems"):
                        try:
                            parsed = json.loads(body.decode("utf-8"))
                        except Exception:
                            parsed = {"raw": body.decode("utf-8", errors="replace")}
                        with _zotero_mock_lock:
                            _zotero_mock_items.append(parsed)
                        self.send_response(201)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(b'{"saved":true}')
                        return
                    self.send_response(404)
                    self.end_headers()

            srv = ThreadingHTTPServer(("127.0.0.1", 0), _ZoteroStubHandler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            _zotero_mock_server = srv
            _zotero_mock_thread = th
        port = _zotero_mock_server.server_address[1]
        library._zotero_url = f"http://127.0.0.1:{port}"
        return {"ok": True, "running": True, "url": library._zotero_url}


@app.get("/__testing/zotero")
async def testing_get_zotero():
    with _zotero_mock_lock:
        return {
            "running": _zotero_mock_server is not None,
            "url": library._zotero_url,
            "received_items": list(_zotero_mock_items),
        }


from book_library import welcome as welcome_module

_welcome_force_fresh = [False]
_orig_is_existing_configured = welcome_module.is_existing_configured_library


def _testing_is_existing_configured(lib):
    if _welcome_force_fresh[0] and lib is library:
        return False
    return _orig_is_existing_configured(lib)


welcome_module.is_existing_configured_library = _testing_is_existing_configured


@app.post("/__testing/welcome")
async def testing_welcome_mode(payload: dict):
    """Toggle synthetic first-run welcome state cleanly for browser E2E tests."""
    mode = str(payload.get("mode") or "reset")
    welcome_file = library.state / welcome_module.WELCOME_FILENAME
    if welcome_file.exists() or welcome_file.is_symlink():
        welcome_file.unlink()
    if mode == "fresh":
        _welcome_force_fresh[0] = True
    else:
        _welcome_force_fresh[0] = False
    if hasattr(library, "_binding_path"):
        delattr(library, "_binding_path")
    return {"mode": mode, "welcome": welcome_module.welcome_state(library)}


@app.get("/__testing/state")
def observations():
    books_by_title = {b["title"]: b for b in library.books()}
    work = books_by_title["The River and the Thread"]
    hit = original_search("copper birds", engine="exact")["direct"][0]
    bks_epub_work = books_by_title["Harbor Lanterns"]
    bks_epub_hit = original_search("lantern harbor beacons", engine="exact")["direct"][0]
    from book_library import block_records
    with library._db() as db:
        unit_blocks = block_records.blocks_for_unit(db, bks_epub_hit["unit_id"])
    pb_block = next(b for b in unit_blocks if b.get("kind") == "pagebreak")
    bks_docx_work = books_by_title["Cedar Bridge"]
    bks_docx_hit = original_search("cedar bridge archives", engine="exact")["direct"][0]
    return {
        "searches": searches,
        "work_id": work["id"],
        "intake_id": sample_intake["id"],
        "hit": hit,
        "curation_count": len(library._curation()),
        "bookshare_epub": {
            "work_id": bks_epub_work["id"],
            "hit": bks_epub_hit,
            "page_anchor_id": pb_block["id"],
        },
        "bookshare_docx": {"work_id": bks_docx_work["id"], "hit": bks_docx_hit},
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=TEST_PORT)

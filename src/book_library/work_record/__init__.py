"""Standalone reusable tamper-evident project work-record component (ADR 0011).

Public interface independent of Reading Room internals so any producer
(library UI/CLI, MCP servers, writing tools, or standalone scripts) can record
attributed entries, verify hash-chain integrity, and render readable exports.
"""
from __future__ import annotations

from .chain import build_entry, build_head, canonical_json, compute_checkpoint_hash, compute_content_hash, verify_chain
from .export import render_html, render_markdown, safe_export_filename, summarize_entries
from .models import (
    ACTOR_KINDS,
    ATTESTATIONS,
    Actor,
    CATEGORIES,
    ENTRY_TYPES,
    EXPECTED_ENTRY_KEYS,
    EXPECTED_HEAD_KEYS,
    ExportContext,
    GENESIS_HASH,
    MAX_ACTOR_NAME,
    MAX_DESCRIPTION,
    MAX_DETAILS_BYTES,
    MAX_ID,
    MAX_PRODUCER,
    MAX_SUMMARY,
    MAX_TOOL,
    SCHEMA_VERSION,
    VerificationIssue,
    VerificationResult,
    WorkRecordEntry,
    WorkRecordIntegrityError,
    entry_type_label,
    validate_producer,
)
from .store import HEAD_FILENAME, LOG_FILENAME, WorkRecordStore

__all__ = [
    'ACTOR_KINDS',
    'ATTESTATIONS',
    'Actor',
    'CATEGORIES',
    'ENTRY_TYPES',
    'EXPECTED_ENTRY_KEYS',
    'EXPECTED_HEAD_KEYS',
    'ExportContext',
    'GENESIS_HASH',
    'HEAD_FILENAME',
    'LOG_FILENAME',
    'MAX_ACTOR_NAME',
    'MAX_DESCRIPTION',
    'MAX_DETAILS_BYTES',
    'MAX_ID',
    'MAX_PRODUCER',
    'MAX_SUMMARY',
    'MAX_TOOL',
    'SCHEMA_VERSION',
    'VerificationIssue',
    'VerificationResult',
    'WorkRecordEntry',
    'WorkRecordIntegrityError',
    'WorkRecordStore',
    'build_entry',
    'build_head',
    'canonical_json',
    'compute_checkpoint_hash',
    'compute_content_hash',
    'entry_type_label',
    'render_html',
    'render_markdown',
    'safe_export_filename',
    'summarize_entries',
    'validate_producer',
    'verify_chain',
]

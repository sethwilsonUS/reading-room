"""`library local-embed`: inspect, estimate, explicitly download, and build on-device local embedding candidates."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from . import local_embeddings as le

ACTIONS = ('candidates', 'status', 'estimate', 'download', 'build')


def add_parser(subparsers):
    command = subparsers.add_parser(
        'local-embed',
        help='Manage pinned on-device local embedding candidates (never downloads silently or spends paid budget)',
    )
    command.add_argument('action', choices=ACTIONS, nargs='?', default='candidates')
    command.add_argument(
        'candidate_id',
        nargs='?',
        help='Candidate ID from `library local-embed candidates` (required for estimate/download/build; optional for status)',
    )
    command.add_argument(
        '--confirm-download',
        action='store_true',
        help='download: explicitly authorize downloading the pinned model revision from Hugging Face Hub',
    )
    command.add_argument(
        '--cache-dir',
        type=Path,
        default=None,
        help='Optional local Hugging Face cache directory for downloaded weights',
    )
    command.add_argument(
        '--force',
        action='store_true',
        help='build/estimate: rebuild all per-work shards instead of reusing unchanged shards',
    )
    command.add_argument(
        '--batch-size',
        type=int,
        default=None,
        help='build: passages encoded per batch (1–512, default 32)',
    )
    command.add_argument(
        '--device',
        default=None,
        help='build: override device (e.g. mps or cpu; default auto-detects Apple Silicon MPS)',
    )
    command.add_argument(
        '--work-id',
        action='append',
        default=[],
        help='build/estimate: restrict local semantic indexing to specific work IDs (repeatable)',
    )
    return command


def run(lib, args) -> dict[str, Any]:
    from .agent_checkpoint import assert_author_only_cli, resolve_agent_cli_checkpoint

    action = args.action
    if action == 'candidates':
        checkpoint = resolve_agent_cli_checkpoint(lib, command_name='local-embed candidates')
        if checkpoint is not None:
            checkpoint.enforce_project_policy('local-embed candidates')
        if (
            args.candidate_id
            or args.confirm_download
            or args.force
            or args.work_id
            or args.device is not None
            or args.batch_size is not None
        ):
            raise ValueError('`local-embed candidates` is read-only; do not combine with candidate ID, build, or download flags.')
        reg = le.candidate_registry()
        return {
            'schema_version': reg['schema_version'],
            'verified_at': reg['verified_at'],
            'target_hardware': reg['target_hardware'],
            'candidates': le.list_candidates(lib, cache_dir=args.cache_dir),
        }
    if action == 'status':
        checkpoint = resolve_agent_cli_checkpoint(lib, command_name='local-embed status')
        if checkpoint is not None:
            checkpoint.enforce_project_policy('local-embed status')
        if (
            args.confirm_download
            or args.force
            or args.work_id
            or args.device is not None
            or args.batch_size is not None
        ):
            raise ValueError('`local-embed status` is read-only; do not combine with build or download flags.')
        if args.candidate_id:
            return le.local_candidate_status(lib, args.candidate_id, cache_dir=args.cache_dir)
        return {
            'candidates': [
                le.local_candidate_status(lib, item['id'], cache_dir=args.cache_dir)
                for item in le.candidate_registry()['candidates']
            ],
        }
    if action == 'estimate':
        checkpoint = resolve_agent_cli_checkpoint(lib, command_name='local-embed estimate')
        if checkpoint is not None:
            checkpoint.enforce_project_policy('local-embed estimate')
        if not args.candidate_id:
            raise ValueError('Provide a candidate ID from `library local-embed candidates`.')
        if (
            args.confirm_download
            or args.device is not None
            or args.batch_size is not None
            or args.cache_dir is not None
        ):
            raise ValueError('`local-embed estimate` is read-only and accepts only `--force` and `--work-id`.')
        return le.estimate_local_candidate_disk(
            lib,
            args.candidate_id,
            force=args.force,
            work_ids=args.work_id or None,
        )
    if action == 'download':
        assert_author_only_cli(
            'local-embed download',
            action_label='downloading on-device embedding model weights from Hugging Face Hub',
        )
        if not args.candidate_id:
            raise ValueError('Provide a candidate ID from `library local-embed candidates`.')
        if args.force or args.work_id or args.device is not None or args.batch_size is not None:
            raise ValueError('`local-embed download` accepts only the candidate ID, `--confirm-download`, and optional `--cache-dir`.')
        return le.download_candidate_model(
            args.candidate_id,
            confirm_download=args.confirm_download,
            cache_dir=args.cache_dir,
        )
    if action == 'build':
        assert_author_only_cli(
            'local-embed build',
            action_label='building on-device local embedding candidate indexes',
        )
        if not args.candidate_id:
            raise ValueError('Provide a candidate ID from `library local-embed candidates`.')
        if args.confirm_download:
            raise ValueError(
                'Model download and local indexing are separate steps. '
                f'Run `library local-embed download {args.candidate_id} --confirm-download` first, then `build`.'
            )
        return le.build_local_candidate_index(
            lib,
            args.candidate_id,
            device=args.device,
            cache_dir=args.cache_dir,
            force=args.force,
            batch_size=32 if args.batch_size is None else args.batch_size,
            work_ids=args.work_id or None,
        )
    raise ValueError(f'Unknown local-embed action: {action}')

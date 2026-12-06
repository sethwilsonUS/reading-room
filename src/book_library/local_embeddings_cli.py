"""`library local-embed`: inspect, estimate, explicitly download, and build on-device local embedding candidates."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from . import local_embeddings as le

ACTIONS = ('candidates', 'status', 'estimate', 'download', 'build', 'restricted')


def add_parser(subparsers):
    command = subparsers.add_parser(
        'local-embed',
        help='Manage pinned on-device local embedding candidates (never downloads silently or spends paid budget)',
    )
    command.add_argument('action', choices=ACTIONS, nargs='?', default='candidates')
    command.add_argument(
        'candidate_id',
        nargs='?',
        help='Candidate ID from `library local-embed candidates` (required for estimate/download/build; optional for status/restricted)',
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
    command.add_argument(
        '--local-only',
        action='store_true',
        help='build/estimate: scope local semantic indexing strictly to works with local-only AI processing permission',
    )
    command.add_argument(
        '--disable',
        action='store_true',
        help='restricted: disable on-device semantic search for local-only sources (retains cached vectors and shards)',
    )
    return command


def run(lib, args) -> dict[str, Any]:
    from .agent_checkpoint import assert_author_only_cli, resolve_agent_cli_checkpoint

    action = args.action
    if action != 'restricted' and args.disable:
        raise ValueError('`--disable` is only valid with `library local-embed restricted --disable`.')
    if action == 'candidates':
        checkpoint = resolve_agent_cli_checkpoint(lib, command_name='local-embed candidates')
        if checkpoint is not None:
            checkpoint.enforce_project_policy('local-embed candidates')
        if (
            args.candidate_id
            or args.confirm_download
            or args.force
            or args.work_id
            or args.local_only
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
            or args.local_only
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
    if action == 'restricted':
        if args.disable or args.candidate_id:
            assert_author_only_cli(
                'local-embed restricted',
                action_label='configuring on-device semantic search for local-only sources',
            )
        else:
            checkpoint = resolve_agent_cli_checkpoint(lib, command_name='local-embed restricted')
            if checkpoint is not None:
                checkpoint.enforce_project_policy('local-embed restricted')
        if (
            args.confirm_download
            or args.force
            or args.work_id
            or args.local_only
            or args.device is not None
            or args.batch_size is not None
        ):
            raise ValueError('`local-embed restricted` accepts only an optional candidate ID or `--disable`.')
        if args.disable:
            if args.candidate_id or args.cache_dir is not None:
                raise ValueError('Do not pass a candidate ID or `--cache-dir` with `local-embed restricted --disable`.')
            return le.disable_restricted_local(lib)
        if args.candidate_id:
            if args.cache_dir is not None:
                raise ValueError('Do not pass `--cache-dir` when configuring `local-embed restricted <candidate_id>`.')
            return le.configure_restricted_local(lib, args.candidate_id, enabled=True)
        return le.restricted_local_status(lib, cache_dir=args.cache_dir)
    if action == 'estimate':
        checkpoint = resolve_agent_cli_checkpoint(lib, command_name='local-embed estimate')
        if checkpoint is not None:
            checkpoint.enforce_project_policy('local-embed estimate')
        if (
            args.confirm_download
            or args.device is not None
            or args.batch_size is not None
            or args.cache_dir is not None
        ):
            raise ValueError('`local-embed estimate` is read-only and accepts only `--force`, `--work-id`, or `--local-only`.')
        if args.local_only:
            if args.work_id:
                raise ValueError('Do not combine `--local-only` with `--work-id`; choose one scope.')
            return le.estimate_local_only_disk(
                lib,
                args.candidate_id,
                force=args.force,
            )
        if not args.candidate_id:
            raise ValueError('Provide a candidate ID from `library local-embed candidates`.')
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
        if (
            args.force
            or args.work_id
            or args.local_only
            or args.device is not None
            or args.batch_size is not None
        ):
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
        if args.confirm_download:
            raise ValueError(
                'Model download and local indexing are separate steps. '
                'Run `library local-embed download <candidate_id> --confirm-download` first, then `build`.'
            )
        if args.local_only:
            if args.work_id:
                raise ValueError('Do not combine `--local-only` with `--work-id`; choose one scope.')
            return le.build_local_only_index(
                lib,
                args.candidate_id,
                activate=True,
                device=args.device,
                cache_dir=args.cache_dir,
                force=args.force,
                batch_size=32 if args.batch_size is None else args.batch_size,
            )
        if not args.candidate_id:
            raise ValueError('Provide a candidate ID from `library local-embed candidates`.')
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

"""CLI wiring for deliberately enabled, metered features."""
from . import public_config


def add_parsers(subparsers):
    for name, actions in [('semantic', ['status', 'estimate', 'enable', 'disable']),
                          ('review', ['status', 'enable', 'disable']),
                          ('budget', ['status', 'configure'])]:
        command = subparsers.add_parser(name, help={'semantic': 'Configure optional OpenAI semantic search',
            'review': 'Choose automatic metadata review for future imports',
            'budget': 'Inspect or explicitly accept library spending limits'}[name])
        command.add_argument('action', choices=actions, nargs='?', default='status')
        command.add_argument('--accept-budget', action='store_true', help='Accept the displayed/suggested limits ($10 initial/$10 monthly for new libraries)')
        command.add_argument('--initial-usd')
        command.add_argument('--monthly-usd')
        command.add_argument('--timezone')
        command.add_argument('--approval-evidence', default='Explicit library command-line choice')
        if name == 'semantic':
            command.add_argument(
                '--engine',
                default=None,
                help='Semantic engine to enable or estimate (openai or local:<candidate_id>; defaults to the saved engine or openai)',
            )
    ai_perm = subparsers.add_parser(
        'ai-permission',
        help='Inspect or update per-source AI processing permissions (local-only vs external AI allowed)',
    )
    ai_perm.add_argument('action', choices=['status', 'set'], nargs='?', default='status')
    ai_perm.add_argument('target_id', nargs='?', help='Book (work) ID or intake ID')
    ai_perm.add_argument('--permission', choices=['local-only', 'external-allowed', 'local_only', 'external_allowed'])
    ai_perm.add_argument('--reason', help='Reason for this AI processing permission')
    ai_perm.add_argument('--origin', choices=['institutional_license', 'publisher_terms', 'user_choice'], default=None)
    ai_perm.add_argument('--version', type=int, help='Expected permission version for optimistic concurrency')
    ai_perm.add_argument(
        '--confirm-less-restrictive',
        action='store_true',
        help='Explicitly confirm changing a local-only source to external AI allowed',
    )
    return subparsers


def _resolve_cli_semantic_engine(lib, requested_engine, *, action: str) -> str:
    from . import semantic_library
    if requested_engine is not None:
        if requested_engine == 'local':
            raise ValueError(
                'Legacy bare "local" semantic engine is compatibility-only and cannot be selected via the CLI. '
                'Choose "openai" or "local:<candidate_id>" (see `library local-embed candidates`).'
            )
        return semantic_library._validate_engine(requested_engine)
    saved = semantic_library._settings(lib).get('engine')
    if saved is None:
        return 'openai'
    if saved == 'local':
        if action == 'enable':
            raise ValueError(
                'Saved legacy "local" semantic engine is compatibility-only; pass `--engine openai` or '
                '`--engine local:<candidate_id>` to enable a supported engine.'
            )
        return 'local'
    return semantic_library._validate_engine(saved)


def run(lib, args):
    from . import ai_permissions, semantic_library
    from .budget import Budget
    if args.command == 'ai-permission':
        if args.action == 'status':
            if any((
                args.permission is not None,
                args.reason is not None,
                args.origin is not None,
                args.version is not None,
                args.confirm_less_restrictive,
            )):
                raise ValueError(
                    'Use `library ai-permission set` to change an AI processing permission; `status` is read-only.'
                )
            if not args.target_id:
                cat = lib._catalog()
                perm_store = ai_permissions._read_store(lib.state)
                return {
                    'summary': ai_permissions.permission_summary(lib, catalog=cat, store=perm_store),
                    'books': ai_permissions.list_work_permissions(lib, catalog=cat, store=perm_store),
                }
            if args.target_id.startswith('intake_'):
                job = lib.intake_status(args.target_id)
                return {
                    'target_scope': 'intake',
                    'target_id': job['id'],
                    'ai_processing_permission': job['ai_processing_permission'],
                    'history': ai_permissions.permission_history(lib, job['acquisition_id']),
                }
            cat = lib._catalog()
            if args.target_id not in cat.get('works', {}):
                raise LookupError('Unknown book or intake identifier.')
            return {
                'target_scope': 'work',
                'target_id': args.target_id,
                'title': cat['works'][args.target_id].get('title', args.target_id),
                'ai_processing_permission': ai_permissions.work_permission(lib, args.target_id, catalog=cat),
                'history': ai_permissions.permission_history(lib, args.target_id),
            }
        if not args.target_id:
            raise ValueError('Provide a book (work) ID or intake ID.')
        from .agent_checkpoint import assert_author_only_cli
        assert_author_only_cli('ai-permission set', action_label='changing source AI processing permissions')
        if not args.permission:
            raise ValueError('Provide --permission local-only or --permission external-allowed.')
        if not args.reason or not args.reason.strip():
            raise ValueError('Provide --reason explaining this AI processing permission.')
        origin = args.origin or 'user_choice'
        if args.target_id.startswith('intake_'):
            return lib.set_intake_ai_permission(
                args.target_id,
                args.permission,
                reason=args.reason,
                origin=origin,
                confirm_less_restrictive=args.confirm_less_restrictive,
                expected_version=args.version,
            )
        return lib.set_ai_permission(
            args.target_id,
            args.permission,
            reason=args.reason,
            origin=origin,
            confirm_less_restrictive=args.confirm_less_restrictive,
            expected_version=args.version,
        )
    action = args.action
    budget_changes = args.accept_budget or args.initial_usd is not None or args.monthly_usd is not None or args.timezone is not None
    if action in ('status', 'estimate', 'disable') and budget_changes:
        raise ValueError('Use budget configure or an enable command to accept spending limits.')
    if args.command == 'budget':
        if action == 'configure':
            from .agent_checkpoint import assert_author_only_cli
            assert_author_only_cli('budget configure', action_label='configuring paid spending limits')
            if not (args.accept_budget or args.initial_usd is not None or args.monthly_usd is not None):
                raise ValueError('Accept the suggested limits with --accept-budget or supply dollar limits.')
            public_config.ensure_budget(lib, accept=args.accept_budget,
                initial_usd=args.initial_usd, monthly_usd=args.monthly_usd, timezone=args.timezone,
                approval_evidence=args.approval_evidence)
        return {**Budget(lib.state).report(), 'settings': public_config.settings_status(lib)}
    if action == 'enable':
        from .agent_checkpoint import assert_author_only_cli
        assert_author_only_cli(
            f'{args.command} enable',
            action_label='authorizing paid AI features or spending limits',
        )
        if args.command == 'semantic':
            target_engine = _resolve_cli_semantic_engine(lib, getattr(args, 'engine', None), action='enable')
            if ai_permissions.is_external_semantic_engine(target_engine):
                public_config.ensure_budget(lib, accept=args.accept_budget,
                    initial_usd=args.initial_usd, monthly_usd=args.monthly_usd, timezone=args.timezone,
                    approval_evidence=args.approval_evidence)
            elif budget_changes:
                raise ValueError('On-device local semantic engines do not use paid spending limits; omit budget flags.')
            return semantic_library.configure_engine(lib, target_engine, approval_evidence=args.approval_evidence)
        public_config.ensure_budget(lib, accept=args.accept_budget,
            initial_usd=args.initial_usd, monthly_usd=args.monthly_usd, timezone=args.timezone,
            approval_evidence=args.approval_evidence)
        return public_config.set_review_default(lib, True, approval_evidence=args.approval_evidence)
    if args.command == 'review':
        if action == 'disable':
            from .agent_checkpoint import assert_author_only_cli
            assert_author_only_cli('review disable', action_label='changing automatic AI review authorization')
            return public_config.set_review_default(lib, False, approval_evidence=args.approval_evidence)
        return public_config.settings_status(lib)
    if action == 'disable':
        from .agent_checkpoint import assert_author_only_cli
        assert_author_only_cli('semantic disable', action_label='changing paid semantic search authorization')
        if getattr(args, 'engine', None) is not None:
            raise ValueError('Do not pass --engine with semantic disable.')
        return semantic_library.disable_engine(lib)
    if action == 'estimate':
        target_engine = _resolve_cli_semantic_engine(lib, getattr(args, 'engine', None), action='estimate')
        return semantic_library.estimate_index(lib, engine=target_engine)
    if getattr(args, 'engine', None) is not None:
        raise ValueError('Do not pass --engine with semantic status.')
    return {**semantic_library.status(lib), 'settings': public_config.settings_status(lib)}

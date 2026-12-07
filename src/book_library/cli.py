from __future__ import annotations
import argparse,json,os,sys
from pathlib import Path
from .service import Library
from .local_server import DEFAULT_PORT, server_address


def _add_project_tracking_args(cmd):
    cmd.add_argument('--project',dest='project_id',default=None,help='Active Project ID for Project work-record logging and Project AI policy (overrides LIBRARY_PROJECT)')
    cmd.add_argument('--agent-name',default=None,help='Agent identity name enabling Agent CLI safeguards and attribution (overrides LIBRARY_AGENT_NAME)')


def parser():
    p=argparse.ArgumentParser(prog='library',description='Local book research: exact sources, explicit connections.')
    p.add_argument('--root',type=Path); sub=p.add_subparsers(dest='command',required=True)
    from . import agent_cli, assistant_cli, correction_cli, evaluation_cli, local_embeddings_cli, onboarding, page_witness_cli, paid_cli, project_cli, quotation_check_cli, scripture_cli, work_record_cli, zotero_export
    onboarding.add_parsers(sub)
    paid_cli.add_parsers(sub)
    assistant_cli.add_parsers(sub)
    correction_cli.add_parser(sub)
    evaluation_cli.add_parser(sub)
    local_embeddings_cli.add_parser(sub)
    project_cli.add_parsers(sub)
    work_record_cli.add_parsers(sub)
    agent_cli.add_parsers(sub)
    zotero_export.add_zotero_parser(sub)
    page_witness_cli.add_parsers(sub)
    quotation_check_cli.add_parsers(sub)
    scripture_cli.add_parsers(sub)
    sync=sub.add_parser('sync'); sync.add_argument('--path'); sync.add_argument('--rebuild',action='store_true'); sync.add_argument('--exact',action='store_true',help='Update exact index only; leave semantic work pending')
    intake=sub.add_parser('intake',help='Prepare a book using your saved optional AI choices')
    intake.add_argument('action',nargs='?',choices=['add','status','pause','resume','undo','review','run','provenance'],default='add')
    intake.add_argument('intake_id',nargs='?')
    intake.add_argument('target_id',nargs='?')
    intake.add_argument('--path',type=Path); intake.add_argument('--context',type=Path)
    intake.add_argument('--version',type=int); intake.add_argument('--event',help='Undo only this automatic correction event')
    review_choice=intake.add_mutually_exclusive_group()
    review_choice.add_argument('--review-metadata',dest='review_metadata',action='store_true',help='Authorize automatic provisional metadata review for this intake')
    review_choice.add_argument('--no-review-metadata',dest='review_metadata',action='store_false',help='Skip automatic metadata review for this intake')
    intake.set_defaults(review_metadata=None)
    intake.add_argument('--local-only',action='store_true',help='Skip both paid stages for this intake')
    intake.add_argument('--ai-permission',choices=['local-only','external-allowed','local_only','external_allowed'],default=None,help='Set durable per-source AI processing permission (local-only or external-allowed)')
    intake.add_argument('--ai-permission-reason',default=None,help='Reason recorded with the source AI processing permission')
    intake.add_argument('--ai-permission-origin',choices=['institutional_license','publisher_terms','user_choice','intake_default'],default=None,help='Origin recorded with the source AI processing permission')
    intake.add_argument('--confirm-less-restrictive',action='store_true',help='Explicitly confirm changing a local-only default or source to external-allowed')
    intake.add_argument('--run-exact',action='store_true',help='With intake add: run per-book incremental exact indexing synchronously without paid processing')
    intake.add_argument('--exact-only',action='store_true',help='With intake run: run synchronous zero-paid exact indexing while leaving authorized paid stages queued')
    intake.add_argument('--provider',default=None,help='With intake provenance set: acquisition provider name (e.g. bookshare)')
    intake.add_argument('--provider-id',default=None,help='With intake provenance set: numeric provider record identifier')
    intake.add_argument('--source-url',default=None,help='With intake provenance set: optional acquisition source URL')
    intake.add_argument('--source-label',default=None,help='With intake provenance set: optional acquisition source label')
    intake.add_argument('--replace',action='store_true',help='With intake provenance set: overwrite a different recorded provider_id')
    intake.add_argument('--missing-only',action='store_true',help='With intake provenance audit: return only works missing bookshare_id or printed-page markers')
    search=sub.add_parser('search'); search.add_argument('query'); search.add_argument('--focus'); search.add_argument('--mode',choices=['focused','balanced','exploratory'],default=None); search.add_argument('--filter',action='append',default=[]); search.add_argument('--limit',type=int,default=12); search.add_argument('--connections',type=int,default=5); engine=search.add_mutually_exclusive_group(); engine.add_argument('--engine',choices=['local','openai']); engine.add_argument('--exact',action='store_true',help='Wholly local exact-text search'); engine.add_argument('--semantic',action='store_true',help='Explicitly opt into authorized semantic search in agent mode'); engine.add_argument('--local-candidate',default=None,help='Search using a built on-device local embedding candidate (never sends text off-device)')
    search.add_argument('--cache-dir',type=Path,default=None,help='With --local-candidate: optional local Hugging Face cache directory for downloaded weights')
    search.add_argument('--hybrid',action=argparse.BooleanOptionalAction,default=None,help='Feature-flagged exact + semantic rank fusion (default: off unless enabled in library config)')
    search.add_argument('--rerank',action=argparse.BooleanOptionalAction,default=None,help='Feature-flagged on-device local reranking of top candidates (default: off)')
    search.add_argument('--reranker',default=None,help='Local reranker backend (default: lexical; optional: fastembed, cross-encoder)')
    search.add_argument('--reranker-model',default=None,help='Override local reranker model identifier')
    search.add_argument('--rrf-k',type=int,default=None,help='Reciprocal Rank Fusion constant k (default: 60)')
    search.add_argument('--rerank-top-n',type=int,default=None,help='Maximum top fused candidates sent to the local reranker (default: 25)')
    search.add_argument('--with-context',action='store_true',help='Attach surrounding source text and a citation draft to every hit (for agents; pair with --json)')
    search.add_argument('--context',type=int,default=2,help='With --with-context: neighboring passages on each side (0-8, default 2)')
    search.add_argument('--max-chars',type=int,default=6000,help='With --with-context: source characters per hit (default 6000)')
    search.add_argument('--total-chars',type=int,default=60000,help='With --with-context: source characters across all hits (default 60000)')
    _add_project_tracking_args(search)
    hybrid_cmd=sub.add_parser('hybrid',help='Inspect or toggle the feature-flagged local hybrid fusion and reranker setting (off by default)')
    hybrid_cmd.add_argument('action',choices=['status','enable','disable'],nargs='?',default='status')
    hybrid_cmd.add_argument('--rerank',action=argparse.BooleanOptionalAction,default=None,help='enable: also turn on on-device local reranking')
    hybrid_cmd.add_argument('--reranker',default=None,help='enable: local reranker backend (default: lexical)')
    hybrid_cmd.add_argument('--reranker-model',default=None,help='enable: override local reranker model identifier')
    hybrid_cmd.add_argument('--clear-reranker-model',action='store_true',help='enable: reset reranker model to backend default')
    hybrid_cmd.add_argument('--rrf-k',type=int,default=None,help='enable: Reciprocal Rank Fusion constant k (1-1000, default 60)')
    hybrid_cmd.add_argument('--rerank-top-n',type=int,default=None,help='enable: maximum top fused candidates reranked locally (1-100, default 25)')
    read=sub.add_parser('read'); read.add_argument('passage_id'); read.add_argument('--context',type=int,default=3); read.add_argument('--offset',type=int,default=0); read.add_argument('--max-chars',type=int,default=20000); _add_project_tracking_args(read)
    contents=sub.add_parser('contents'); contents.add_argument('work_id'); contents.add_argument('--offset',type=int,default=0); contents.add_argument('--limit',type=int,default=100); _add_project_tracking_args(contents)
    unit=sub.add_parser('read-unit'); unit.add_argument('unit_id'); unit.add_argument('--anchor'); unit.add_argument('--cursor',type=int,default=0); unit.add_argument('--max-chars',type=int,default=200000); _add_project_tracking_args(unit)
    cite_unit=sub.add_parser('cite-unit'); cite_unit.add_argument('unit_id'); cite_unit.add_argument('--locator',help='JSON source-verified locator'); _add_project_tracking_args(cite_unit)
    select=sub.add_parser('create-selection'); select.add_argument('unit_id'); select.add_argument('--ranges',help='JSON list of block_id/start/end source ranges'); select.add_argument('--file',type=Path); _add_project_tracking_args(select)
    selection=sub.add_parser('selection',help='Inspect a saved selection or resolve a quotation receipt')
    selection.add_argument('target',help='Saved selection ID, or `resolve` followed by a receipt ID or JSON')
    selection.add_argument('receipt',nargs='?',default=None,help='With `resolve`: quotation receipt ID, selection ID, or JSON receipt')
    selection.add_argument('--file',type=Path,default=None,help='With `resolve`: path to a JSON quotation receipt file')
    _add_project_tracking_args(selection)
    cite_selection=sub.add_parser('cite-selection'); cite_selection.add_argument('selection_id'); cite_selection.add_argument('--locator',help='JSON source-verified locator'); _add_project_tracking_args(cite_selection)
    cite=sub.add_parser('cite'); cite.add_argument('passage_id'); cite.add_argument('--locator',help='JSON locator with type, value, verified and evidence'); cite.add_argument('--format',choices=['all','note','short','bibliography','markdown'],default='all')
    cite.add_argument('--segment',help='First source block ID of a separately credited portion; see component_citations')
    _add_project_tracking_args(cite)
    sub.add_parser('status')
    storage=sub.add_parser('storage',help='Inspect disk usage or compact recognized derived caches without indexing or paid work')
    storage.add_argument('action',nargs='?',choices=['report','compact'],default='report')
    books=sub.add_parser('books'); books.add_argument('query',nargs='?',default=''); books.add_argument('--limit',type=int,default=50); books.add_argument('--offset',type=int,default=0)
    browse=sub.add_parser('browse',help='Browse the shelves like the interface: sort, filter, or list books with one classification')
    browse.add_argument('query',nargs='?',default='',help='Title or creator text')
    browse.add_argument('--filter',action='append',default=[],help='subject=VALUE, form=VALUE, or author=VALUE; repeatable')
    browse.add_argument('--classification',help='FACET=VALUE from `taxonomy list`, e.g. themes=water; not combined with query or filters')
    browse.add_argument('--sort',choices=['title','creator'],default='title'); browse.add_argument('--limit',type=int,default=50); browse.add_argument('--offset',type=int,default=0)
    book=sub.add_parser('book'); book.add_argument('id'); book.add_argument('--section-offset',type=int,default=0); book.add_argument('--section-limit',type=int,default=100)
    focus=sub.add_parser('focus'); focus.add_argument('action',choices=['list','show','set']); focus.add_argument('id',nargs='?'); focus.add_argument('--value'); focus.add_argument('--file',type=Path)
    annotate=sub.add_parser('annotate'); annotate.add_argument('target'); annotate.add_argument('--field',required=True); annotate.add_argument('--value',required=True); annotate.add_argument('--evidence',required=True); annotate.add_argument('--origin',choices=['user','codex','import'],default='user'); annotate.add_argument('--status',choices=['provisional','confirmed','disputed'],default='confirmed'); _add_project_tracking_args(annotate)
    usage=sub.add_parser('usage',help='List, record, import, or migrate research-use events')
    usage.add_argument('action',choices=['list','record','import','migrate-propose','migrate-validate','migrate-apply','migrate-rollback','migrate-status'],default='list',nargs='?')
    usage.add_argument('path',type=Path,nargs='?')
    usage.add_argument('--event')
    usage.add_argument('--project',dest='project_id',help='Project ID to attach when recording (overrides LIBRARY_PROJECT) or filter when listing')
    usage.add_argument('--agent-name',default=None,help='Agent identity name enabling Agent CLI safeguards and attribution when recording (overrides LIBRARY_AGENT_NAME)')
    usage.add_argument('--limit',type=int,default=None)
    usage.add_argument('--plan',help='Migration plan ID or .json path inside .library/usage-migrations (for migrate-validate/migrate-apply)')
    usage.add_argument('--rules',type=Path,help='Optional JSON clustering rules file (for migrate-propose)')
    usage.add_argument('--out',help='Optional output filename inside .library/usage-migrations (for migrate-propose)')
    usage.add_argument('--include-unassigned',action='store_true',help='Include previously unassigned events in a new migration proposal')
    usage.add_argument('--confirm',action='store_true',help='Explicitly confirm applying a reviewed migration plan (required for migrate-apply)')
    usage.add_argument('--confirmed-by',default=None,help='Optional reviewer name recorded in the confirmation receipt (for migrate-apply)')
    usage.add_argument('--note',default=None,help='Optional confirmation note recorded in the receipt (for migrate-apply)')
    usage.add_argument('--backup',dest='backup_id',default=None,help='Backup snapshot ID to restore (for migrate-rollback; defaults to latest applied backup)')
    usage.add_argument('--force',action='store_true',help='Allow rollback even if usage.jsonl or projects.json changed after migration')
    taxonomy=sub.add_parser('taxonomy'); taxonomy.add_argument('action',choices=['list','set']); taxonomy.add_argument('id',nargs='?'); taxonomy.add_argument('--value'); taxonomy.add_argument('--file',type=Path); taxonomy.add_argument('--query',default=''); taxonomy.add_argument('--offset',type=int,default=0)
    serve=sub.add_parser('serve'); serve.add_argument('--port',type=int,default=None,help=f'Override the configured local port (default {DEFAULT_PORT})')
    app=sub.add_parser('app',help='Open the Reading Room in its own window; reuses a running server for this library'); app.add_argument('--port',type=int,default=None,help=f'Override the configured local port (default {DEFAULT_PORT})')
    for cmd in sub.choices.values(): cmd.add_argument('--json',action='store_true')
    return p


BROWSE_FILTERS=('subject','form','author')


def _pairs(values,allowed,usage):
    pairs={}
    for value in values:
        key,sep,item=value.partition('=')
        if not sep or not item or key not in allowed: raise ValueError(usage)
        pairs[key]=item
    return pairs


def browse(lib,args):
    """The shelves page (browse_books) or a classification's books (facet_books)."""
    if args.classification:
        if args.query or args.filter: raise ValueError('Use --classification alone; it lists every book with that classification.')
        from .service import FACETS
        from .taxonomy import facet_books
        facet,value=next(iter(_pairs([args.classification],FACETS,'Classification syntax: FACET=VALUE, where FACET is one of '+', '.join(sorted(FACETS))+'.').items()))
        return facet_books(lib,facet,value,offset=args.offset,limit=args.limit,sort=args.sort)
    filters=_pairs(args.filter,BROWSE_FILTERS,'Browse filter syntax: subject=VALUE, form=VALUE, or author=VALUE.')
    return lib.browse_books(args.query,facet=filters or None,sort=args.sort,limit=args.limit,offset=args.offset)


def _parse_cli_json(raw: str, label: str):
    from .ai_policy import PolicyConfigurationError, reject_json_constant, validate_json_depth
    try:
        parsed = json.loads(raw, parse_constant=reject_json_constant)
    except PolicyConfigurationError:
        raise
    except (ValueError, RecursionError):
        raise ValueError(f'{label} must contain valid JSON.') from None
    validate_json_depth(parsed, label)
    return parsed


def _resolve_cli_agent_actor(args):
    from .work_record import Actor
    explicit = getattr(args, 'agent_name', None)
    if explicit is not None:
        return Actor.agent(explicit)
    env_agent = os.environ.get('LIBRARY_AGENT_NAME')
    if env_agent is not None and env_agent != '':
        return Actor.agent(env_agent)
    return None


def _resolve_cli_project_id(args, *, event_project_id=None, has_event_project_id: bool = False) -> str | None:
    cli_project = getattr(args, 'project_id', None)
    if cli_project is not None:
        if not isinstance(cli_project, str) or not cli_project.strip():
            raise ValueError('Provide a valid project ID for --project.')
        if has_event_project_id and event_project_id is not None:
            if not isinstance(event_project_id, str) or not event_project_id.strip():
                raise ValueError('Invalid project_id in --event.')
            if event_project_id != cli_project:
                raise ValueError('Conflicting project_id values between --project and --event.')
        return cli_project
    env_project = os.environ.get('LIBRARY_PROJECT')
    if env_project is not None and env_project != '':
        if not env_project.strip():
            raise ValueError('LIBRARY_PROJECT must be a valid project ID.')
        if has_event_project_id and event_project_id is not None:
            if not isinstance(event_project_id, str) or not event_project_id.strip():
                raise ValueError('Invalid project_id in --event.')
            if event_project_id != env_project:
                raise ValueError(
                    'Conflicting project_id values between LIBRARY_PROJECT and --event. '
                    'Pass --project to override LIBRARY_PROJECT.'
                )
        return env_project
    if has_event_project_id and event_project_id is not None:
        if not isinstance(event_project_id, str) or not event_project_id.strip():
            raise ValueError('Invalid project_id in --event.')
        return event_project_id
    return None


def _prepare_cli_context(lib, args, *, event_project_id=None, has_event_project_id: bool = False):
    from .agent_checkpoint import AgentCheckpoint
    from .work_record import Actor
    from .work_records import CLI_PRODUCER, preflight_project_activity

    project_id = _resolve_cli_project_id(
        args,
        event_project_id=event_project_id,
        has_event_project_id=has_event_project_id,
    )
    agent_actor = _resolve_cli_agent_actor(args)
    if agent_actor is not None:
        env_project = os.environ.get('LIBRARY_PROJECT')
        if env_project is not None and env_project != '':
            if not env_project.strip():
                raise ValueError('LIBRARY_PROJECT must be a valid project ID.')
            if project_id != env_project:
                active_env_project = preflight_project_activity(
                    lib,
                    env_project,
                    actor=agent_actor,
                    producer=CLI_PRODUCER,
                    require_enabled=False,
                    return_disabled=True,
                )
                active_cp = AgentCheckpoint(lib, actor=agent_actor, project=active_env_project, producer=CLI_PRODUCER)
                if active_cp.effective_restrictions.get('forbid_all_ai'):
                    active_cp._refuse_project_rule(getattr(args, 'command', 'agent'), 'forbid_all_ai')
    actor = agent_actor if agent_actor is not None else (Actor.user() if project_id is not None else None)
    project = None
    if project_id is not None:
        assert actor is not None
        project = preflight_project_activity(
            lib,
            project_id,
            actor=actor,
            producer=CLI_PRODUCER,
            require_enabled=False,
            return_disabled=True,
        )
    checkpoint = (
        AgentCheckpoint(lib, actor=agent_actor, project=project, producer=CLI_PRODUCER)
        if agent_actor is not None
        else None
    )
    return project_id, actor, checkpoint


def _prompt_pdf_ai_permission():
    print(
        'This PDF intake does not identify a licensed library source.\n'
        'Choose durable AI processing permission: local-only or external-allowed.',
        file=sys.stderr,
    )
    try:
        raw = input('AI processing permission [local-only]: ').strip().lower()
    except EOFError as exc:
        raise ValueError(
            'PDF intake requires an AI processing permission. Pass --ai-permission local-only or --ai-permission external-allowed.'
        ) from exc
    if raw in ('', 'local', 'local-only', 'local_only', 'l'):
        return 'local_only', 'intake_default' if not raw else 'user_choice'
    if raw in ('external', 'external-allowed', 'external_allowed', 'e'):
        return 'external_allowed', 'user_choice'
    raise ValueError('Choose local-only or external-allowed for AI processing permission.')


def run(args):
    lib=Library(args.root)
    if args.command in {'init','doctor','demo','autostart'}:
        from . import onboarding
        return onboarding.run(args,lib)
    if args.command=='correction':
        from . import correction_cli
        return correction_cli.run(lib,args)
    if args.command=='eval':
        from . import evaluation_cli
        return evaluation_cli.run(lib,args)
    if args.command=='local-embed':
        from . import local_embeddings_cli
        return local_embeddings_cli.run(lib,args)
    if args.command in {'semantic','review','budget','ai-permission'}:
        from . import paid_cli
        return paid_cli.run(lib,args)
    if args.command=='assistant':
        from . import assistant_cli
        return assistant_cli.run(lib,args)
    if args.command in {'course','project'}:
        from . import project_cli
        return project_cli.run(lib,args)
    if args.command=='work-record':
        from . import work_record_cli
        return work_record_cli.run(lib,args)
    if args.command=='agent':
        from . import agent_cli
        return agent_cli.run(lib,args)
    if args.command=='zotero':
        from . import zotero_export
        return zotero_export.run_zotero_cli(lib,args)
    if args.command=='page-witness':
        from . import page_witness_cli
        return page_witness_cli.run(lib,args)
    if args.command=='quotation-check':
        from . import quotation_check_cli
        return quotation_check_cli.run(lib,args)
    if args.command=='scripture':
        from . import scripture_cli
        return scripture_cli.run(lib,args)
    match args.command:
        case 'sync':
            if not args.exact:
                from .agent_checkpoint import assert_author_only_cli
                assert_author_only_cli('sync', action_label='running paid semantic indexing during sync')
            return lib.sync(args.path,args.rebuild,semantic=not args.exact)
        case 'intake':
            if args.action!='add' and any((args.ai_permission is not None,args.ai_permission_reason is not None,args.ai_permission_origin is not None,args.confirm_less_restrictive)):
                raise ValueError('AI permission flags apply only to `intake add`; use `library ai-permission set` to change an existing intake or book.')
            if args.action!='add' and any((args.run_exact,args.path is not None,args.context is not None,args.local_only,args.review_metadata is not None)):
                raise ValueError('`--path`, `--context`, `--run-exact`, `--local-only`, and metadata-review flags apply only to `intake add`.')
            if args.action!='run' and args.exact_only:
                raise ValueError('`--exact-only` applies only to `library intake run INTAKE_ID --exact-only`.')
            if args.action!='provenance' and (args.target_id is not None or any((args.provider is not None,args.provider_id is not None,args.source_url is not None,args.source_label is not None,args.replace,args.missing_only))):
                raise ValueError('Provenance options apply only to `library intake provenance audit|set`.')
            if args.action=='status': return lib.intake_status(args.intake_id)
            if args.action=='provenance':
                sub_action=args.intake_id
                if sub_action=='audit':
                    if args.target_id is not None or any((args.provider is not None,args.provider_id is not None,args.source_url is not None,args.source_label is not None,args.replace)):
                        raise ValueError('`library intake provenance audit` accepts only `--missing-only` and `--json`.')
                    return lib.audit_intake_provenance(missing_only=bool(args.missing_only))
                if sub_action=='set':
                    if args.missing_only:
                        raise ValueError('`--missing-only` applies only to `library intake provenance audit`.')
                    from .agent_checkpoint import assert_author_only_cli
                    assert_author_only_cli(
                        'intake provenance set',
                        action_label='attaching or modifying book provenance',
                    )
                    if not args.target_id:
                        raise ValueError('Provide WORK_ID for `library intake provenance set`.')
                    if not args.provider or args.provider_id is None:
                        raise ValueError('Provide `--provider` and `--provider-id` for `library intake provenance set`.')
                    return lib.set_work_provenance(
                        args.target_id,
                        provider=args.provider,
                        provider_id=args.provider_id,
                        source_url=args.source_url,
                        source_label=args.source_label,
                        replace=bool(args.replace),
                    )
                raise ValueError('Choose `audit` or `set` for `library intake provenance`.')
            if args.action=='run':
                if not args.intake_id:
                    raise ValueError('Provide the intake identifier from intake status.')
                if not args.exact_only:
                    raise ValueError('Pass `--exact-only` with `library intake run` to run synchronous zero-paid exact indexing.')
                return lib.run_intake_exact(args.intake_id)
            from .agent_checkpoint import assert_author_only_cli
            assert_author_only_cli(
                f'intake {args.action}',
                action_label='modifying intake authorization or source AI processing permissions',
            )
            if args.action=='add':
                if not args.path: raise ValueError('Provide --path for one book file or folder.')
                if args.context:
                    from .ai_policy import read_strict_text
                    raw_ctx=read_strict_text(args.context,'Intake context',max_bytes=1_000_000)
                    if raw_ctx is None:
                        raise ValueError('Intake context file does not exist.')
                    context_data=_parse_cli_json(raw_ctx,'Intake context')
                else:
                    context_data=None
                from .ai_permissions import PermissionRequiredError
                try:
                    created=lib.intake(args.path,context_data,review_metadata=args.review_metadata,local_only=args.local_only,ai_permission=args.ai_permission,ai_permission_reason=args.ai_permission_reason,ai_permission_origin=args.ai_permission_origin,confirm_less_restrictive=args.confirm_less_restrictive)
                except PermissionRequiredError:
                    if args.json or args.ai_permission is not None or not sys.stdin.isatty():
                        raise
                    chosen_permission,chosen_origin=_prompt_pdf_ai_permission()
                    created=lib.intake(args.path,context_data,review_metadata=args.review_metadata,local_only=args.local_only,ai_permission=chosen_permission,ai_permission_reason=args.ai_permission_reason,ai_permission_origin=args.ai_permission_origin or chosen_origin,confirm_less_restrictive=args.confirm_less_restrictive)
                if args.run_exact:
                    return lib.run_intake_exact(created['id'])
                return created
            if not args.intake_id: raise ValueError('Provide the intake identifier from intake status.')
            if args.action=='review': return lib.review_intake(args.intake_id,expected_version=args.version)
            if args.action=='pause': return lib.pause_intake(args.intake_id,expected_version=args.version)
            if args.action=='resume': return lib.resume_intake(args.intake_id,expected_version=args.version)
            return lib.undo_intake(args.intake_id,event_id=args.event,expected_version=args.version)
        case 'status':
            from .agent_checkpoint import resolve_agent_cli_checkpoint
            checkpoint=resolve_agent_cli_checkpoint(lib,command_name='status')
            if checkpoint is not None:
                checkpoint.enforce_project_policy('status')
                return checkpoint.apply_status_bounds(lib.status())
            return lib.status()
        case 'storage':
            from .storage_maintenance import storage
            return storage(lib,compact=args.action=='compact')
        case 'hybrid':
            from .agent_checkpoint import assert_author_only_cli, resolve_agent_cli_checkpoint
            from .hybrid import configure_hybrid, hybrid_status
            if args.action=='status':
                checkpoint=resolve_agent_cli_checkpoint(lib,command_name='hybrid status')
                if checkpoint is not None:
                    checkpoint.enforce_project_policy('hybrid status')
                if any(v is not None for v in (args.rerank,args.reranker,args.reranker_model,args.rrf_k,args.rerank_top_n)) or args.clear_reranker_model:
                    raise ValueError('Use `library hybrid enable` to change hybrid fusion or reranker options.')
                return hybrid_status(lib)
            assert_author_only_cli(
                f'hybrid {args.action}',
                action_label='changing hybrid search or local reranking settings',
            )
            if args.action=='disable':
                if any(v is not None for v in (args.rerank,args.reranker,args.reranker_model,args.rrf_k,args.rerank_top_n)) or args.clear_reranker_model:
                    raise ValueError('Use `library hybrid enable` to change hybrid fusion or reranker options.')
                return configure_hybrid(lib,enabled=False,rerank=False)
            return configure_hybrid(
                lib,
                enabled=True,
                rerank=args.rerank,
                reranker=args.reranker,
                reranker_model=args.reranker_model,
                clear_reranker_model=args.clear_reranker_model,
                rrf_k=args.rrf_k,
                rerank_top_n=args.rerank_top_n,
            )
        case 'search':
            from .work_records import CLI_PRODUCER, record_cli_project_activity
            filters={}
            for f in args.filter:
                if '=' not in f: raise ValueError('Filter syntax: subject=value, form=value, book=value, author=value, scripture=value, text_type=value')
                k,v=f.split('=',1);filters[k]=v
            hybrid_options={}
            if args.cache_dir is not None and args.local_candidate is None:
                raise ValueError('`search --cache-dir` applies only together with `--local-candidate`.')
            if args.local_candidate is not None: hybrid_options['local_candidate']=args.local_candidate
            if args.cache_dir is not None: hybrid_options['local_candidate_cache_dir']=args.cache_dir
            if args.hybrid is not None: hybrid_options['hybrid']=args.hybrid
            if args.rerank is not None: hybrid_options['rerank']=args.rerank
            if args.reranker is not None: hybrid_options['reranker']=args.reranker
            if args.reranker_model is not None: hybrid_options['reranker_model']=args.reranker_model
            if args.rrf_k is not None: hybrid_options['rrf_k']=args.rrf_k
            if args.rerank_top_n is not None: hybrid_options['rerank_top_n']=args.rerank_top_n
            project_id,actor,checkpoint=_prepare_cli_context(lib,args)
            if checkpoint is not None:
                effective_engine,is_exact=checkpoint.resolve_search_engine(
                    exact_flag=bool(args.exact),
                    semantic_flag=bool(args.semantic),
                    engine_arg=args.engine,
                    local_candidate_arg=args.local_candidate,
                    with_context=bool(args.with_context),
                )
                options=dict(focus=args.focus,mode=args.mode,filters=filters,limit=args.limit,connections=args.connections,engine=effective_engine,**hybrid_options)
                raw=lib.search(args.query,**options)
                result=checkpoint.apply_search_bounds(
                    raw,
                    query=args.query,
                    with_context=bool(args.with_context),
                    context_passages=args.context,
                    hit_max_chars=args.max_chars,
                    total_chars=args.total_chars,
                )
                log_context={
                    'query': args.query,
                    'focus': args.focus,
                    'mode': args.mode,
                    'filters': filters,
                    'exact': is_exact,
                    'engine': effective_engine,
                    'local_candidate': args.local_candidate,
                    'with_context': bool(args.with_context),
                }
            else:
                engine_val='exact' if args.exact else (None if args.semantic else args.engine)
                options=dict(focus=args.focus,mode=args.mode,filters=filters,limit=args.limit,connections=args.connections,engine=engine_val,**hybrid_options)
                if args.with_context:
                    from .research import search_with_context
                    result=search_with_context(lib,args.query,context=args.context,max_chars=args.max_chars,total_chars=args.total_chars,**options)
                else:
                    result=lib.search(args.query,**options)
                log_context={
                    'query': args.query,
                    'focus': args.focus,
                    'mode': args.mode,
                    'filters': filters,
                    'exact': bool(args.exact),
                    'engine': engine_val,
                    'local_candidate': args.local_candidate,
                    'with_context': bool(args.with_context),
                }
            if project_id is not None:
                assert actor is not None
                record_cli_project_activity(
                    lib,
                    project_id,
                    action='search',
                    result=result,
                    actor=actor,
                    context=log_context,
                    producer=CLI_PRODUCER,
                )
            return result
        case 'read':
            from .agent_checkpoint import lookup_passage_work_id
            from .work_records import CLI_PRODUCER, record_cli_project_activity
            project_id,actor,checkpoint=_prepare_cli_context(lib,args)
            if checkpoint is not None:
                checkpoint.enforce_project_policy('read')
                work_id=lookup_passage_work_id(lib,args.passage_id)
                source_policy=checkpoint.resolve_source_policy(work_id) if work_id is not None else None
                if source_policy is not None:
                    checkpoint.enforce_read_navigation('read',source_policy,offset=args.offset)
                read_context=0 if (source_policy is not None and source_policy.excerpt_bounded) else args.context
                raw=lib.read(args.passage_id,read_context,offset=args.offset,max_chars=args.max_chars)
                if source_policy is None:
                    resolved_wid=str((raw.get('passage') or {}).get('work_id') or (raw.get('work') or {}).get('id') or '')
                    source_policy=checkpoint.resolve_source_policy(resolved_wid)
                    checkpoint.enforce_read_navigation('read',source_policy,offset=args.offset)
                max_override=args.max_chars if isinstance(args.max_chars,int) and args.max_chars>=1 else None
                result=checkpoint.apply_read_bounds(raw,source_policy,max_chars_override=max_override)
            else:
                result=lib.read(args.passage_id,args.context,offset=args.offset,max_chars=args.max_chars)
            if project_id is not None:
                assert actor is not None
                record_cli_project_activity(
                    lib,
                    project_id,
                    action='read',
                    result=result,
                    actor=actor,
                    context={'passage_id': args.passage_id, 'context': args.context, 'offset': args.offset, 'max_chars': args.max_chars},
                    producer=CLI_PRODUCER,
                )
            return result
        case 'contents':
            from .work_records import CLI_PRODUCER, record_cli_project_activity
            project_id,actor,checkpoint=_prepare_cli_context(lib,args)
            if checkpoint is not None:
                checkpoint.enforce_project_policy('contents')
                raw=lib.contents(args.work_id,offset=args.offset,limit=args.limit)
                resolved_wid=str((raw.get('work') or {}).get('id') or args.work_id)
                source_policy=checkpoint.resolve_source_policy(resolved_wid)
                result=checkpoint.apply_contents_bounds(raw,source_policy)
            else:
                result=lib.contents(args.work_id,offset=args.offset,limit=args.limit)
            if project_id is not None:
                assert actor is not None
                record_cli_project_activity(
                    lib,
                    project_id,
                    action='contents',
                    result=result,
                    actor=actor,
                    context={'work_id': args.work_id, 'offset': args.offset, 'limit': args.limit},
                    producer=CLI_PRODUCER,
                )
            return result
        case 'read-unit':
            from .agent_checkpoint import lookup_unit_work_id
            from .work_records import CLI_PRODUCER, record_cli_project_activity
            project_id,actor,checkpoint=_prepare_cli_context(lib,args)
            if checkpoint is not None:
                checkpoint.enforce_project_policy('read-unit')
                work_id=lookup_unit_work_id(lib,args.unit_id)
                source_policy=checkpoint.resolve_source_policy(work_id) if work_id is not None else None
                if source_policy is not None:
                    checkpoint.enforce_read_navigation('read-unit',source_policy,cursor=args.cursor,anchor=args.anchor)
                raw=lib.read_unit(args.unit_id,anchor=args.anchor,cursor=args.cursor,max_chars=args.max_chars)
                if source_policy is None:
                    resolved_wid=str((raw.get('unit') or {}).get('work_id') or (raw.get('work') or {}).get('id') or '')
                    source_policy=checkpoint.resolve_source_policy(resolved_wid)
                    checkpoint.enforce_read_navigation('read-unit',source_policy,cursor=args.cursor,anchor=args.anchor)
                max_override=args.max_chars if isinstance(args.max_chars,int) and args.max_chars>=1 else None
                result=checkpoint.apply_read_unit_bounds(raw,source_policy,max_chars_override=max_override)
            else:
                result=lib.read_unit(args.unit_id,anchor=args.anchor,cursor=args.cursor,max_chars=args.max_chars)
            if project_id is not None:
                assert actor is not None
                record_cli_project_activity(
                    lib,
                    project_id,
                    action='read-unit',
                    result=result,
                    actor=actor,
                    context={'unit_id': args.unit_id, 'anchor': args.anchor, 'cursor': args.cursor, 'max_chars': args.max_chars},
                    producer=CLI_PRODUCER,
                )
            return result
        case 'cite-unit':
            from .agent_checkpoint import lookup_unit_work_id
            from .work_records import CLI_PRODUCER, record_cli_project_activity
            project_id,actor,checkpoint=_prepare_cli_context(lib,args)
            locator_payload=_parse_cli_json(args.locator,'--locator') if args.locator else None
            if checkpoint is not None:
                checkpoint.enforce_project_policy('cite-unit')
                work_id=lookup_unit_work_id(lib,args.unit_id)
                raw=lib.cite_unit(args.unit_id,locator=locator_payload)
                resolved_wid=work_id or str((raw.get('source_identity') or {}).get('work_id') or '')
                source_policy=checkpoint.resolve_source_policy(resolved_wid)
                result=checkpoint.apply_cite_bounds(raw,source_policy)
                if project_id is not None:
                    assert actor is not None
                    record_cli_project_activity(
                        lib,
                        project_id,
                        action='cite-unit',
                        result=result,
                        actor=actor,
                        context={'target_id': args.unit_id},
                        producer=CLI_PRODUCER,
                    )
                return result
            if project_id is not None:
                if not isinstance(locator_payload,dict) or locator_payload.get('verified') is not True:
                    raise ValueError('Provide a verified --locator (with "verified": true and "evidence") to record a citation verification with --project, or use `library work-record verify-quotation`.')
                result=lib.cite_unit(args.unit_id,locator=locator_payload)
                recorded=lib.record_quotation_verification(project_id,unit_id=args.unit_id,locator=locator_payload,evidence=locator_payload.get('evidence','') if isinstance(locator_payload.get('evidence'),str) else '',producer=CLI_PRODUCER)
                if recorded.get('entry') is not None: result={**result,'work_record_entry':recorded['entry']}
                return result
            return lib.cite_unit(args.unit_id,locator=locator_payload)
        case 'create-selection':
            from .agent_checkpoint import lookup_unit_work_id
            from .ai_policy import read_strict_text
            from .work_records import CLI_PRODUCER
            project_id,actor,checkpoint=_prepare_cli_context(lib,args)
            if checkpoint is not None:
                checkpoint.enforce_project_policy('create-selection')
            if args.file is not None:
                raw_ranges_text=read_strict_text(args.file,'Selection ranges file',max_bytes=1_000_000)
                if raw_ranges_text is None:
                    raise ValueError('Selection ranges file must be an existing readable file.')
            else:
                raw_ranges_text=args.ranges or '[]'
            ranges_payload=_parse_cli_json(raw_ranges_text,'Selection ranges')
            if checkpoint is not None:
                work_id=lookup_unit_work_id(lib,args.unit_id)
                source_policy=checkpoint.resolve_source_policy(work_id) if work_id is not None else None
                if source_policy is not None:
                    checkpoint.enforce_selection_creation_bounds(source_policy,ranges_payload,unit_id=args.unit_id)
                raw=lib.create_selection(args.unit_id,ranges_payload,project_id=project_id,actor=actor,producer=CLI_PRODUCER)
                if source_policy is None:
                    source_policy=checkpoint.resolve_source_policy(str(raw.get('work_id') or ''))
                    checkpoint.enforce_selection_creation_bounds(source_policy,ranges_payload,unit_id=args.unit_id)
                return checkpoint.apply_selection_bounds(raw,source_policy)
            return lib.create_selection(args.unit_id,ranges_payload,project_id=project_id,producer=CLI_PRODUCER)
        case 'selection':
            from .agent_checkpoint import PolicyStateError, lookup_receipt_work_id, lookup_selection_work_id
            from .ai_policy import read_strict_text
            from .work_records import CLI_PRODUCER, record_cli_project_activity
            project_id,actor,checkpoint=_prepare_cli_context(lib,args)
            if args.target=='resolve':
                if args.file is not None and args.receipt is not None:
                    raise ValueError('Provide either a receipt argument or --file to `selection resolve`, not both.')
                if args.file is not None:
                    raw_receipt_text=read_strict_text(args.file,'Quotation receipt file',max_bytes=1_000_000)
                    if raw_receipt_text is None:
                        raise ValueError('Quotation receipt file must be an existing readable file.')
                    receipt_input=_parse_cli_json(raw_receipt_text,'Quotation receipt')
                    if not isinstance(receipt_input,dict):
                        raise ValueError('Quotation receipt JSON must be an object.')
                elif args.receipt is not None:
                    raw_receipt_str=args.receipt
                    if raw_receipt_str.strip().startswith('{'):
                        receipt_input=_parse_cli_json(raw_receipt_str,'Quotation receipt')
                        if not isinstance(receipt_input,dict):
                            raise ValueError('Quotation receipt JSON must be an object.')
                    else:
                        receipt_input=raw_receipt_str
                else:
                    raise ValueError('Provide a quotation receipt ID, selection ID, JSON receipt, or --file to resolve.')
                if checkpoint is not None:
                    checkpoint.enforce_project_policy('selection')
                    preliminary_wid=lookup_receipt_work_id(lib,receipt_input)
                    raw=lib.resolve_selection_receipt(receipt_input)
                    canonical_wid=str(raw.get('work_id') or '').strip()
                    if preliminary_wid and canonical_wid and preliminary_wid != canonical_wid:
                        raise PolicyStateError('Resolved quotation receipt work_id disagrees with saved selection lookup.')
                    resolved_wid=canonical_wid or (preliminary_wid or '')
                    if resolved_wid:
                        source_policy=checkpoint.resolve_source_policy(resolved_wid)
                        result=checkpoint.apply_selection_bounds(raw,source_policy)
                    else:
                        result=raw
                else:
                    result=lib.resolve_selection_receipt(receipt_input)
                if project_id is not None:
                    assert actor is not None
                    record_cli_project_activity(
                        lib,
                        project_id,
                        action='selection-resolve',
                        result=result,
                        actor=actor,
                        context={
                            'selection_id': result.get('id') or result.get('selection_id'),
                            'receipt_id': result.get('receipt_id'),
                        },
                        producer=CLI_PRODUCER,
                    )
                return result
            if args.receipt is not None:
                raise ValueError('Unknown selection action; use `library selection SELECTION_ID` or `library selection resolve RECEIPT`.')
            if args.file is not None:
                raise ValueError('--file is only valid with `library selection resolve`.')
            if checkpoint is not None:
                checkpoint.enforce_project_policy('selection')
                preliminary_wid=lookup_selection_work_id(lib,args.target)
                raw=lib.selection(args.target)
                canonical_wid=str(raw.get('work_id') or '').strip()
                if preliminary_wid and canonical_wid and preliminary_wid != canonical_wid:
                    raise PolicyStateError('Resolved selection work_id disagrees with saved selection lookup.')
                resolved_wid=canonical_wid or (preliminary_wid or '')
                source_policy=checkpoint.resolve_source_policy(resolved_wid)
                result=checkpoint.apply_selection_bounds(raw,source_policy)
            else:
                result=lib.selection(args.target)
            if project_id is not None:
                assert actor is not None
                record_cli_project_activity(
                    lib,
                    project_id,
                    action='selection',
                    result=result,
                    actor=actor,
                    context={'selection_id': args.target},
                    producer=CLI_PRODUCER,
                )
            return result
        case 'cite-selection':
            from .agent_checkpoint import lookup_selection_work_id
            from .work_records import CLI_PRODUCER, record_cli_project_activity
            project_id,actor,checkpoint=_prepare_cli_context(lib,args)
            locator_payload=_parse_cli_json(args.locator,'--locator') if args.locator else None
            if checkpoint is not None:
                checkpoint.enforce_project_policy('cite-selection')
                work_id=lookup_selection_work_id(lib,args.selection_id)
                raw=lib.cite_selection(args.selection_id,locator=locator_payload)
                resolved_wid=work_id or str((raw.get('source_identity') or {}).get('work_id') or '')
                source_policy=checkpoint.resolve_source_policy(resolved_wid)
                result=checkpoint.apply_cite_bounds(raw,source_policy)
                if project_id is not None:
                    assert actor is not None
                    record_cli_project_activity(
                        lib,
                        project_id,
                        action='cite-selection',
                        result=result,
                        actor=actor,
                        context={'target_id': args.selection_id},
                        producer=CLI_PRODUCER,
                    )
                return result
            if project_id is not None:
                if not isinstance(locator_payload,dict) or locator_payload.get('verified') is not True:
                    raise ValueError('Provide a verified --locator (with "verified": true and "evidence") to record a citation verification with --project, or use `library work-record verify-quotation`.')
                result=lib.cite_selection(args.selection_id,locator=locator_payload)
                recorded=lib.record_quotation_verification(project_id,selection_id=args.selection_id,locator=locator_payload,evidence=locator_payload.get('evidence','') if isinstance(locator_payload.get('evidence'),str) else '',producer=CLI_PRODUCER)
                if recorded.get('entry') is not None: result={**result,'work_record_entry':recorded['entry']}
                return result
            return lib.cite_selection(args.selection_id,locator=locator_payload)
        case 'cite':
            from .agent_checkpoint import lookup_passage_work_id
            from .work_records import CLI_PRODUCER, record_cli_project_activity
            project_id,actor,checkpoint=_prepare_cli_context(lib,args)
            locator_payload=_parse_cli_json(args.locator,'--locator') if args.locator else None
            if checkpoint is not None:
                checkpoint.enforce_project_policy('cite')
                work_id=lookup_passage_work_id(lib,args.passage_id)
                try:
                    raw=lib.cite(args.passage_id,locator=locator_payload,segment_id=args.segment,_include_warning_provenance=True)
                except TypeError as exc:
                    if '_include_warning_provenance' not in str(exc): raise
                    raw=lib.cite(args.passage_id,locator=locator_payload,segment_id=args.segment)
                resolved_wid=work_id or str((raw.get('source_identity') or {}).get('work_id') or '')
                source_policy=checkpoint.resolve_source_policy(resolved_wid)
                result=checkpoint.apply_cite_bounds(raw,source_policy,segment_requested=bool(args.segment),passage_id=args.passage_id)
                if project_id is not None:
                    assert actor is not None
                    record_cli_project_activity(
                        lib,
                        project_id,
                        action='cite',
                        result=result,
                        actor=actor,
                        context={'target_id': args.passage_id, 'segment_id': args.segment},
                        producer=CLI_PRODUCER,
                    )
                return result
            if project_id is not None:
                if not isinstance(locator_payload,dict) or locator_payload.get('verified') is not True:
                    raise ValueError('Provide a verified --locator (with "verified": true and "evidence") to record a citation verification with --project, or use `library work-record verify-quotation`.')
                result=lib.cite(args.passage_id,locator=locator_payload,segment_id=args.segment)
                recorded=lib.record_quotation_verification(project_id,passage_id=args.passage_id,segment_id=args.segment,locator=locator_payload,evidence=locator_payload.get('evidence','') if isinstance(locator_payload.get('evidence'),str) else '',producer=CLI_PRODUCER)
                if recorded.get('entry') is not None: result={**result,'work_record_entry':recorded['entry']}
                return result
            return lib.cite(args.passage_id,locator=locator_payload,segment_id=args.segment)
        case 'books':
            agent_actor=_resolve_cli_agent_actor(args)
            if agent_actor is not None:
                _, _, checkpoint=_prepare_cli_context(lib,args)
                assert checkpoint is not None
                checkpoint.enforce_project_policy('books')
                return [checkpoint.apply_book_structure_bounds(b) for b in lib.books(args.query,limit=args.limit,offset=args.offset)]
            return lib.books(args.query,limit=args.limit,offset=args.offset)
        case 'browse':
            agent_actor=_resolve_cli_agent_actor(args)
            if agent_actor is not None:
                _, _, checkpoint=_prepare_cli_context(lib,args)
                assert checkpoint is not None
                checkpoint.enforce_project_policy('browse')
                out=dict(browse(lib,args))
                out['books']=[checkpoint.apply_book_structure_bounds(b) for b in out.get('books',[])]
                return out
            return browse(lib,args)
        case 'book':
            agent_actor=_resolve_cli_agent_actor(args)
            if agent_actor is not None:
                _, _, checkpoint=_prepare_cli_context(lib,args)
                assert checkpoint is not None
                checkpoint.enforce_project_policy('book')
                return checkpoint.apply_book_structure_bounds(lib.book(args.id,args.section_offset,args.section_limit))
            return lib.book(args.id,args.section_offset,args.section_limit)
        case 'focus':
            if args.action=='list': return lib.focuses()
            if args.action=='show': return next((f for f in lib.focuses() if f['id']==args.id),None)
            from .agent_checkpoint import assert_author_only_cli
            assert_author_only_cli('focus set',action_label='modifying saved research focuses')
            if not args.id: raise ValueError('Provide a focus ID.')
            data=json.loads(args.file.read_text() if args.file else args.value or '{}')
            return lib.save_focus(args.id,data)
        case 'annotate':
            from .agent_checkpoint import assert_author_only_cli
            from .work_records import CLI_PRODUCER
            project_id,actor,checkpoint=_prepare_cli_context(lib,args)
            if checkpoint is not None:
                if args.origin!='codex':
                    assert_author_only_cli(
                        f'annotate --origin {args.origin}',
                        action_label='recording non-agent metadata annotations',
                        agent_name=checkpoint.actor.name,
                    )
                if args.status!='provisional':
                    assert_author_only_cli(
                        f'annotate --status {args.status}',
                        action_label='marking metadata annotations as author-confirmed or disputed',
                        agent_name=checkpoint.actor.name,
                    )
                checkpoint.enforce_project_policy('annotate')
            return lib.annotate(
                args.target,
                {'field':args.field,'value':_parse_cli_json(args.value,'--value'),'evidence':args.evidence,'origin':args.origin,'status':args.status},
                project_id=project_id,
                actor=actor if checkpoint is not None else None,
                producer=CLI_PRODUCER,
            )
        case 'usage':
            migration_flags = [
                flag for flag, active in [
                    ('--plan', args.plan is not None),
                    ('--rules', args.rules is not None),
                    ('--out', args.out is not None),
                    ('--include-unassigned', bool(args.include_unassigned)),
                    ('--confirm', bool(args.confirm)),
                    ('--confirmed-by', args.confirmed_by is not None),
                    ('--note', args.note is not None),
                    ('--backup', args.backup_id is not None),
                    ('--force', bool(args.force)),
                ] if active
            ]
            def _forbid(allowed, *, allow_path=False, allow_event=False, allow_project=False, allow_limit=False):
                bad = [flag for flag in migration_flags if flag not in allowed]
                if not allow_path and args.path is not None:
                    bad.append('positional PATH')
                if not allow_event and args.event is not None:
                    bad.append('--event')
                if not allow_project and args.project_id is not None:
                    bad.append('--project')
                if not allow_limit and args.limit is not None:
                    bad.append('--limit')
                if bad:
                    raise ValueError(f"Unsupported option(s) for `usage {args.action}`: {', '.join(bad)}.")
            if args.action=='record':
                _forbid(set(), allow_event=True, allow_project=True)
                from .agent_checkpoint import resolve_usage_work_id
                from .work_records import CLI_PRODUCER
                event=_parse_cli_json(args.event or '{}','Usage --event')
                if not isinstance(event,dict): raise ValueError('Usage --event must be a JSON object.')
                project_id,actor,checkpoint=_prepare_cli_context(
                    lib,
                    args,
                    event_project_id=event.get('project_id'),
                    has_event_project_id='project_id' in event,
                )
                if checkpoint is not None:
                    checkpoint.enforce_project_policy('usage_record')
                    pre_wid=resolve_usage_work_id(lib,event)
                    if pre_wid is not None:
                        checkpoint.resolve_source_policy(pre_wid)
                if project_id is not None:
                    event['project_id']=project_id
                if event.get('target_scope') in ('unit','selection'):
                    raw_result=lib.record_target_usage(event['target_scope'],event.get('target_id',''),event,actor=actor,producer=CLI_PRODUCER)
                else:
                    raw_result=lib.record_usage(event,actor=actor,producer=CLI_PRODUCER)
                if checkpoint is not None:
                    resolved_wid=resolve_usage_work_id(lib,raw_result)
                    return checkpoint.apply_usage_record_bounds(raw_result,work_id=resolved_wid)
                return raw_result
            if args.action=='import':
                from .agent_checkpoint import assert_author_only_cli
                agent_actor=_resolve_cli_agent_actor(args)
                assert_author_only_cli(
                    'usage import',
                    action_label='importing bulk research-use events',
                    agent_name=agent_actor.name if agent_actor is not None else None,
                )
                _forbid(set(), allow_path=True)
                from .usage_import import import_usage
                return import_usage(lib,args.path)
            if args.action in ('migrate-propose','migrate-validate','migrate-apply','migrate-rollback','migrate-status'):
                from .agent_checkpoint import assert_author_only_cli
                agent_actor=_resolve_cli_agent_actor(args)
                migrate_action_labels={
                    'migrate-propose': 'proposing and writing research-use migration plans',
                    'migrate-validate': 'inspecting cross-project research-use migration plans',
                    'migrate-apply': 'applying research-use label migrations and modifying projects or usage history',
                    'migrate-rollback': 'rolling back research-use label migrations and restoring library state',
                    'migrate-status': 'inspecting cross-project research-use migration status and history',
                }
                assert_author_only_cli(
                    f'usage {args.action}',
                    action_label=migrate_action_labels[args.action],
                    agent_name=agent_actor.name if agent_actor is not None else None,
                )
            if args.action=='migrate-propose':
                _forbid({'--rules', '--out', '--include-unassigned'})
                return lib.propose_usage_migration(rules_path=args.rules, out=args.out, include_unassigned=args.include_unassigned)
            if args.action=='migrate-validate':
                _forbid({'--plan'})
                if not args.plan: raise ValueError('Provide --plan with the migration plan ID or .json path inside .library/usage-migrations.')
                return lib.validate_usage_migration(args.plan)
            if args.action=='migrate-apply':
                _forbid({'--plan', '--confirm', '--confirmed-by', '--note'})
                if not args.plan: raise ValueError('Provide --plan with the reviewed migration plan ID or .json path.')
                return lib.apply_usage_migration(args.plan, confirm=args.confirm, confirmed_by=args.confirmed_by or '', confirmation_note=args.note or '')
            if args.action=='migrate-rollback':
                _forbid({'--backup', '--force'})
                return lib.rollback_usage_migration(args.backup_id, force=args.force)
            if args.action=='migrate-status':
                _forbid(set())
                return lib.usage_migration_status()
            _forbid(set(), allow_project=True, allow_limit=True)
            resolved_limit = 50 if args.limit is None else args.limit
            agent_actor=_resolve_cli_agent_actor(args)
            if agent_actor is not None:
                project_id, _, checkpoint=_prepare_cli_context(lib,args)
                assert checkpoint is not None
                checkpoint.enforce_project_policy('usage_list')
                return checkpoint.apply_usage_list_bounds(lib.usage(resolved_limit,project_id=project_id))
            return lib.usage(resolved_limit,project_id=args.project_id)
        case 'taxonomy':
            from .taxonomy import list_taxonomy,save_term
            if args.action=='list': return list_taxonomy(lib,query=args.query,offset=args.offset)
            from .agent_checkpoint import assert_author_only_cli
            assert_author_only_cli('taxonomy set',action_label='modifying library taxonomy settings')
            if not args.id: raise ValueError('Provide a term ID.')
            return save_term(lib,args.id,json.loads(args.file.read_text() if args.file else args.value or '{}'))
        case 'serve':
            import uvicorn
            from .web import create_app
            host,port,base_url=server_address(lib,args.port)
            lib._local_base_url=base_url
            uvicorn.run(create_app(lib,enable_intake_worker=True),host=host,port=port)
        case 'app':
            from .desktop import run_app
            run_app(lib,args.port)


def main():
    from . import work_record_cli
    from .agent_checkpoint import PolicyRefusalError, PolicyStateError
    from .ai_policy import PolicyConfigurationError
    from .assistant.budget import AssistantBudgetConflictError, AssistantBudgetExceededError
    from .assistant.keychain import KeychainError
    from .assistant.provider import AssistantBudgetRequiredError
    from .disk_guard import InsufficientDiskSpace
    from .work_record import WorkRecordIntegrityError
    args=parser().parse_args()
    as_json=bool(getattr(args,'json',False))
    try: result=run(args)
    except PolicyRefusalError as exc:
        if as_json:
            print(json.dumps(exc.to_error_payload(),ensure_ascii=False),file=sys.stderr)
        else:
            print('Policy refused: '+str(exc)+'\n'+exc.refusal['override_instructions'],file=sys.stderr)
        return 1
    except (PolicyStateError,PolicyConfigurationError) as exc:
        payload=exc.to_error_payload() if isinstance(exc,PolicyStateError) else {'error':str(exc),'code':'policy_state_error'}
        print(json.dumps(payload,ensure_ascii=False) if as_json else 'Error: '+str(exc),file=sys.stderr); return 1
    except InsufficientDiskSpace as exc:
        print(json.dumps({'error':str(exc),'code':'insufficient_disk_space','disk':exc.details},ensure_ascii=False) if as_json else 'Error: '+str(exc),file=sys.stderr); return 1
    except AssistantBudgetExceededError as exc:
        print(json.dumps(exc.to_error_payload(),ensure_ascii=False) if as_json else 'Error: '+str(exc),file=sys.stderr); return 1
    except AssistantBudgetConflictError as exc:
        print(json.dumps(exc.to_error_payload(),ensure_ascii=False) if as_json else 'Error: '+str(exc),file=sys.stderr); return 1
    except AssistantBudgetRequiredError as exc:
        print(json.dumps({'error':str(exc),'code':exc.code},ensure_ascii=False) if as_json else 'Error: '+str(exc),file=sys.stderr); return 1
    except KeychainError as exc:
        print(json.dumps({'error':str(exc),'code':'keychain_error'},ensure_ascii=False) if as_json else 'Error: '+str(exc),file=sys.stderr); return 1
    except (ValueError,OSError,LookupError,WorkRecordIntegrityError) as exc:
        print(json.dumps({'error':str(exc)},ensure_ascii=False) if as_json else 'Error: '+str(exc),file=sys.stderr); return 1
    if result is None: return 0
    wr_action = (
        work_record_cli.canonical_work_record_action(args.action)
        if args.command == 'work-record'
        else ''
    )
    if as_json:
        print(json.dumps(result,ensure_ascii=False,indent=2))
    elif args.command=='assistant' and args.action=='meter' and isinstance(result,dict) and 'summary_text' in result:
        print(result['summary_text'])
        if result.get('paused_reason'):
            print(result['paused_reason'])
    elif args.command=='quotation-check' and args.qc_action=='check':
        from .quotation_check_cli import format_report_text
        print(format_report_text(result))
    elif args.command=='scripture' and args.scripture_action=='passage':
        from .scripture_cli import format_passage_text
        print(format_passage_text(result))
    elif args.command=='work-record' and wr_action=='pre-submission-check':
        from .work_record import format_pre_submission_text
        print(format_pre_submission_text(result))
    elif args.command=='work-record' and wr_action=='export' and 'content' in result:
        sys.stdout.write(result['content'])
    elif args.command=='zotero':
        if args.action=='status':
            print(result['message'])
        elif args.action=='send':
            stream=sys.stdout if result.get('sent') else sys.stderr
            print(result['message'],file=stream)
            for warning in result.get('export',{}).get('warnings',[]):print('Review: '+str(warning),file=sys.stderr)
            return 0 if result.get('sent') else 1
        else:
            if result.get('output_path'):
                state='verified' if result.get('ready') else f"needs review ({result.get('verification_state','unverified')})"
                print(f"Wrote {len(result['items'])} CSL-JSON item(s) ({state}) to {result['output_path']}")
            else:
                print(json.dumps(result['items'],ensure_ascii=False,indent=2))
            for warning in result.get('warnings',[]):print('Review: '+str(warning),file=sys.stderr)
    elif args.command=='work-record' and wr_action=='fingerprint':
        print(result['fingerprint'])
        print(f"Spoken summary: {result['spoken_summary']}")
    elif args.command=='work-record' and wr_action=='verify' and getattr(args,'against',None) is not None:
        print(result['message'])
        if result.get('spoken_summary'):
            print(f"Spoken summary: {result['spoken_summary']}")
    elif args.command=='work-record' and wr_action=='seal-submission':
        print(result['message'])
        sub=result.get('submission') or {}
        if sub.get('has_submitted_file'):
            print(f"Submitted file: {sub.get('raw_filename')} ({sub.get('byte_size', 0):,} bytes)")
        else:
            print('Submission mode: Submitted without an attached file (no_file_attached)')
        print(f"Post-seal Record stamp (work record reference): {result['fingerprint']}")
        print(f"Spoken summary: {result['spoken_summary']}")
    elif args.command=='work-record' and wr_action=='export-bundle':
        targets=[]
        if result.get('output_zip'):
            targets.append(f"zip {result['output_zip']} ({result.get('zip_bytes_written', 0):,} bytes)")
        if result.get('output_dir'):
            targets.append(f"directory {result['output_dir']} ({result.get('dir_bytes_written', 0):,} bytes)")
        print(f"Exported Record packet ({result.get('file_count', 0)} files) to {', '.join(targets)}")
        if result.get('active_redaction_count'):
            print(f"Visible redactions applied: {result['active_redaction_count']} (redacted content withheld)")
    elif args.command=='work-record' and wr_action=='sample-packet':
        targets=[]
        if result.get('output_dir'):
            targets.append(f"directory {result['output_dir']} ({result.get('dir_bytes_written', 0):,} bytes)")
        if result.get('output_zip'):
            targets.append(f"zip {result['output_zip']} ({result.get('zip_bytes_written', 0):,} bytes)")
        if result.get('tampered_dir'):
            targets.append(f"tampered copy {result['tampered_dir']} ({result.get('tampered_bytes_written', 0):,} bytes)")
        print(f"Generated 100% synthetic sample Record packet ({result.get('file_count', 0)} files) to {', '.join(targets)}")
        print(f"Visible redactions applied: {result.get('active_redaction_count', 0)} ({result.get('redacted_entry_count', 0)} entry, {result.get('redacted_attachment_count', 0)} attachment)")
        print(f"Withheld Local-only quotations during Studio proofreading: {result.get('withheld_quotation_count', 0)}")
        print(f"Earlier milestone Record stamp: {result['early_stamp']}")
        print(f"Paper AI disclosure line: {result['disclosure_reference_line']}")
        print(f"Post-seal Record stamp: {result['post_seal_stamp']}")
    elif args.command=='work-record' and wr_action=='verify-bundle':
        from .work_record import format_bundle_verification_text
        print(format_bundle_verification_text(result))
    elif args.command=='cite':
        keys={'note':'full_note','short':'short_note','bibliography':'bibliography'}
        if args.format in keys:print(result[keys[args.format]])
        elif args.format=='markdown':print(json.dumps(result.get('markdown',{}),ensure_ascii=False,indent=2))
        else:
            for label,key in [('Full note','full_note'),('Shortened note','short_note'),('Bibliography','bibliography')]:print(label+'\n'+result[key]+'\n')
            loc=result.get('locator') if isinstance(result.get('locator'),dict) else {}
            if loc:
                origin_label=loc.get('origin_label') or loc.get('origin') or ''
                rung=loc.get('rung') or ''
                display=loc.get('display') or loc.get('value') or 'none'
                print(f"Locator ({rung}: {origin_label}): {display}")
                if loc.get('origin')=='page_witness' and isinstance(loc.get('witness'),dict):
                    w=loc['witness']
                    print(f"Page witness: {w.get('witness_identity','')} (checked by {w.get('checked_by','')} on {w.get('checked_at','')}; {w.get('edition_evidence','')})")
        for warning in result.get('warnings',[]):print('Review: '+str(warning),file=sys.stderr)
    elif args.command=='search':
        if result['holdings_gap']: print(result['holdings_gap']+'\n')
        for label,key in [('Direct results','direct'),('Possible connections','connections')]:
            print(label)
            for i,h in enumerate(result[key],1):
                print(f"{i}. {h['title']}\n   {h['attribution']} · {h['heading']}\n   {h['text'][:500]}\n   {h['reason']}\n   {h['id']}")
                if h.get('semantic_engine'):
                    rank_note=f" (#{h['semantic_rank']})" if h.get('semantic_rank') else ''
                    print(f"   Semantic engine: {h['semantic_engine']}{rank_note}")
                if h.get('bookshare_reader_url'):
                    print(f"   Bookshare Reader: {h['bookshare_reader_url']}")
                if h.get('context'):
                    for part in ('before','passage','after'):
                        if h['context'][part]: print(f"   [{part}]\n   "+h['context'][part].replace('\n','\n   '))
                if h.get('citation'): print('   Citation (draft): '+h['citation'].get('full_note',''))
                print()
        hyb=result.get('hybrid')
        if isinstance(hyb,dict) and hyb.get('enabled'):
            fus=hyb.get('fusion') if isinstance(hyb.get('fusion'),dict) else {}
            rrk=hyb.get('rerank') if isinstance(hyb.get('rerank'),dict) else {}
            fusion_label='Exact-only rank fusion' if hyb.get('hybrid_fusion') is False else 'Hybrid rank fusion'
            summary=f"{fusion_label} (RRF k={fus.get('rrf_k')}, {fus.get('latency_ms')} ms)"
            if rrk.get('enabled'):
                summary+=f"; local reranker {rrk.get('backend')} ({rrk.get('latency_ms')} ms)"
            print(summary)
        print('\n'.join(result['warnings']))
    else: print(json.dumps(result,ensure_ascii=False,indent=2))
    if args.command=='work-record' and wr_action in ('verify', 'verify-bundle') and not result.get('valid',False):
        return 1
    if args.command=='zotero' and args.action=='send' and not result.get('sent'):
        return 1
    if args.command=='assistant' and args.action=='test':
        test_res=result.get('test_result') if isinstance(result,dict) else None
        if not isinstance(test_res,dict) or not test_res.get('ok',False):
            return 1
    return 0

if __name__=='__main__': raise SystemExit(main())

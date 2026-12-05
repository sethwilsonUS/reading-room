"""CLI commands for the Agent CLI checkpoint (`library agent context|policy`)."""
from __future__ import annotations

import argparse
import os
from typing import Any

from .agent_checkpoint import assert_author_only_cli, build_agent_context


def add_parsers(subparsers):
    agent = subparsers.add_parser(
        'agent',
        help='Inspect read-only active-project agent context or configure local-only excerpt bounds',
    )
    agent_sub = agent.add_subparsers(dest='agent_action', required=True)

    ctx = agent_sub.add_parser(
        'context',
        help='Read-only active project metadata, Course/Project AI policy, and work-record status',
    )
    ctx.add_argument(
        '--project',
        dest='project_id',
        default=None,
        help='Active Project ID (overrides LIBRARY_PROJECT)',
    )
    ctx.add_argument(
        '--agent-name',
        default=None,
        help='Agent identity name (overrides LIBRARY_AGENT_NAME)',
    )
    ctx.add_argument('--json', action='store_true', default=argparse.SUPPRESS)

    policy = agent_sub.add_parser(
        'policy',
        help='Inspect or configure local-only excerpt bounds enforced in Agent CLI mode',
    )
    policy.add_argument(
        'policy_action',
        nargs='?',
        choices=['status', 'configure'],
        default='status',
    )
    policy.add_argument(
        '--local-only-max-excerpt-chars',
        type=int,
        default=None,
        help='Maximum excerpt characters returned per agent call for local-only sources (100-4000, default 600)',
    )
    policy.add_argument(
        '--local-only-max-blocks',
        type=int,
        default=None,
        help='Maximum source blocks returned per agent reading call for local-only sources (1-10, default 3)',
    )
    policy.add_argument('--json', action='store_true', default=argparse.SUPPRESS)

    return subparsers


def _resolve_context_project_id(args) -> str:
    cli_project = getattr(args, 'project_id', None)
    if cli_project is not None:
        if not isinstance(cli_project, str) or not cli_project.strip():
            raise ValueError('Provide a valid project ID for --project.')
        return cli_project
    env_project = os.environ.get('LIBRARY_PROJECT')
    if env_project is None or env_project == '':
        raise ValueError('Provide --project or set LIBRARY_PROJECT to inspect active project agent context.')
    if not env_project.strip():
        raise ValueError('LIBRARY_PROJECT must be a valid project ID.')
    return env_project


def _resolve_context_agent_name(args) -> str | None:
    cli_agent = getattr(args, 'agent_name', None)
    if cli_agent is not None:
        return cli_agent
    env_agent = os.environ.get('LIBRARY_AGENT_NAME')
    if env_agent is not None and env_agent != '':
        return env_agent
    return None


def run(lib, args) -> dict[str, Any]:
    if args.agent_action == 'context':
        project_id = _resolve_context_project_id(args)
        agent_name = _resolve_context_agent_name(args)
        return build_agent_context(lib, project_id=project_id, agent_name=agent_name)
    if args.agent_action == 'policy':
        if args.policy_action == 'status':
            if args.local_only_max_excerpt_chars is not None or args.local_only_max_blocks is not None:
                raise ValueError('Use `library agent policy configure` to change local-only excerpt bounds.')
            return lib.agent_policy_settings()
        if args.policy_action == 'configure':
            assert_author_only_cli('agent policy configure', action_label='configuring local-only excerpt bounds')
            return lib.configure_agent_policy(
                local_only_max_excerpt_chars=args.local_only_max_excerpt_chars,
                local_only_max_blocks=args.local_only_max_blocks,
            )
        raise ValueError('Unknown agent policy action.')
    raise ValueError('Unknown agent command.')

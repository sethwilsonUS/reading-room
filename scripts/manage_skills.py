"""Install or remove only Reading Room's managed sibling skill symlinks."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

NAMES = ('bookshare-find', 'bookshare-download', 'library-search')
COMPANION_SCRIPTS = {
    'bookshare-download': ('scripts/inspect_book.py',),
    'library-search': ('scripts/library',),
}
CHECKOUT = Path(__file__).resolve().parents[1]


def inspect_bundle(checkout, destination, *, legacy_roots=(), require_companions=True):
    records = []
    for name in NAMES:
        source = checkout / 'skills' / name
        target = destination / name
        skill_ok = not source.is_symlink() and (source / 'SKILL.md').is_file()
        if require_companions and not skill_ok:
            raise ValueError(f'The source skill {name} is incomplete. Restore the checkout before installing.')
        companions = list(COMPANION_SCRIPTS.get(name, ()))
        companion_issues = []
        if not skill_ok:
            companion_issues.append('missing SKILL.md')
        for rel in companions:
            companion = source / rel
            if companion.is_symlink() or not companion.is_file():
                msg = f'The source skill {name} is missing companion script {rel}. Restore the checkout before installing.'
                if require_companions:
                    raise ValueError(msg)
                companion_issues.append(f'missing {rel}')
            elif rel == 'scripts/library' and not os.access(companion, os.X_OK):
                msg = f'The source skill {name} companion script {rel} must be executable. Restore the checkout before installing.'
                if require_companions:
                    raise ValueError(msg)
                companion_issues.append(f'non-executable {rel}')
        if target.is_symlink() and target.resolve() == source.resolve():
            state = 'managed'
        elif target.exists() or target.is_symlink():
            state = 'conflict'
        else:
            state = 'absent'
        duplicates = [str(root / name) for root in legacy_roots
                      if root != destination and ((root / name).exists() or (root / name).is_symlink())
                      and (root / name).resolve() != source.resolve()]
        record = {
            'name': name,
            'source': str(source.resolve()),
            'destination': str(target),
            'state': state,
            'other_installed_copies': duplicates,
            'companion_scripts': companions,
        }
        if companion_issues:
            record['companion_issues'] = companion_issues
        records.append(record)
    return records


def manage(action, *, checkout=CHECKOUT, destination=None, home=None, project=False):
    home = Path(home or Path.home())
    default = home / '.agents' / 'skills'
    checkout = Path(checkout).resolve()
    if project:
        if destination is not None:
            raise ValueError('Choose project discovery or an explicit destination, not both.')
        destination = checkout / '.agents' / 'skills'
        for folder in (destination.parent, destination):
            if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
                raise ValueError('Project skill discovery needs ordinary .agents/skills directories inside the checkout. Existing paths were left untouched.')
    destination = Path(destination or default).expanduser().absolute()
    legacy = [Path(os.environ.get('CODEX_HOME', str(home / '.codex'))) / 'skills'] if destination == default else []
    records = inspect_bundle(
        checkout,
        destination,
        legacy_roots=legacy,
        require_companions=action in {'check', 'install'},
    )
    if action == 'status':
        return {'destination': str(destination), 'skills': records}
    if action in {'check', 'install'}:
        if any(item['state'] == 'conflict' or item['other_installed_copies'] for item in records):
            conflicts = ', '.join(item['name'] for item in records if item['state'] == 'conflict' or item['other_installed_copies'])
            raise ValueError(f'Existing skill copies conflict: {conflicts}. Nothing was changed. Use status to inspect them; preserve customized skills and resolve duplicates explicitly.')
        if action == 'check':
            return {'ready': True, 'destination': str(destination)}
        destination.mkdir(parents=True, exist_ok=True)
        created = []
        try:
            for item in records:
                if item['state'] == 'absent':
                    target = Path(item['destination'])
                    source = os.path.relpath(item['source'], destination) if project else item['source']
                    target.symlink_to(source, target_is_directory=True)
                    created.append(target)
        except OSError:
            for target in created:
                # Roll back only links just created by this invocation.
                if target.is_symlink() and target.resolve() == (checkout / 'skills' / target.name).resolve():
                    target.unlink()
            raise
        return {'installed': True, 'created': len(created), 'destination': str(destination),
                'message': 'Skills follow this checkout. Restart your agent host (Antigravity, Codex, or another .agents/skills host) if discovery does not refresh. Updating this checkout updates the linked skills.'}
    if action == 'uninstall':
        removed = []
        for item in records:
            if item['state'] == 'managed':
                Path(item['destination']).unlink()
                removed.append(item['name'])
        return {'removed': removed, 'preserved': [item['name'] for item in records if item['state'] == 'conflict'],
                'message': 'Only matching managed symlinks were removed. Books, settings, source checkout, and unrelated skills were retained.'}
    raise ValueError('Choose check, install, status, or uninstall.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['check', 'install', 'status', 'uninstall'])
    location = parser.add_mutually_exclusive_group()
    location.add_argument('--destination', type=Path)
    location.add_argument('--project', action='store_true', help='Manage checkout-local .agents/skills discovery links for Antigravity, Codex, and compatible hosts instead of user-wide links')
    args = parser.parse_args()
    try:
        print(json.dumps(manage(args.action, destination=args.destination, project=args.project), indent=2))
        return 0
    except (OSError, ValueError) as exc:
        print(json.dumps({'error': str(exc)}), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

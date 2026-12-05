"""Install the bundled LignD Assurance skill into a coding assistant's skill directory."""
from __future__ import annotations

import argparse
from pathlib import Path
from tempfile import NamedTemporaryFile

NAME = 'lignd-assurance'
SOURCE = Path(__file__).resolve().parent / '.agents' / 'skills' / NAME
FILES = (Path('SKILL.md'), Path('scripts/lignd_assurance.py'))
ASSISTANTS = {
    'claude-code': '.claude/skills',
    'codex': '.agents/skills',
    'copilot': '.github/skills',
    'cursor': '.agents/skills',
    'devin': '.devin/skills',
    'gemini-cli': '.gemini/skills',
    'grok-build': '.grok/skills',
    'opencode': '.opencode/skills',
    'windsurf': '.windsurf/skills',
}


def plan_install(skills_dir, payload, replace):
    """Check all bundled paths before editing an existing installation."""
    destination = skills_dir / NAME
    if destination.is_symlink() or (destination / 'scripts').is_symlink():
        raise ValueError(f'Skill directories must be regular directories: {destination}')
    changes = []
    for relative, content in payload.items():
        path = destination / relative
        if not path.resolve().is_relative_to(skills_dir.resolve()) or path.is_symlink():
            raise ValueError(f'Skill file must be inside the selected skills directory: {path}')
        if path.exists():
            if path.read_bytes() == content:
                continue
            if not replace:
                raise ValueError(f'{path} differs from the bundle. Use --replace to update the bundled files.')
        changes.append((path, content))
    return changes


def write_file(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(content)
        temporary.replace(path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, default=Path.cwd(), help='Project directory (default: current directory)')
    target = parser.add_mutually_exclusive_group()
    target.add_argument('--assistant', choices=ASSISTANTS, action='append',
                        help='Assistant to install into (repeatable, defaults to claude-code)')
    target.add_argument('--skills-dir', type=Path, help='Custom skills directory, relative to the project or absolute')
    parser.add_argument('--replace', action='store_true', help='Update existing bundled files')
    args = parser.parse_args(argv)
    project = args.project.expanduser().resolve()
    if not project.is_dir():
        parser.error('The project directory must already exist.')
    if args.skills_dir:
        directories = [project / args.skills_dir.expanduser()]
    else:
        directories = list(dict.fromkeys(project / ASSISTANTS[host] for host in (args.assistant or ['claude-code'])))
        if any(not directory.resolve().is_relative_to(project) for directory in directories):
            parser.error('An assistant skills directory resolves outside the selected project. Select it explicitly with --skills-dir.')
    try:
        payload = {relative: (SOURCE / relative).read_bytes() for relative in FILES}
        plans = [(directory, plan_install(directory, payload, args.replace)) for directory in directories]
        for directory, changes in plans:
            for path, content in changes:
                write_file(path, content)
            print(f"{'Installed' if changes else 'Already current'}: {directory / NAME}")
    except (OSError, ValueError, RuntimeError) as e:
        parser.exit(1, f'{e}\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

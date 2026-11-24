"""Check local Markdown links, Python snippets, and maintained skill references."""
from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path
from urllib.parse import unquote, urlsplit

PROJECT = Path(__file__).resolve().parents[1]
LINK = re.compile(r'(?<!!)\[[^\]]+\]\(([^)]+)\)')
FENCE = re.compile(r'^```python\s*\n(.*?)^```', re.M | re.S)
REPOSITORY_PATH = re.compile(r'`((?:docs|src/metatables|scripts)/[^`\n]+)`')
INSTALLED_EXAMPLE = re.compile(r'`(metatables/examples/[^`\n]+)`')
# Client skills are copied into other repositories, where this checkout's paths do not
# exist (the SDK scaffold rule): they cite the documentation site and installed examples.
CLIENT_SKILLS = 'src/metatables/_client_skills'


def _documentation_site(project: Path) -> str | None:
    try:
        urls = tomllib.loads((project / 'pyproject.toml').read_text())['project']['urls']
    except (OSError, KeyError, ValueError):
        return None
    return urls.get('Documentation', '').rstrip('/') or None


def check(project: Path = PROJECT) -> list[str]:
    files = [project / 'README.md']
    files += list((project / 'src/metatables/examples').rglob('*.md'))
    files += list((project / 'docs').rglob('*.md'))
    files += list((project / '.agents/skills').rglob('SKILL.md'))
    files += list((project / CLIENT_SKILLS).rglob('SKILL.md'))
    site = _documentation_site(project)
    # The Analyst's own skills; the vendored pg-aiguide skills beside them are upstream text.
    files += [project / '.tau/skills' / name / 'SKILL.md' for name in ('discover-tables', 'analyze-with-sql')]
    errors = []
    for path in files:
        if not path.is_file(): continue
        source = path.read_text()
        name = path.relative_to(project)
        for link in LINK.findall(source):
            url = urlsplit(link.strip('<>'))
            if url.scheme or url.netloc: continue
            target = (path.parent / unquote(url.path)).resolve() if url.path else path
            if not target.exists():
                errors.append(f'{name}: missing link {link}')
            elif url.fragment and target.suffix == '.md':
                headings = re.findall(r'^#{1,6}\s+(.+)$', target.read_text(), re.M)
                slugs = {re.sub(r'[^\w\- ]', '', h.lower()).replace(' ', '-') for h in headings}
                if unquote(url.fragment) not in slugs:
                    errors.append(f'{name}: missing heading {link}')
        for number, snippet in enumerate(FENCE.findall(source), 1):
            try: ast.parse(snippet)
            except SyntaxError as exc: errors.append(f'{name}: Python block {number}: {exc.msg}')
        if path.is_relative_to(project / CLIENT_SKILLS):
            for reference in REPOSITORY_PATH.findall(source):
                errors.append(f'{name}: client skill cites repository path {reference}')
            for reference in INSTALLED_EXAMPLE.findall(source):
                if not (project / 'src' / reference).is_file(): errors.append(f'{name}: missing installed example {reference}')
            if site:
                for page in re.findall(re.escape(site) + r'/([^)\s>#]*)', source):
                    page = page.strip('/')
                    candidates = [project / 'docs' / f'{page}.md', project / 'docs' / page / 'index.md']
                    if not any(candidate.is_file() for candidate in candidates):
                        errors.append(f'{name}: documentation link has no page /{page}')
        # `ms-tau skills sync` writes ms_tau_sdk; its paths name the SDK's own docs.
        elif path.name == 'SKILL.md' and not path.is_relative_to(project / '.agents/skills/ms_tau_sdk'):
            for reference in re.findall(r'`((?:docs|src/metatables/examples|scripts)/[^`\n]+)`', source):
                if not (project / reference).is_file(): errors.append(f'{name}: missing skill reference {reference}')
    return errors


if __name__ == '__main__':
    errors = check()
    print('\n'.join(errors) if errors else 'Documentation links and Python snippets passed.')
    raise SystemExit(bool(errors))

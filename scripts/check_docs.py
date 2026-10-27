"""Check local Markdown links, Python snippets, and maintained skill references."""
from __future__ import annotations

import ast
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

PROJECT = Path(__file__).resolve().parents[1]
LINK = re.compile(r'(?<!!)\[[^\]]+\]\(([^)]+)\)')
FENCE = re.compile(r'^```python\s*\n(.*?)^```', re.M | re.S)


def check(project: Path = PROJECT) -> list[str]:
    files = [project / 'README.md']
    files += list((project / 'src/metatables/examples').rglob('*.md'))
    files += list((project / 'docs').rglob('*.md'))
    files += list((project / '.agents/skills').rglob('SKILL.md'))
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
        # `ms-tau skills sync` writes ms_tau_sdk; its paths name the SDK's own docs.
        if path.name == 'SKILL.md' and not path.is_relative_to(project / '.agents/skills/ms_tau_sdk'):
            for reference in re.findall(r'`((?:docs|src/metatables/examples|scripts)/[^`\n]+)`', source):
                if not (project / reference).is_file(): errors.append(f'{name}: missing skill reference {reference}')
    return errors


if __name__ == '__main__':
    errors = check()
    print('\n'.join(errors) if errors else 'Documentation links and Python snippets passed.')
    raise SystemExit(bool(errors))

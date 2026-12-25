"""Every playbook shown in the docs parses: no invented actions or keys, no undefined variables.

A snippet counts as a playbook when it has a top-level ``actions:``, or is a bare list whose first
entry is a ``loop`` or a ``save_variable``.
"""

import re
import textwrap
from pathlib import Path

import pytest
import yaml

from adare.types.playbook import parse_playbook

pytestmark = pytest.mark.unit

DOCS = Path(__file__).resolve().parents[4] / 'docsrc' / 'source'
_YAML_BLOCK = re.compile(r'\.\. code-block:: yaml\n(?:   :[^\n]*\n)*\n((?:   [^\n]*\n|\n)+)')


#: Snippets that do not load today, and why. Fix the page (or the parser), then drop the entry.
KNOWN_BROKEN: dict[str, str] = {}


def _as_playbook(text: str) -> str | None:
    if re.search(r'^actions:', text, re.M):
        return text
    if re.search(r'^- (save_variable|loop):', text, re.M):
        return 'actions:\n' + textwrap.indent(text, '  ')
    return None


def _playbook_snippets():
    for path in sorted(DOCS.rglob('*.rst')):
        for number, block in enumerate(_YAML_BLOCK.findall(path.read_text(encoding='utf-8')), 1):
            text = '\n'.join(line[3:] for line in block.split('\n'))
            if (playbook := _as_playbook(text)) is None:
                continue
            snippet = f'{path.relative_to(DOCS).as_posix()}#{number}'
            broken = KNOWN_BROKEN.get(snippet)
            marks = (
                [pytest.mark.xfail(reason=broken, strict=True, raises=(ValueError, yaml.YAMLError))] if broken else []
            )
            yield pytest.param(playbook, id=snippet, marks=marks)


SNIPPETS = list(_playbook_snippets())


def test_the_docs_have_playbook_snippets():
    assert len(SNIPPETS) >= 90


@pytest.mark.parametrize('text', SNIPPETS)
def test_playbook_snippet_parses(text, tmp_path):
    playbook = tmp_path / 'playbook.yml'
    playbook.write_text(text, encoding='utf-8')

    parse_playbook(playbook)  # raises ValueError naming the unknown action / key

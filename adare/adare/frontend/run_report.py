"""``adare runs report``: a run step by step, as text or as one HTML file with the pictures inside."""

from __future__ import annotations

import base64
import html
from pathlib import Path

from adare.backend.experiment.run_steps import Search, Step, all_steps
from adare.helperfunctions.image import decode_base64_image, encode_webp, shrink

SCREEN_WIDTH = 960
MARKS = {True: '✓', False: '✗'}


def describe(search: Search) -> str:
    """What was found and why this place, in one sentence."""
    if not search.found:
        if not (near_miss := search.match.get('near_miss')):
            return f'{search.target}: not found'
        (x, y), similarity = near_miss['location'], near_miss['similarity']
        return f'{search.target}: not found, most similar ({similarity:.0%}) is the place at ({x}, {y})'
    x, y = search.coordinates or ('?', '?')
    parts = [f'{search.target}: found at ({x}, {y})']
    match = search.match
    if search.matched_text and search.matched_text.strip() != search.target.strip():
        parts.append(f'read as "{search.matched_text}"')
    if match.get('found_by') and match.get('similarity') is not None:
        parts.append(f'{match["similarity"]:.0%} similar')
    if match.get('candidates', 1) > 1:
        rest = f', next best {match["runner_up"]:.0%}' if match.get('runner_up') is not None else ''
        parts.append(f'one of {match["candidates"]} places{rest}')
    if search.strategy and not search.strategy.startswith(('BestConfidence', 'ExactText')):
        parts.append(f'chosen by {search.strategy.removesuffix("Strategy")}')
    return ', '.join(parts)


def outcome(step: Step) -> str | None:
    """What happened on the screen."""
    return {
        'changed': 'the screen changed there',
        'verified': 'the expected result was on the screen',
        'none': 'no change was expected',
    }.get(step.effect or '')


def title(step: Step) -> str:
    kind = step.kind.replace('_', ' ')
    return ' '.join(filter(None, (kind, step.what if step.what != step.description else None)))


def as_text(heading: str, steps: list[Step], only_remarks: bool = False) -> str:
    """One line per step, with what was found and what to look at below it."""
    lines = [heading, _summary(steps), '']
    for step in all_steps(steps):
        remarks = step.remarks()
        if only_remarks and step.ok and not remarks:
            continue
        seconds = f'  {step.seconds:.1f} s' if step.seconds is not None else ''
        about = f'  ({step.description})' if step.description else ''
        lines.append(f'{MARKS[step.ok]} {step.number:<6} {_short(title(step))}{about}{seconds}')
        lines += [f'         {describe(search)}' for search in step.searches]
        lines += [f'         ! {remark}' for remark in remarks]
        if not step.ok:
            lines += [f'         {step.result}: {_short(detail, 300)}' for detail in step.details or ['']]
    return '\n'.join(lines)


def _summary(steps: list[Step]) -> str:
    every = all_steps(steps)
    bad, noted = sum(not step.ok for step in every), sum(bool(step.remarks()) for step in every)
    return f'{len(every)} steps, {bad} not successful, {noted} to look at'


def _short(text: str, limit: int = 120) -> str:
    text = ' '.join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + '…'


STYLE = """
:root { --bg:#fff; --fg:#1c1f23; --dim:#667; --line:#e3e6ea; --card:#f7f8fa; --ok:#1a7f4b; --bad:#c22f2f; --note:#9a6200 }
@media (prefers-color-scheme: dark) {
 :root { --bg:#15171a; --fg:#e6e8eb; --dim:#98a0aa; --line:#2b3036; --card:#1d2024; --ok:#4cc38a; --bad:#ff7b72; --note:#e0a83e } }
body { background:var(--bg); color:var(--fg); font:15px/1.5 system-ui,sans-serif; max-width:1060px; margin:0 auto; padding:24px 16px }
h1 { font-size:22px; margin:0 } .dim { color:var(--dim) } code { overflow-wrap:anywhere }
label { display:inline-block; margin:12px 0; cursor:pointer }
article { border-top:1px solid var(--line); padding:12px 0; display:grid; grid-template-columns:72px 1fr; gap:0 12px }
article.inner { margin-left:28px } .no { color:var(--dim); font-variant-numeric:tabular-nums }
.ok .mark { color:var(--ok) } .bad .mark,.why { color:var(--bad) } .note { color:var(--note) }
p { margin:2px 0; overflow-wrap:anywhere } .pic { position:relative; margin:8px 0 0; max-width:100% }
.pic img { display:block; width:100%; border:1px solid var(--line); border-radius:6px; box-sizing:border-box }
.pic i { position:absolute; width:40px; height:40px; margin:-20px 0 0 -20px; border:2px solid #ff2d55; border-radius:50%;
 box-shadow:0 0 0 1px #fff, inset 0 0 0 1px #fff; box-sizing:border-box }
.two::after { content:""; position:absolute; left:50%; top:0; bottom:0; border-left:2px solid var(--bg) }
.caps { display:flex; font-size:13px; color:var(--dim) } .caps span { flex:1 }
body:has(#only:checked) article:not(.look) { display:none }
"""


def as_html(heading: str, subtitle: str, steps: list[Step], run_dir: Path | None) -> str:
    """One file that needs nothing else: the pictures of the run are inside."""
    nested = {id(inner) for step in all_steps(steps) for inner in step.steps}
    body = '\n'.join(_article(step, run_dir, id(step) in nested) for step in all_steps(steps))
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(heading)}</title><style>{STYLE}</style></head><body>
<h1>{html.escape(heading)}</h1><p class="dim">{html.escape(subtitle)}</p><p>{_summary(steps)}</p>
<label><input type="checkbox" id="only"> Only steps to look at</label>
{body}
</body></html>
"""


def _article(step: Step, run_dir: Path | None, inner: bool) -> str:
    remarks = step.remarks()
    classes = ['ok' if step.ok else 'bad', *(['inner'] if inner else []), *(['look'] if remarks or not step.ok else [])]
    lines = [f'<p>{html.escape(describe(search))}</p>' for search in step.searches]
    if seen := outcome(step):
        lines.append(f'<p class="dim">{seen}</p>')
    lines += [f'<p class="note">⚠ {html.escape(remark)}</p>' for remark in remarks]
    lines += [
        f'<p class="{"dim" if step.ok else "why"}">{html.escape(_short(detail, 600))}</p>'
        for detail in step.details[:12]
    ]
    when = f'{step.started:%H:%M:%S}' if step.started else ''
    seconds = f'{step.seconds:.1f} s' if step.seconds is not None else ''
    about = f' <span class="dim">{html.escape(step.description)}</span>' if step.description else ''
    state = '' if step.ok and step.result != 'skipped' else f' <b class="mark">{html.escape(step.result)}</b>'
    return (
        f'<article class="{" ".join(classes)}"><div class="no"><span class="mark">{MARKS[step.ok]}</span> {step.number}</div>'
        f'<div><b>{html.escape(_short(title(step), 300))}</b>{about}{state} <span class="dim">{when} {seconds}</span>'
        f'{"".join(lines)}{_picture(step, run_dir)}</div></article>'
    )


def _picture(step: Step, run_dir: Path | None) -> str:
    picture = step.picture
    if run_dir is None:
        return ''
    if not picture:
        return _whole_screen(step, run_dir)
    data = _read(run_dir, picture['path'])
    if data is None:
        return '<p class="dim">The picture of this step is not in the run folder.</p>'
    encoded = base64.b64encode(data).decode()
    width, height = picture['view']
    views = 2 if picture.get('after') else 1
    rings = ''.join(
        _ring((x + width * view) / (width * views), y / height) for view in range(views) for x, y in picture['points']
    )
    names = ''.join(f'<span>{name}</span>' for name in ('before', 'after')[:views])
    return (
        f'<div class="pic{" two" if views == 2 else ""}" style="width:{width * views}px"><img alt="Screen around the step" '
        f'src="data:image/webp;base64,{encoded}">{rings}</div><div class="caps" style="max-width:{width * views}px">{names}</div>'
    )


def _read(run_dir: Path, name: str) -> bytes | None:
    """A file of the run; None if it is missing or *name* leads out of the run folder."""
    path = (run_dir / name).resolve()
    try:
        return path.read_bytes() if path.is_relative_to(run_dir.resolve()) else None
    except OSError:
        return None


def _whole_screen(step: Step, run_dir: Path) -> str:
    """The screenshot that a run keeps of a failed or ineffective step (see failure_evidence), made smaller.

    If the step did not find its image, a ring shows the most similar place.
    """
    names = [step.effect_info.get('evidence')]
    if not step.ok and step.index is not None:
        names += [f'reporting/failure/a{step.index + 1:02d}_{name}.png' for name in ('last_search', 'screen')]
    data = next((data for name in names if name and (data := _read(run_dir, name))), None)
    if data is None:
        return ''
    try:
        image = decode_base64_image(base64.b64encode(data).decode())
    except ValueError:
        return ''
    small = base64.b64encode(encode_webp(shrink(image, SCREEN_WIDTH), 60)).decode()
    near_miss = step.searches[-1].match.get('near_miss') if step.searches else None
    ring = (
        _ring(near_miss['location'][0] / image.shape[1], near_miss['location'][1] / image.shape[0]) if near_miss else ''
    )
    return (
        f'<div class="pic" style="width:{SCREEN_WIDTH}px"><img alt="Screen after the step" '
        f'src="data:image/webp;base64,{small}">{ring}</div><div class="caps">the screen at that moment</div>'
    )


def _ring(x: float, y: float) -> str:
    """A ring on a picture, at parts of its width and height."""
    return f'<i style="left:{x:.2%};top:{y:.2%}"></i>'

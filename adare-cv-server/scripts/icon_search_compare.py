"""Compare the two icon searches on the screenshots of recorded runs.

    python adare-cv-server/scripts/icon_search_compare.py PROJECT... --out DIR [--absent 200]

Every screenshot on which a run searched an image (``..._click_left_img_<name>.png``) is searched
again for the same image, with the stages and with the verified search. DIR gets ``results.json`` and
``recorded.png``, which shows each distinct change: the icon, what the stages click, what the verified
search clicks. Look at it before you switch (``ADARE_ICON_SEARCH=verified``).

``--absent`` also searches icons of other experiments. Most of them are not on the screenshot, so
this shows how often a search finds something that is not there (``absent.png``).

Results stay on this machine; screenshots of runs may show anything, so do not commit them.
"""

import base64
import itertools
import json
import logging
import random
import re
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from statistics import median

import click
import cv2
import numpy as np
from adare_cv_server import server

CONFIDENCE_FLOOR = 0.7  # of MCPTargetResolver: weaker matches are not clicked
SEARCHES = {'stages': server._find_icon_sync, 'verified': server._find_icon_verified}
TILE = 150


def recorded_searches(project: Path) -> list[tuple[Path, Path]]:
    """(screenshot, icon) of the image searches in the runs of *project*."""
    found = []
    for screenshot in sorted(project.glob('run/*/*/reporting/screenshots/*_img_*.png')):
        images = project / 'experiments' / screenshot.parents[3].name / 'img'
        name = screenshot.stem.split('_img_', 1)[1]  # shortened, special characters replaced
        for icon in sorted(images.glob('*.png')):
            if re.sub(r'\W', '_', icon.stem).startswith(re.sub(r'\W', '_', name)):
                found.append((screenshot, icon))
                break
    return found


def compare(case: tuple[Path, Path, bool]) -> dict:
    """Best click point of both searches (None: nothing found), with score and time."""
    logging.disable(logging.CRITICAL)
    screenshot, icon, recorded = case
    images = [base64.b64encode(path.read_bytes()).decode() for path in (icon, screenshot)]
    result = {'screenshot': str(screenshot), 'icon': str(icon), 'recorded': recorded}
    for name, find in SEARCHES.items():
        started = time.perf_counter()
        found = find(*images, 0, 0, CONFIDENCE_FLOOR, 10, True, 4, 0.8, True, 2, 10, 80.0)
        milliseconds = (time.perf_counter() - started) * 1000
        similar = found['similarities']
        clicks = bool(similar) and similar[0] >= CONFIDENCE_FLOOR
        result[name] = {
            'click': [int(value) for value in found['locations'][0]] if clicks else None,
            'score': round(float(similar[0]), 3) if similar else 0,
            'ms': round(milliseconds),
            'near_miss': found.get('near_miss'),
        }
    return result


def change(result: dict) -> str:
    """What the verified search changes."""
    old, new = result['stages']['click'], result['verified']['click']
    if not old or not new:
        return 'both find nothing' if old == new else 'only stages' if old else 'only verified'
    return 'same click' if max(abs(old[0] - new[0]), abs(old[1] - new[1])) <= 3 else 'other click'


def _tile(image: np.ndarray | None, text: str) -> np.ndarray:
    tile = np.full((TILE + 20, TILE, 3), 60, np.uint8)
    if image is not None and image.size:
        factor = TILE / max(image.shape[:2])
        image = cv2.resize(image, None, fx=factor, fy=factor, interpolation=cv2.INTER_NEAREST)[:TILE, :TILE]
        tile[20 : 20 + image.shape[0], : image.shape[1]] = image
    cv2.putText(tile, text, (3, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 255, 255), 1)
    return tile


def _around(screenshot: np.ndarray, point: list[int] | None) -> np.ndarray | None:
    if point is None:
        return None
    padded = cv2.copyMakeBorder(screenshot, 50, 50, 50, 50, cv2.BORDER_CONSTANT)
    part = padded[point[1] : point[1] + 100, point[0] : point[0] + 100].copy()
    cv2.circle(part, (50, 50), 4, (0, 0, 255), 1)
    return part


def draw(result: dict, count: int) -> np.ndarray:
    """One row of the overview: icon, click of the stages, click (or near miss) of the verified search."""
    screenshot = cv2.imread(result['screenshot'])
    old, new = result['stages'], result['verified']
    near = new['near_miss']
    point, text = new['click'], f"verified {new['score']}"
    if point is None:
        point, text = (
            (list(near['location']), f"not found, near {near['similarity']:.2f}") if near else (None, 'not found')
        )
    row = [
        _tile(cv2.imread(result['icon']), f'{count}x'),
        _tile(_around(screenshot, old['click']), f"stages {old['score']}" if old['click'] else 'not found'),
        _tile(_around(screenshot, point), text),
    ]
    return np.hstack(row)


def report(title: str, results: list[dict], out: Path) -> None:
    """Print the counts and draw every distinct change."""
    if not results:
        return
    groups: dict[tuple, list[dict]] = {}
    for result in results:
        clicks = [[v // 40 for v in result[name]['click'] or ()] for name in SEARCHES]
        groups.setdefault((change(result), result['icon'], str(clicks)), []).append(result)
    click.echo(f'\n{title}: {len(results)} searches')
    for kind in ('same click', 'other click', 'only stages', 'only verified', 'both find nothing'):
        click.echo(f'  {kind:18} {sum(change(result) == kind for result in results)}')
    for name in SEARCHES:
        times = sorted(result[name]['ms'] for result in results)
        click.echo(f'  {name:9} median {median(times):.0f} ms, 95% below {times[int(len(times) * 0.95)]} ms')
    changed = [
        draw(group[0], len(group))
        for key, group in sorted(groups.items())
        if key[0] not in ('same click', 'both find nothing')
    ]
    if not changed:
        return
    rows = [
        np.hstack(pair)
        for pair in itertools.batched([*changed, *[np.zeros_like(changed[0])] * (len(changed) % 2)], 2, strict=True)
    ]
    cv2.imwrite(str(out / f'{title.split()[0]}.png'), np.vstack(rows))


@click.command(help=__doc__)
@click.argument('projects', nargs=-1, required=True, type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option('--out', required=True, type=click.Path(file_okay=False, path_type=Path))
@click.option('--absent', default=0, help='Also search this many icons of other experiments.')
@click.option('--jobs', default=4, show_default=True)
def main(projects: tuple[Path, ...], out: Path, absent: int, jobs: int) -> None:
    out.mkdir(parents=True, exist_ok=True)
    recorded = [case for project in projects for case in recorded_searches(project)]
    icons = sorted(icon for project in projects for icon in project.glob('experiments/*/img/*.png'))
    chosen = random.Random(1)
    others = []
    while recorded and len(others) < absent:
        screenshot, icon = chosen.choice(recorded)[0], chosen.choice(icons)
        if icon.parents[1].name != screenshot.parents[3].name:
            others.append((screenshot, icon))
    cases = [(*case, True) for case in recorded] + [(*case, False) for case in others]
    with ProcessPoolExecutor(jobs) as pool:
        results = list(pool.map(compare, cases))
    (out / 'results.json').write_text(json.dumps(results, indent=1))
    report('recorded searches', [result for result in results if result['recorded']], out)
    report('absent icons of other experiments', [result for result in results if not result['recorded']], out)


if __name__ == '__main__':
    main()

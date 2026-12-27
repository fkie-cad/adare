"""Benchmark where ADARE clicks: the image search, and recorded clicks that are replayed.

    make bench                                              # both parts, drawn screens only
    python scripts/bench_clicks.py --out now.json --baseline before.json
    python scripts/bench_clicks.py --screenshots PROJECT/run   # also replay on your own screenshots

``search``: drawn icons at known places, sizes and backgrounds, lookalikes and absent icons.
``replay``: clicks on a drawn desktop go through the real recorder, playbook parser, target resolver
and image search, on the same screen, with another clock and the window moved, and with a list scrolled. A click counts
as right inside the widget that was clicked while recording.

The cases run in ``--jobs`` processes, so times are comparable between the two searches only. For
the time of a single search use ``--jobs 1`` (and ``--cores 1`` for a small computer).

``--baseline`` compares with an earlier ``--out`` and fails if a count got worse. Times are only
shown: they depend on the computer and on what else it does.
"""

import asyncio
import base64
import json
import logging
import os
import platform
import random
import sys
import tempfile
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import click
import cv2
import numpy as np
from adare_cv_server import server
from drawn_ui import draw

sys.path.insert(0, str(Path(__file__).parents[1] / 'adare-cv-server' / 'tests'))
import icon_test_set as drawn  # noqa: E402

SLOW = 5.0  # seconds: such cases are named in the report
FLOOR = 0.7  # of MCPTargetResolver: weaker matches are not clicked
SEARCHES = {'stages': server._find_icon_sync, 'verified': server._find_icon_verified}
OPTIONS = (10, True, 4, 0.8, True, 2, 10, 80.0)  # defaults of the find_icon tool after the threshold


#: Search and group, case, 'right'/'wrong'/'missed', seconds
Outcome = tuple[str, str, str, float]


class Results:
    """Outcomes and times per search and group."""

    def __init__(self) -> None:
        self.counts: dict[str, Counter] = defaultdict(Counter)
        self.times: dict[str, list[float]] = defaultdict(list)
        self.notable: dict[str, list[str]] = defaultdict(list)  # not right, or slow

    def add(self, key: str, case: str, outcome: str, seconds: float) -> None:
        if outcome != 'right':
            self.notable[key].append(f'{case} {outcome}')
        if seconds > SLOW:
            self.notable[key].append(f'{case} {seconds:.0f} s')
        self.counts[key][outcome] += 1
        self.times[key].append(seconds * 1000)

    def as_dict(self) -> dict:
        return {
            key: {
                **{outcome: self.counts[key][outcome] for outcome in ('right', 'wrong', 'missed')},
                'median_ms': round(float(np.median(times)), 1),
                'p95_ms': round(float(np.percentile(times, 95)), 1),
                'notable': self.notable[key],
            }
            for key, times in self.times.items()
        }


# --- search -----------------------------------------------------------------------------------


def _screen(seed: int = 3) -> np.ndarray:
    """1920x1080 of different drawn desktops; the first quarter is where icons are shown."""
    parts = [drawn.desktop(seed + number) for number in range(4)]
    return np.vstack([np.hstack(parts[:2]), np.hstack(parts[2:])])


def search_cases():
    """(group, name, screen, icon, center or None if the icon is not shown)."""
    for name, icon in drawn.TRANSPARENT.items():
        for ground, place in drawn.PLACES.items():
            for scale in (0.67, 1.0, 1.25, 1.5):
                screen = _screen()
                yield 'drawn icon', f'{name} on {ground} x{scale}', screen, icon, drawn.show(screen, icon, place, scale)
            screen = _screen()
            drawn.show(screen, icon, place)
            x, y = place
            crop = screen[y : y + drawn.SIDE, x : x + drawn.SIDE].copy()
            yield 'crop', f'{name} on {ground}', screen, crop, (x + drawn.SIDE // 2, y + drawn.SIDE // 2)
    for scale in (0.67, 1.0, 1.1):
        for searched in (235, 20):
            screen = _screen()
            center = drawn.show(screen, drawn.symbol(235), drawn.PLACES['panel'], scale)
            yield 'symbol', f'gray {searched} x{scale}', screen, drawn.symbol(searched), center
    for shown, searched in (('arrow', 'plus'), ('plus', 'arrow'), ('arrow', ''), ('', 'plus')):
        screen = _screen()
        drawn.show(screen, drawn.folder(shown), drawn.PLACES['window'])
        yield 'lookalike', f'{shown or "plain"} for {searched or "plain"}', screen, drawn.folder(searched), None
    for seed in range(10, 13):
        icons = {**drawn.TRANSPARENT, 'dark symbol': drawn.symbol(20), 'light symbol': drawn.symbol(235)}
        for name, icon in icons.items():
            yield 'absent', f'{name}, screen {seed}', _screen(seed), icon, None


def bench_search(case) -> list[Outcome]:
    group, case_name, screen, icon, center = case
    images = [base64.b64encode(drawn.png(image)).decode() for image in (icon, screen)]
    outcomes = []
    for name, find in SEARCHES.items():
        started = time.perf_counter()
        found = find(*images, 0, 0, FLOOR, *OPTIONS)
        seconds = time.perf_counter() - started
        similar = found['similarities']
        point = found['locations'][int(np.argmax(similar))] if similar and max(similar) >= FLOOR else None
        if point is None:
            outcome = 'right' if center is None else 'missed'
        else:
            near = center is not None and np.abs(np.subtract(point, center)).max() <= drawn.SIDE // 4
            outcome = 'right' if near else 'wrong'
        outcomes.append((f'{name}: {group}', case_name, outcome, seconds))
    return outcomes


# --- record -> replay -------------------------------------------------------------------------


class _LocalSearch:
    """The find_icon tool without a server."""

    def __init__(self, find) -> None:
        self.find = find

    async def call_tool(self, _tool: str, params: dict) -> dict:
        return self.find(
            params['icon_base64'],
            params['screenshot_base64'],
            params['offset_x'],
            params['offset_y'],
            params['threshold'],
            *OPTIONS,
        )


class _Screen:
    """GUI executor that shows one picture."""

    def __init__(self, png: bytes) -> None:
        self.image = {'data': base64.b64encode(png).decode()}

    async def screenshot(self) -> dict:
        return {'status': 'success', 'image': self.image}


def record(folder: Path, png: bytes, point: tuple[int, int], name: str):
    """The target that the recorder writes for a click at *point*, as a replay reads it."""
    from adare.backend.experiment.vlm.recorder import PlaybookRecorder
    from adare.types.playbook import ClickAction, parse_playbook

    recorder = PlaybookRecorder(folder / 'playbook.yml')
    recorder.record_click(png, *point, name)
    actions = parse_playbook(recorder.finalize()).actions
    return next(action.target for action in actions if isinstance(action, ClickAction))


def replay(folder: Path, target, png: bytes, find) -> tuple[int, int] | None:
    """Where a run clicks for *target* on the screen *png*."""
    from adare.backend.experiment.execution.target_resolution import TargetResolutionExecutor
    from adare.backend.experiment.target_resolver import MCPTargetResolver

    resolver = MCPTargetResolver(experiment_dir=folder)
    resolver.mcp_client = _LocalSearch(find)
    executor = TargetResolutionExecutor(None, resolver, gui_executor=_Screen(png))
    return asyncio.run(executor.resolve_target_with_steps(target))


def _outcome(point: tuple[int, int] | None, box: tuple[int, int, int, int]) -> str:
    if point is None:
        return 'missed'
    left, top, right, bottom = box
    return 'right' if left <= point[0] <= right and top <= point[1] <= bottom else 'wrong'


def _replays(png: bytes, point: tuple[int, int], name: str, screens: dict) -> list[Outcome]:
    """Record a click, then replay it on *screens* (name: png, box that has to be hit)."""
    outcomes = []
    with tempfile.TemporaryDirectory() as folder:
        target = record(Path(folder), png, point, name)
        for screen, (shown, box) in screens.items():
            for search, find in SEARCHES.items():
                started = time.perf_counter()
                clicked = replay(Path(folder), target, shown, find)
                seconds = time.perf_counter() - started
                outcomes.append((f'{search}: {screen}', name, _outcome(clicked, box), seconds))
    return outcomes


def click_point(box: tuple[int, int, int, int]) -> tuple[int, int]:
    """Inside *box*, but not its center: agents rarely hit that exactly."""
    left, top, right, bottom = box
    return left + (right - left) * 3 // 5, top + (bottom - top) * 2 // 5


def bench_replay(name: str) -> list[Outcome]:
    recorded, moved = draw(), draw((437, 171), '17:08')
    png = recorded.png()
    screens = {'same screen': (png, recorded.widgets[name]), 'window moved': (moved.png(), moved.widgets[name])}
    scrolled = draw(scrolled=2)
    if name.startswith('checkbox') and name in scrolled.widgets:
        screens['list scrolled'] = scrolled.png(), scrolled.widgets[name]
    return _replays(png, click_point(recorded.widgets[name]), name, screens)


def bench_drag(pair: tuple[str, str]) -> list[Outcome]:
    """Record a drag between two widgets; it is only right if a replay finds both ends."""
    from adare.backend.experiment.vlm.recorder import PlaybookRecorder
    from adare.types.playbook import parse_playbook

    recorded, moved = draw(), draw((437, 171), '17:08')
    outcomes = []
    with tempfile.TemporaryDirectory() as folder:
        recorder = PlaybookRecorder(Path(folder) / 'playbook.yml')
        recorder.record_drag(recorded.png(), *(click_point(recorded.widgets[name]) for name in pair), *pair)
        drag = parse_playbook(recorder.finalize()).actions[-1]
        for screen, ui in (('same screen', recorded), ('window moved', moved)):
            for search, find in SEARCHES.items():
                started = time.perf_counter()
                ends = [
                    _outcome(replay(Path(folder), target, ui.png(), find), ui.widgets[name])
                    for target, name in zip((drag.src, drag.dst), pair, strict=True)
                ]
                worst = next((bad for bad in ('wrong', 'missed') if bad in ends), 'right')
                seconds = time.perf_counter() - started
                outcomes.append((f'{search}: drag, {screen}', ' -> '.join(pair), worst, seconds))
    return outcomes


def screenshot_cases(source: Path, count: int):
    """(place, path, point): clicks at the edges and at other detailed places of real screenshots."""
    rng = random.Random(1)
    paths = sorted(source.glob('**/screenshots/*.png'))
    for path in rng.sample(paths, min(count, len(paths))):
        gray = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
        corners = None if gray is None else cv2.goodFeaturesToTrack(gray, 60, 0.02, 40)
        if corners is None:
            continue  # unreadable, or nothing to click on
        points = [tuple(int(value) for value in corner[0]) for corner in corners]
        height, width = gray.shape
        edge = [p for p in points if min(p[0], width - p[0]) < 110 or min(p[1], height - p[1]) < 45]
        for place, chosen in (('edge', edge), ('inside', [p for p in points if p not in edge])):
            for point in rng.sample(chosen, min(1, len(chosen))):
                yield place, path, point


def bench_screenshot(case: tuple[str, Path, tuple[int, int]]) -> list[Outcome]:
    place, path, (x, y) = case
    png = path.read_bytes()
    return _replays(
        png, (x, y), f'{path.name} ({x}, {y})', {f'your screens, {place}': (png, (x - 6, y - 6, x + 6, y + 6))}
    )


# --- report -----------------------------------------------------------------------------------


def show(title: str, results: dict) -> None:
    click.echo(f'\n{title:34}{"right":>7}{"wrong":>7}{"missed":>8}{"median":>10}{"95 %":>10}')
    for key, row in sorted(results.items()):
        click.echo(
            f'{key:34}{row["right"]:7}{row["wrong"]:7}{row["missed"]:8}{row["median_ms"]:7.0f} ms{row["p95_ms"]:7.0f} ms'
        )
        if row['notable']:
            click.echo(f'    {", ".join(row["notable"][:8])}{" ..." if len(row["notable"]) > 8 else ""}')


def worse(now: dict, before: dict) -> list[str]:
    """What got worse since *before*; only groups with the same number of cases are comparable."""
    found = []
    for part, rows in before.items():
        for key, old in rows.items():
            new = now.get(part, {}).get(key)
            outcomes = ('right', 'wrong', 'missed')
            if new is None or sum(new[o] for o in outcomes) != sum(old[o] for o in outcomes):
                continue
            if new['right'] < old['right'] or new['wrong'] > old['wrong']:
                found.append(f'{key}: {old["right"]} right, {old["wrong"]} wrong -> {new["right"]}, {new["wrong"]}')
    return found


def _prepare(cores: int | None, search: str) -> None:
    logging.disable(logging.CRITICAL)
    for other in set(SEARCHES) - {search} if search != 'both' else ():
        del SEARCHES[other]
    if cores:
        cv2.setNumThreads(cores)
        os.environ['ADARE_CV_THREADS'] = os.environ['ADARE_CV_MAX_THREADS'] = str(cores)


@click.command(help=__doc__.split('\n\n')[0])
@click.option('--part', type=click.Choice(['search', 'replay', 'all']), default='all')
@click.option('--search', type=click.Choice([*SEARCHES, 'both']), default='both')
@click.option('--jobs', default=max(1, (os.cpu_count() or 1) // 3), help='Processes (default: a third of the cores).')
@click.option('--cores', type=int, help='Threads of each search (default: as ADARE does).')
@click.option('--screenshots', type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option('--count', default=30, help='How many of your screenshots to use.')
@click.option('--out', type=click.Path(dir_okay=False, path_type=Path))
@click.option('--baseline', type=click.Path(exists=True, dir_okay=False, path_type=Path))
def main(
    part: str,
    search: str,
    jobs: int,
    cores: int | None,
    screenshots: Path | None,
    count: int,
    out: Path | None,
    baseline: Path | None,
):
    parts = {}
    if part in ('search', 'all'):
        parts['search'] = [(bench_search, case) for case in search_cases()]
    if part in ('replay', 'all'):
        names = list(draw().widgets)
        parts['replay'] = [(bench_replay, name) for name in names]
        # Every second widget, dropped on one that is far down the list
        parts['replay'] += [(bench_drag, (name, names[(i + 17) % len(names)])) for i, name in enumerate(names) if i % 2]
        if screenshots:
            parts['replay'] += [(bench_screenshot, case) for case in screenshot_cases(screenshots, count)]
    report = {}
    with ProcessPoolExecutor(jobs, initializer=_prepare, initargs=(cores, search)) as pool:
        for title, cases in parts.items():
            results = Results()
            for running in [pool.submit(run, case) for run, case in cases]:
                for outcome in running.result():
                    results.add(*outcome)
            report[title] = results.as_dict()
            show(title, report[title])
    load = f', load {os.getloadavg()[0]:.0f}' if hasattr(os, 'getloadavg') else ''
    click.echo(f'\n{platform.machine()}, {os.cpu_count()} cores{load}, --jobs {jobs}, --cores {cores or "auto"}')
    if out:
        out.write_text(json.dumps(report, indent=2))
    if baseline and (found := worse(report, json.loads(baseline.read_text()))):
        raise click.ClickException('worse than the baseline:\n  ' + '\n  '.join(found))


if __name__ == '__main__':
    main()

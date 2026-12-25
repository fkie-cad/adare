"""The live console renders only the rows it shows, and its last frame is complete."""

import io

import pytest
from rich.console import Console

from adare.backend.experiment.print import ExperimentFlowConsole

pytestmark = pytest.mark.unit

HEIGHT = 20
VISIBLE = HEIGHT - 2


def terminal(height) -> Console:
    return Console(file=io.StringIO(), force_terminal=True, highlight=False, width=100, height=height)


@pytest.fixture
def console(monkeypatch):
    flow = ExperimentFlowConsole()
    flow.console = terminal(HEIGHT)
    flow.rendered = []
    render = flow._generate_message

    def counting(identifier, *args, **kwargs):
        flow.rendered.append(identifier)
        return render(identifier, *args, **kwargs)

    monkeypatch.setattr(flow, '_generate_message', counting)
    return flow


def fill(flow, count):
    for number in range(count):
        flow.log_success(f'row{number}', f'message {number}', level=1 + number % 3, duration=1.5)


def text(flow) -> str:
    return flow.console.file.getvalue()


def test_only_the_visible_rows_are_rendered(console):
    fill(console, 500)
    frame = console._render_visible_messages(0).split('\n')

    assert len(console.rendered) == VISIBLE
    assert 'message 482' in frame[0]
    assert 'message 499' in frame[-1]


def test_the_visible_rows_look_as_in_the_full_tree(console):
    fill(console, 50)
    frame = console._render_visible_messages(0).split('\n')
    identifiers, messages = console._ordered_messages()
    prefixes = console._compute_tree_prefixes(identifiers, messages)

    assert frame == [console._generate_message(i, messages[i], 0, prefix=prefixes[i]) for i in identifiers[-VISIBLE:]]


def test_the_timer_is_first_while_everything_fits(console):
    fill(console, 3)
    console.start_experiment_timer('my experiment')
    frame = console._render_visible_messages(0).split('\n')
    assert len(frame) == 4
    assert 'my experiment' in frame[0]


def test_empty_rows_do_not_take_up_space(console, monkeypatch):
    fill(console, 40)
    render = console._generate_message
    monkeypatch.setattr(
        console, '_generate_message', lambda i, *a, **k: ' ' if i in ('row39', 'row30') else render(i, *a, **k)
    )
    frame = console._render_visible_messages(0).split('\n')
    assert len(frame) == VISIBLE
    assert 'message 20' in frame[0]


def test_a_message_with_several_lines_counts_with_all_of_them(console):
    fill(console, 40)
    console.log_success('SUMMARY', 'line 1\nline 2\nline 3')
    frame = console._render_visible_messages(0).split('\n')
    assert len(frame) == VISIBLE
    assert 'message 25' in frame[0]
    assert frame[-1] == 'line 3'


def test_the_tree_branches():
    """├ while another row of the level follows, └ for its last, │ for an ancestor that goes on."""
    levels = [0, 1, 2, 2, 1, 2, 3, 0, 1]
    ids = [str(number) for number in range(len(levels))]
    prefixes = ExperimentFlowConsole()._compute_tree_prefixes(
        ids, {identifier: {'level': level} for identifier, level in zip(ids, levels, strict=True)}
    )
    drawn = [prefixes[i].replace('[dim]', '').replace('[/dim]', '').rstrip() for i in ids]
    assert drawn == ['', '├─', '│  ├─', '│  └─', '└─', '   └─', '      └─', '', '└─']


@pytest.mark.parametrize('height', [1, 2])
def test_a_tiny_terminal_shows_the_last_row(console, height):
    console.console = terminal(height)
    fill(console, 5)
    assert 'message 4' in console._render_visible_messages(0)
    assert console.rendered == ['row4']


def test_the_final_output_has_every_row(console):
    fill(console, 100)
    console.print_final_output()
    for number in range(100):
        assert f'message {number} ' in text(console)


def test_what_is_logged_just_before_the_stop_is_painted(console, monkeypatch):
    """run/diff/vm-test log the summary and stop at once; they used to sleep 3 s in between."""
    monkeypatch.setattr('adare.backend.experiment.print.time.sleep', lambda _s: console.stop_event.wait(5))
    console.start()
    try:
        console.log_success('SUMMARY', 'the summary')
    finally:
        console.stop()
    assert not console.thread.is_alive()
    assert 'the summary' in text(console)

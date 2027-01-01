"""``adare runs report``."""

from pathlib import Path

import click
from rich.text import Text

from adare.api import AdareAPI
from adare.cli.output import STRUCTURED_FORMATS, emit, get_formatter_from_context
from adare.cli.utils import handle_api_error
from adare.frontend.run_report import as_html, as_text
from adare.helperfunctions.output_formatter import RawText
from adarelib.constants import StatusEnum


def exec_run_report(arguments):
    """Print the steps of a run, or write them as one HTML file."""
    api = AdareAPI()
    found = api.show.get_run(ulid=arguments.ulid, latest_in_project=not arguments.ulid)
    if not found.success:
        return handle_api_error(found)
    run = found.data
    steps, files = api.show.get_run_steps(run.ulid), api.show.get_run_files(run.ulid)
    for result in (steps, files):
        if not result.success:
            return handle_api_error(result)
    result = StatusEnum(run.result_status).name if run.result_status else run.status
    heading = f'{run.experiment_name} on {run.environment_name}: {result}'
    if arguments.html:
        folder = files.data.get('run_dir')
        started = f'{run.start_time:%Y-%m-%d %H:%M} UTC, ' if run.start_time else ''
        page = as_html(heading, f'{started}run {run.ulid}', steps.data, Path(folder) if folder else None)
        Path(arguments.html).write_text(page, encoding='utf-8')
        click.echo(f'Report written: {arguments.html} ({len(page.encode()) / 1000:.0f} KB)', err=True)
        return None
    text = as_text(heading, steps.data, arguments.attention)
    if get_formatter_from_context()[0].format_type.value not in STRUCTURED_FORMATS:
        return emit(RawText(text), rich=Text(text))
    steps_data = [step.to_dict() for step in steps.data]
    return emit({'run': run.ulid, 'experiment': run.experiment_name, 'steps': steps_data})

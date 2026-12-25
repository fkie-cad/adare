from __future__ import annotations

# external imports
import logging
from typing import TYPE_CHECKING

from rich.layout import Layout
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table

# internal imports
from adare.database.api.frontend import DataRetrievalApi
from adare.frontend.terminal.console import DefaultConsole, TagsText, pad_string_to_length

if TYPE_CHECKING:
    import pandas as pd

log = logging.getLogger(__name__)


class TestsPanel:
    tests_data: dict

    def __init__(self, tests_data: dict):
        self.tests_data = tests_data

    def __rich__(self) -> Panel:
        grid = Table.grid(expand=True)
        grid.add_column(justify="left", ratio=1)

        for test_data in self.tests_data.values():
            color = 'grey'
            grid.add_row(
                Rule(
                    title=f'[b {color}]{test_data["name"]} ([i]{test_data["testfunction_name"]}[/i])[/b {color}]',
                    style=color,
                    align='left',
                ),
            )
            grid.add_row(':gear: [b]parameters[/b]:')
            for parameter in test_data['parameters']:
                grid.add_row(f'  {parameter["name"]} ([i]{parameter["dtype"]}[/i]): [b]{parameter["value"]}[/b]')
            grid.add_row('')

        title = '[b light_steel_blue]tests[/b light_steel_blue]'
        return Panel(grid, title=title, border_style="blue", title_align='left', style='')


class InfoPanel:
    experiment: pd.DataFrame

    def __init__(self, experiment: pd.DataFrame):
        self.experiment = experiment

    def __rich__(self) -> Panel:
        grid = Table.grid(expand=True)
        grid.add_column(justify="left")

        grid.add_row(
            f'{pad_string_to_length("name", 8)}: {self.experiment["name"].values[0]}',
        )
        grid.add_row(
            f'{pad_string_to_length("ulid", 8)}: {self.experiment["ulid"].values[0]}',
        )
        grid.add_row(
            f'{pad_string_to_length("created", 8)}: {self.experiment["created_at"].values[0]}',
        )
        grid.add_row(
            f'{pad_string_to_length("environments", 8)}: {self.experiment["environments"].values[0] or "None"}',
        )

        title = '[b medium_turquoise]info[/b medium_turquoise]'
        return Panel(grid, title=title, border_style="blue", title_align="left")


class ExperimentPanel:
    experiment: pd.DataFrame
    abstract_tests: dict

    def __init__(self, experiment: pd.DataFrame, abstract_tests: dict):
        self.experiment = experiment
        self.abstract_tests = abstract_tests

    def __rich__(self) -> Panel:
        layout = Layout()
        layout.split(
            Layout(name="tags", size=1),
            Layout(name="data"),
        )
        layout["data"].split_row(Layout(name="info", ratio=1), Layout(name="tests", ratio=2))
        info = InfoPanel(self.experiment)
        tests = TestsPanel(self.abstract_tests)
        layout["data"]["info"].update(info)
        layout["tags"].update(TagsText(self.experiment['tags'].values[0]))
        layout["data"]["tests"].update(tests)
        # Use dotnotation if available, otherwise fall back to name
        display_title = self.experiment.get("dotnotation", self.experiment["name"]).values[0]
        title = f'[b gold3]{display_title}[/b gold3]'
        return Panel(layout, title=title, border_style="blue", title_align="left")


def _as_list(value) -> list[str]:
    """A DataFrame cell holding a ", "-joined string (or a list) as a list."""
    if isinstance(value, str):
        return [item.strip() for item in value.split(',') if item.strip()]
    if value is None or isinstance(value, float):
        return []
    return list(value)


def print_experiment(
    name: str = None,
    dotnotation: str = None,
    ulid: str = None,
    project_name: str = None,
    environment_name: str = None,
    experiment_name: str = None,
    formatter=None,
    output_file=None,
    dual_output=False,
):
    # Get formatter if not provided
    if formatter is None:
        from adare.run import get_formatter_from_context

        formatter, output_file, dual_output = get_formatter_from_context()

    with DataRetrievalApi() as db:
        console = DefaultConsole()

        # Check for conflicting arguments
        provided_args = sum(bool(arg) for arg in [name, dotnotation, ulid])
        if provided_args > 1:
            from adare.exceptions import ArgumentsError

            raise ArgumentsError(log, 'Only one of name, --dotnotation, or --ulid should be provided')

        if name:
            # Check if name contains dots - if so, treat as dotnotation
            if '.' in name:
                experiment = db.get_experiment_by_dotnotation(name)
            else:
                # Find experiment by name in current project (names are unique per project)
                experiment = db.get_experiment_by_name_in_current_project(name)
        elif dotnotation:
            experiment = db.get_experiment_by_dotnotation(dotnotation)
        elif ulid:
            experiment = db.get_experiment(ulid=ulid)
        elif project_name and environment_name and experiment_name:
            experiment = db.get_experiment(project_name, environment_name, experiment_name)
        else:
            from adare.exceptions import ArgumentsError

            raise ArgumentsError(
                log, 'Either name, dotnotation, ulid, or project_name/environment_name/experiment_name must be provided'
            )

        ulid = experiment['ulid'].values[0]
        abstract_tests = db.get_abstract_tests(ulid)

        # Check if structured output is needed
        if dual_output or formatter.format_type.value != 'rich':
            structured_data = {
                'name': experiment['name'].values[0],
                'ulid': ulid,
                'created_at': str(experiment['created_at'].values[0]),
                # Lists, never ", "-joined strings (the DataFrame view joins them).
                'environments': _as_list(experiment['environments'].values[0]),
                'tags': _as_list(experiment['tags'].values[0]) if 'tags' in experiment.columns else [],
                'dotnotation': experiment.get('dotnotation', experiment['name']).values[0]
                if 'dotnotation' in experiment.columns
                else experiment['name'].values[0],
                'abstract_tests': abstract_tests,
            }
            formatter.print_or_save(structured_data, output_file, dual_output)

            if not dual_output:
                return

        # Printed directly, NOT wrapped in a Layout: a Layout crops its content to
        # the terminal height and silently drops whatever overflows, so a short
        # window hid tests without any indication they were there.
        console.print(ExperimentPanel(experiment, abstract_tests))

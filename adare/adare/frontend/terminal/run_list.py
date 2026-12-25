from __future__ import annotations

# external imports
import logging
from typing import TYPE_CHECKING

from rich.panel import Panel
from rich.table import Table

# internal imports
from adare.frontend.terminal.console import timedelta_to_str
from adarelib.constants import StatusEnum

if TYPE_CHECKING:
    import pandas as pd

log = logging.getLogger(__name__)


class RunListPanel:
    def __init__(self, runs: pd.DataFrame, project: str = None):
        self.runs = runs
        self.project = project

    def __rich__(self) -> Panel:
        title = '[b gold3]runs[/b gold3]'
        table = Table()
        table.add_column("ulid", justify="left", style="cyan", no_wrap=True, max_width=26)
        table.add_column("experiment", justify="left", style="cyan", no_wrap=False, max_width=40)
        table.add_column("type", justify="left", style="cyan", no_wrap=True, max_width=10)
        table.add_column("flow status", justify="left", style="cyan", no_wrap=True, max_width=14)
        table.add_column("tests status", justify="left", style="cyan", no_wrap=True, max_width=14)
        table.add_column("duration", justify="left", style="cyan", no_wrap=True, max_width=12)

        for _, row in self.runs.iterrows():
            # Determine if run is fake or real
            run_type = "[red]fake[/red]" if row.get('fake', False) else "[green]real[/green]"

            # Show context-aware experiment name
            experiment_display = row['experiment_dotnotation']
            if self.project and experiment_display.startswith(f"{self.project}."):
                # Remove project prefix when we're in project context
                experiment_display = experiment_display[len(self.project) + 1 :]

            table.add_row(
                row['id'],
                experiment_display,
                run_type,
                StatusEnum.get_icon(row['status'], color=True),
                StatusEnum.get_icon(row['result_status'], color=True),
                timedelta_to_str(row['duration']) if row['duration'] else '...',
            )

        return Panel(table, border_style="blue", title_align='left', style='', title=title)

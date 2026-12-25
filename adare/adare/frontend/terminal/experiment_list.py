from __future__ import annotations

# external imports
import logging
from typing import TYPE_CHECKING

from rich.panel import Panel
from rich.table import Table

# internal imports

if TYPE_CHECKING:
    import pandas as pd

log = logging.getLogger(__name__)


class ExperimentTablePanel:
    experiments: pd.DataFrame

    def __init__(self, experiments: pd.DataFrame):
        self.experiments = experiments

    def __rich__(self) -> Panel:
        table = Table(expand=True)
        table.add_column("name", style="cyan", no_wrap=True, min_width=10, max_width=30)
        table.add_column("ulid", style="cyan", no_wrap=True, min_width=10, max_width=26)
        table.add_column("environments", style="cyan", no_wrap=False, min_width=14, max_width=40)
        table.add_column("description", style="cyan", no_wrap=False, min_width=14, max_width=50)
        table.add_column("tags", style="magenta", no_wrap=False, min_width=8, max_width=30)
        table.add_column("web status", style="cyan", no_wrap=True, min_width=12, max_width=14)

        for _i, row in self.experiments.iterrows():
            published = row['published'] == 'True'
            in_request = row['in_request'] == 'True'
            web_status = 'NOT published'
            if published:
                web_status = 'published'
            if in_request:
                web_status = 'in request'

            tags = row.get('tags', '') if 'tags' in row.index else ''

            table.add_row(
                row['display_name'],
                row['ulid'],
                row['environments_names'],
                row['description'],
                tags,
                web_status,
            )
        return Panel(table, title="[b gold3]experiments[/b gold3]", border_style="blue", title_align="left")

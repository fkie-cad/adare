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


class EnvironmentTablePanel:
    def __init__(self, environments: pd.DataFrame):
        self.environments = environments

    def __rich__(self) -> Panel:
        table = Table(expand=True)
        table.add_column("name", style="cyan", no_wrap=True, min_width=10, max_width=26)
        table.add_column("ulid", style="cyan", no_wrap=True, min_width=10, max_width=26)
        table.add_column("file path", style="yellow", no_wrap=False, min_width=14, max_width=40)
        table.add_column("vm", style="cyan", no_wrap=False, min_width=10, max_width=22)
        table.add_column("os", style="cyan", no_wrap=False, min_width=10, max_width=24)
        # The disk a run would actually boot. Distinct from "file path", which is the
        # environment's YAML descriptor and survives the qcow2 being pruned -- without
        # this column a dangling environment is indistinguishable from a working one
        # until a run fails at VM setup.
        table.add_column("disk", style="cyan", no_wrap=True, min_width=7, max_width=9)
        table.add_column("web status", style="cyan", no_wrap=True, min_width=12, max_width=14)

        for _i, row in self.environments.iterrows():
            published = row['published'] == 'True'
            in_request = row['in_request'] == 'True'
            web_status = 'NOT published'
            if published:
                web_status = 'published'
            if in_request:
                web_status = 'in request'

            # None means there was no local path to check (e.g. a URL-baked env), which
            # must not be reported as either present or missing.
            disk_present = row.get('disk_present') if hasattr(row, 'get') else None
            if disk_present is None:
                disk_status = '[dim]-[/dim]'
            elif disk_present:
                disk_status = '[green]ok[/green]'
            else:
                disk_status = '[bold red]MISSING[/bold red]'

            table.add_row(
                row['display_name'],
                row['id'],
                row['file'] if 'file' in row and row['file'] else 'N/A',
                row['vm_name'] if 'vm_name' in row and row['vm_name'] else 'No VM',
                row['osinfo'] if 'osinfo' in row and row['osinfo'] else 'Unknown',
                disk_status,
                web_status,
            )
        return Panel(table, title="[b gold3]environments[/b gold3]", border_style="blue", title_align="left")

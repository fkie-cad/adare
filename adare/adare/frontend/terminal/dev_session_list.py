from __future__ import annotations

# external imports
# internal imports
import logging
from typing import TYPE_CHECKING

from rich.panel import Panel
from rich.table import Table

if TYPE_CHECKING:
    import pandas as pd

log = logging.getLogger(__name__)


class DevSessionTablePanel:
    def __init__(self, sessions: pd.DataFrame):
        self.sessions = sessions

    def __rich__(self) -> Panel:
        table = Table(expand=True)
        table.add_column("status", style="cyan", no_wrap=True)
        table.add_column("name", style="gold3", no_wrap=True)
        table.add_column("session id", style="green", no_wrap=True)
        table.add_column("experiment", style="white", no_wrap=True)
        table.add_column("environment", style="white", no_wrap=True)
        table.add_column("vm", style="cyan", no_wrap=True)
        table.add_column("actions", style="magenta", no_wrap=True)
        table.add_column("created", style="blue", no_wrap=True)

        for _i, row in self.sessions.iterrows():
            # Status formatting
            status = row.get('status', 'unknown')
            if status == 'running':
                status_display = "[green]●[/green] running"
            elif status == 'stopped':
                status_display = "[yellow]⏸[/yellow] stopped"
            elif status == 'crashed':
                status_display = "[red]✗[/red] crashed"
            else:
                status_display = f"[white]?[/white] {status}"

            # VM status
            vm_running = row.get('vm_running', False)
            vm_display = "[green]active[/green]" if vm_running else "[dim]off[/dim]"

            name = row.get('name')
            name_display = str(name) if name else "[dim]—[/dim]"

            table.add_row(
                status_display,
                name_display,
                str(row.get('session_id', 'N/A')),
                str(row.get('experiment_name', 'N/A')),
                str(row.get('environment_name', 'N/A')),
                vm_display,
                str(row.get('actions_executed', 0)),
                str(row.get('created_at', 'N/A')),
            )

        return Panel(table, title="[b gold3]dev sessions[/b gold3]", border_style="blue", title_align="left")


class DevCheckpointTablePanel:
    def __init__(self, checkpoints: pd.DataFrame):
        self.checkpoints = checkpoints

    def __rich__(self) -> Panel:
        table = Table(expand=True)
        table.add_column("name", style="green", no_wrap=True)
        table.add_column("description", style="white", no_wrap=False)
        table.add_column("created", style="blue", no_wrap=True)
        table.add_column("variables", style="magenta", no_wrap=True)
        table.add_column("size", style="cyan", no_wrap=True)
        table.add_column("id", style="dim", no_wrap=True)

        for _i, row in self.checkpoints.iterrows():
            # Size formatting
            size_mb = row.get('file_size_mb', 0)
            size_display = f"{size_mb:.1f} MB" if size_mb > 0 else "-"

            table.add_row(
                str(row.get('name', 'N/A')),
                str(row.get('description', '')),
                str(row.get('created_at', 'N/A')),
                str(row.get('variable_count', 0)),
                size_display,
                str(row.get('checkpoint_id', 'N/A')),
            )

        return Panel(table, title="[b gold3]checkpoints[/b gold3]", border_style="blue", title_align="left")

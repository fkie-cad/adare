# external imports
import logging

from rich.panel import Panel
from rich.table import Table
from rich.text import Text

# internal imports
from adare.backend.vm.commands import get_vm_info
from adare.frontend.terminal.console import DefaultConsole

log = logging.getLogger(__name__)


class VMInfoPanel:
    def __init__(self, vm_info: dict):
        self.vm_info = vm_info

    def __rich__(self) -> Panel:
        table = Table(show_header=False, expand=True, box=None)
        table.add_column("Property", style="cyan", width=20)
        table.add_column("Value", style="white")

        # Basic VM information
        table.add_row("Name:", self.vm_info['name'])
        table.add_row("ID:", self.vm_info['id'])
        table.add_row("Description:", self.vm_info.get('description', 'N/A'))
        table.add_row("File Path:", self.vm_info['file'])
        table.add_row("Hash:", self.vm_info['hash'][:16] + "...")

        # Note: VirtualBox UUID and base_snapshot are now tracked per-instance
        # This is an abstract VM template, not a concrete VirtualBox VM

        self._add_record_rows(table, self.vm_info.get('image_record'))

        uses_snapshots = self.vm_info.get('use_snapshots', False)
        snapshot_status = Text("✅ Enabled", style="green") if uses_snapshots else Text("❌ Disabled", style="red")
        table.add_row("Snapshots:", snapshot_status)

        # Snapshot details
        snapshots = self.vm_info.get('snapshots', {})
        if snapshots:
            total_snapshots = snapshots.get('total_snapshots', 0)
            table.add_row("Total Snapshots:", str(total_snapshots))

            base_snap = snapshots.get('base_snapshot', {})
            if base_snap.get('exists'):
                base_status = Text(f"✅ {base_snap.get('name', 'Unknown')}", style="green")
            else:
                base_status = Text("❌ Missing", style="red")
            table.add_row("Base Snapshot:", base_status)

            exp_snapshots = snapshots.get('experiment_snapshots', [])
            if exp_snapshots:
                table.add_row("Experiment Snapshots:", f"{len(exp_snapshots)} found")

                # Show first few experiment snapshots
                for i, snap in enumerate(exp_snapshots[:3]):
                    created_at = snap.get('created_at', 'Unknown')
                    if isinstance(created_at, str) and len(created_at) > 16:
                        created_at = created_at[:16] + "..."
                    table.add_row(f"  Snapshot {i + 1}:", f"{snap['name']} ({created_at})")

                if len(exp_snapshots) > 3:
                    table.add_row("", f"... and {len(exp_snapshots) - 3} more")

        title = f"[b gold3]VM: {self.vm_info['name']}[/b gold3]"
        return Panel(table, title=title, border_style="blue", title_align="left")

    @staticmethod
    def _add_record_rows(table: Table, record: dict | None) -> None:
        """How the image was made, where it is published and what ran on it (its image record)."""
        if not record:
            return
        build = record.get('build')
        if build:
            table.add_row(
                "Built:", f"{build.get('created')} by {build.get('method')} from profile {build.get('profile')}"
            )
            iso = build.get('iso') or {}
            if iso.get('filename'):
                table.add_row("ISO:", f"{iso['filename']} ({str(iso.get('sha256'))[:12]}...)")
            adare = build.get('adare') or {}
            table.add_row("Setup / ADARE:", f"{build.get('setup')} / {adare.get('version')} ({adare.get('commit')})")
        else:
            table.add_row("Built:", Text("unknown (no build record)", style="yellow"))
        packages = record.get('packages')
        if packages:
            table.add_row("Packages:", f"{packages.get('count')} ({packages.get('file')})")
        for entry in record.get('published') or []:
            table.add_row("Published:", str(entry.get('url')))
        checks = record.get('checks') or []
        if checks:
            last = checks[-1]
            table.add_row("Last check:", f"{last.get('run')}: {last.get('result')} ({last.get('date')})")


def print_vm_or_instance_info(vm_or_instance_id: str, formatter=None, output_file=None, dual_output=False):
    """Print detailed information about a VM or instance (auto-detected).

    Accepts a base-VM ID or name, or a VM-instance ID or name. Raises
    ``VMNotFoundError`` (exit 3 at the CLI boundary) when nothing matches.
    """
    from adare.backend.vm.resolve import resolve_vm_target
    from adare.frontend.terminal.vm_instances import print_vm_instance_info

    # Get formatter if not provided
    if formatter is None:
        from adare.run import get_formatter_from_context

        formatter, output_file, dual_output = get_formatter_from_context()

    target = resolve_vm_target(vm_or_instance_id)
    if target.kind == 'instance':
        print_vm_instance_info(target.id, formatter, output_file, dual_output)
        return

    vm_info = get_vm_info(target.id)
    if vm_info:
        from adare.backend.vm.image_record import record_of

        found = record_of(target.id)
        vm_info['image_record'] = found[1] if found else None
        # Check if structured output is needed
        if dual_output or formatter.format_type.value != 'rich':
            structured_data = {
                'type': 'vm',
                'name': vm_info['name'],
                'id': vm_info['id'],
                'description': vm_info.get('description'),
                'file': vm_info['file'],
                'hash': vm_info['hash'],
                'use_snapshots': bool(vm_info.get('use_snapshots', False)),
                'snapshots': vm_info.get('snapshots', {}),
                'image': vm_info['image_record'],
            }
            formatter.print_or_save(structured_data, output_file, dual_output)

            if not dual_output:
                return

        # Printed directly, NOT wrapped in a Layout: a Layout crops its content
        # to the terminal height and silently drops whatever overflows, so a
        # short window hid snapshot rows without any indication.
        DefaultConsole().print(VMInfoPanel(vm_info))
        return

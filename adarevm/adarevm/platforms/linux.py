import dataclasses
import logging
import re
import subprocess

log = logging.getLogger(__name__)


@dataclasses.dataclass
class Window:
    id: int
    name: str
    x: int
    y: int
    width: int
    height: int
    hidden: bool = dataclasses.field(default=False)
    shadow: tuple[int, int, int, int] = dataclasses.field(default_factory=lambda: (0, 0, 0, 0))
    identifiers: list[str] = dataclasses.field(default_factory=list)

    @property
    def rect(self):
        return (
            self.x + self.shadow[0],
            self.y + self.shadow[1],
            self.width - self.shadow[0] - self.shadow[2],
            self.height - self.shadow[1] - self.shadow[3],
        )


def get_window_info(window_id):
    command = ["xwininfo", "-id", str(window_id)]
    output = subprocess.check_output(command).decode()
    lines = output.splitlines()
    name = ""
    x = y = width = height = -1
    for line in lines:
        if "Absolute upper-left X:" in line:
            x = int(line.split(":")[1].strip())
        elif "Absolute upper-left Y:" in line:
            y = int(line.split(":")[1].strip())
        elif "Width:" in line:
            width = int(line.split(":")[1].strip())
        elif "Height:" in line:
            height = int(line.split(":")[1].strip())
        elif "Window id:" in line:
            name = line.split(" ")[-1].strip()

    xprop_command = ["xprop", "-id", str(window_id)]
    output = subprocess.check_output(xprop_command).decode()
    hidden = "_NET_WM_STATE_HIDDEN" in output
    shadow = (0, 0, 0, 0)
    if "_GTK_FRAME_EXTENTS(CARDINAL)" in output:
        # GTK applications may have frame extents that we need to account for
        gtk_frame_extents = output.split("_GTK_FRAME_EXTENTS(CARDINAL) = ")[1].split('\n')[0].split(', ')
        shadow = tuple(int(extent) for extent in gtk_frame_extents)
    return Window(
        id=window_id, name=name, x=x, y=y, width=width, height=height, hidden=hidden, shadow=shadow, identifiers=[]
    )


def get_windows_by_search_string(search_string: str) -> list[Window]:
    try:
        window_ids = subprocess.check_output(["xdotool", "search", "--any", search_string]).decode().splitlines()
    except subprocess.CalledProcessError:
        log.warning(f"No windows found matching: {search_string}")
        return []

    window_ids = [int(window_id.strip(), 10) for window_id in window_ids if window_id.strip()]
    windows = []

    for window_id in window_ids:
        try:
            xwininfo_output = subprocess.check_output(["xwininfo", "-id", str(window_id)]).decode()
            xprop_output = subprocess.check_output(["xprop", "-id", str(window_id)]).decode()
        except subprocess.CalledProcessError:
            log.warning(f"Failed to get window info for ID {window_id}")
            continue

        if "IsViewable" not in xwininfo_output:
            log.debug(f"Window {window_id} is not viewable, skipping.")
            continue

        # Filter based on size
        if re.search(r"Width:\s+1\s*\n\s*Height:\s+1", xwininfo_output):
            log.debug(f"Window {window_id} is 1x1, skipping.")
            continue

        # Filter based on negative position
        if re.search(r"Absolute upper-left X:\s*-\d+", xwininfo_output) or re.search(
            r"Absolute upper-left Y:\s*-\d+", xwininfo_output
        ):
            log.debug(f"Window {window_id} is off-screen, skipping.")
            continue

        # Skip if it has SKIP_TASKBAR or SKIP_PAGER state
        if "_NET_WM_STATE_SKIP_TASKBAR" in xprop_output or "_NET_WM_STATE_SKIP_PAGER" in xprop_output:
            log.debug(f"Window {window_id} is skipping taskbar/pager, skipping.")
            continue

        # Skip if override redirect
        if "Override Redirect State: yes" in xwininfo_output:
            log.debug(f"Window {window_id} has override redirect, skipping.")
            continue

        log.info(f"Found valid window ID: {window_id}")
        windows.append(get_window_info(window_id))

    return windows


def get_os_info():
    """Get Linux OS information."""
    import subprocess

    info = {}

    try:
        # Get OS release info
        with open('/etc/os-release') as f:
            for line in f:
                line = line.strip()
                if '=' in line:
                    key, value = line.split('=', 1)
                    value = value.strip('"')
                    if key == 'NAME':
                        info['name'] = value
                    elif key == 'VERSION':
                        info['version'] = value
                    elif key == 'VERSION_ID':
                        info['version_id'] = value
    except FileNotFoundError:
        pass

    try:
        # Get kernel info
        result = subprocess.run(['uname', '-r'], capture_output=True, text=True)
        if result.returncode == 0:
            info['kernel'] = result.stdout.strip()
    except FileNotFoundError:
        pass

    try:
        # Get architecture
        result = subprocess.run(['uname', '-m'], capture_output=True, text=True)
        if result.returncode == 0:
            info['architecture'] = result.stdout.strip()
    except FileNotFoundError:
        pass

    return info


def detect_package_manager():
    """Detect which package manager is available, preferring dpkg for Debian and rpm for RedHat."""
    import os
    import subprocess

    # Check for Debian-based systems first
    if os.path.exists('/etc/debian_version'):
        try:
            subprocess.run(['which', 'dpkg'], capture_output=True, check=True)
            return 'dpkg'
        except (subprocess.CalledProcessError, FileNotFoundError):
            pass

    # Check for RedHat-based systems
    if os.path.exists('/etc/redhat-release'):
        try:
            subprocess.run(['which', 'rpm'], capture_output=True, check=True)
            return 'rpm'
        except (subprocess.CalledProcessError, FileNotFoundError):
            pass

    # Fallback to other package managers
    other_managers = ['pacman', 'zypper']

    for manager in other_managers:
        try:
            subprocess.run(['which', manager], capture_output=True, check=True)
            return manager
        except (subprocess.CalledProcessError, FileNotFoundError):
            continue

    return None


def get_installed_packages(manager=None):
    """Get list of installed packages using detected package manager."""
    import subprocess

    if manager is None:
        manager = detect_package_manager()

    if manager is None:
        return []

    packages = []

    try:
        if manager == 'dpkg':
            result = subprocess.run(['dpkg', '-l'], capture_output=True, text=True)
            if result.returncode == 0:
                packages = _parse_dpkg_output(result.stdout)

        elif manager in ('rpm', 'zypper'):  # zypper installs rpm packages, its own listing is a table for people
            result = subprocess.run(['rpm', '-qa'], capture_output=True, text=True)
            if result.returncode == 0:
                packages = _parse_rpm_output(result.stdout)

        elif manager == 'pacman':
            result = subprocess.run(['pacman', '-Q'], capture_output=True, text=True)
            if result.returncode == 0:
                packages = _parse_pacman_output(result.stdout)

    except subprocess.CalledProcessError as e:
        log.warning(f"Failed to get packages with {manager}: return code {e.returncode}")
    except FileNotFoundError as e:
        log.warning(f"Package manager {manager} not found: {e}")
    except Exception as e:
        log.warning(f"Unexpected error getting packages with {manager}: {e}")

    return packages


def _parse_dpkg_output(output):
    """Parse dpkg -l output."""
    packages = []
    for line in output.split('\n'):
        line = line.strip()
        if line.startswith('ii'):
            parts = line.split()
            if len(parts) >= 3:
                packages.append({'name': parts[1], 'version': parts[2]})
    return packages


def _parse_rpm_output(output):
    """Parse rpm -qa output."""
    packages = []
    for line in output.split('\n'):
        line = line.strip()
        if '-' in line:
            parts = line.rsplit('-', 2)
            if len(parts) >= 2:
                name = parts[0]
                version = '-'.join(parts[1:])
                packages.append({'name': name, 'version': version})
    return packages


def _parse_pacman_output(output):
    """Parse pacman -Q output."""
    packages = []
    for line in output.split('\n'):
        line = line.strip()
        parts = line.split()
        if len(parts) >= 2:
            packages.append({'name': parts[0], 'version': parts[1]})
    return packages

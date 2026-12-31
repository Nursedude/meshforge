"""Dependency management and deprecation fixes"""

import subprocess
import shutil
try:
    from rich.console import Console
    from rich.table import Table
    HAS_RICH = True
except ImportError:
    from utils.rich_fallback import Console, Table
    HAS_RICH = False

from utils.system import run_command, check_package_installed
from utils.logger import log, log_command
from utils.pip_install import ensure_pip, pip_install
from utils.requirements_floor import meshtastic_spec

console = Console()


class DependencyManager:
    """Manages system and Python dependencies"""

    # Known deprecated packages and their replacements
    DEPRECATED_PACKAGES = {
        'python-dev': 'python3-dev',
        'python-pip': 'python3-pip',
        'python-setuptools': 'python3-setuptools',
    }

    # Required system packages (includes pipx for isolated meshtastic CLI)
    REQUIRED_PACKAGES = [
        'python3',
        'python3-pip',
        'python3-dev',
        'python3-venv',
        'pipx',
        'git',
        'curl',
        'build-essential',
        'libssl-dev',
        'libffi-dev',
    ]

    # Required Python packages for the installer UI (not meshtastic - that uses pipx)
    REQUIRED_PYTHON_PACKAGES = [
        'click',
        'rich',
        'pyyaml',
        'requests',
        'psutil',
        'distro',
    ]

    # Packages that should be installed via pipx (isolated environments)
    PIPX_PACKAGES = [
        'meshtastic',
    ]

    def __init__(self):
        self.issues = []

    def check_all(self):
        """Check all dependencies"""
        self.issues = []

        self.check_system_packages()
        self.check_python_packages()
        self.check_pipx_packages()
        self.check_deprecated_packages()
        self.check_permissions()

        return self.issues

    def check_pipx_packages(self):
        """Check packages that should be installed via pipx"""
        log("Checking pipx packages")

        # First check if pipx is available
        if not shutil.which('pipx'):
            self.issues.append("pipx not installed (required for meshtastic CLI)")
            return

        result = run_command('pipx list')

        if result['success']:
            output = result['stdout'].lower()
            for package in self.PIPX_PACKAGES:
                if package.lower() not in output:
                    self.issues.append(f"Missing pipx package: {package} (install with: pipx install {package})")

    def check_system_packages(self):
        """Check required system packages"""
        log("Checking system packages")

        for package in self.REQUIRED_PACKAGES:
            if not check_package_installed(package):
                self.issues.append(f"Missing system package: {package}")

    def check_python_packages(self):
        """Check required Python packages"""
        log("Checking Python packages")

        # pip itself must exist before we can inspect installed packages. This
        # checker was historically pip-dependent: when pip was absent
        # `pip3 list` failed, the success guard was skipped, and NO issue was
        # recorded — a clean report while pip was missing (the exact fresh-user
        # failure). Probe pip read-only (allow_apt=False — a checker must never
        # apt-install) and surface its absence explicitly.
        if not ensure_pip('python3', allow_apt=False).ok:
            self.issues.append(
                "pip is not available for python3 — install with: "
                "sudo apt install -y python3-pip"
            )
            return

        result = run_command('pip3 list --format=json')

        if result['success']:
            import json
            try:
                installed = json.loads(result['stdout'])
                installed_names = [pkg['name'].lower() for pkg in installed]

                for package in self.REQUIRED_PYTHON_PACKAGES:
                    if package.lower() not in installed_names:
                        self.issues.append(f"Missing Python package: {package}")
            except json.JSONDecodeError:
                self.issues.append("Could not parse pip list output")

    def check_deprecated_packages(self):
        """Check for deprecated packages"""
        log("Checking for deprecated packages")

        for old_pkg, new_pkg in self.DEPRECATED_PACKAGES.items():
            if check_package_installed(old_pkg):
                self.issues.append(f"Deprecated package installed: {old_pkg} (use {new_pkg} instead)")

    def check_permissions(self):
        """Check GPIO/SPI permissions"""
        log("Checking GPIO/SPI permissions")

        # Check if user is in required groups
        result = run_command('groups')
        if result['success']:
            groups = result['stdout'].strip().split()

            required_groups = ['gpio', 'spi', 'i2c', 'dialout']
            for group in required_groups:
                if group not in groups:
                    self.issues.append(f"User not in {group} group")

        # Check if SPI is enabled
        import os
        config_files = ['/boot/config.txt', '/boot/firmware/config.txt']

        spi_enabled = False
        for config_file in config_files:
            if os.path.exists(config_file):
                with open(config_file, 'r') as f:
                    content = f.read()
                    if 'dtparam=spi=on' in content:
                        spi_enabled = True
                        break

        if not spi_enabled:
            self.issues.append("SPI not enabled in config.txt")

    def fix_all(self):
        """Fix all dependency issues"""
        log("Fixing dependency issues")

        self.fix_system_packages()
        self.fix_python_packages()
        self.fix_pipx_packages()
        self.fix_deprecated_packages()

        console.print("\n[bold green]Dependency fixes completed![/bold green]")

    def fix_pipx_packages(self):
        """Install missing pipx packages"""
        console.print("\n[cyan]Installing pipx packages (isolated environments)...[/cyan]")

        # Ensure pipx is available
        if not shutil.which('pipx'):
            console.print("[yellow]pipx not found, installing...[/yellow]")
            result = run_command('apt-get install -y pipx')
            log_command('apt-get install pipx', result)
            if not result['success']:
                console.print("[red]Failed to install pipx[/red]")
                return

        # Ensure pipx path
        run_command('pipx ensurepath')

        for package in self.PIPX_PACKAGES:
            console.print(f"  Installing {package} via pipx...")
            # Check if already installed
            check_result = run_command('pipx list')
            if check_result['success'] and package.lower() in check_result['stdout'].lower():
                console.print(f"  [green]{package} already installed[/green]")
                # Upgrade instead
                result = run_command(f"pipx install --force '{meshtastic_spec()}'"
                                     if package == 'meshtastic' else f'pipx upgrade {package}')
                log_command(f'pipx upgrade {package}', result)
            else:
                # Install with [cli] extras for meshtastic
                pkg_spec = f'"{meshtastic_spec("cli")}"' if package == 'meshtastic' else package
                result = run_command(f'pipx install {pkg_spec} --force')
                log_command(f'pipx install {pkg_spec}', result)

                if result['success']:
                    console.print(f"  [green]✓ {package} installed[/green]")
                else:
                    console.print(f"  [red]✗ Failed to install {package}[/red]")
                    # Try without extras
                    if '[cli]' in pkg_spec:
                        console.print(f"  [yellow]Retrying without extras...[/yellow]")
                        result = run_command(f'pipx install {package} --force')
                        if result['success']:
                            console.print(f"  [green]✓ {package} installed[/green]")

    def fix_system_packages(self):
        """Install missing system packages"""
        console.print("\n[cyan]Installing missing system packages...[/cyan]")

        missing = [pkg for pkg in self.REQUIRED_PACKAGES if not check_package_installed(pkg)]

        if missing:
            packages_str = ' '.join(missing)
            result = run_command(f'apt-get install -y {packages_str}')
            log_command(f'apt-get install {packages_str}', result)

            if result['success']:
                console.print(f"[green]Installed: {packages_str}[/green]")
            else:
                console.print(f"[red]Failed to install: {packages_str}[/red]")

    def fix_python_packages(self):
        """Install missing Python packages for the installer UI"""
        console.print("\n[cyan]Installing missing Python packages...[/cyan]")

        # Install UI dependencies via the ONE hardened helper (meshtastic uses
        # pipx separately): ensure_pip first, single PEP 668 decision, return
        # code CHECKED. A real per-package failure is surfaced honestly (red ✗
        # with detail) instead of the old "may be system package" reclassify
        # that hid genuine failures (honest_failure_modes: error must not read
        # as benign).
        result = pip_install(self.REQUIRED_PYTHON_PACKAGES, python='python3', upgrade=True)
        log_command('pip install UI packages', {'success': result.ok, 'stdout': result.stdout,
                                                'stderr': result.stderr})

        if result.ok:
            console.print("[green]Python packages installed/updated[/green]")
        else:
            console.print(f"[yellow]Batch install failed: {result.detail}[/yellow]")
            console.print("[yellow]Checking each package individually...[/yellow]")
            for pkg in self.REQUIRED_PYTHON_PACKAGES:
                r = pip_install([pkg], python='python3')
                if r.ok:
                    console.print(f"  [green]✓ {pkg}[/green]")
                else:
                    console.print(f"  [red]✗ {pkg}: {r.detail}[/red]")

    def fix_deprecated_packages(self):
        """Remove deprecated packages and install replacements"""
        console.print("\n[cyan]Fixing deprecated packages...[/cyan]")

        for old_pkg, new_pkg in self.DEPRECATED_PACKAGES.items():
            if check_package_installed(old_pkg):
                # Remove old package
                result = run_command(f'apt-get remove -y {old_pkg}')
                log_command(f'apt-get remove {old_pkg}', result)

                if result['success']:
                    console.print(f"[green]Removed deprecated package: {old_pkg}[/green]")

                # Install new package
                result = run_command(f'apt-get install -y {new_pkg}')
                log_command(f'apt-get install {new_pkg}', result)

                if result['success']:
                    console.print(f"[green]Installed replacement: {new_pkg}[/green]")

    def show_dependency_table(self):
        """Display dependency status table"""
        table = Table(title="Dependency Status", show_header=True, header_style="bold magenta")
        table.add_column("Package", style="cyan")
        table.add_column("Status", style="green")
        table.add_column("Type", style="yellow")

        # System packages
        for package in self.REQUIRED_PACKAGES:
            status = "✓ Installed" if check_package_installed(package) else "✗ Missing"
            table.add_row(package, status, "System")

        # Python packages — render pip's absence explicitly rather than leaving
        # the rows silently empty (the table is a status surface; a blank for a
        # missing pip reads as "all fine").
        if not ensure_pip('python3', allow_apt=False).ok:
            for package in self.REQUIRED_PYTHON_PACKAGES:
                table.add_row(package, "⚠ pip unavailable", "Python")
        else:
            result = run_command('pip3 list --format=json')
            if result['success']:
                import json
                try:
                    installed = json.loads(result['stdout'])
                    installed_names = [pkg['name'].lower() for pkg in installed]

                    for package in self.REQUIRED_PYTHON_PACKAGES:
                        status = "✓ Installed" if package.lower() in installed_names else "✗ Missing"
                        table.add_row(package, status, "Python")
                except json.JSONDecodeError:
                    pass

        # Pipx packages (isolated environments)
        pipx_result = run_command('pipx list')
        if pipx_result['success']:
            pipx_output = pipx_result['stdout'].lower()
            for package in self.PIPX_PACKAGES:
                status = "✓ Installed (pipx)" if package.lower() in pipx_output else "✗ Missing"
                table.add_row(package, status, "Pipx (isolated)")
        else:
            for package in self.PIPX_PACKAGES:
                table.add_row(package, "⚠ pipx not available", "Pipx (isolated)")

        console.print(table)

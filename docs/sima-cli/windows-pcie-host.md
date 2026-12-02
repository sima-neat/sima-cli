# Install Neat PCIe Host on Windows

Install the Windows PCIe host release with one `sima-cli` command. The release
manifest identifies the matching Scheduler and Core MSI packages, their install
order, versions, and checksums. `sima-cli` downloads and verifies the complete
set before passing each native package to Windows Installer.

This page covers only the `sima-cli` command. For prerequisites, card
enrollment, verification, and recovery, follow
[Install PCIe Host](/getting-started/neat-library/pcie-host).

Run the command from PowerShell after installing the Platform PCIe package with
`sima-cli install drivers/windows`, the x64 GStreamer MSVC runtime, and, unless
you use `--native-only`, 64-bit Python 3.14. From a PowerShell window that is not
elevated, you approve one Windows administrator prompt for the machine-wide
Scheduler and Core MSI packages: one elevated step installs Scheduler and then
Core, and does not start Core if Scheduler fails. Only that step is elevated;
the CLI, managed Python environment, and customer skills remain in the current
user's session and profile. Run the command from an interactive PowerShell window so Windows can
present that approval prompt; a window opened with Run as administrator needs
no prompt.

```powershell
sima-cli neat install core/pciehost/windows/amd64@v<Neat version>
```

Replace `<Neat version>` with a Neat release that publishes the Windows host
packages; it is the same release tag as the Ubuntu host packages use.

Before starting either MSI, `sima-cli` checks the Windows OpenSSH tools, the
running Platform service, GStreamer, and a compatible Python version,
architecture, pip, and wheel tags (a free-threaded Python does not accept the
wheel). It stops without changing the native install if a prerequisite is
missing. By default, `sima-cli` creates or reuses
`%USERPROFILE%\pyneatpcie`, installs the matching `pyneatpcie` wheel there, and
checks its version and import. Use `--python-executable <path>` to select a
different application environment or `--native-only` for a C++-only install.

After Windows Installer completes, the CLI runs the installed host doctor and
syncs the package-matched `neat-pcie-application-builder` skill into the current
user's Codex and Claude skill directories. Before either MSI runs, the CLI also
checks that this skill ID is unclaimed or is already registered to the same
installed package path. A skill from another source, or an unregistered skill
directory with the same ID, is left untouched and stops the installation.
Repeating the package install may replace only the skill registered to that same
package path.

Last, as the Ubuntu installer runs `pcie-setup.sh`, the CLI runs the installed
`pcie-setup.cmd` in the same window, with that window's privileges, also with
`--native-only`. It sets up passwordless SSH to each card and may ask for the
card password. To skip it, set `$env:SIMAPCIE_SKIP_SETUP = "1"` before the
command; a session without interactive input also skips it, because a first
enrollment needs the password. A skipped step prints the command to run later.
If the step fails, the installed packages are kept, the receipt state is
`setup-failed`, the command exits with a non-zero code, and it prints the
command that runs the step again.

Repeating the command runs the same checks and repairs, in the same order,
each MSI that is already installed: `sima-cli` passes it to Windows Installer
with `/fomus`, which reinstalls files that are missing or older than the
release's and rewrites the package's registry entries and shortcuts; files that
are present and current are left alone. If a file that needs replacing is in
use, Windows Installer may ask for a restart, so close running PCIe applications
before you repeat the command. A newer
release upgrades the packages in place and replaces the older release's
registry receipt. Windows Installer does not downgrade a package in place; to
install an older release, remove the installed one as described below, then
install the older one. The Python package is left in place only when
it was installed from this release's wheel and still imports; otherwise
`sima-cli` reinstalls the wheel. If a native package or pip step fails, correct
the reported problem; if Windows Installer requests a restart, the command exits
with code `3010` and you restart Windows. Then run the retry command that
`sima-cli` prints: it names the exact release this run resolved, so the retry
cannot pick up a different one. The installer reports any native packages that
completed before the failure.
Windows Installer error `1625` means the package was rejected by the host's
application-control policy. The Neat MSI packages and the DLLs and Python
extension module in the first release are not code-signed. `sima-cli` downloads
them over HTTPS from the release channel, verifies each package's SHA-256
checksum after download and again before starting Windows Installer or pip
(from a window that is not elevated, both before the approval prompt and inside
the elevated step), and stops if a package no longer matches. A corporate application-control policy may block
unsigned binaries; ask the Windows administrator to review that policy.
`sima-cli` does not disable any Windows security control.
If Windows Installer cannot be started, `sima-cli` reports the attempted package,
permissions guidance, and the intended installer-log location.

When it installs the release, `sima-cli` records each MSI's product code in its
registry receipt. One command uses those codes to uninstall Core and then
Scheduler in one elevated step, under one administrator prompt, and then removes
the receipt:

```powershell
sima-cli packages list
sima-cli packages remove gh:sima-neat/core/pciehost/windows/amd64 --version INSTALLED_VERSION --yes
```

Replace `INSTALLED_VERSION` with the exact value shown by `packages list`. A
package that is already absent counts as removed. If Windows Installer fails,
Scheduler is not removed while Core remains, the receipt is kept with the state
`remove-failed`, and the same command can be run again. Exit code `3010` means
both packages were removed and Windows must restart to finish.

The command does not delete the current user's Python package, managed Python
environment, or synced customer skill; it prints the commands that remove them:

```powershell
& "$env:USERPROFILE\pyneatpcie\Scripts\python.exe" -m pip uninstall -y pyneatpcie
sima-cli playbooks remove neat-pcie-application-builder --yes
```

`sima-cli` finds the packages through its receipt in
`%USERPROFILE%\.sima-cli\registry.json`, so remove them before you remove
`sima-cli` or that folder. If the receipt is gone, either run the install
command for the installed release again, which restores the receipt, and then
remove the packages as above; or uninstall `sima-pcie-host` and then
`simaai-scheduler-pcie-host` under Settings > Apps > Installed apps. If you
deleted the whole `%USERPROFILE%\.sima-cli` folder, the install command stops
first with a message that the skill already exists outside the sima-cli
registry; delete the skill folders that the message names, then run the
install command again.

The receipt belongs to the Windows account that ran the install; the packages
are installed for the whole machine. Another account runs the same install
command to get its own receipt, Python environment, skill and card SSH key;
this repairs the packages instead of installing them again. Before it uninstalls
a package, `sima-cli packages remove` reads the other accounts' receipts in its
elevated step. It keeps every package that another account's receipt records,
or might record because that receipt cannot be read, names those accounts, and
removes only the current account's receipt. The last account to remove its
receipt uninstalls the packages.

## Install from an offline bundle

A host without internet access installs the release from a copy of the Windows
offline bundle. [Install PCIe Host](/getting-started/neat-library/pcie-host)
describes how to download the bundle on a connected computer and install its
prerequisites and `sima-cli` on the host. Copy the bundle to a local disk of the
host: the installer logs are written beside its packages. Then run, in the
folder that holds the bundle's `metadata.json`:

```powershell
sima-cli install -m .\metadata.json
```

`sima-cli` installs the files in that folder. It downloads nothing and does not
check for a newer `sima-cli`. Before the first MSI, it runs the prerequisite
checks described above and checks every file of the bundle against the SHA-256
in `metadata.json`; if a file is missing or changed, it names the file and
installs nothing, and you copy the bundle again. pip installs `pyneatpcie`, and
each dependency that is missing or at another version, from the bundle only. It
uses no package index and no pip configuration file, and installs only files
whose SHA-256 the bundle lists. A dependency already installed at the bundle's
version is kept as it is, without checking its files. An upgrade sets the
dependencies to the newer bundle's versions.

Everything else works as described above, with the same receipt:
`--python-executable`, `--native-only` and the setup step; repeat the command
to repair, run it from a newer bundle to upgrade, and remove the release with
`sima-cli packages remove`. If a step fails, correct the reported problem and
rerun the same command. Other `sima-cli` commands still try to check for a
newer `sima-cli` and continue when they cannot; to skip that check, set
`$env:SIMA_CLI_CHECK_FOR_UPDATE = "0"` first.

The bundle does not contain the SiMa Platform Windows driver package, which
`sima-cli install drivers/windows` installs on a connected host. Download it on
the connected computer with your SiMa.ai login. The command saves the package's
files without installing them, on any operating system:

```text
sima-cli install drivers/windows --download-only -d platform
```

Copy the `platform` folder to the host, and install it before the bundle: run
its `install.bat` from a Command Prompt started as administrator.

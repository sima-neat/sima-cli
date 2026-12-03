# sima-cli Command Reference

Generated Markdown reference documentation for the sima-cli command line interface.

## Installation

For most users, install the latest official release from the public installer URL for your operating system.

### Linux, macOS, and DevKit

Run the installer from a terminal:

```bash
curl -fsSL https://artifacts.neat.sima.ai/sima-cli/linux-mac.sh | bash
```

After installation, open a new terminal or reload your shell profile, then verify the install:

```bash
sima-cli --version
```

### Windows PowerShell

Download and run the Windows installer from PowerShell:

```powershell
Invoke-WebRequest https://artifacts.neat.sima.ai/sima-cli/windows.bat -OutFile windows.bat
.\windows.bat
```

After installation, open a new Command Prompt or PowerShell window, then verify the install:

```powershell
sima-cli --version
```

If a new window would run another `sima-cli`, the installer prints a warning that names that copy and the full path to run the new one meanwhile. Windows searches the system PATH before the user PATH. Uninstall the other copy or remove its folder from that PATH. If it is another account's `.sima-cli-env\Scripts`, run `windows.bat` in that account from an administrator window, which moves the entry to that account's user PATH. `where.exe sima-cli` lists every copy in the order Windows searches them.

To update `sima-cli`, or to switch between the PyPI release and a branch build, run the installer again; see the next section for branch builds. On Windows, `sima-cli selfupdate` and the update prompt print a `pip` command instead of updating in place. To see which version a new window runs, open one and run `sima-cli --version`.

To remove `sima-cli`, first remove the packages it installed with Windows Installer, such as the Windows PCIe host packages, with `sima-cli packages remove`. Then run:

```powershell
.\windows.bat uninstall
```

This removes `%USERPROFILE%\.sima-cli-env` and its PATH entries. While such packages are still recorded, it stops and lists the command that removes each one; `.\windows.bat uninstall --force` removes `sima-cli` anyway. Your sign-in, package receipts and settings stay in `%USERPROFILE%\.sima-cli`; delete that folder to remove them too. Python is not removed.

### Advanced: choose a branch or release

Use `install.py` only when you need to choose a specific tested branch build or release instead of installing the latest official PyPI release.

On Linux, macOS, or DevKit:

```bash
curl -fsSL https://artifacts.neat.sima.ai/sima-cli/install.py -o sima-cli-install.py
python3 sima-cli-install.py
```

Install a specific branch or release:

```bash
python3 sima-cli-install.py feature/my-branch latest
python3 sima-cli-install.py v2.1.6 latest
```

On Windows PowerShell:

```powershell
Invoke-WebRequest https://artifacts.neat.sima.ai/sima-cli/install.py -OutFile sima-cli-install.py
python .\sima-cli-install.py
```

To install a specific branch or release:

```powershell
python .\sima-cli-install.py feature/my-branch latest
python .\sima-cli-install.py v2.1.6 latest
```

Release tags such as `v2.1.6` install from public PyPI. Branch names install tested artifacts from `artifacts.neat.sima.ai/sima-cli`.

Public PyPI releases can also be installed directly:

```bash
pip install sima-cli
```

## Guides

| Guide | Description |
| --- | --- |
| [Boot Image and Netboot Operations](guides/boot-image-and-netboot.md) | Prepare local or downloaded images, configure remote netboot safely, recover from address changes, and prepare eMMC for flashing with `sima-cli bootimg`. |
| [SDK Setup and Extension Management](guides/sdk-setup.md) | Choose optional SDK services, browser VS Code extensions, and the Model Compiler installation source when running `sima-cli sdk setup`. |
| [System Update Operations](guides/system-updates.md) | Use daily builds, signed eLxr 3.0 SWU bundles, A/B inspection, storage staging, and persistent-overlay handling with `sima-cli update`. |
| [Neat SDK Networking Setup](sdk-networking/index.md) | The Neat SDK, also known as the Neat Development Environment, runs inside a Docker container. `sima-cli sdk setup` creates the container, prepares the host workspace mount, starts Insight when enabled, and publishes the container ports that the host browser and a DevKit use during development. |
| [Roll Back SDK Network Changes](sdk-networking/rollback.md) | Use rollback when you want to inspect or undo Linux host networking changes made by SDK setup or network repair. |
| [Troubleshoot SDK Networking](sdk-networking/troubleshooting.md) | Use the network doctor when the SDK container, Insight UI, DevKit SSH, RTSP, WebRTC video, or workspace sync does not behave as expected. |
| [Install Neat PCIe Host on Windows](windows-pcie-host.md) | Install the Windows PCIe host release with one `sima-cli` command. The release manifest identifies the matching Scheduler and Core MSI packages, their install order, versions, and checksums. `sima-cli` downloads and verifies the complete set before passing each native package to Windows Installer. |

## Top-Level Commands

| Command | Description |
| --- | --- |
| [`sima-cli appzoo`](commands/sima-cli-appzoo.md) | Access sample apps from the App Zoo. |
| [`sima-cli bootimg`](commands/sima-cli-bootimg.md) | Prepare a bootable image for the SiMa DevKit. |
| [`sima-cli cloudex`](commands/sima-cli-cloudex.md) | Connect to a DevKit allocated to you over an encrypted tunnel. |
| [`sima-cli device`](commands/sima-cli-device.md) | Discover nearby SiMa.ai devices on the local network. |
| [`sima-cli download`](commands/sima-cli-download.md) | Download a file or a whole folder from a given URL. |
| [`sima-cli install`](commands/sima-cli-install.md) | Install SiMa packages. |
| [`sima-cli login`](commands/sima-cli-login.md) | Authenticate with the SiMa Developer Portal. |
| [`sima-cli logout`](commands/sima-cli-logout.md) | Log out by deleting cached credentials and config files. |
| [`sima-cli mla`](commands/sima-cli-mla.md) | Machine Learning Accelerator Utilities. |
| [`sima-cli models`](commands/sima-cli-models.md) | Browse and download Model Registry artifacts from production by default. |
| [`sima-cli modelzoo`](commands/sima-cli-modelzoo.md) | Access models from the Model Zoo. |
| [`sima-cli neat`](commands/sima-cli-neat.md) | Discover, download, and install Neat build artifacts. |
| [`sima-cli network`](commands/sima-cli-network.md) | Setup Network IP address on the DevKit |
| [`sima-cli nvme`](commands/sima-cli-nvme.md) | Perform NVMe operations on Modalix SoM and DVT DevKits with NVMe storage. |
| [`sima-cli packages`](commands/sima-cli-packages.md) | Manage sima-cli package registry (list, inspect, clean, etc.) |
| [`sima-cli palette`](commands/sima-cli-palette.md) | Discover, download, and install Neat build artifacts. |
| [`sima-cli peripherals`](commands/sima-cli-peripherals.md) | Show the cameras and microphones plugged into this DevKit. |
| [`sima-cli playbooks`](commands/sima-cli-playbooks.md) | Install and manage playbooks (Codex/Claude). |
| [`sima-cli sdcard`](commands/sima-cli-sdcard.md) | Prepare the SD Card as a data storage device for MLSoc DevKit or Modalix Early Access Unit |
| [`sima-cli sdk`](commands/sima-cli-sdk.md) | Manage and launch SiMa SDK container environments. |
| [`sima-cli selfupdate`](commands/sima-cli-selfupdate.md) | Update sima-cli manually from PyPI or a direct wheel URL. |
| [`sima-cli serial`](commands/sima-cli-serial.md) | Connect to the UART serial console of the DevKit. |
| [`sima-cli update`](commands/sima-cli-update.md) | Update a SiMa DevKit, remote device, or Linux PCIe host. |

## Complete Command List

- [`sima-cli`](commands/sima-cli.md)
- [`sima-cli appzoo`](commands/sima-cli-appzoo.md)
- [`sima-cli bootimg`](commands/sima-cli-bootimg.md)
- [`sima-cli cloudex`](commands/sima-cli-cloudex.md)
- [`sima-cli device`](commands/sima-cli-device.md)
- [`sima-cli download`](commands/sima-cli-download.md)
- [`sima-cli install`](commands/sima-cli-install.md)
- [`sima-cli login`](commands/sima-cli-login.md)
- [`sima-cli logout`](commands/sima-cli-logout.md)
- [`sima-cli mla`](commands/sima-cli-mla.md)
- [`sima-cli models`](commands/sima-cli-models.md)
- [`sima-cli modelzoo`](commands/sima-cli-modelzoo.md)
- [`sima-cli neat`](commands/sima-cli-neat.md)
- [`sima-cli network`](commands/sima-cli-network.md)
- [`sima-cli nvme`](commands/sima-cli-nvme.md)
- [`sima-cli packages`](commands/sima-cli-packages.md)
- [`sima-cli palette`](commands/sima-cli-palette.md)
- [`sima-cli peripherals`](commands/sima-cli-peripherals.md)
- [`sima-cli playbooks`](commands/sima-cli-playbooks.md)
- [`sima-cli sdcard`](commands/sima-cli-sdcard.md)
- [`sima-cli sdk`](commands/sima-cli-sdk.md)
- [`sima-cli selfupdate`](commands/sima-cli-selfupdate.md)
- [`sima-cli serial`](commands/sima-cli-serial.md)
- [`sima-cli update`](commands/sima-cli-update.md)
- [`sima-cli appzoo clone`](commands/sima-cli-appzoo-clone.md)
- [`sima-cli appzoo describe`](commands/sima-cli-appzoo-describe.md)
- [`sima-cli appzoo get`](commands/sima-cli-appzoo-get.md)
- [`sima-cli appzoo list`](commands/sima-cli-appzoo-list.md)
- [`sima-cli cloudex connect`](commands/sima-cli-cloudex-connect.md)
- [`sima-cli cloudex disconnect`](commands/sima-cli-cloudex-disconnect.md)
- [`sima-cli cloudex list`](commands/sima-cli-cloudex-list.md)
- [`sima-cli cloudex login`](commands/sima-cli-cloudex-login.md)
- [`sima-cli cloudex logout`](commands/sima-cli-cloudex-logout.md)
- [`sima-cli cloudex power-cycle`](commands/sima-cli-cloudex-power-cycle.md)
- [`sima-cli cloudex update`](commands/sima-cli-cloudex-update.md)
- [`sima-cli device discover`](commands/sima-cli-device-discover.md)
- [`sima-cli mla meminfo`](commands/sima-cli-mla-meminfo.md)
- [`sima-cli models branches`](commands/sima-cli-models-branches.md)
- [`sima-cli models download`](commands/sima-cli-models-download.md)
- [`sima-cli models list`](commands/sima-cli-models-list.md)
- [`sima-cli modelzoo describe`](commands/sima-cli-modelzoo-describe.md)
- [`sima-cli modelzoo get`](commands/sima-cli-modelzoo-get.md)
- [`sima-cli modelzoo list`](commands/sima-cli-modelzoo-list.md)
- [`sima-cli neat artifacts`](commands/sima-cli-neat-artifacts.md)
- [`sima-cli neat download`](commands/sima-cli-neat-download.md)
- [`sima-cli neat install`](commands/sima-cli-neat-install.md)
- [`sima-cli neat sdk`](commands/sima-cli-neat-sdk.md)
- [`sima-cli packages build`](commands/sima-cli-packages-build.md)
- [`sima-cli packages list`](commands/sima-cli-packages-list.md)
- [`sima-cli packages remove`](commands/sima-cli-packages-remove.md)
- [`sima-cli packages show`](commands/sima-cli-packages-show.md)
- [`sima-cli palette artifacts`](commands/sima-cli-palette-artifacts.md)
- [`sima-cli palette download`](commands/sima-cli-palette-download.md)
- [`sima-cli palette install`](commands/sima-cli-palette-install.md)
- [`sima-cli palette sdk`](commands/sima-cli-palette-sdk.md)
- [`sima-cli peripherals describe`](commands/sima-cli-peripherals-describe.md)
- [`sima-cli peripherals list`](commands/sima-cli-peripherals-list.md)
- [`sima-cli playbooks apply`](commands/sima-cli-playbooks-apply.md)
- [`sima-cli playbooks delete`](commands/sima-cli-playbooks-delete.md)
- [`sima-cli playbooks describe`](commands/sima-cli-playbooks-describe.md)
- [`sima-cli playbooks install`](commands/sima-cli-playbooks-install.md)
- [`sima-cli playbooks list`](commands/sima-cli-playbooks-list.md)
- [`sima-cli playbooks remove`](commands/sima-cli-playbooks-remove.md)
- [`sima-cli playbooks update`](commands/sima-cli-playbooks-update.md)
- [`sima-cli sdk doctor`](commands/sima-cli-sdk-doctor.md)
- [`sima-cli sdk elxr`](commands/sima-cli-sdk-elxr.md)
- [`sima-cli sdk ls`](commands/sima-cli-sdk-ls.md)
- [`sima-cli sdk model`](commands/sima-cli-sdk-model.md)
- [`sima-cli sdk mpk`](commands/sima-cli-sdk-mpk.md)
- [`sima-cli sdk neat`](commands/sima-cli-sdk-neat.md)
- [`sima-cli sdk network`](commands/sima-cli-sdk-network.md)
- [`sima-cli sdk remove`](commands/sima-cli-sdk-remove.md)
- [`sima-cli sdk ros2`](commands/sima-cli-sdk-ros2.md)
- [`sima-cli sdk run`](commands/sima-cli-sdk-run.md)
- [`sima-cli sdk setup`](commands/sima-cli-sdk-setup.md)
- [`sima-cli sdk start`](commands/sima-cli-sdk-start.md)
- [`sima-cli sdk stop`](commands/sima-cli-sdk-stop.md)
- [`sima-cli sdk yocto`](commands/sima-cli-sdk-yocto.md)
- [`sima-cli sdk doctor network`](commands/sima-cli-sdk-doctor-network.md)
- [`sima-cli sdk network repair`](commands/sima-cli-sdk-network-repair.md)
- [`sima-cli sdk network rollback`](commands/sima-cli-sdk-network-rollback.md)

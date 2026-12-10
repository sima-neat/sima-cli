# Install Neat PCIe Host on Windows

Install, upgrade, or uninstall the Neat PCIe host packages on Windows.

For prerequisites, checks, and troubleshooting, see
[Install PCIe Host](/getting-started/neat-library/pcie-host).

## Install, repair, or upgrade

Close any running PCIe applications, then run this command in PowerShell:

```powershell
sima-cli neat install core/pciehost/windows/amd64@v<Neat version>
```

Replace `<Neat version>` with a Neat release that includes Windows host packages.
Approve the Windows administrator prompt. Enter the card password if asked.

To repair the installation, run the command again. To upgrade, use a newer
version. To go back to an older version, uninstall first.

Add an option if you need it:

- `--native-only`: Install C++ support only, without Python.
- `--python-executable <path>`: Use your own `python.exe` instead of the one in
  `%USERPROFILE%\pyneatpcie`.

If you see code `3010`, restart Windows and run the same command again.
Code `1625` means a Windows policy blocked the package. Ask your Windows
administrator for help.

## Uninstall

1. Remove the packages. Replace `INSTALLED_VERSION` with the version that
   `packages list` shows. Restart Windows if asked.

   ```powershell
   sima-cli packages list
   sima-cli packages remove gh:sima-neat/core/pciehost/windows/amd64 --version INSTALLED_VERSION --yes
   ```

2. Remove the Python package and the coding agent skill. Step 1 prints the exact
   commands for your setup. For a default installation, they are:

   ```powershell
   & "$env:USERPROFILE\pyneatpcie\Scripts\python.exe" -m pip uninstall -y pyneatpcie
   sima-cli playbooks remove neat-pcie-application-builder --yes
   ```

If more than one Windows account installed the packages, uninstall from each
account. The packages are removed with the last one.

If `packages list` no longer shows the package, open
**Settings > Apps > Installed apps**. Uninstall `sima-pcie-host`, then
`simaai-scheduler-pcie-host`.

# `sima-cli update`

Update a SiMa DevKit, remote device, or Linux PCIe host.

Parent command: [`sima-cli`](./sima-cli.md)

## Usage

```bash
sima-cli update [OPTIONS] [VERSION_OR_URL]
```

## Options

| Name | Description |
| --- | --- |
| `-v, --version` | Specify version string (e.g., '1.7.0', 'ga', 'beta', or a direct firmware URL). Default is GA if not specifiedOverrides positional argument if both are given. |
| `--ip` | Target device IP address for remote firmware update. |
| `-y, --yes` | Assume yes for update confirmation prompts and select the newest matching full-system build. |
| `-p, --passwd` | Password for remote board SSH or local ELXR sudo authentication. (default: edgeai) |
| `--flavor` | Firmware flavor: 'full' image supports NVMe and GUI on Modalix DevKit. This option is deprecated for 2.0 and above (default: auto) |
| `-f, --force` | If the internal mirror is unreachable, fall back to the external pre-release mirror (eLxr only). eLxr 3.0+ still verifies signed full-system bundles. On eLxr 2.1, this disables repository signature verification and, without --internal, selects the mirror directly. |
| `-t, --troot_only` | Update only tRoot for Yocto conversion or Modalix eLxr 3.0+ devices with --troot_file. Incompatible SPI firmware can prevent boot. OS rollback may not help and external recovery may be required. |
| `--dryrun` | For eLxr, preview an update, slot swap, or overlay reset without making changes. |
| `--inspect` | Show eLxr 3.0+ A/B slots and overlay customizations without updating (local or --ip). |
| `--reset-overlay` | Discard local overlay software and settings without updating firmware; reboot to use the clean system (eLxr 3.0+). |
| `--swap` | Select the available inactive eLxr 3.0+ slot for next boot; use --reboot to restart now. |
| `--verbose` | Show detailed overlay file categories during eLxr 3.0+ inspection or update, or error details with --spi-flash. |
| `--signing-cert` | SWUpdate PEM verification certificate, the signer's issuing CA or a self-signed signer: HTTP(S) URL or local file. Defaults to the board's /etc/swupdate/swupdate.crt, else the certificate for the selected channel when configured (eLxr 3.0+). |
| `--reboot` | Reboot after successful eLxr 3.0+ installation, slot selection, or overlay reset. |
| `--accept-troot-risk` | With --yes and eLxr --troot_only, acknowledge possible boot failure and external SPI recovery. |
| `--spi-flash` | Program the Modalix tRoot SPI flash through a Total Phase Aardvark adapter from a Windows, macOS or Linux PC, instead of updating a running board. |
| `--troot_file` | Use a local troot_blob.be with --spi-flash or eLxr --troot_only. Use a trusted, compatible image. The CLI cannot check the blob signature. |
| `--port` | With --spi-flash, the Aardvark port to use. Default: the only connected adapter. |
| `--no-verify` | With --spi-flash, skip reading the flash back to verify it. |
| `--retry` | With --spi-flash, SPI transfer retries before restarting from chip erase. (default: 10) |

## Arguments

| Name | Description |
| --- | --- |
| `VERSION_OR_URL` |  |

## Full Help

```text
Usage: sima-cli update [OPTIONS] [VERSION_OR_URL]

  Update a SiMa DevKit, remote device, or Linux PCIe host.

  This command downloads and applies system software updates across different
  SiMa environments (Modalix, MLSoC/Davinci, headless images, or remote
  devices accessible over the network). Updates may be installed directly on
  the device or pushed from a development host.

  eLxr 3.0+ uses signed full-system SWU bundles. Use --inspect for A/B state,
  --ip for remote updates, and --reboot to reboot after installation.

  For a Modalix eLxr 3.0+ board, preview a standalone SPI update with sima-cli
  update --troot_only --troot_file ./troot_blob.be --dryrun. Stop applications
  and keep power connected through verification. If the outcome is uncertain,
  do not reboot or retry. Save logs and contact support.

  Use --reset-overlay to discard local software and settings without updating
  firmware or switching slots. Save needed files first; the saved inventory
  contains metadata only. Reboot promptly, or add --reboot. Use --dryrun to
  preview.

  Use --swap to select the valid inactive slot without downloading an update.
  The current and target versions are shown before confirmation; --yes skips
  confirmation. Reboot separately to apply, or add --reboot to restart now.
  Shared data and overlay customizations persist and can override files in the
  selected version. Blank, invalid, pending, and unknown states are refused.

  Examples: sima-cli update --swap; sima-cli update --ip 192.168.6.5 --swap
  --reboot

  Use --spi-flash on a Windows, macOS or Linux PC to program the Modalix tRoot
  SPI flash through a Total Phase Aardvark I2C/SPI Host Adapter. sima-cli
  takes troot_blob.be from the release's minimal netboot archive (GA by
  default, -v to choose, -i for internal builds) or from --troot_file, then
  erases, writes and verifies the flash. It installs the Aardvark library and,
  on Linux, the USB udev rule after asking; on Windows, install the Total
  Phase USB driver first; macOS needs no driver. See the tRoot SPI Flash
  Programming guide.

  The bundle is verified against the board's /etc/swupdate/swupdate.crt, else
  the certificate downloaded for the selected channel when configured;
  --signing-cert URL_OR_FILE overrides both. For official eLxr 3.0+ releases,
  specify -v 3.0.0 (or -v 3.0) to download the SWU from docs.sima.ai using
  your developer-portal login.

  Internal mode warns that pre-release software may be unstable and is used at
  your own risk. On eLxr 3.0+, unavailable Artifactory access falls back to
  the public daily platform mirror, including missing login, HTTP 401/403,
  connection failures, timeouts, and server errors. Exact build names select
  directly; partial matches show builds newest first by build number.

  Mirror downloads verify the indexed size and SHA-256 before signed
  installation. A missing build or failed download stops before installation.
  A connection loss after installation starts requires inspecting the board
  before retrying. Devices running eLxr 2.1.3 retain the APT update flow. To
  move one to 3.0, follow the conversion guide:

  https://developer.sima.ai/hardware/reference/tech-notes/convert-2-1-3-to-3-0-0

  How Version Resolution Works:

    • If a version string is provided (e.g., ``1.7.0``), sima-cli
    automatically resolves it to the correct downloadable firmware asset based
    on channel, flavor, and board type.

    • If a URL or local bundle path is provided, sima-cli will use the
    specified file directly.

    • The ``--version`` option overrides the positional argument
    (``VERSION_OR_URL``).

  Requirements:

    • A valid SiMa Developer Portal account

    • You must run ``sima-cli login`` before performing updates

    • Remote updates require an accessible IP address (``--ip``)

    • PCIe host updates require Linux and ``-i/--internal``; omit the
    version to choose from the available daily platform builds

  Typical Use Cases:

    • Updating a SiMa DevKit to the latest GA release

    • Pushing a test build to a remote Modalix device

    • Applying a specific firmware version during bring-up

    • Running updates from both the device itself or a host PC

    • Installing a daily PCIe host package on a Linux development host

  Examples:

      # Update the device you're currently logged into

      sima-cli update

      # Update a remote device by IP address

      sima-cli update --ip 192.168.6.5

      # Update to a specific version

      sima-cli update -v 1.7.0

      # Update using a direct firmware bundle URL

      sima-cli update https://example.com/fw/sima-1.8.0.tar.gz

      # Silent/auto-confirm mode

      sima-cli update -v 1.7.0 -y

      # Update legacy eLxr (<3.0) to the latest official release without
      prompts

      sima-cli update -y

      # Update ELXR from the internal mirror without prompts

      sima-cli -i update -y

      # Select and install a PCIe host package from the daily build catalog
      (Linux only)

      sima-cli -i update

      # Or install a specific indexed daily platform build

      sima-cli -i update -v 3.0.0_daily_develop_B1774

      # Update legacy eLxr (<3.0) from the public pre-release mirror without
      prompts

      sima-cli -y update -f -y

      # Validate the eLxr update path without installing

      sima-cli update --dryrun

      # Provide root password for remote updates

      sima-cli update --ip 192.168.6.5 --passwd root

      # Program the tRoot SPI flash through an Aardvark from the GA release

      sima-cli update --spi-flash

      # Program a specific release, or your own signed blob

      sima-cli update --spi-flash -v 3.0.0

      sima-cli update --spi-flash --troot_file ./troot_blob.be

Options:
  -v, --version TEXT             Specify version string (e.g., '1.7.0', 'ga',
                                 'beta', or a direct firmware URL). Default is
                                 GA if not specifiedOverrides positional
                                 argument if both are given.
  --ip TEXT                      Target device IP address for remote firmware
                                 update.
  -y, --yes                      Assume yes for update confirmation prompts
                                 and select the newest matching full-system
                                 build.
  -p, --passwd TEXT              Password for remote board SSH or local ELXR
                                 sudo authentication.  [default: edgeai]
  --flavor [headless|full|auto]  Firmware flavor: 'full' image supports NVMe
                                 and GUI on Modalix DevKit. This option is
                                 deprecated for 2.0 and above  [default: auto]
  -f, --force                    If the internal mirror is unreachable, fall
                                 back to the external pre-release mirror (eLxr
                                 only). eLxr 3.0+ still verifies signed full-
                                 system bundles. On eLxr 2.1, this disables
                                 repository signature verification and,
                                 without --internal, selects the mirror
                                 directly.
  -t, --troot_only               Update only tRoot for Yocto conversion or
                                 Modalix eLxr 3.0+ devices with --troot_file.
                                 Incompatible SPI firmware can prevent boot.
                                 OS rollback may not help and external
                                 recovery may be required.
  --dryrun                       For eLxr, preview an update, slot swap, or
                                 overlay reset without making changes.
  --inspect                      Show eLxr 3.0+ A/B slots and overlay
                                 customizations without updating (local or
                                 --ip).
  --reset-overlay                Discard local overlay software and settings
                                 without updating firmware; reboot to use the
                                 clean system (eLxr 3.0+).
  --swap                         Select the available inactive eLxr 3.0+ slot
                                 for next boot; use --reboot to restart now.
  --verbose                      Show detailed overlay file categories during
                                 eLxr 3.0+ inspection or update, or error
                                 details with --spi-flash.
  --signing-cert URL_OR_FILE     SWUpdate PEM verification certificate, the
                                 signer's issuing CA or a self-signed signer:
                                 HTTP(S) URL or local file. Defaults to the
                                 board's /etc/swupdate/swupdate.crt, else the
                                 certificate for the selected channel when
                                 configured (eLxr 3.0+).
  --reboot                       Reboot after successful eLxr 3.0+
                                 installation, slot selection, or overlay
                                 reset.
  --accept-troot-risk            With --yes and eLxr --troot_only, acknowledge
                                 possible boot failure and external SPI
                                 recovery.
  --spi-flash                    Program the Modalix tRoot SPI flash through a
                                 Total Phase Aardvark adapter from a Windows,
                                 macOS or Linux PC, instead of updating a
                                 running board.
  --troot_file PATH              Use a local troot_blob.be with --spi-flash or
                                 eLxr --troot_only. Use a trusted, compatible
                                 image. The CLI cannot check the blob
                                 signature.
  --port N                       With --spi-flash, the Aardvark port to use.
                                 Default: the only connected adapter.  [x>=0]
  --no-verify                    With --spi-flash, skip reading the flash back
                                 to verify it.
  --retry N                      With --spi-flash, SPI transfer retries before
                                 restarting from chip erase.  [default: 10;
                                 x>=1]
  --help                         Show this message and exit.
```

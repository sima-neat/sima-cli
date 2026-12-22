# tRoot SPI Flash Programming

Program the Modalix tRoot SPI flash through a Total Phase Aardvark I2C/SPI Host Adapter from a Windows, macOS or Linux PC with `sima-cli update --spi-flash`.

Command reference: [`sima-cli update`](../commands/sima-cli-update.md)

## What you need

- A Windows, macOS or Linux PC. WSL and the DevKit itself are not supported.
- A Total Phase Aardvark I2C/SPI Host Adapter, wired to the board as shown in
  [Connect the Aardvark to the Modalix DevKit](https://developer.sima.ai/hardware/deployment/factory-build-and-test#connect-the-aardvark-to-the-modalix-devkit).
- The host driver prerequisite for your operating system, below.

## Host prerequisites

sima-cli checks every prerequisite before it downloads anything or touches the
board. When something is missing it says what to install and from where.

| Host | USB driver | Aardvark library |
| --- | --- | --- |
| Windows x86_64 | **You install** the Total Phase USB driver, before plugging in the adapter. | sima-cli installs it after asking. |
| macOS, Intel | None. | sima-cli installs it after asking. |
| macOS, Apple Silicon | None. | Intel-only on PyPI: run sima-cli under Rosetta 2 (below). |
| Linux x86_64 | No kernel driver. sima-cli installs the udev rule after asking (uses `sudo`). | sima-cli installs it after asking. |
| Linux arm64 | As Linux x86_64. | Not on PyPI. Use the Aardvark Software API for your host from Total Phase, if they provide one. |

### Windows: Total Phase USB driver

sima-cli cannot install this driver: Total Phase distributes it only from their
website, and a free Total Phase account is required to download it.

1. Download **USB Drivers - Windows** from
   [totalphase.com/products/usb-drivers-windows](https://www.totalphase.com/products/usb-drivers-windows/).
2. Run the installer **before** you plug in the Aardvark. If the adapter was
   already plugged in, unplug and replug it after the installer finishes.
3. In Device Manager, the adapter appears under **Universal Serial Bus controllers**.

Run sima-cli from PowerShell or Command Prompt on Windows itself, not from WSL:
USB devices are not visible inside WSL by default.

### macOS

macOS needs no driver and no permission setup: plug in the Aardvark and run the
command.

Total Phase publishes `aardvark_py` for Intel Macs only, so on Apple Silicon
sima-cli must run under an Intel (x86_64) Python through Rosetta 2. The Python
that ships with the Xcode Command Line Tools (`/usr/bin/python3`) runs either
way:

```bash
softwareupdate --install-rosetta --agree-to-license   # once, if Rosetta is not installed
arch -x86_64 /usr/bin/python3 -m venv ~/sima-cli-x86
arch -x86_64 ~/sima-cli-x86/bin/python -m pip install "sima-cli[aardvark]"
arch -x86_64 ~/sima-cli-x86/bin/python -m sima_cli update --spi-flash
```

Start every run with `arch -x86_64` as shown; without it the same Python runs
natively and cannot load the library. The summary's Host line reads
`(x86_64 under Rosetta)` when this is set up correctly. If Total Phase has given
you an Aardvark Software API built for Apple Silicon, add its `python` folder to
`PYTHONPATH` instead.

### Linux: udev rule

Linux needs no kernel driver, but a normal user cannot open the adapter until a
udev rule allows it. When sima-cli finds an Aardvark it cannot open, it offers to
install `/etc/udev/rules.d/99-totalphase.rules` with `sudo` and reload udev. To
install the rule yourself:

```bash
echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="0403", ATTR{idProduct}=="e0d0", MODE="0666"' | sudo tee /etc/udev/rules.d/99-totalphase.rules
sudo chmod 644 /etc/udev/rules.d/99-totalphase.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
```

Then unplug and replug the adapter. Do not run sima-cli as root.

### Aardvark library (all hosts)

sima-cli drives the adapter through Total Phase's `aardvark_py` package from
PyPI. It is published by Total Phase under the Total Phase License and may only
be used with Total Phase hardware, so sima-cli does not bundle it. On first use
sima-cli asks before installing it into its own Python environment (`-y`
accepts). To install it ahead of time:

```bash
pip install "sima-cli[aardvark]"
```

## Program the flash

```bash
sima-cli update --spi-flash                          # stock tRoot from the GA release
sima-cli update --spi-flash -v 3.0.0                 # stock tRoot from a given release
sima-cli -i update --spi-flash -v <internal-build>   # internal builds (SiMa employees)
sima-cli update --spi-flash --troot_file ./troot_blob.be
```

Without `--troot_file`, sima-cli resolves the release the same way as
`bootimg --netboot`, downloads only its minimal netboot archive (not the eMMC
image) into the managed netboot cache, and takes `troot_blob.be` from it. With
`-i`, `-f` allows the daily mirror when Artifactory is unavailable. The summary
shows the release, the archive, and the SHA-256 of the blob so a factory log can
be traced to a release.

`--troot_file` programs your own file, for example a secure-boot signed blob or
the OTP programming firmware. sima-cli does not check secure-boot signatures: a
blob signed with the wrong key can stop the board from booting.

| Option | Behavior |
| --- | --- |
| `--port N` | Aardvark port. Default: the only connected adapter. With more than one, sima-cli lists them and asks for `--port`. |
| `--no-verify` | Skip the read-back verify. Verify is on by default. |
| `--retry N` | SPI transfer retries before restarting from chip erase (default 10). After three full attempts, sima-cli stops. |
| `-y` | Skip the confirmation prompt and accept prerequisite installs, for factory scripting. |
| `--verbose` | Show a traceback for unexpected errors. |

`--spi-flash` cannot be combined with `--ip`, `--troot_only`, `--swap`,
`--reset-overlay`, `--inspect`, `--dryrun`, or `--reboot`.

## What happens

1. **Entering recovery mode**: sima-cli holds the core in reset (Aardvark SCL),
   drives `FORCE_RECOVERY` low (Aardvark SDA) to switch the SPI mux to the
   flash, and reads the flash JEDEC ID. A flash that does not answer stops the
   run here, before anything is erased.
2. **Erasing flash**: chip erase.
3. **Writing**: 256-byte page programs from address 0.
4. **Verifying**: reads the flash back and compares it with the image.

On success, error, or Ctrl-C, sima-cli switches the mux back to the SoC,
releases the core reset, and closes the adapter. If programming stops after the
erase, the flash is incomplete: run the command again before powering off the
board.

## Troubleshooting

| Message | What to do |
| --- | --- |
| The Total Phase USB driver is not installed | Install the Windows driver above, then unplug and replug the adapter. |
| This user does not have permission to open the Aardvark adapter | Install the udev rule above, then unplug and replug the adapter. |
| No Aardvark adapter was found | Check the USB cable and that the adapter's LED is on. |
| The Total Phase Aardvark library is not available for Apple Silicon Python | Run sima-cli under Rosetta 2 as shown in the macOS section. |
| The Aardvark on port N is already in use | Close Total Phase Flash Center, Control Center, or another sima-cli. |
| The Aardvark firmware is too old | Update it with Total Phase's `aaflash` utility from the Aardvark firmware download. |
| No response from the SPI flash | Check board power and wiring. On SoM Rev 1, MISO and MOSI are on opposite pins from SoM Rev 2. |
| Verify failed at offset 0x... | Run the command again. Do not power off and use the board until it passes. |

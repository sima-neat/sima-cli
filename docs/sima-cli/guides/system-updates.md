# System Update Operations

Use daily builds, signed eLxr 3.0 SWU bundles, A/B inspection, storage staging, and persistent-overlay handling with `sima-cli update`.

Command reference: [`sima-cli update`](../commands/sima-cli-update.md)

## Public releases on eLxr 3.0+

The public SWU path on eLxr 3.0+ resolves the published GA release when no
version is given. Explicit `ga`, `beta`, and `alpha` selectors use the same
Developer Portal release metadata. Explicit versions and SWU files/URLs retain
their existing behavior. Internal daily builds use their existing catalog.

Devices running eLxr 2.1.3 use only the Debian APT mirror: an unversioned update
installs its latest packages, and explicit package versions are checked against
APT. This path never reads `releases.json` and does not accept release-channel
selectors. To move from eLxr 2.1.3 to 3.0+, follow the
[Convert from 2.1.3 to 3.0.0](https://developer.sima.ai/hardware/reference/tech-notes/convert-2-1-3-to-3-0-0) guide.

## Internal daily updates on eLxr 3.0+

Internal mode displays a pre-release warning. On Modalix devices already running
eLxr 3.0+, `sima-cli -i update` queries Artifactory first. Missing credentials,
HTTP 401/403 or 5xx responses, connection failures, and timeouts fall back to the
[daily platform index](https://artifacts.neat.sima.ai/daily-platform-images/index.json).
A successful query with no matching build does not fall back.

```bash
sima-cli -i update -f -v 3.0
sima-cli -i update -f -v 3.0.0_daily_develop_B1247
```

Exact matches take priority. Partial queries filter the index and display matches
newest first. Only builds containing a palette SWU are eligible. Mirror downloads
verify indexed size and SHA-256 before signed installation. With `-f`, a failed
Artifactory artifact download may fall back only to the same selected build.
A missing artifact or failed integrity check stops before installation.

Devices running eLxr 2.1.3 keep their APT update behavior and `--force` policy.
To move those devices to 3.0, follow the conversion guide linked above.

## eLxr 3.0 signed A/B updates

On an A/B-provisioned Modalix system, `update` installs a signed full-system SWU
into the inactive slot while preserving the running slot and `/data`.

```bash
sima-cli update /path/to/full-system.swu
sima-cli update --ip 192.168.6.5 /path/to/full-system.swu
sima-cli update --inspect
sima-cli update --ip 192.168.6.5 --inspect
```

Staging checks `/data`, `/media/nvme/swupdate`, then `/tmp`, requiring room for
the bundle plus a 64 MiB margin. SWUpdate also needs extraction space in `/tmp`.
When `/tmp` is RAM-backed, available RAM is checked even if `df` reports enough
space. A dedicated tmpfs may be enlarged for the current mount only when at least
512 MiB or 10% of RAM, whichever is larger, remains reserved for the system.
`--dryrun` reports a feasible expansion without changing the mount.

NVMe is mounted or remounted read/write before use except during `--dryrun`.
Downloaded bundles and temporary staging are removed immediately after a
successful install. Failed installs retain their staged bundle for diagnosis;
user-provided source files are never removed.

Remote updates download on the host, transfer to selected board storage, verify
the transfer checksum, and run SWUpdate on the board. Both local and remote modes
verify the signed bundle and select `update,full`. If `/etc/swupdate/public.pem`
is absent, the bundled SiMa certificate is provisioned temporarily and removed
afterward; existing keys are preserved. `--force` changes mirror fallback only
and never disables signature verification.

A successful installation requires reboot. With `--reboot`, remote updates
reconnect and verify the new slot and health confirmation. Connection loss or a
failed installation should be inspected before retrying.

## A/B inspection

`--inspect` displays both slots, versions and validity, the running and next-boot
slots, pending-update and rollback status, and boot count. It never downloads or
installs firmware, switches slots, reboots, or self-updates sima-cli.

On persistent-overlay images, inspection reads the active version from the
pristine root at `/oldroot` after verifying its backing device. If necessary it
temporarily mounts the peer root read-only with journal replay disabled and then
restores its prior LVM activation state. Missing or unverifiable metadata remains
unknown.

### Restore a retired slot after rollback

Run `sima-cli update --inspect`. If the boot mode is `rollback boot`, restart
once and inspect again. A normal boot can still show `Rolled back: yes`.
Only if inspection identifies a failed activation as pending, run
`sudo simaai-trootctl upgrade-flag clr` on the board and inspect again.

Install a known-good signed full bundle with `sima-cli update image.swu`,
replacing `image.swu` with the bundle path. A swap or partial update cannot
restore the retired slot. After a successful install, leave the new activation
pending and reboot. Verify that both slots are valid, the restored slot is
running, and both the pending and rollback flags are clear.

## Persistent-overlay customization handling

Inspection and regular 3.0 updates show a read-only overlay overview. The report
compares the effective and lower-layer dpkg databases and groups upper-layer
entries into configuration/services, local software candidates, deletions,
package state, caches/logs, and other files. `--verbose` adds complete package
comparisons and category counts.

When `simaai-palette-*` identifies different package-set build IDs, sima-cli
warns that persistent metadata came from an earlier image and that APT may report
incorrect versions or mix image and overlay files. Copied-up files are not
automatically classified as intentional customizations, and unavailable or
unreadable baselines are reported rather than guessed.

During an update, a package-build mismatch offers a clean-overlay workflow:

1. Verify that the selected SWU supports `SWUPDATE_CLEAN_OVERLAY`.
2. Save and checksum an inventory under `/data/.overlay-backup`.
3. Run SWUpdate with overlay cleanup enabled.
4. Print post-reboot verification and reinstall guidance.

With `-y`, a detected mismatch selects cleanup automatically. Without `-y`, the
user can retain the overlay. A bundle lacking the cleanup contract is rejected
before installation or backup. The inventory records package selections, image
identity, paths, ownership, and permissions, but no file contents, dpkg database,
APT caches, or complete upper layer. It is recovery information, not an automatic
restore archive. The same workflow applies through `--ip` on a remote DevKit.

### Reset without updating firmware

Use `sima-cli update --reset-overlay` to discard the current eLxr 3.0+ overlay
without downloading a bundle or switching slots. Add `--dryrun` to preview,
`--reboot` to reboot after cleanup, or `--ip ADDRESS` for a remote board.
Confirmation is required unless `-y` is given. Reboot promptly after a reset.

This removes local packages, software, settings, credentials, and home-directory
files. Back up needed files first. Other `/data` files remain. The same verified
metadata inventory is saved under `/data/.overlay-backup`; it does not contain
file contents. Network and SSH settings can return to image defaults. After
reboot, reconnect and run `sima-cli update --inspect`.

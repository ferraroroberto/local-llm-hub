# Fleet machines

A single coherent record of the physical machines this hub knows about — their
OS, hardware class and role, and how the hub reaches them. The **source of
truth for what the hub acts on** is `config/models.yaml` `hosts:` (the machine
console reads it directly) plus the gitignored `config/machines.local.yaml`
overlay that supplies the addressing; this page is the human-readable
companion, and the cross-machine SSH/access details also live in the Life OS
`geek-out` `context/setup.md` skill. Update all together when a machine changes.

> **This repo is public, so no real machine identity is recorded here**.
> Magic-DNS hostnames, tailnet `100.x` addresses, LAN addresses, wired-NIC MAC
> addresses and SSH logins live only in `config/machines.local.yaml`, which is
> gitignored — see `config/machines.local.example.yaml` for the shape. This page
> describes *how* each mechanism works and which machine has which capability;
> read the overlay for the actual values. The sudo/login password is **never**
> stored anywhere in these repos — passwordless-sudo sudoers drop-ins make it
> unnecessary for automation.

## Inventory

| Host id | Role | OS | Hardware |
| --- | --- | --- | --- |
| `tower` | The hub runs here; Windows workstation | Windows 11 | Ryzen 7 7800X3D · RTX 5060 Ti 16 GB · 128 GB RAM | <!-- term-domain-exempt: fleet host id, not a domain -->
| `mac-mini-m4` | Apple-silicon hub peer — current model placement: `config/models.yaml` | macOS | Apple M4 · 16 GB unified |
| `openclaw` | Ubuntu laptop · future inference node | Ubuntu | GeForce MX250 · Wi-Fi only (no wired NIC) |
| `gaming` | Ryzen inference satellite · STT/TTS offload | Ubuntu 24.04 (HWE, kernel 7.0) | Ryzen 9 5900X · GeForce GTX 1070 8 GB · 16 GB RAM |

Addresses, SSH logins and MACs for these hosts: `config/machines.local.yaml`.

All non-host machines carry a `sudoers.d/99-<user>-nopasswd` drop-in
(passwordless sudo), so reboot/shutdown and read-only stat probes run over the
hub user's own SSH with no key deploy. On the systemd satellite (`gaming`) the
same passwordless sudo also covers `systemctl` — the Linux hub-lifecycle
dispatcher (`assets/deploy/linux/bin/hub-remote-ctl.sh`) and the
`POST /admin/api/hub/{stop,restart}` endpoints run `sudo -n systemctl
{start,stop,restart} local-llm-hub`, and `python -m src.install --fix` writes
the unit via `sudo -n tee`. All use `sudo -n`, so a missing/incorrect drop-in
fails fast with "a password is required" instead of hanging. The bootstrap/sync
verbs themselves ride the dedicated **forced-command** SSH key (the
`authorized_keys` line is documented in
[model-lifecycle.md](../models/model-lifecycle.md)), separate from this general-SSH sudo channel.

### GPU-VRAM capacity ceilings

The GPU-VRAM facts in the Hardware column above are now also declared as
**structured** data the placement system reads — `config/models.yaml` `hosts:`
carries an optional `vram_mb` per host, and each GPU model row carries a rough
`est_vram_mb` footprint. The fleet placement grid sums a host's placed models'
`est_vram_mb` and shows an **advisory** warning (never a hard block) when the
total exceeds that host's `vram_mb` ceiling — replacing the ad-hoc `nvidia-smi`
glance that used to gate a placement change by hand.

| Host id | `vram_mb` ceiling | Source |
| --- | --- | --- |
| `tower` | `16384` | RTX 5060 Ti 16 GB | <!-- term-domain-exempt: fleet host id, not a domain -->
| `gaming` | `8192` | GTX 1070 8 GB — the tightest ceiling; current placement + footprint math: `config/models.yaml` |
| `mac-mini-m4` | *(none)* | Apple-silicon **unified memory** has no fixed VRAM partition to check against — the grid skips the warning rather than inventing a misleading ceiling |
| `openclaw` | *(none)* | Serves no models; not placeable, so no ceiling needed |

The `est_vram_mb` estimates are engineering approximations (weights quant + KV
cache + any CPU-offload), each documented inline in `config/models.yaml`; they
are deliberately static, not live telemetry (exact live VRAM accounting was
explicitly out of scope). CPU-only backends (`whisper_translate`,
`piper`) and virtual aliases are `0`. On the Mac (unified memory, no `vram_mb`)
the field is the RAM footprint, so `parakeet` on the ANE carries its measured
value, which the grid sums against the host's `ram_mb`. Keep both the prose Hardware column and these fields in sync when a
machine's GPU changes.

`gaming`'s NVIDIA proprietary driver (`nvidia-driver-535`) was installed
2026-07-21 (Secure Boot off, DKMS built against the running HWE kernel), so its
Machines-tab card now renders a live GPU gauge alongside CPU/RAM/disk. Until
then the box ran only `nouveau` with no `nvidia-smi`, which is why the GPU gauge
was absent. Current STT/TTS placement across hosts is
[`config/models.yaml`](../../config/models.yaml)'s alone.

## Dormant machines

A machine marked dormant in Settings › Machines › Dormant machines (off on purpose) is left out of the Machines tab, which then says how many are hidden. Settings › Machines › "Show dormant machines" (off by default, remembered per browser) lists them again as neutral rows. It changes the view only: what dormant means for routing and probing is the same either way.

## Wake-on-LAN

Each host row in `config/models.yaml` takes an optional `mac:` field — the box's **wired-NIC MAC address**, since Wake-on-LAN over WiFi is not supported by any of these machines' network adapters. Accepted formats are `aa:bb:cc:dd:ee:ff` or `AA-BB-CC-DD-EE-FF` (case-insensitive, `:` or `-` separators, validated by `src/fleet/wake_on_lan.py`). A host with no `mac:` simply has no Wake action on its Machines-console card — that's the case for `openclaw`, which has no wired NIC at all.

Mechanically, waking a host sends a standard 102-byte magic packet (6 bytes of `0xFF` followed by the target MAC repeated 16 times) as a UDP broadcast to `255.255.255.255:9`, built and sent by `src/fleet/wake_on_lan.py`. The admin SPA's Machines tab shows Wake as the row's visible verb on any down/dormant machine whose host carries a `mac:`; clicking it calls `POST /admin/api/machines/{id}/wake`. This is **fire-and-forget by design** — Wake-on-LAN has no acknowledgement path, so the hub can only report that the packet was handed to the OS for broadcast, never that the target actually woke. A "wake failed" case only exists for a malformed MAC or a socket-level send error; there is no way to detect "packet sent but machine didn't wake" from the hub side.

**The hub cannot wake its own host.** `tower` runs the hub itself, so there is no remote path for a magic packet to reach it after a power outage — recovery there depends on the BIOS's AC-restore behavior (power state resumes automatically when mains power returns), not on WOL. <!-- term-domain-exempt: fleet host id, not a domain -->

### Per-machine WOL status

Re-verified on 2026-07-24 during remote-prep recon.

- **`tower`** (Windows 11, hub host) — wired MAC recorded in the overlay (Realtek 2.5GbE, link up). Tailscale service confirmed `Running`/`Automatic` (a boot-time service, not a login item — starts pre-login by construction); the reboot-with-nobody-logged-in *proof* remains untested on this box alone, because `tower` is the hub host and rebooting it would kill the very session driving the test (see the reboot-proof subsection below). **NIC-driver WOL confirmed enabled 2026-07-24**: `Get-NetAdapterAdvancedProperty` on "integrated ethernet" shows "Reactivar en Magic Packet" (Wake on Magic Packet) = Activado, "Activación con LAN de apagado" (WOL from shutdown) = Activado, and Energy-Efficient Ethernet = Desactivado (the setting the issue flagged as a potential WOL-breaker); `powercfg /devicequery wake_armed` lists the Realtek adapter, confirming Windows itself has the device armed to wake the system. This is the full OS/driver-level WOL configuration — only the **BIOS-level** WOL toggle (and ErP/deep-sleep) and **BIOS AC-restore** remain, both requiring physical screen access — a manual checklist item. <!-- term-domain-exempt: fleet host id, not a domain -->
- **`mac-mini-m4`** (macOS, Apple silicon) — ethernet MAC recorded in the overlay; `pmset womp=1` and `autorestart=1` both set 2026-07-22, **re-confirmed live 2026-07-24** via SSH (`pmset -g`). Still wired since 2026-07-23: `en0` shows `status: active` and owns the default route. Apple-silicon caveat unchanged: WOL only wakes from sleep, never from a full power-off — full-off recovery relies on "start up after power failure" (`autorestart=1`, already enabled, no BIOS-equivalent step needed on this box).
- **`openclaw`** (Ubuntu laptop) — **re-confirmed 2026-07-24**: no wired NIC exists (`lspci` shows only the Comet Lake WiFi controller, no Ethernet device), so Wake-on-LAN isn't possible without a USB-ethernet adapter; no `mac:` is set in the registry, consistent with that. `tailscaled` is `enabled`+`active` (systemd, boots pre-login). The box answers SSH at its overlay `address:` (ICMP is filtered — plain `ping` times out, TCP/22 does not) — worth knowing if a future reachability check uses `ping` and reports a false negative.
- **`gaming`** (Ubuntu 24.04) — **re-confirmed 2026-07-24**: `enp4s0` link detected, 1 Gb/s, MAC matches the overlay; `ethtool` reports `Wake-on: g` live and `nmcli` shows the `Wired connection 1` profile persists `802-3-ethernet.wake-on-lan: magic`; `tailscaled` is `enabled`+`active`. BIOS WOL / AC-restore are still unverified (physical access required).

### Tailscale-at-boot: reboot proof

The remote-prep checklist's verification bar is *"reboot → reachable over tailnet with nobody logged in"*. Three of the four boxes were rebooted remotely on 2026-07-24 through the Machines console's own `POST /admin/api/machines/{id}/reboot`, and reachability was then re-established **over the tailnet address only** — `tailscale ping 100.x` from `tower`, followed by SSH to that same `100.x` address, never the LAN IP. Routing the probe through the tailnet is what makes it a proof: it shows the peer's own Tailscale came up on its own, not merely that the box booted. <!-- term-domain-exempt: fleet host id, not a domain -->

| Box | Tailnet pong | SSH over tailnet | `who` after boot | Verdict |
|---|---|---|---|---|
| `openclaw` | +35 s | +36 s | *(empty)* | ✅ Proven — `tailscaled` is a pre-login systemd daemon; zero console sessions exist at all |
| `gaming` | +42 s | +42 s | *(empty)* | ✅ Proven — same mechanism; `local-llm-hub.service` additionally self-restored all six backend listeners (`:8000`, whisper `:8090`/`:8091`, `:8093`/`:8094`, llama-server `:18093`) with no intervention |
| `mac-mini-m4` | +35 s | +37 s | `<you> console` | ⚠️ Reachable unattended, but **by way of auto-login** — see the caveat below |
| `tower` | — | — | — | Not tested — it is the hub host; rebooting it kills the session driving the test. Its Tailscale is a `Running`/`Automatic` **service**, pre-login by construction, so the mechanism is sound even though the empirical reboot is outstanding | <!-- term-domain-exempt: fleet host id, not a domain -->

On the two Linux boxes the "nobody logged in" half was confirmed with `loginctl`, not just `who`: the only logind session on each is the SSH login the probe itself opened (`seat = -`, no TTY — no physical seat attached), `graphical.target` is `inactive`, and both default to `multi-user.target`. Ignore `uptime`'s "1 user" counter here; it disagrees with `who`/`loginctl` on both boxes before *and* after the reboot, so it is an accounting artifact rather than a hidden console session.

**The `mac-mini-m4` result is the one real finding here.** The Mac does rejoin the tailnet unattended, but *not* because Tailscale is a boot daemon: `launchctl list` shows **no system-level Tailscale job**, and both `Tailscale.app` and its `IPNExtension` run as the console user. It reconnects only because `/Library/Preferences/com.apple.loginwindow` carries an `autoLoginUser` entry and FileVault is **off**, so macOS auto-logs that user in and the login item then starts. The practical consequence is worth knowing before anyone hardens this box: **enabling FileVault, or switching auto-login off, would silently drop the Mac off the tailnet after every reboot.** It would stay recoverable — `sshd` is a true system daemon (Remote Login is on) and keeps answering on the LAN at its overlay `address:` — but the tailnet path would then need a physical login. The GUI Tailscale build has no pre-login mode; a genuine boot daemon would mean moving to the standalone `tailscaled` distribution, which is out of scope here.

Post-reboot the settled facts all survived: `pmset womp=1` / `autorestart=1` still set on the Mac, `enp4s0` and `en0` both came back **wired**, and all three peers returned to `state: up` in the Machines console.

**Pending manual items** — all requiring physical presence: BIOS-level WOL + AC-restore on `tower` and `gaming` (`mac-mini-m4` needs no BIOS step — `autorestart` covers it, and Apple silicon has no BIOS); the reboot-with-nobody-logged-in Tailscale proof on `tower` (the other three are proven above); the UPS-outlet mapping; and a USB-ethernet adapter for `openclaw` (no wired NIC controller exists — WOL is structurally impossible without one) if WOL there is ever wanted. <!-- term-domain-exempt: fleet host id, not a domain -->

## Peer stats are the last reading, never a wait

One SSH read of a peer takes over a second, so no request waits for it (the rule is project-scaffolding's `docs/webapp/slow-reads.md`). The hub holds each probed peer's stats in a `ReadSnapshot` (`src/fleet/remote_stats.py`), filled at startup. `GET /admin/api/machines/status` and `/admin/api/fleet-placement` answer at once with `stats` (or `ram`/`gpu`) and a `stats_reading` of `state`, `age_seconds`, `built_at` and `error`:

- `current`: read within the last 60 s.
- `stale`: older. The views show the age, and a refresh is already running behind the reply.
- `unknown`: the peer has never answered, so there are no stats.

A read older than 30 s starts the refresh. A failed refresh keeps the last reading and names the failure in `error`. Whether the box is on stays a live TCP probe, not part of the reading.

## Live connection status — type, AP/signal, link health

Beyond the static `mac:` field above (config, WOL-only), the Machines-tab peer
card also shows **live** connection detail, read over the same general-SSH
channel as the CPU/RAM/GPU/disk snapshot (`src/fleet/remote_stats.py`'s per-OS
one-liner, folded into `stats.network` by `_parse()`) — no extra SSH
round-trip. It reports whichever interface currently owns the peer's
**outbound default route** (the link the box is actually using right now, not
every NIC it happens to have), so a box that's simultaneously wired and has a
Wi-Fi fallback up (`mac-mini-m4`'s `en1`, `gaming`'s parked dongle) reads as
whichever one is live.

| Signal | Linux (`openclaw`, `gaming`) | macOS (`mac-mini-m4`) | Windows (`tower`) | <!-- term-domain-exempt: fleet host id, not a domain -->
| --- | --- | --- | --- |
| Wired vs Wi-Fi | Yes — `/sys/class/net/<iface>/wireless` existing | Yes — `networksetup -listallhardwareports`' Hardware Port label | Not probed (`tower` is the hub host; live probing is scoped to *peers*) | <!-- term-domain-exempt: fleet host id, not a domain -->
| Live interface MAC | Yes — `/sys/class/net/<iface>/address` | Yes — `ifconfig <iface>` | — |
| SSID + signal (dBm) | Yes, if `iw` is installed — `iw dev <iface> link` | Yes, via passwordless `sudo -n wdutil info` (same sudoers drop-in the reboot/shutdown/systemctl paths already use) | — |

Every field degrades independently and gracefully: no `iw` on a Linux peer
still reports "Wired"/"Wi-Fi", just without SSID/signal; a peer that's down
or unreachable shows no live network block at all (the card falls back to the
static config `mac:`, which needs no probe). A signal reading of -70 dBm or
weaker is flagged (Fair/Weak) on the card. `tower` gets no live probe since <!-- term-domain-exempt: fleet host id, not a domain -->
`src/fleet/remote_stats.py` only runs against SSH'd peers, not the host the hub
itself is running on — see the Wake-on-LAN section above for the same
active-host exclusion pattern.

**Connection health.** The liveness probe (`remote_stats.locate()`) already
retries once after a missed first SYN pass (idle-NIC wake-up) before
calling a box down. When a peer's *most recent* successful probe needed that
retry, the card flags it "Flaky link" — a simple proxy for a marginal
connection, not a diagnostic (`remote_stats.connection_flaky()`).

## Boot mode — Server (headless) default, Desktop (GUI) opt-in

`openclaw` and `gaming` both dual-boot between two systemd targets — done and
verified live via real reboots, 2026-07-21 (Life OS `geek-out` session; the
Mac Mini and hub box aren't in scope, this only applies to the two Linux
boxes):

- **Server (default)** — `systemctl set-default multi-user.target`. No
  GNOME/gdm3, no GUI compositor. This is what actually boots on an
  unattended remote reboot with no keyboard/monitor attached. Networking,
  SSH, Tailscale, and the local-llm-hub role are unaffected — none of those
  are gated by `graphical.target`.
- **Desktop (opt-in)** — a custom GRUB entry (`/etc/grub.d/12_desktop_mode`,
  "Ubuntu (Desktop mode)") reuses the same kernel/initrd (`/boot/vmlinuz`,
  `/boot/initrd.img` — stable symlinks that survive kernel upgrades) with
  `systemd.unit=graphical.target` appended, overriding the target for that
  one boot only. The GRUB menu is visible for ~5s
  (`GRUB_TIMEOUT_STYLE=menu`, `GRUB_TIMEOUT=5`) if a screen/keyboard is
  attached; otherwise it just times out to Server.
- **Remote switch, no physical access needed**:
  `sudo grub-reboot "Ubuntu (Desktop mode)" && sudo reboot` boots once into
  Desktop, then auto-reverts to Server on the next boot after.
- Also trimmed on both: `bluetooth`, `avahi-daemon`, `ModemManager`, `cups`
  (+ its snap variant on `openclaw`) disabled — unused by
  SSH/Tailscale/local-llm-hub. `tlp` installed + enabled on both for
  ongoing USB/PCIe/disk power tuning.
- **Known limitation** — `openclaw`'s NVIDIA MX250 does not support Runtime
  D3 (`Runtime D3 status: Not supported`, even after setting
  `NVreg_DynamicPowerManagement=0x02`); its idle GPU draw is a hardware
  ceiling, not fixable via driver config.
- **`gaming`'s WiFi flakiness — superseded by the wire.** The 10-20s
  SSH/Tailscale drops were fixed by an antenna reseat + 5 GHz pin
  (2026-07-22, 0% loss over 400 pings), but a later test (2026-07-23) showed the
  dongle still **collapses under any sustained transfer** (throughput decays
  3 MB/s → ~37 KB/s → link dead; box unaffected, auto-recovers). Wired
  ethernet went live 2026-07-23 and is now the only routine link; the dongle
  stays plugged as a parked manual fallback (`autoconnect no`). If it must
  carry a bulk transfer again, use the burst+bounce pattern from that dongle-collapse test.
- **`gaming` runs under a systemd-supervised hub on `:8000`, CUDA-built for
  the GTX 1070 (`sm_61`) where applicable.** Current per-host model placement
  (which STT/TTS backends each box owns or cross-enables) is
  [`config/models.yaml`](../../config/models.yaml)'s alone — see each row's
  `host:`/`hosts:` and the per-host `enabled:` list there, not here.
- **`gaming`'s torch must come from the cu126 wheel index**: PyTorch
  dropped Pascal (`sm_61`) kernels from cu128+ builds, so a default
  `pip install torch` silently yields a CUDA-blind torch and orpheus's SNAC
  vocoder falls back to CPU. Install
  `torch==<ver>+cu126 --index-url https://download.pytorch.org/whl/cu126`
  (satisfies the `>=2.9` pin; verified 2026-07-23 — GPU SNAC took the orpheus
  hub-e2e median from 4469 ms to 3753 ms).

## GitHub Actions runner

`mac-mini-m4` hosts the fleet's self-hosted GitHub Actions runner (the nightly WebKit and iOS Simulator pass). Its machine sheet carries a **Runner** section, shown for any machine whose overlay row has an `actions_runner:` block. The block names a repo and a registered runner, so like the addressing it lives only in `config/machines.local.yaml`; `config/machines.local.example.yaml` shows the shape. Every key is optional:

| Key | Default | Meaning |
| --- | --- | --- |
| `dir` | `~/actions-runner` | the runner folder on the machine (a plain path; anything else is reported, not run) |
| `repo` | read from the folder's `.runner` file | `owner/repo` the runner is registered on |
| `name` | read from the folder's `.runner` file | the registered runner name |
| `workflow` | none | a workflow file whose latest run the section shows; without it there is no Last run row |

**Two readings, shown separately.** The hub reads the *service* with `./svc.sh status` over the hub user's own SSH (`src/fleet/ssh_exec.py`, the same channel as the stats), and *GitHub's view* with `gh api` on the hub machine: the runner online or offline, busy or idle, and the latest result of the workflow. The two are never merged into one guess. A disagreement (service running, GitHub offline) is its own state, and a reading that could not be taken (SSH down, `gh` missing or logged out, an unreadable folder) reads **Not confirmed** and never counts as fine. The Runner state is read when the sheet opens and every 20 s while it stays open; GitHub answers are cached for 15 s.

**Verbs.** `GET /admin/api/machines/{id}/runner` returns the readings, the verbs the state allows and why the others are off. `POST /admin/api/machines/{id}/runner/{start|stop|install}` runs `./svc.sh` over SSH, then re-reads both sources every 3 s for up to 40 s until they match the verb, and answers with the outcome of that re-read (`ok` is true only when the service and GitHub both match; `outcome` is `done`, `service_only` when GitHub lags, or `failed`). The sheet's toast repeats it. Install runs `svc.sh install` then `start`, and is offered only when the service is not installed. **Stop is refused** (409, nothing sent) while GitHub reports a job running, and while GitHub's view cannot be read, because idle cannot then be confirmed. Start is refused on a service that is already running. The runner on the hub's own machine is never managed from here.

**Boot persistence.** The runner is installed with `svc.sh install`, a **LaunchAgent**, and it comes back after a reboot because the Mac auto-logs-in the runner user. A LaunchDaemon would not depend on a login, but it runs outside the user's GUI session and the iOS Simulator needs that session, so the nightly smoke would fail; the LaunchAgent plus auto-login stays. The same SSH read reports the three facts that make that work: auto-login set for the runner user, FileVault off (it blocks auto-login), and sleep disabled (`autorestart` is shown too). When one is missing the **Boot** row reads *Needs a step at the Mac* and the section names it. Turning auto-login on needs the user's password, so it is an owner step at the Mac (System Settings › Users & Groups), never done from the hub. Full runner setup and the remote install: project-scaffolding's `docs/mac-runner.md`.

## Tailscale identities

Every host has a Tailscale magic-DNS name. The names themselves are **not
recorded in this repo** — they live in `config/machines.local.yaml` under each
host's `tailscale:` key.

Those names are more than an inventory: every peer-connect path in
the hub (model-proxy upstream, SSH ops, remote stats/liveness) dials the wired
LAN `address:` first and falls back to the host's `tailscale:` magic-DNS name
when the LAN path stops answering — by design, a wired-NIC failure moves a box
to an unreserved Wi-Fi pool address, and only the tailnet name survives that.
The failover is logged at info level and surfaces as a "via tailnet" badge on
the Machines card. A host with no `tailscale:` in the overlay simply never
falls back, which is the correct behaviour for a machine that isn't on the
tailnet.

What is worth recording here, because it cost real debugging time:

- **The hub box (id `tower`) owns the magic-DNS name that also serves Langfuse** <!-- term-domain-exempt: fleet host id, not a domain -->
  (`docs/operations/telemetry-langfuse.md`'s `LANGFUSE_PUBLIC_URL`, port 3000). The
  `gaming` satellite is a **separate** tailnet node and does not share it —
  earlier records that attributed the hub's name to `gaming` were mistaken.
- **`openclaw`'s tailnet node was renamed** from its original name; the fleet
  host id `openclaw` and its tailnet node name are not the same string. The
  tailnet also lists an unrelated Windows node that maps to no fleet host in
  `config/models.yaml`; its identity is left unstated rather than guessed.
- Fleet host ids and tailnet node names drift apart over time. Treat
  `config/machines.local.yaml` as the mapping of record, and re-confirm with
  `tailscale status` rather than assuming a name from the host id.


## Machine specs snapshot

`config/machine_specs.yaml` is a separate, **auto-generated** hardware snapshot
of whichever box runs `scripts/detect_machine_specs.py`; it is keyed by that
box's OS **hostname**, not by fleet host id. Its `name: tower` is the snapshot of <!-- term-domain-exempt: fleet host id, not a domain -->
the hub box (whose hostname is `tower`). Note both the hub box and the `gaming` <!-- term-domain-exempt: fleet host id, not a domain -->
satellite happen to report OS hostname `tower`, so `name:` alone doesn't <!-- term-domain-exempt: fleet host id, not a domain -->
disambiguate them — the fleet host id (`tower` vs `gaming`) does. <!-- term-domain-exempt: fleet host id, not a domain -->

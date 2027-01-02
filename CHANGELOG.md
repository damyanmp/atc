# Changelog

All notable changes to `atc` are documented here. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/); versioning is not strict
semver (this is a personal tool, not a published library) but bumps roughly
track breaking config/CLI changes.

## [Unreleased]

### Fixed
- The `atc` launcher clears `PYTHONPATH`/`PYTHONHOME` before starting. A
  caller's PYTHONPATH (e.g. an agent harness venv) shadowed atc's venv and
  broke cffi, so the encrypted keyring failed and atc prompted for secrets
  that were already set.

## [0.7.0] - 2026-12-31

### Added
- `atc acars` reads what Beszel 0.22 agents report (each skipped, never read
  as zero, on older agents/hubs):
  - containers with a failing health check (WARN) or crashed — restarting,
    dead, or exited with a code other than 0/143 (CRIT), named with their
    Compose stack;
  - pending package updates: security updates WARN, others INFO;
  - root filesystem inodes, `--beszel-inode-warn/--beszel-inode-crit`
    (85/95);
  - failed systemd units and inactive timers (WARN);
  - SMART / Linux MD RAID devices in FAILED (CRIT) or WARNING (WARN, e.g.
    resync) state, and ZFS pools not ONLINE (CRIT), with scrub or vdev
    errors (WARN);
  - a down system says when it was last seen.
  Each finding's `next` points at the matching command (`atc docker logs`,
  `atc update hosts`, `atc get`).

## [0.6.0] - 2026-12-31

### Changed
- Beszel: a static API key (`beszel.api_key`, hub 0.22+ Settings > API Keys)
  is now the preferred auth and wins when both it and email/password are set.
  No login request is made when the key is set. `atc init` asks for the key
  first; `config.yaml.example` leads with it.
- Beszel: a hub that returns 0 systems is now reported as an error (dead,
  revoked or unshared API key) instead of a quiet, clean result.
- `atc acars`: the API-key expiry warning points at Settings > API Keys, and
  only checks expiry when the key is the auth in use.

### Deprecated
- Beszel `email`/`password` auth. It keeps working, with one stderr line per
  run and a warning in `atc config validate`. Next minor (0.7.0): `atc acars`
  raises a WARN while it's configured. Removal planned in 0.8.0.

### Fixed
- Keychain failures no longer dump a Python traceback. `atc secrets set/delete`
  (and anything else touching the keyring) print one line saying what failed and
  how to fix it, including macOS `-25244` (an item created by an older atc Python):
  the exact `security delete-generic-password` command plus the follow-up step.
  `atc secrets set` also says when the value was saved but the index update failed.
- `atc secrets delete` no longer reports a key the keychain refused to delete
  as "not found".

## [0.5.0] - 2026-12-26

### Added
- `atc config validate [--config PATH] [--strict] [-o json] [--no-keyring]` —
  reads config.yaml without starting anything. Says which file was used and
  which rule picked it (`--config`, `$ATC_CONFIG`, XDG, legacy repo-root),
  what atc made of each section, and finds: keys atc ignores (with a
  "did you mean" from the keys the loader actually reads), missing required
  keys, bad values, `keychain:` references not in the keyring (otherwise a
  `Secret needed:` prompt mid-command), plaintext secrets, a world-readable
  file, and broken sidecars. Unknown keys are found by running the real
  loader on tracked data, so there's no second schema to drift. Never prints
  secret values. Exit 1 on errors; `--strict` on warnings too.
- `atc acars`: every finding names the command to run next; a failed source
  is reported as `INCOMPLETE`, not an all-clear; `--strict` exits 1 on WARN or
  a failed source; new INFO source `Images` — running containers whose tag
  now names a different image in the registry (cached 6h, `--no-images` to
  skip). A container whose tag was merely removed on the host is resolved
  to the reference it was created from and compared like any other, so a
  lost local tag alone isn't reported. See README
  "Upgrading notes" for the JSON additions.
- `atc reboot nodes [ORDER...]` — interactive rolling Proxmox node reboots,
  one node at a time. Opens a plan editor first: reorder by position
  (`3 1 2`) or name, `up N`/`down N`/`mv N P`/`rm N`/`add NAME`, `w 5m` to
  change the wait, Enter to start. Per node: checks quorum and that every
  other node is online, reboots through a *different* node's API, waits for
  the node to come back, waits until every guest that was running is running
  again, waits `--wait` (default 10m), then **asks before the next node**
  (continue, reorder or drop the remaining nodes, or stop). Any failure stops
  the rollout and leaves the rest alone. `--no-pause` + `-y` runs unattended;
  `--boot-timeout`, `--guest-timeout`, `--poll`, `--dry-run`. Won't start
  while the node hosting the machine running atc is anywhere but last. Uses
  the API token (needs `Sys.PowerMgmt`), no SSH. Overlapping node reboots send
  every guest back to the network controller at once, and that burst can hang
  a UniFi Network app.
- `atc update nodes` ends with a hint to reboot nodes one at a time.
- `atc upgrade` shows the release tag for the local checkout and the remote
  tip (`Current: v0.5.0 (1a2b3c4)`, `v0.5.0+3` = three commits past the tag),
  and fetches tags so the remote's label is current.

### Changed
- `atc blackbox` rewritten to look at a past incident, not just "now".
  `--at` picks the incident time (`14:00`, `"yesterday 14:00"`,
  `"2026-12-22 03:10"`, `26h`), `--hours` how far back, `--after` how far past
  (default 30m with `--at`), `--tz` the zone for reading and printing times.
  Without `--at` it scans the last 24 hours (with `--at`, 2 hours before) and
  adds a "Hot spots" section: the busiest stretches, each with a ready-made
  zoom-in command. Loki is read in 2-hour slices, each with its own line cap,
  so a long window keeps its oldest hours.
  History comes from sources that keep it: Prometheus (alerts that fired,
  scrape targets down, host boots, container (re)starts and disappearances
  from cAdvisor, OOM kills, CPU/mem/disk peaks, gaps in Prometheus itself,
  Uptime Kuma `monitor_status` if scraped), Loki (journals, syslog/varlogs,
  error-level container logs, Pi-hole, and hosts/jobs that went quiet compared
  with the stretch before the window), Proxmox (failed tasks, node boots),
  Home Assistant (restarts, bursts of entities going unavailable, ignoring
  entities that flap all the time) and UniFi (device boots). Output is one
  time-ordered timeline with a verdict on top. Repeated lines are collapsed
  with a count, and messages running at their usual rate go to a Background
  section. Current state (container status, node and device tables) is
  labelled "now". Markdown by default; `-o json` for agents; `--out -` prints
  to stdout. `--hours` now takes fractions.
- SSH journal collection is only a fallback for hosts whose journal isn't in
  Loki, and uses `ssh.guest_users` for the login user.

### Fixed
- `atc blackbox` no longer reports "event fetch failed" as outages on every
  Docker environment. The Docker `/events` call had no `until`, so Docker kept
  streaming until the read timed out. `fetch_container_events` now always
  sends `until`. Blackbox no longer uses Docker events at all: Docker keeps 256
  events and health checks fill that in about two minutes.
- `atc blackbox` read the docker-1 journal as root, which docker-1 refuses, and
  printed the refusal banner as if it were the journal. A refused login is now
  reported as an error.
- `atc blackbox` no longer pulls info-level lines into the dump. Grafana's
  `err=` info lines and Loki logging blackbox's own queries made up most of the
  old file.
- `atc unifi *` no longer dumps a Python traceback when the controller fails.
  A 502/503/504/401/403/404, a timeout or an unreachable console now prints a
  one-line error plus a next-step hint on stderr and exits 1. For example,
  502 means UniFi OS is up but the Network app behind it is hung. The lib now
  raises `UniFiError`, a `RuntimeError` subclass, so existing callers still
  catch it.
- Beszel: Net I/O and Disk I/O always showed "—". Agents 0.21+ no longer put
  network/disk rates, memory/swap sizes or disk size in `systems.info`; atc
  now reads them from the newest 1-minute `system_stats` record. Network is
  the sum of physical NICs from `ni` (`b` counts bonds/bridges/tunnels on top
  of their member NICs, doubling the figure on bonded hosts), falling back to
  `b`, then the pre-0.13 MB/s keys. `info.dt` is a temperature on 0.21, not
  disk total, and is no longer read as one. A value the agent didn't report
  is `None` and shows as "?", not as zero traffic; merged guests without
  Beszel rates fall back to Proxmox's counters.
- `atc push-key` pushed `~/.ssh/id_ed25519.pub` whenever it existed, even when
  atc logged in with a different key, then reported success. It now pushes
  the `.pub` of the key atc logs in with (`ssh.key_file` first; `-k` still
  overrides) and logs in once afterwards to prove it: ❌ with the reason,
  the pushed key and the offered keys if the login fails.
- `ssh.key_file` was never passed to the SSH client. atc now offers it first,
  followed by the default `~/.ssh/id_*` keys and the ssh-agent, so pinning a
  key never drops one that worked before. Passphrase-protected key files are
  skipped instead of failing the connection.
- Key injection for a non-root user wrote to `/home/<user>/.ssh` as root even
  when the user didn't exist, and left the files root-owned (sshd rejects
  that). It now fails with "user does not exist", takes the home directory
  from the passwd entry, and chowns `.ssh` to the user. Unsafe user names or
  keys are rejected.
- `atc update hosts`: a refused login now prints which user was used, where
  that comes from (`ssh.guest_users` / `guest_users.yaml`) and the
  `atc push-key` command.
- The `atc radar` update screen ignored `ssh.guest_users` and always logged in
  as `ssh.default_user`.

## [0.4.0] - 2026-12-16

### Added
- `install.sh` — one-line installer (`curl … | bash`) or `./install.sh` from
  a checkout: clones/updates, installs uv, builds the venv on Python 3.12,
  links `~/bin/atc`, sets the keyring file fallback on headless Linux, then
  offers `atc init` / `atc import`. Idempotent.
- `uninstall.sh` — reverses the install step by step (symlink, keychain
  secrets incl. leftover plaintext copies, encrypted keyring, config dir,
  checkout). Asks per step, defaults to keeping data; `--all` skips prompts.
- `atc init` opens with an 8-bit banner (control tower on a server rack,
  terminal prompt), step headings, an integration status table, and a
  closing summary. Banner is skipped on no-colour or <71-column terminals.

- `atc logs` — fetch Loki logs in one call: `--host/-H` (case-insensitive),
  `--container/-c` (substring), `--job/-j`, `--label k=v`, `--grep/-g` /
  `--exclude/-x` (literal, or RE2 with `-E`), `--since/--until` (`15m`, `2h`,
  `3d`), `-n` (cap 5000), `--count` per host/container, raw `--query`.
  Lines print oldest first, ANSI codes stripped, and consecutive lines that
  differ only in numbers/ids collapse to one with `[×N]` (`--no-collapse`).
  `-o json` lists labels once per stream. `atc logs labels [name]` lists
  what you can filter on. Exit 3 = no lines.
- `atc unifi vpn [--key PUBKEY|NAME]` — WireGuard server(s), registered peers
  (key fingerprints only), live connections and remote-user counts. `--key`
  exits 1 when no peer matches (client key not registered on the server).
- `atc unifi client <query> [--offline]` — one client's IP, network, AP,
  signal, satisfaction, uptime and last-seen, matched by name/hostname/MAC/
  IP/vendor. Exit 1 on no match.
- `atc export [FILE]` / `atc import FILE` — move an install to a new machine.
  One passphrase-encrypted bundle (scrypt + AES-256-GCM) holds every indexed
  secret, `local_only` flags, the auth PIN, and `config.yaml` +
  `guest_users.yaml` + `guest_update_cmds.yaml`. Import writes into the new
  machine's own keyring backend, backs up differing config files, keeps
  differing secrets unless `--overwrite`, supports `--dry-run`, and reads
  every value back. No plaintext mode.

### Fixed
- README clone URL is HTTPS (SSH failed on machines without a GitHub key);
  secrets-sharing docs point at `atc export` / `atc import`.
- `atc docker logs --since` (and `atc blackbox`'s per-container log window) now actually limit by time. The seconds value was passed straight to Docker's `since`, which is an absolute Unix timestamp, so `--since 7200` meant "since 1970" and every call fetched the container's full history, limited only by `--tail`. A large `-n` on a noisy container could exhaust host memory. Log text is also printed without Rich markup parsing, so lines like `[AF_INET]` show as-is.
- `atc update nodes`/`hosts` now flag a pending reboot on Proxmox VE and plain Debian. The check used to rely only on Ubuntu's `/var/run/reboot-required`, which Debian-based Proxmox never writes, so nodes running an old kernel with a newer one installed showed "no reboot". It now also compares `uname -r` with the newest `/boot/vmlinuz-*` and prints the reason (e.g. `kernel 7.0.0-3-pve running, 7.0.14-29-pve installed`).

### Changed
- Fresh headless boxes (no OS keychain) never store secrets in the
  plaintext keyring: atc creates its AES-256 encrypted store, empty, before
  the first write (`atc init`, `atc import`, `atc secrets set`,
  `atc auth set-pin`; `install.sh` does it up front). It's skipped when an
  OS keychain is active or the plaintext file already holds secrets —
  `atc secrets migrate-encryption` still handles that case, and now also
  creates the empty store when there's nothing to migrate.
- `atc acars` UniFi port alerts are now based on recent change, not lifetime totals. Link-down and rx/tx error counters are compared against a rolling 24h history stored in `acars_state.json` next to `config.yaml`. An old flap stops alerting once it leaves the window, and a switch reboot (counter or uptime going down) starts a new baseline. The first run after upgrading only records a baseline and raises no port alerts.
- `atc acars` Pi-hole FTL messages now end with their age, e.g. `(2h ago)`. Messages older than 24h are dropped (they stay visible in the Pi-hole UI), except `DISK_MESSAGE`/`DISK_EXTENDED`. Messages without a usable timestamp are kept and marked `(age unknown)`.

### Security
- Env files (`.env`, `.env.*`, `*.env`) are gitignored, and a tracked `.githooks/pre-commit` runs gitleaks on staged changes and blocks commits that contain secrets. Enable once per clone with `git config core.hooksPath .githooks` (needs `gitleaks` on PATH).

## [0.3.0] - 2026-10-24

### Breaking
- **The mobile QR wire format changed.** `mobile_qr` payloads are now
  passphrase-encrypted (`ATCQR1:` + base64; scrypt-derived AES-256-GCM, with
  a fresh salt and nonce on every run). A scanner that reads the old plaintext
  YAML QR has to be updated; the ATCQR1 format is documented in the repo.
- **SSH host-key verification is now on by default.** `verify_host_keys`
  defaults to `true`. A config that never set it used to connect with
  `StrictHostKeyChecking=no`. Set it to `false` explicitly only when you
  mean it.

### Security
- The mobile QR config no longer embeds plaintext Proxmox/Plex/Tautulli/*arr/
  Seerr/Portainer/Beszel credentials, either in the terminal QR or in a
  `--save` PNG. You are prompted for the passphrase (min 8 chars, typed twice);
  it is never written to disk or passed as an argument.
- The UniFi write helpers (`delete_port_forward`, `update_port_forward`,
  `update_firewall_zone_v1`, `update_firewall_policy_v1`,
  `delete_firewall_policy_v1`, `create_firewall_policy_v1`) are now
  **dry-run by default**. They return a `UniFiWritePlan` (method, URL, body)
  and send nothing unless called with `dry_run=False` or via
  `execute_write_plan()`. A new `cli._unifi_apply()` guard is in place for
  future write commands: it prints the plan, honours `--dry-run`, and sends
  only with `-y/--yes` or an interactive confirm.

### Added
- `atc acars` shows Pi-hole FTL's own diagnostic messages
  (`/api/info/messages`: rate limits, certificate mismatch, gravity/list
  failures, disk, NTP and more) for every configured Pi-hole instance.

### Fixed
- `atc upgrade` now recovers when the remote history was rewritten (a
  force-push after a PII scrub). It used to fail on `--ff-only` every time.
- `atc quick list` and the TUI now parse quick-site's new card-based directory
  page, keeping the old format as a fallback. They used to report
  "nothing published".


### Media overhaul

**Fixed**
- Seerr request status `5` (completed) was unmapped and showed as "pending";
  media statuses `6`/`7` (blocklisted/deleted) showed as "unknown".
- `media seerr list` only read the newest 100 requests before filtering —
  it now pages through all of them, and looks up titles only for rows shown.
  The default view hides available, completed and declined requests.
- `media status` reported Seerr as "online" with no version (reads `/api/v1/status` now).
- `seerr request` refuses duplicates (already available / processing / in an
  active request; TV checks per season) unless `--force`.
- Queue reasons were often blank (`statusMessages[0].messages` empty) — now
  falls back to the status title; queue fetch pages past 100 records.
- Pipeline "Download" stage said "Imported" for movies whose file was since
  deleted; stuck queue items now show as stuck with a suggested fix.

**Added**
- `atc media queue [--stuck] [-o json]` — Radarr + Sonarr queue, one row per
  download (season packs collapsed), stuck detection + fix hints.
- `atc media search <title> | --tmdb ID --type T [--season N]` — force one
  indexer search when Seerr didn't trigger one.
- `media_search:` config section (`enabled`, `max_items`, `min_healthy_pct`)
  replacing the hardcoded `ENABLE_ARR_SEARCH` constant. Every search path
  (search, search-missing, search-today, pipeline menu) checks it, plus an
  indexer-health gate (from the *arr's own health checks), per-item cooldowns,
  and skip-if-queued. `--force` overrides once. Exit 3 = refused by a guard rail.
- `acars` "Media" source: stuck queue items, *arr health errors, indexers
  mostly failing, failed Seerr requests (all WARN).
- `-o json` on `pipeline`, `calendar`, `status`, `today`, `queue`, `search`,
  `seerr request`; `poster_url` in `seerr search -o json`.
- `pipeline`/`calendar`/`search` never prompt without a TTY: ambiguous titles
  print candidates and exit 2 (`--pick N` or `--tmdb ID --type T`).
- `seerr request --seasons 1,3` / `2-4`.

**Changed / removed**
- `radarr|sonarr search-missing` no longer fire the broad
  MissingMoviesSearch/MissingEpisodeSearch (whole backlog × every indexer).
  They search the newest `--limit N` items (default `media_search.max_items`),
  skipping queued/cooled-down ones, so repeated runs roll through the backlog.
  Radarr skips titles that aren't released yet.
- Removed `media radarr status` / `media sonarr status` (use `media status --radarr|--sonarr`).
- `media status` exits 1 when a configured service is down.
- `search-today` matches the queue per episode, not per series.
- Merged the two near-identical pipeline implementations (search vs calendar).

### Added
- `atc acars -o json` — machine-readable alert digest for scripts and
  monitoring wrappers: `{summary: {total, crit, warn, sources_checked},
  alerts: [{severity, source, message}], source_errors: [...]}`. No spinner
  or table in JSON mode; exit code is still 1 when any CRIT is present.

## [0.2.0] - 2026-10-15

### Added
- `atc init` now opens with a p10k-`configure`-style keyring-hardening step:
  if the plaintext (base64) keyring fallback is active and has real secrets
  in it, it explains the risk and the upgrade path in plain language, asks
  one yes/no question, and runs `secrets migrate-encryption` on confirm.
  Already encrypted or nothing to migrate? A single confirmation line, no
  interruption. `config.keyring_backend_status()` is the reusable detection
  helper behind it (used standalone too, e.g. future `atc secrets status`).
- `atc secrets migrate-encryption` — upgrades the headless-Linux plaintext
  (base64, not encrypted) keyring fallback to a real AES-256-GCM encrypted
  backend (`keyrings.cryptfile`), protected by a freshly generated
  0600-permissioned master password file. Read-only against the old
  plaintext backend (never modified/deleted), verifies every migrated value
  byte-for-byte, safe to re-run. `atc` auto-detects and switches to the
  encrypted backend on every subsequent run once it exists, with no config
  changes needed and no impact on macOS/GNOME-Keyring/KWallet setups where
  a real OS keychain is already in use. Uses Argon2 KDF params tuned for a
  machine-generated random master password rather than the library's
  human-password-oriented defaults (time_cost=2, 19MB memory vs the
  library's time_cost=15, 64MB) — the stock defaults re-derive the key on
  every individual secret lookup and made multi-secret commands (`atc
  pihole status`, `atc acars`) take 8-10s; tuned params keep them at ~1-2s.
- `atc init` — interactive setup wizard. Lists all 20 supported config
  sections with a checkmark for what's already configured; pick sections by
  number, `all`, or quit. Secrets are stored in the OS keychain automatically
  (never written to config.yaml in plaintext). Safe to re-run — untouched
  sections are preserved, only selected sections are replaced. Also supports
  `atc init <section>` for a non-interactive single-section add/update.
  Backed by a declarative registry (`lib/config_sections.py`) with 23 unit
  tests, and end-to-end verified against real scratch config files covering
  scalar sections, secret fields, list sections (multi-instance Pi-hole),
  the interactive menu, and merge-preserves-existing-sections behavior.
- `atc upgrade` — self-update command. Repo-agnostic (reads the checkout's
  own git remote, so forks self-update from themselves automatically),
  refuses to run on a dirty working tree, fast-forward-only pulls, and
  re-syncs dependencies via `uv sync` afterward. `--check`/`--yes`/
  `--remote-url` flags. Verified end-to-end against real scratch git repos
  (check/pull/dirty-refusal/fork-remote scenarios), not just unit-mocked.
- TUI screens for Docker/Portainer, UniFi, Prometheus metrics, Proxmox
  backups, and Quick sites — closes most of the CLI/TUI parity gap
  (`versions`, and the admin-only `unifi`/`npm`/`ha`/`certs`/`acars`/
  `secrets`/`auth` commands, remain CLI-only by design).

## [0.1.0] - 2026-09-08

Initial standalone release — extracted from `pentagon-management`
(`infrastructure/cli/`) into its own repo with full git history preserved
via `git-filter-repo`.

### Added
- `COMPATIBILITY.md` — required API/version matrix per integration (e.g.
  Pi-hole v6+ only, InfluxDB 2.x only, Radarr/Sonarr v3 API only).
- Full install instructions in `README.md` (uv, PATH, keyring backend
  bootstrap, optional PIN auth).
- `keyrings.alt` as a declared dependency — fixes a previously-silent gap
  where headless/no-secret-service Linux boxes couldn't use `atc secrets`
  at all (`ModuleNotFoundError: No module named 'keyrings'`).
- Test coverage for `lib/registry.py` (n-2 version-pin logic) and
  `lib/portainer.py` (container state/health classification) — previously
  untested at 0%.
- CI (GitHub Actions): ruff lint, mypy (advisory), pytest with coverage on
  every push/PR.
- `ruff` linting config (minimal ruleset: `E`, `F`, `UP`, `B` — not the full
  opinionated default, to avoid drowning real signal in a codebase that was
  never linted before) and `mypy` config (advisory only, not yet gating).

### Fixed
- `tests/test_config.py` — stale import of `DSMConfig`, which was replaced
  by `BeszelConfig` in an earlier (pre-extraction) commit; test suite
  couldn't even be collected until this was fixed.
- `tests/test_tautulli.py` — `TautulliStream` fixture helpers were missing
  the (now-required) `session_id` field, causing 7 test failures.
- Two genuinely undefined names in `cli.py` (`NodeStatus`, `PlexMatch` used
  in forward-ref type annotations but never imported) — harmless at runtime
  (quoted annotations aren't evaluated) but real gaps caught by `ruff`/type
  checking.
- Untracked a large (~700KB) diagnostic dump file (`blackbox-*.txt`) that
  had been committed to the old repo; added to `.gitignore`.

### Changed
- Repo structure flattened: `infrastructure/cli/*` is now repo root.

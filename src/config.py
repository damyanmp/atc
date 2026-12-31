"""Config loader — reads config.yaml into typed dataclasses.

Secrets can be stored in the system keychain rather than in plain text.
Use the sentinel  keychain:<key-name>  as a value in config.yaml, e.g.:

    token_value: keychain:pve-01-token

On first use atc will prompt for the value and store it in the keychain.
Subsequent runs fetch it silently.  Run  atc secrets  to manage stored keys.
"""
from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import keyring
import yaml

KEYCHAIN_SERVICE = "atc"
KEYCHAIN_PREFIX = "keychain:"

# ── Encrypted keyring backend (optional, opt-in) ─────────────────────────────
# On headless Linux boxes with no OS Secret Service daemon (GNOME
# Keyring/KWallet), the `keyring` package silently falls back to
# keyrings.alt.file.PlaintextKeyring — a base64-encoded, NOT encrypted, file.
# If a migrated AES-256 encrypted backend + master-password file are present
# (see migrate_atc_keyring.py), switch to that instead. This never touches
# or requires the old plaintext file; if the encrypted backend/password
# aren't present, `keyring` uses its normal auto-detected backend unchanged
# (macOS Keychain, Secret Service, or the plaintext fallback).
_ENCRYPTED_KEYRING_PASSWORD_FILE = Path.home() / ".config/atc/keyring.key"
_ENCRYPTED_KEYRING_FILE = Path.home() / ".local/share/atc-keyring/keyring_crypt.cfg"


def _try_use_encrypted_keyring() -> None:
    if not (_ENCRYPTED_KEYRING_PASSWORD_FILE.exists() and _ENCRYPTED_KEYRING_FILE.exists()):
        return
    try:
        backend_cls = _fast_cryptfile_keyring_class()
    except ImportError:
        return
    try:
        password = _ENCRYPTED_KEYRING_PASSWORD_FILE.read_text().strip()
        if not password:
            return
        backend = backend_cls()
        backend.file_path = str(_ENCRYPTED_KEYRING_FILE)
        backend.keyring_key = password
        keyring.set_keyring(backend)
    except Exception as exc:
        # Never hard-fail config loading over a keyring backend issue —
        # fall through to whatever `keyring` auto-detected. But don't
        # swallow it silently: a fallback to the plaintext keyring means
        # secrets that only exist in the encrypted backend (e.g. beszel
        # creds) will look "unset" and trigger an interactive re-prompt,
        # which aborts non-interactively. Log so that's debuggable.
        print(f"atc: encrypted keyring backend failed, falling back ({exc!r})", file=sys.stderr)


def _fast_cryptfile_keyring_class():
    """CryptFileKeyring subclass with Argon2 cost params tuned for a
    cryptographically-random master password rather than a human-memorable
    one.

    keyrings.cryptfile's defaults (time_cost=15, memory_cost=64MB) are
    calibrated to make brute-forcing a *weak, guessable* password
    computationally expensive — the classic password-hashing threat model.
    Our master password (see secrets_migrate_encryption) is a
    secrets.token_urlsafe(48) value with ~384 bits of entropy: brute force
    is already astronomically infeasible regardless of KDF cost, so the
    extra hardening buys nothing here while costing ~400ms of Argon2 work
    on EVERY individual secret lookup (each stored secret has its own
    random salt, so the KDF reruns per-secret, not once per process — a
    command resolving 5+ config secrets was taking 8-10s as a result).

    OWASP's own "second recommended option" for interactive, low-value KDF
    use (2 iterations, 19MB memory, 1 thread) is dramatically cheaper
    (~35-40ms) while still not being "free" against a hypothetical offline
    attacker — and the actual security here rests on the master password's
    entropy, not the KDF's cost, since that password is machine-generated
    and never human-chosen.
    """
    from keyrings.cryptfile.cryptfile import CryptFileKeyring

    class FastCryptFileKeyring(CryptFileKeyring):
        time_cost = 2
        memory_cost = 19 * 1024  # 19 MB, in KiB per argon2-cffi's units
        parallelism = 1

    return FastCryptFileKeyring


_try_use_encrypted_keyring()


def _resolve_secret(raw_value: str, key_hint: str) -> str:
    """If raw_value is a keychain sentinel, look up (or prompt+store) the real value."""
    if not isinstance(raw_value, str) or not raw_value.startswith(KEYCHAIN_PREFIX):
        return raw_value

    key_name = raw_value[len(KEYCHAIN_PREFIX):]
    stored = keyring.get_password(KEYCHAIN_SERVICE, key_name)
    if stored:
        return stored

    # Not stored yet — prompt once and save
    print(f"\n🔑  Secret needed: {key_hint!r} (key: {key_name!r})")
    print("    This will be stored securely in your system keychain.")
    try:
        import getpass
        value = getpass.getpass("    Enter value: ").strip()
    except (KeyboardInterrupt, EOFError):
        print("\nAborted.")
        sys.exit(1)

    if not value:
        print("    Empty value — aborting.")
        sys.exit(1)

    secret_set(key_name, value)
    print(f"    ✅  Stored in keychain as {key_name!r}\n")
    return value


# ── Infrastructure ────────────────────────────────────────────────────────────

@dataclass
class ProxmoxClusterConfig:
    host: str
    user: str
    token_name: str
    token_value: str
    port: int = 8006
    verify_ssl: bool = False


@dataclass
class GuestUpdateCmd:
    cmd: str
    headless: bool = False
    use_sudo: bool = True   # False for user-level tools that refuse root (e.g. Homebrew)


@dataclass
class SSHConfig:
    default_user: str = "root"
    key_file: str = "~/.ssh/id_rsa"
    connect_timeout: int = 10
    node_host_pattern: str = "{name}"  # e.g. "pve-{name}.local.example.com"
    verify_host_keys: bool = True      # set False to skip ~/.ssh/known_hosts checking (lab rebuilds)
    guest_users: dict = field(default_factory=dict)                      # guest name → ssh user
    guest_update_cmds: dict = field(default_factory=dict)                # guest name → GuestUpdateCmd

    @property
    def expanded_key_file(self) -> str:
        return os.path.expanduser(self.key_file)

    def node_host(self, node_name: str) -> str:
        return self.node_host_pattern.format(name=node_name)

    def guest_user(self, guest_name: str) -> str | None:
        return self.guest_users.get(guest_name)

    def guest_update_cmd(self, guest_name: str) -> GuestUpdateCmd | None:
        return self.guest_update_cmds.get(guest_name)


# ── Monitoring ────────────────────────────────────────────────────────────────

@dataclass
class BeszelConfig:
    host: str
    api_key: str = ""     # preferred: static user token (hub 0.22+ Settings > API Keys)
    email: str = ""        # deprecated fallback: user login (removal planned in 0.8.0)
    password: str = ""     # deprecated fallback: user login password
    port: int = 443
    https: bool = True
    verify_ssl: bool = False

    @property
    def base_url(self) -> str:
        scheme = "https" if self.https else "http"
        return f"{scheme}://{self.host}:{self.port}"

    @property
    def has_login(self) -> bool:
        return bool(self.email and self.password)

    @property
    def auth_mode(self) -> str:
        """"api_key" or "login". The API key wins when both are set."""
        return "api_key" if self.api_key else "login"


# ── Network ───────────────────────────────────────────────────────────────────

@dataclass
class UniFiConfig:
    host: str
    api_key: str = ""        # preferred: UniFi Network 8.x+ API key
    username: str = ""       # fallback: username/password cookie auth
    password: str = ""
    port: int = 443
    https: bool = True
    udm: bool = True         # True for UDM/UDR (adds /proxy/network/ prefix)
    site: str = "default"
    verify_ssl: bool = False

    @property
    def base_url(self) -> str:
        scheme = "https" if self.https else "http"
        return f"{scheme}://{self.host}:{self.port}"


@dataclass
class PiholeInstanceConfig:
    name: str
    host: str
    password: str
    port: int = 80
    https: bool = False
    verify_ssl: bool = False
    primary: bool = False

    @property
    def base_url(self) -> str:
        scheme = "https" if self.https else "http"
        return f"{scheme}://{self.host}:{self.port}"


# ── Home Automation ───────────────────────────────────────────────────────────

@dataclass
class HAStatConfig:
    name: str
    entity: str
    unit: str = ""


@dataclass
class HAConfig:
    host: str
    token: str
    port: int = 8123
    https: bool = False
    verify_ssl: bool = False
    stats: list[HAStatConfig] = field(default_factory=list)

    @property
    def base_url(self) -> str:
        scheme = "https" if self.https else "http"
        return f"{scheme}://{self.host}:{self.port}"


# ── Media ─────────────────────────────────────────────────────────────────────

@dataclass
class PlexConfig:
    host: str
    token: str
    port: int = 32400
    https: bool = False
    verify_ssl: bool = False

    @property
    def base_url(self) -> str:
        scheme = "https" if self.https else "http"
        return f"{scheme}://{self.host}:{self.port}"


@dataclass
class ArrConfig:
    """Shared config for Radarr and Sonarr (both use the Servarr API)."""
    name: str           # "radarr" or "sonarr" — used in keychain key names
    host: str
    api_key: str
    port: int = 80
    base_path: str = ""  # e.g. "/radarr" or "/sonarr"
    https: bool = False
    verify_ssl: bool = False

    @property
    def base_url(self) -> str:
        scheme = "https" if self.https else "http"
        return f"{scheme}://{self.host}:{self.port}{self.base_path}"


@dataclass
class SeerrConfig:
    host: str
    api_key: str
    port: int = 443
    https: bool = True
    verify_ssl: bool = False

    @property
    def base_url(self) -> str:
        scheme = "https" if self.https else "http"
        return f"{scheme}://{self.host}:{self.port}"


@dataclass
class MediaSearchConfig:
    """Guard rails for forcing Radarr/Sonarr indexer searches from atc.

    Seerr sometimes never searches for a request, so atc can force one — but
    unbounded searches got indexers throttled. Off by default; `--force` on a
    single command overrides `enabled` (and the health gate) one time.
    """
    enabled: bool = False
    max_items: int = 10            # cap per search-missing run (rolling batches via cooldown)
    min_healthy_pct: int = 50      # refuse when fewer auto-search indexers than this % are healthy


@dataclass
class TautulliConfig:
    host: str
    api_key: str
    port: int = 8181
    https: bool = False
    verify_ssl: bool = False

    @property
    def base_url(self) -> str:
        scheme = "https" if self.https else "http"
        return f"{scheme}://{self.host}:{self.port}"


# ── Monitoring ────────────────────────────────────────────────────────────────

@dataclass
class OpenSpeedTestConfig:
    host: str
    port: int = 3000
    https: bool = False
    verify_ssl: bool = False

    @property
    def base_url(self) -> str:
        scheme = "https" if self.https else "http"
        return f"{scheme}://{self.host}:{self.port}"


@dataclass
class TLSCheckConfig:
    name: str
    host: str
    port: int = 443
    sni: str | None = None  # SNI override — useful for wildcard certs on internal IPs
    verify_ssl: bool = True


# ── Docker Hub ───────────────────────────────────────────────────────────────

@dataclass
class DockerHubConfig:
    """Optional Docker Hub credentials for authenticated tag-list API calls.

    Without this, atc queries Docker Hub anonymously and will hit rate limits
    quickly when checking many images. Create a Personal Access Token (PAT) at
    hub.docker.com → Account Settings → Personal access tokens.

    config.yaml:
        docker_hub:
          username: damyanmp
          token: keychain:dockerhub-token
    """
    username: str
    token: str    # Docker Hub PAT (read-only scope is enough)


# ── Portainer ─────────────────────────────────────────────────────────────────

@dataclass
class PortainerConfig:
    host: str
    api_key: str          # Portainer API token
    port: int = 9000
    https: bool = False
    verify_ssl: bool = False

    @property
    def base_url(self) -> str:
        scheme = "https" if self.https else "http"
        return f"{scheme}://{self.host}:{self.port}"


# ── Nginx Proxy Manager ──────────────────────────────────────────────────────

@dataclass
class NginxProxyManagerConfig:
    host: str
    email: str = ""         # admin login email (keychain-backed) — fallback auth
    password: str = ""      # admin login password (keychain-backed) — fallback auth
    token: str = ""         # pre-issued long-lived JWT (keychain-backed) — preferred auth
    port: int = 81
    https: bool = False
    verify_ssl: bool = False

    @property
    def base_url(self) -> str:
        scheme = "https" if self.https else "http"
        return f"{scheme}://{self.host}:{self.port}"


# ── Monitoring ────────────────────────────────────────────────────────────────

@dataclass
class UptimeKumaConfig:
    host: str
    api_key: str = ""
    slug: str = "default"
    port: int = 3001
    https: bool = False
    verify_ssl: bool = False

    @property
    def base_url(self) -> str:
        scheme = "https" if self.https else "http"
        return f"{scheme}://{self.host}:{self.port}"


@dataclass
class PrometheusConfig:
    host: str
    port: int = 9090
    https: bool = False
    verify_ssl: bool = False

    @property
    def base_url(self) -> str:
        scheme = "https" if self.https else "http"
        return f"{scheme}://{self.host}:{self.port}"


@dataclass
class LokiConfig:
    host: str
    port: int = 3100
    https: bool = False
    verify_ssl: bool = False

    @property
    def base_url(self) -> str:
        scheme = "https" if self.https else "http"
        return f"{scheme}://{self.host}:{self.port}"


@dataclass
class InfluxDBConfig:
    host: str
    org: str
    token: str
    port: int = 8086
    https: bool = True
    verify_ssl: bool = True

    @property
    def base_url(self) -> str:
        scheme = "https" if self.https else "http"
        # Support a bare hostname (reverse-proxied, no explicit port) as well
        # as host:port — atc's other *Config classes always assume a port,
        # but InfluxDB here sits behind a TLS-terminating reverse proxy on
        # the default 443, so an explicit ':8086' would be wrong.
        if self.port in (443, 80):
            return f"{scheme}://{self.host}"
        return f"{scheme}://{self.host}:{self.port}"


# ── Blackbox ──────────────────────────────────────────────────────────────────

@dataclass
class BlackboxSshHost:
    name: str
    host: str
    user: str = ""  # empty = use ssh.default_user


@dataclass
class BlackboxConfig:
    ssh_hosts: list[BlackboxSshHost] = field(default_factory=list)
    # Proxmox nodes are always added automatically


@dataclass
class QuickConfig:
    """'atc quick' ad hoc file/page hosting — all fields are site-specific,
    fill these in from your own setup (see config.yaml.example)."""
    domain: str = ""  # e.g. "quick.local.example.com"
    image: str = ""  # e.g. "ghcr.io/youruser/quick-site:latest"
    fallback_ip: str = ""  # known LAN IP of the target host, empty = no fallback
    cert_id: int = 0  # NPM certificate id to attach, 0 = no cert


# ── Top-level config ──────────────────────────────────────────────────────────

@dataclass
class Config:
    proxmox: ProxmoxClusterConfig = field(default_factory=lambda: ProxmoxClusterConfig("", "", "", ""))
    ssh: SSHConfig = field(default_factory=SSHConfig)
    beszel: BeszelConfig | None = None
    pihole_instances: list[PiholeInstanceConfig] = field(default_factory=list)
    ha: HAConfig | None = None
    plex: PlexConfig | None = None
    radarr: ArrConfig | None = None
    sonarr: ArrConfig | None = None
    tautulli: TautulliConfig | None = None
    seerr: SeerrConfig | None = None
    media_search: MediaSearchConfig = field(default_factory=MediaSearchConfig)
    openspeedtest: OpenSpeedTestConfig | None = None
    tls_checks: list[TLSCheckConfig] = field(default_factory=list)
    uptimekuma: UptimeKumaConfig | None = None
    portainer: PortainerConfig | None = None
    nginx_proxy_manager: NginxProxyManagerConfig | None = None
    prometheus: PrometheusConfig | None = None
    loki: LokiConfig | None = None
    influxdb: InfluxDBConfig | None = None
    unifi: UniFiConfig | None = None
    blackbox: BlackboxConfig = field(default_factory=BlackboxConfig)
    docker_hub: DockerHubConfig | None = None
    quick: QuickConfig = field(default_factory=QuickConfig)
    scripts_dir: str | None = None
    refresh_interval: int = 30
    config_path: Path = field(default_factory=Path)

    @property
    def resolved_scripts_dir(self) -> Path:
        # No scripts_dir configured: default to a `scripts/` folder next to
        # config.yaml rather than walking up into sibling repos (the old
        # "../../" default was only correct back when atc lived nested
        # inside pentagon-management; after the 2026-09-08 repo split it
        # silently resolved to ~/repos and scanned every sibling checkout).
        base = self.config_path.parent if self.config_path else Path.cwd()
        if not self.scripts_dir:
            return (base / "scripts").resolve()
        raw = Path(self.scripts_dir).expanduser()
        return raw.resolve() if raw.is_absolute() else (base / raw).resolve()


# ── Loader ────────────────────────────────────────────────────────────────────

def default_config_path() -> Path:
    """Resolve where config.yaml lives when no --config is given.

    Order: $ATC_CONFIG (explicit full path) > XDG config dir
    (~/.config/atc/config.yaml) > legacy repo-root config.yaml (back-compat
    for existing installs that haven't moved their file yet). The repo-root
    location sits inside a git working tree even though it's gitignored —
    moving real IPs/hostnames to the XDG path keeps them off disk anywhere
    `git add -A`/misconfigured .gitignore could ever reach them.
    """
    return resolve_config_path()[0]


def resolve_config_path(explicit: Path | None = None) -> tuple[Path, str]:
    """(path, rule) — the config.yaml atc would use, and which rule picked it.

    Same order as `default_config_path()`, plus an explicit `--config`
    first. `rule` is a short human label for `atc config validate`.
    """
    if explicit is not None:
        return Path(explicit).expanduser(), "--config"

    env_path = os.environ.get("ATC_CONFIG")
    if env_path:
        return Path(env_path).expanduser(), "$ATC_CONFIG"

    xdg_path = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "atc" / "config.yaml"
    if xdg_path.exists():
        return xdg_path, "~/.config/atc (XDG)"

    return Path(__file__).parent.parent / "config.yaml", "legacy repo-root fallback"


def load_config(config_path: Path | None = None) -> Config:
    """Load config.yaml, resolving any keychain:* secret sentinels."""
    if config_path is None:
        config_path = default_config_path()

    if not config_path.exists():
        raise FileNotFoundError(
            f"config.yaml not found at {config_path}\n"
            f"Copy config.yaml.example → config.yaml and fill in your values."
        )

    with open(config_path) as f:
        raw = yaml.safe_load(f)

    return build_config(raw, config_path, _resolve_secret)


def build_config(raw: dict, config_path: Path, resolve: Callable[[str, str], str]) -> Config:
    """Turn parsed config.yaml data into a Config.

    `resolve(raw_value, key_hint)` turns a secret field into its value —
    `_resolve_secret` at runtime; `atc config validate` passes a recorder
    that never touches the keyring, and a tracking dict as `raw` to find
    keys this function never reads (see lib.config_validate).
    """
    # Proxmox
    px_raw = raw.get("proxmox", {})
    proxmox = ProxmoxClusterConfig(
        host=px_raw["host"],
        port=int(px_raw.get("port", 8006)),
        user=px_raw["user"],
        token_name=px_raw["token_name"],
        token_value=resolve(px_raw["token_value"], "proxmox/cluster/token_value"),
        verify_ssl=bool(px_raw.get("verify_ssl", False)),
    )

    # SSH
    ssh_raw = raw.get("ssh", {})
    # guest_users: merge config.yaml's ssh.guest_users with the optional sidecar file
    guest_users: dict[str, str] = dict(ssh_raw.get("guest_users", {}))
    sidecar = config_path.parent / "guest_users.yaml"
    if sidecar.exists():
        with open(sidecar) as _f:
            guest_users.update(yaml.safe_load(_f) or {})
    # guest_update_cmds: optional sidecar for per-guest custom update commands
    # Supports both plain string ("update") and dict ({cmd: ..., headless: true, use_sudo: false})
    def _parse_update_cmds(raw_dict: dict) -> dict:
        out = {}
        for name, val in raw_dict.items():
            if isinstance(val, str):
                out[name] = GuestUpdateCmd(cmd=val)
            elif isinstance(val, dict):
                out[name] = GuestUpdateCmd(
                    cmd=val["cmd"],
                    headless=bool(val.get("headless", False)),
                    use_sudo=bool(val.get("use_sudo", True)),
                )
        return out

    guest_update_cmds: dict[str, GuestUpdateCmd] = _parse_update_cmds(ssh_raw.get("guest_update_cmds", {}))
    cmds_sidecar = config_path.parent / "guest_update_cmds.yaml"
    if cmds_sidecar.exists():
        with open(cmds_sidecar) as _f:
            guest_update_cmds.update(_parse_update_cmds(yaml.safe_load(_f) or {}))
    ssh = SSHConfig(
        default_user=ssh_raw.get("default_user", "root"),
        key_file=ssh_raw.get("key_file", "~/.ssh/id_rsa"),
        connect_timeout=int(ssh_raw.get("connect_timeout", 10)),
        node_host_pattern=ssh_raw.get("node_host_pattern", "{name}"),
        verify_host_keys=bool(ssh_raw.get("verify_host_keys", True)),
        guest_users=guest_users,
        guest_update_cmds=guest_update_cmds,
    )

    # Beszel
    beszel: BeszelConfig | None = None
    if "beszel" in raw:
        bz = raw["beszel"]
        beszel = BeszelConfig(
            host=bz["host"],
            port=int(bz.get("port", 443)),
            https=bool(bz.get("https", True)),
            api_key=resolve(bz["api_key"], "beszel/api_key") if bz.get("api_key") else "",
            email=resolve(bz["email"], "beszel/email") if bz.get("email") else "",
            password=resolve(bz["password"], "beszel/password") if bz.get("password") else "",
            verify_ssl=bool(bz.get("verify_ssl", False)),
        )
        if not beszel.has_login and not beszel.api_key:
            raise ValueError(
                "beszel config needs 'api_key' (Beszel > Settings > API Keys, hub 0.22+) "
                "or the deprecated 'email'+'password'."
            )

    # Pi-hole
    pihole_instances: list[PiholeInstanceConfig] = []
    for p in raw.get("pihole", []):
        ph_name = p["name"]
        pihole_instances.append(PiholeInstanceConfig(
            name=ph_name,
            host=p["host"],
            port=int(p.get("port", 80)),
            https=bool(p.get("https", False)),
            password=resolve(p["password"], f"pihole/{ph_name}/password"),
            verify_ssl=bool(p.get("verify_ssl", False)),
            primary=bool(p.get("primary", False)),
        ))

    # Home Assistant
    ha: HAConfig | None = None
    if "homeassistant" in raw:
        ha_raw = raw["homeassistant"]
        ha = HAConfig(
            host=ha_raw["host"],
            port=int(ha_raw.get("port", 8123)),
            https=bool(ha_raw.get("https", False)),
            token=resolve(ha_raw["token"], "homeassistant/token"),
            verify_ssl=bool(ha_raw.get("verify_ssl", False)),
            stats=[
                HAStatConfig(name=s["name"], entity=s["entity"], unit=s.get("unit", ""))
                for s in ha_raw.get("stats", [])
            ],
        )

    # Plex
    plex: PlexConfig | None = None
    if "plex" in raw:
        px2 = raw["plex"]
        plex = PlexConfig(
            host=px2["host"],
            port=int(px2.get("port", 32400)),
            https=bool(px2.get("https", False)),
            token=resolve(px2["token"], "plex/token"),
            verify_ssl=bool(px2.get("verify_ssl", False)),
        )

    # Radarr
    radarr: ArrConfig | None = None
    if "radarr" in raw:
        rr = raw["radarr"]
        radarr = ArrConfig(
            name="radarr",
            host=rr["host"],
            port=int(rr.get("port", 7878)),
            base_path=rr.get("base_path", ""),
            https=bool(rr.get("https", False)),
            api_key=resolve(rr["api_key"], "radarr/api_key"),
            verify_ssl=bool(rr.get("verify_ssl", False)),
        )

    # Sonarr
    sonarr: ArrConfig | None = None
    if "sonarr" in raw:
        sr = raw["sonarr"]
        sonarr = ArrConfig(
            name="sonarr",
            host=sr["host"],
            port=int(sr.get("port", 8989)),
            base_path=sr.get("base_path", ""),
            https=bool(sr.get("https", False)),
            api_key=resolve(sr["api_key"], "sonarr/api_key"),
            verify_ssl=bool(sr.get("verify_ssl", False)),
        )

    # Tautulli
    tautulli: TautulliConfig | None = None
    if "tautulli" in raw:
        tt = raw["tautulli"]
        tautulli = TautulliConfig(
            host=tt["host"],
            port=int(tt.get("port", 8181)),
            https=bool(tt.get("https", False)),
            api_key=resolve(tt["api_key"], "tautulli/api_key"),
            verify_ssl=bool(tt.get("verify_ssl", False)),
        )

    # Seerr (Overseerr / Jellyseerr)
    seerr: SeerrConfig | None = None
    if "seerr" in raw:
        sr2 = raw["seerr"]
        seerr = SeerrConfig(
            host=sr2["host"],
            port=int(sr2.get("port", 443)),
            https=bool(sr2.get("https", True)),
            api_key=resolve(sr2["api_key"], "seerr/api_key"),
            verify_ssl=bool(sr2.get("verify_ssl", False)),
        )

    # Forced *arr searches (guard rails) — always present, defaults = disabled
    ms = raw.get("media_search") or {}
    media_search = MediaSearchConfig(
        enabled=bool(ms.get("enabled", False)),
        max_items=max(1, int(ms.get("max_items", 10))),
        min_healthy_pct=min(100, max(0, int(ms.get("min_healthy_pct", 50)))),
    )

    # OpenSpeedTest
    openspeedtest: OpenSpeedTestConfig | None = None
    if "openspeedtest" in raw:
        ost = raw["openspeedtest"]
        openspeedtest = OpenSpeedTestConfig(
            host=ost["host"],
            port=int(ost.get("port", 3000)),
            https=bool(ost.get("https", False)),
            verify_ssl=bool(ost.get("verify_ssl", False)),
        )

    # TLS cert checks
    tls_checks = []
    for t in raw.get("tls", []):
        tls_checks.append(TLSCheckConfig(
            name=t["name"],
            host=t["host"],
            port=int(t.get("port", 443)),
            sni=t.get("sni"),
            verify_ssl=bool(t.get("verify_ssl", True)),
        ))

    # Portainer
    portainer: PortainerConfig | None = None
    if "portainer" in raw:
        pt = raw["portainer"]
        portainer = PortainerConfig(
            host=pt["host"],
            port=int(pt.get("port", 9000)),
            https=bool(pt.get("https", False)),
            api_key=resolve(pt["api_key"], "portainer/api_key"),
            verify_ssl=bool(pt.get("verify_ssl", False)),
        )

    # Nginx Proxy Manager
    nginx_proxy_manager: NginxProxyManagerConfig | None = None
    if "nginx_proxy_manager" in raw:
        npm = raw["nginx_proxy_manager"]
        nginx_proxy_manager = NginxProxyManagerConfig(
            host=npm["host"],
            port=int(npm.get("port", 81)),
            https=bool(npm.get("https", False)),
            token=resolve(npm["token"], "nginx_proxy_manager/token") if npm.get("token") else "",
            email=resolve(npm["email"], "nginx_proxy_manager/email") if npm.get("email") else "",
            password=resolve(npm["password"], "nginx_proxy_manager/password") if npm.get("password") else "",
            verify_ssl=bool(npm.get("verify_ssl", False)),
        )
        if not nginx_proxy_manager.token and not (nginx_proxy_manager.email and nginx_proxy_manager.password):
            raise ValueError(
                "nginx_proxy_manager config needs either 'token' (preferred) "
                "or both 'email' and 'password'."
            )

    # Uptime Kuma
    uptimekuma: UptimeKumaConfig | None = None
    if "uptimekuma" in raw:
        uk = raw["uptimekuma"]
        uptimekuma = UptimeKumaConfig(
            host=uk["host"],
            port=int(uk.get("port", 3001)),
            slug=uk.get("slug", "default"),
            https=bool(uk.get("https", False)),
            verify_ssl=bool(uk.get("verify_ssl", False)),
            api_key=resolve(uk.get("api_key", ""), "uptimekuma/api_key") if uk.get("api_key") else "",
        )

    # Prometheus
    prometheus: PrometheusConfig | None = None
    if "prometheus" in raw:
        pm = raw["prometheus"]
        prometheus = PrometheusConfig(
            host=pm["host"],
            port=int(pm.get("port", 9090)),
            https=bool(pm.get("https", False)),
            verify_ssl=bool(pm.get("verify_ssl", False)),
        )

    # Loki
    loki: LokiConfig | None = None
    if "loki" in raw:
        lk = raw["loki"]
        loki = LokiConfig(
            host=lk["host"],
            port=int(lk.get("port", 3100)),
            https=bool(lk.get("https", False)),
            verify_ssl=bool(lk.get("verify_ssl", False)),
        )

    # InfluxDB
    influxdb: InfluxDBConfig | None = None
    if "influxdb" in raw:
        idb = raw["influxdb"]
        influxdb = InfluxDBConfig(
            host=idb["host"],
            org=idb["org"],
            token=resolve(idb["token"], "influxdb/token"),
            port=int(idb.get("port", 8086)),
            https=bool(idb.get("https", True)),
            verify_ssl=bool(idb.get("verify_ssl", True)),
        )

    # UniFi
    unifi: UniFiConfig | None = None
    if "unifi" in raw:
        uf = raw["unifi"]
        unifi = UniFiConfig(
            host=uf["host"],
            port=int(uf.get("port", 443)),
            https=bool(uf.get("https", True)),
            udm=bool(uf.get("udm", True)),
            site=uf.get("site", "default"),
            verify_ssl=bool(uf.get("verify_ssl", False)),
            api_key=resolve(uf["api_key"], "unifi/api_key") if uf.get("api_key") else "",
            username=uf.get("username", ""),
            password=resolve(uf["password"], "unifi/password") if uf.get("password") else "",
        )

    # Blackbox
    bb_raw = raw.get("blackbox", {})
    blackbox = BlackboxConfig(
        ssh_hosts=[
            BlackboxSshHost(
                name=h["name"],
                host=h["host"],
                user=h.get("user", ""),
            )
            for h in bb_raw.get("ssh_hosts", [])
        ],
    )

    # Docker Hub (optional — needed for authenticated tag-list API calls)
    docker_hub: DockerHubConfig | None = None
    if "docker_hub" in raw:
        dh = raw["docker_hub"]
        docker_hub = DockerHubConfig(
            username=dh["username"],
            token=resolve(dh["token"], "docker_hub/token"),
        )

    # Quick (optional — 'atc quick' ad hoc file/page hosting)
    qk_raw = raw.get("quick", {})
    quick = QuickConfig(
        domain=qk_raw.get("domain", ""),
        image=qk_raw.get("image", ""),
        fallback_ip=qk_raw.get("fallback_ip", ""),
        cert_id=int(qk_raw.get("cert_id", 0)),
    )

    return Config(
        proxmox=proxmox,
        ssh=ssh,
        beszel=beszel,
        pihole_instances=pihole_instances,
        ha=ha,
        plex=plex,
        radarr=radarr,
        sonarr=sonarr,
        tautulli=tautulli,
        seerr=seerr,
        media_search=media_search,
        openspeedtest=openspeedtest,
        tls_checks=tls_checks,
        uptimekuma=uptimekuma,
        portainer=portainer,
        nginx_proxy_manager=nginx_proxy_manager,
        prometheus=prometheus,
        loki=loki,
        influxdb=influxdb,
        unifi=unifi,
        blackbox=blackbox,
        docker_hub=docker_hub,
        quick=quick,
        scripts_dir=raw.get("scripts_dir"),
        refresh_interval=int(raw.get("refresh_interval", 30)),
        config_path=config_path.resolve(),
    )


# ── Guest user persistence ────────────────────────────────────────────────────

def save_guest_user(config_path: Path, guest_name: str, user: str) -> None:
    """Persist a guest→user mapping to the guest_users.yaml sidecar file."""
    sidecar = config_path.parent / "guest_users.yaml"
    data: dict[str, str] = {}
    if sidecar.exists():
        with open(sidecar) as f:
            data = yaml.safe_load(f) or {}
    data[guest_name] = user
    with open(sidecar, "w") as f:
        yaml.dump(data, f, default_flow_style=False)


def save_guest_update_cmd(config_path: Path, guest_name: str, cmd: str, headless: bool = False, use_sudo: bool = True) -> None:
    """Persist a guest→update-command mapping to the guest_update_cmds.yaml sidecar file."""
    sidecar = config_path.parent / "guest_update_cmds.yaml"
    data: dict = {}
    if sidecar.exists():
        with open(sidecar) as f:
            data = yaml.safe_load(f) or {}
    data[guest_name] = {"cmd": cmd, "headless": headless, "use_sudo": use_sudo}
    with open(sidecar, "w") as f:
        yaml.dump(data, f, default_flow_style=False)


def remove_guest_update_cmd(config_path: Path, guest_name: str) -> bool:
    """Remove a guest's custom update command from the sidecar file.

    Returns True if the entry existed and was removed, False if it wasn't present.
    """
    sidecar = config_path.parent / "guest_update_cmds.yaml"
    if not sidecar.exists():
        return False
    with open(sidecar) as f:
        data = yaml.safe_load(f) or {}
    if guest_name not in data:
        return False
    del data[guest_name]
    with open(sidecar, "w") as f:
        yaml.dump(data, f, default_flow_style=False)
    return True


# ── Keychain management helpers (used by `atc secrets`) ──────────────────────

def secrets_list() -> list[str]:
    """Return all keys stored under the atc service."""
    # keyring doesn't have a list-all API on all backends,
    # so we read from a small index we maintain ourselves.
    index_key = "__index__"
    raw = keyring.get_password(KEYCHAIN_SERVICE, index_key) or ""
    return sorted(k for k in raw.split(",") if k)


def _index_add(key: str) -> None:
    index_key = "__index__"
    raw = keyring.get_password(KEYCHAIN_SERVICE, index_key) or ""
    keys = set(k for k in raw.split(",") if k)
    keys.add(key)
    keyring.set_password(KEYCHAIN_SERVICE, index_key, ",".join(sorted(keys)))


def _index_remove(key: str) -> None:
    index_key = "__index__"
    raw = keyring.get_password(KEYCHAIN_SERVICE, index_key) or ""
    keys = set(k for k in raw.split(",") if k)
    keys.discard(key)
    keyring.set_password(KEYCHAIN_SERVICE, index_key, ",".join(sorted(keys)))


def _maybe_init_encrypted_keyring() -> None:
    """Before the first write on a box with no OS keychain, create atc's
    encrypted store so nothing is ever written to the plaintext fallback.
    Cheap no-op unless the plaintext fallback is the active backend."""
    if type(keyring.get_keyring()).__name__ == "PlaintextKeyring":
        encrypted_keyring_init()


class SecretStoreError(Exception):
    """A keyring write/delete failed. Carries what failed and how to fix it, so the
    CLI can print one clear message instead of a backend traceback.

    `item` is the keychain account that failed (the secret's own name, or one of
    atc's bookkeeping entries like `__index__`); `done` says whether the secret
    itself was already stored (set) or removed (delete) before the failure.
    """

    def __init__(self, op: str, key: str, item: str, cause: Exception, done: bool) -> None:
        self.op, self.key, self.item, self.cause, self.done = op, key, item, cause, done
        super().__init__(self.summary())

    def summary(self) -> str:
        if self.op == "set":
            if self.done:
                return (f"Stored '{self.key}', but updating atc's keychain entry "
                        f"'{self.item}' failed — `atc secrets list` may not show it.")
            return f"Could not store '{self.key}' in the keychain."
        if self.done:
            return (f"Deleted '{self.key}', but updating atc's keychain entry "
                    f"'{self.item}' failed — `atc secrets list` may still show it.")
        return f"Could not delete '{self.key}' from the keychain."

    def hint(self) -> str:
        return keyring_error_hint(self.cause, self.item)


def keyring_error_hint(cause: BaseException, item: str = "") -> str:
    """Plain-language reason + fix for a keyring backend error."""
    text = str(cause)
    if "-25244" in text:
        # errSecInvalidOwnerEdit: the item was created by a different program
        # (typically atc's venv Python before it was rebuilt), and macOS won't let
        # this one replace it. Deleting the item lets the current Python recreate it.
        target = item or "<item>"
        follow = ("then `atc secrets scan`" if target.startswith("__")
                  else f"then `atc secrets set {target}` again")
        return (
            "macOS refused to change a keychain item created by a different program "
            "(errSecInvalidOwnerEdit, -25244 — usually after atc's Python was rebuilt). "
            f"Fix: `security delete-generic-password -s {KEYCHAIN_SERVICE} -a {target}`, {follow}."
        )
    if isinstance(cause, keyring.errors.KeyringLocked):
        return "The keychain is locked or access was denied. Unlock it and retry."
    return f"Keyring backend error: {text}"


def secret_set(key: str, value: str, local_only: bool | None = None) -> None:
    """Store a secret. If local_only is given, sets/updates the local-only
    flag for this key; if None, leaves any existing flag untouched (defaults
    to not-local-only for brand-new keys).

    Raises SecretStoreError (never a raw backend error) when the keyring refuses a write.
    """
    _maybe_init_encrypted_keyring()
    try:
        keyring.set_password(KEYCHAIN_SERVICE, key, value)
    except keyring.errors.KeyringError as e:
        raise SecretStoreError("set", key, key, e, done=False) from e
    try:
        _index_add(key)
    except keyring.errors.KeyringError as e:
        raise SecretStoreError("set", key, "__index__", e, done=True) from e
    if local_only is not None:
        try:
            secret_set_local_only(key, local_only)
        except keyring.errors.KeyringError as e:
            raise SecretStoreError("set", key, _LOCAL_ONLY_INDEX_KEY, e, done=True) from e


def secret_delete(key: str) -> bool:
    """Delete a secret. False if it doesn't exist; SecretStoreError if the
    keyring refuses (macOS reports both as the same exception type)."""
    try:
        keyring.delete_password(KEYCHAIN_SERVICE, key)
    except keyring.errors.PasswordDeleteError as e:
        try:
            still_there = keyring.get_password(KEYCHAIN_SERVICE, key) is not None
        except keyring.errors.KeyringError:
            still_there = True
        if not still_there:
            return False
        raise SecretStoreError("delete", key, key, e, done=False) from e
    try:
        _index_remove(key)
    except keyring.errors.KeyringError as e:
        raise SecretStoreError("delete", key, "__index__", e, done=True) from e
    try:
        _local_only_remove(key)
    except keyring.errors.KeyringError as e:
        raise SecretStoreError("delete", key, _LOCAL_ONLY_INDEX_KEY, e, done=True) from e
    return True


# ── local_only flag: marks a secret as never to be surfaced to an AI model ──
# (never printed/decoded in a chat/agent context, never passed into a model
# turn). This is an advisory/audit marker enforced by callers (CLI commands,
# any future MCP/agent-facing secret accessor) — it does not change how the
# keyring itself stores or encrypts the value.

_LOCAL_ONLY_INDEX_KEY = "__local_only__"


def _local_only_set_raw(keys: set[str]) -> None:
    keyring.set_password(KEYCHAIN_SERVICE, _LOCAL_ONLY_INDEX_KEY, ",".join(sorted(keys)))


def _local_only_get_raw() -> set[str]:
    raw = keyring.get_password(KEYCHAIN_SERVICE, _LOCAL_ONLY_INDEX_KEY) or ""
    return set(k for k in raw.split(",") if k)


def secret_set_local_only(key: str, flag: bool) -> None:
    """Mark (or unmark) a stored secret as local_only."""
    keys = _local_only_get_raw()
    if flag:
        keys.add(key)
    else:
        keys.discard(key)
    _local_only_set_raw(keys)


def secret_is_local_only(key: str) -> bool:
    return key in _local_only_get_raw()


def _local_only_remove(key: str) -> None:
    keys = _local_only_get_raw()
    if key in keys:
        keys.discard(key)
        _local_only_set_raw(keys)


def secret_verify(key: str, candidate: str) -> bool:
    """Return True iff candidate matches the stored secret, compared via SHA-256 hashes.

    Never exposes or returns the stored plaintext value.
    Uses hmac.compare_digest to prevent timing-based side-channel attacks.
    """
    import hashlib
    import hmac as _hmac
    stored = keyring.get_password(KEYCHAIN_SERVICE, key)
    if stored is None:
        return False
    stored_hash = hashlib.sha256(stored.encode()).digest()
    candidate_hash = hashlib.sha256(candidate.encode()).digest()
    return _hmac.compare_digest(stored_hash, candidate_hash)


def keyring_backend_status() -> dict:
    """Report which keyring backend is actually active right now, and
    whether an upgrade path is available/recommended. Used by `atc init`'s
    keyring-hardening step and `atc secrets` diagnostics.

    Returns a dict:
      backend      — class name of the currently active keyring backend
      encrypted    — True if it's a real encrypted backend (OS keychain,
                     Secret Service, or our AES-256 cryptfile backend)
      upgrade_available — True if the plaintext fallback is active AND an
                          upgrade to the encrypted backend hasn't been done
                          yet (i.e. `atc secrets migrate-encryption` would
                          have something useful to do)
      plaintext_has_secrets — True if the old plaintext file exists and has
                              at least one real secret in it
    """
    active = keyring.get_keyring()
    backend_name = type(active).__module__ + "." + type(active).__name__

    is_plaintext_fallback = backend_name == "keyrings.alt.file.PlaintextKeyring"
    is_our_encrypted_backend = _ENCRYPTED_KEYRING_FILE.exists() and _ENCRYPTED_KEYRING_PASSWORD_FILE.exists()

    old_path = Path.home() / ".local/share/python_keyring/keyring_pass.cfg"
    plaintext_has_secrets = False
    if old_path.exists():
        try:
            from keyrings.alt.file import PlaintextKeyring

            old_backend = PlaintextKeyring()
            old_backend.file_path = str(old_path)
            index_raw = old_backend.get_password(KEYCHAIN_SERVICE, "__index__") or ""
            plaintext_has_secrets = bool(index_raw.strip())
        except Exception:
            plaintext_has_secrets = old_path.stat().st_size > 0

    return {
        "backend": backend_name,
        "encrypted": is_our_encrypted_backend or not is_plaintext_fallback,
        "upgrade_available": is_plaintext_fallback and not is_our_encrypted_backend and plaintext_has_secrets,
        # Fresh headless install: nothing to migrate, but the encrypted store
        # can be created empty so the first secret is never written in plaintext.
        "init_available": is_plaintext_fallback and not is_our_encrypted_backend and not plaintext_has_secrets,
        "plaintext_has_secrets": plaintext_has_secrets,
    }


def _ensure_master_password() -> str:
    """Read atc's keyring master password, generating it (0600) if missing."""
    import os
    import secrets as _secrets
    import stat

    _ENCRYPTED_KEYRING_PASSWORD_FILE.parent.mkdir(parents=True, exist_ok=True)
    if _ENCRYPTED_KEYRING_PASSWORD_FILE.exists():
        return _ENCRYPTED_KEYRING_PASSWORD_FILE.read_text().strip()
    master_password = _secrets.token_urlsafe(48)
    _ENCRYPTED_KEYRING_PASSWORD_FILE.write_text(master_password + "\n")
    os.chmod(_ENCRYPTED_KEYRING_PASSWORD_FILE, stat.S_IRUSR | stat.S_IWUSR)
    return master_password


def encrypted_keyring_init() -> str:
    """Create atc's AES-256 encrypted keyring, empty, and switch to it.

    For fresh installs on boxes with no OS keychain: secrets are encrypted
    from the very first write instead of landing in the plaintext fallback
    and needing `migrate-encryption` later.

    Returns "created", "exists" (already set up), or "skipped" — refuses when
    a real OS keychain is active (creating the files would silently override
    it, since their presence alone switches backends) or when the plaintext
    fallback already holds secrets (that's migrate-encryption's job).
    """
    import os
    import stat

    if _ENCRYPTED_KEYRING_FILE.exists() and _ENCRYPTED_KEYRING_PASSWORD_FILE.exists():
        return "exists"
    status = keyring_backend_status()
    if not status["init_available"]:
        return "skipped"

    master_password = _ensure_master_password()
    _ENCRYPTED_KEYRING_FILE.parent.mkdir(parents=True, exist_ok=True)
    backend = _fast_cryptfile_keyring_class()()
    backend.file_path = str(_ENCRYPTED_KEYRING_FILE)
    backend.keyring_key = master_password
    backend.set_password(KEYCHAIN_SERVICE, "__index__", "")  # materialise the file
    os.chmod(_ENCRYPTED_KEYRING_FILE, stat.S_IRUSR | stat.S_IWUSR)
    keyring.set_keyring(backend)
    return "created"


def secrets_migrate_encryption() -> tuple[int, list[str]]:
    """Migrate all secrets from the plaintext keyring backend into a new
    AES-256 encrypted (keyrings.cryptfile) backend.

    Read-only against the old plaintext backend — never modifies or deletes
    it. Writes to a brand-new encrypted file + a locked-down (0600) master
    password file. Verifies every copied value byte-for-byte before
    reporting success. Safe to re-run (skips password regeneration if the
    password file already exists; overwrites individual keys in the new
    backend if already migrated).

    Returns (count_migrated, mismatched_keys). mismatched_keys is empty on
    full success.
    """
    import os
    import stat

    old_path = Path.home() / ".local/share/python_keyring/keyring_pass.cfg"
    if not old_path.exists():
        return 0, []

    from keyrings.alt.file import PlaintextKeyring

    old_backend = PlaintextKeyring()
    old_backend.file_path = str(old_path)

    index_raw = old_backend.get_password(KEYCHAIN_SERVICE, "__index__") or ""
    keys = sorted(k for k in index_raw.split(",") if k)
    old_data: dict[str, str] = {}
    for k in keys:
        val = old_backend.get_password(KEYCHAIN_SERVICE, k)
        if val is not None:
            old_data[k] = val
    if index_raw:
        old_data["__index__"] = index_raw

    if not old_data:
        return 0, []

    _ENCRYPTED_KEYRING_FILE.parent.mkdir(parents=True, exist_ok=True)
    master_password = _ensure_master_password()

    CryptFileKeyring = _fast_cryptfile_keyring_class()

    new_backend = CryptFileKeyring()
    new_backend.file_path = str(_ENCRYPTED_KEYRING_FILE)
    new_backend.keyring_key = master_password

    for k, v in old_data.items():
        new_backend.set_password(KEYCHAIN_SERVICE, k, v)

    verify_backend = CryptFileKeyring()
    verify_backend.file_path = str(_ENCRYPTED_KEYRING_FILE)
    verify_backend.keyring_key = master_password

    mismatches = [k for k, v in old_data.items() if verify_backend.get_password(KEYCHAIN_SERVICE, k) != v]
    if mismatches:
        return 0, mismatches

    os.chmod(_ENCRYPTED_KEYRING_FILE, stat.S_IRUSR | stat.S_IWUSR)
    return len(old_data), []


def _find_keychain_refs(obj: object) -> set[str]:
    """Recursively find all keychain:<key> sentinel values in a parsed YAML object."""
    if isinstance(obj, str) and obj.startswith(KEYCHAIN_PREFIX):
        return {obj[len(KEYCHAIN_PREFIX):]}
    if isinstance(obj, dict):
        result: set[str] = set()
        for v in obj.values():
            result |= _find_keychain_refs(v)
        return result
    if isinstance(obj, list):
        result = set()
        for item in obj:
            result |= _find_keychain_refs(item)
        return result
    return set()


def secrets_scan_config(config_path: Path | None = None) -> tuple[list[str], list[str]]:
    """Scan config.yaml for keychain: sentinels and repair the index for any found in the keychain.

    Returns (repaired, missing):
      repaired — keys that were in the keychain but missing from the index (now added)
      missing  — keys referenced in config.yaml but not yet stored in the keychain
    """
    if config_path is None:
        config_path = default_config_path()

    with open(config_path) as f:
        data = yaml.safe_load(f)

    found_keys = sorted(_find_keychain_refs(data))

    index_key = "__index__"
    raw = keyring.get_password(KEYCHAIN_SERVICE, index_key) or ""
    indexed = {k for k in raw.split(",") if k}

    repaired: list[str] = []
    missing: list[str] = []
    for key in found_keys:
        if keyring.get_password(KEYCHAIN_SERVICE, key) is not None:
            if key not in indexed:
                _index_add(key)
                repaired.append(key)
        else:
            missing.append(key)

    return repaired, missing


def secret_repair(key: str, candidate: str) -> bool:
    """Verify candidate matches the stored secret and, if so, add key to the index.

    Returns True if the hash matched (and the index was repaired), False otherwise.
    Never exposes or returns the stored plaintext value.
    """
    if not secret_verify(key, candidate):
        return False
    _index_add(key)
    return True

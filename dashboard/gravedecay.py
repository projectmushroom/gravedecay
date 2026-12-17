#!/usr/bin/env python3
# gravedecay — status dashboard for a gravedecay appliance.
# Stdlib only. The PWA shell lives in static/ (installed as dashboard-static/).
# Binds 127.0.0.1:$GRAVEDECAY_PORT (gravedecay.service), published tailnet-only
# via `tailscale serve`. Reads host state directly (systemd, docker,
# tmux -L agents, git, sensors, journald) — which is why this is a host
# service, not a container.
#
# Config via environment (set in gravedecay.service / a drop-in):
#   GRAVE_ROOT                default /srv/dev
#   GRAVEDECAY_PORT            default 4712
#   GRAVEDECAY_ALLOWED_USERS   comma-separated Tailscale logins allowed to POST
#                             actions (empty = tailnet viewers are read-only;
#                             local maintenance requires a private token)
#   GRAVEDECAY_UNITS           comma-separated systemd units to display
#   GRAVEDECAY_APPS            launcher tiles, "label=url;label=url".
#                             gravedecay is the appliance's single entry point:
#                             every app you mount (T3, future ones) gets a tile.

import base64
import binascii
import calendar
import concurrent.futures
import functools
import glob
import hmac
import hashlib
import io
import importlib.util
import json
import math
import os
import re
import shutil
import shlex
import socket
import stat
import subprocess
import sys
import threading
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("GRAVEDECAY_PORT", os.environ.get("DASH_PORT", "4712")))
GRAVE_ROOT = os.environ.get("GRAVE_ROOT", "/srv/dev")
PLATFORM = os.environ.get("GRAVEDECAY_PLATFORM", "linux").lower()
MACOS = PLATFORM == "macos"
MACOS_NATIVE = MACOS and os.environ.get("GRAVEDECAY_MACOS_NATIVE") == "1"
# Opt-in macOS agents layer (macos/install.sh --agents): the Mac serves T3
# and the web terminal, so exactly the identity-gated pairing/session subset
# of the endpoint allowlist reopens. Set only by the installer's LaunchAgent.
MACOS_AGENTS = MACOS and os.environ.get("GRAVEDECAY_MACOS_AGENTS") == "1"
# The macOS endpoint allowlists ARE the authorization boundary (hiding UI is
# not); keep them module-level constants so they are auditable in one place.
# The agents layer adds: the pairing SSE console (viewer- and CSRF-gated in
# _stream_action), /api/action (whose macOS ACTIONS table only ever contains
# t3-pair), and session kill/scrollback for the tmux -L agents panel — every
# POST still passes the exact-LoginName ALLOWED_USERS gate in do_POST.
MACOS_GETS = frozenset((
    "/", "/healthz", "/api/auth-check", "/api/state", "/api/graveyard", "/api/t3-activity", "/api/v1/summary", "/api/admin/releases",
    "/api/admin/update-status", "/api/admin/benchmark", "/manifest.webmanifest", "/sw.js",
    "/offline.html", "/apple-touch-icon.png", "/icon-180.png",
    "/icon-192.png", "/icon-512.png", "/icon-16.png", "/icon-32.png", "/favicon.ico",
) + (("/api/action-stream",) if MACOS_AGENTS else ()))
MACOS_POSTS = frozenset(("/api/settings", "/api/admin/upgrade", "/api/admin/update-check", "/api/admin/benchmark")
                        + (("/api/action", "/api/session-kill", "/api/session-capture")
                           if MACOS_AGENTS else ()))
# Native app update endpoints forward to Sparkle through a private mailbox.
PORTABLE = PLATFORM in ("container", "portable")
BIND_HOST = "0.0.0.0" if PORTABLE else "127.0.0.1"
# tmux socket carrying the agent sessions. Single-user uses "agents"; a workspace
# dashboard is handed its per-workspace socket (grave-<slug>) via TMUX_SOCKET so
# the sessions panel and kill button see the same sessions the workspace terminal
# creates. MUST match TMUX_SOCKET on the matching gravedecay-term unit.
TMUX_SOCKET = os.environ.get("TMUX_SOCKET", "agents")
# Where the T3 instance this dashboard drives keeps its pairing state. Single-user
# T3 serves from $GRAVE_ROOT/agents/t3code; a workspace dashboard is handed its
# per-workspace state dir (state/t3) so minted tokens land where its T3 reads them.
T3_BASE_DIR = os.environ.get("GRAVEDECAY_T3_BASE_DIR", f"{GRAVE_ROOT}/agents/t3code")
# Mount prefix when path-routed behind `tailscale serve --set-path` on the same
# origin as T3 (single entry point). Bare paths keep working for localhost.
BASE = os.environ.get("GRAVEDECAY_BASE", "/grave").rstrip("/")
ICON_PATH = os.environ.get("GRAVEDECAY_ICON", os.path.join(GRAVE_ROOT, "config", "gravedecay.png"))
HOST = socket.gethostname()
with open(__file__, "rb") as _source:
    BUILD_ID = hashlib.sha256(_source.read()).hexdigest()
# File manager: browse / upload / edit files from the browser, as a modal in
# the dashboard. Confined to the appliance root — every request path is
# realpath'd and prefix-checked against FILES_ROOT (see _safe_path), so `..`
# and symlinks that escape the tree are refused. Reads are gated to
# ALLOWED_USERS exactly like writes: listing the filesystem is sensitive.
FILES_ROOT = os.path.realpath(GRAVE_ROOT)
# The appliance's OWN secret store (600-mode .env files systemd reads:
# Linear key, t3.env, …) is hidden from the file manager even though it sits
# inside the jail — a browser button that can read or overwrite these is a
# footgun. This is a path guard, NOT a "*.env" blanket: repo .env files under
# repos/ stay fully editable, since projects get copied across boxes.
FILES_DENY = (os.path.join(FILES_ROOT, "config", "secrets"),)
MAX_UPLOAD = 2 * 1024 * 1024 * 1024   # 2 GiB per uploaded file
UMASK = os.umask(0); os.umask(UMASK)   # read once at import, before threads; mkstemp files are 0600
# Tailscale serve injects Tailscale-User-Login for tailnet requests; POSTs
# (actions) are restricted to these identities. Tagged devices have no login
# header, so absence is never proof of a local request.
ALLOWED_USERS = set(filter(None, os.environ.get("GRAVEDECAY_ALLOWED_USERS", "").split(",")))
# Set only on multi-user backends by root-owned EnvironmentFile= entries.  A
# loopback TCP client cannot forge this header; /healthz remains the sole
# unauthenticated maintenance endpoint.
BACKEND_TOKEN = os.environ.get("GRAVEDECAY_BACKEND_TOKEN", "")
REQUIRE_BACKEND_TOKEN = os.environ.get("GRAVEDECAY_REQUIRE_BACKEND_TOKEN") == "1"

LOCAL_TOKEN_PATH = os.path.join(GRAVE_ROOT, "config", "secrets", "dashboard-local-token")


def local_token(create=False):
    """Private capability shared with owner maintenance commands, never the UI."""
    if create:
        os.makedirs(os.path.dirname(LOCAL_TOKEN_PATH), mode=0o700, exist_ok=True)
        try:
            fd = os.open(LOCAL_TOKEN_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "w") as stream:
                stream.write(os.urandom(32).hex() + "\n")
    fd = os.open(LOCAL_TOKEN_PATH, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("dashboard local token must be an owner-private regular file")
        value = stream.read(66).strip()
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("invalid dashboard local token")
    return value


def owner_request(headers):
    login = headers.get("Tailscale-User-Login")
    if login:
        return login in ALLOWED_USERS
    supplied = headers.get("X-Grave-Local-Token", "")
    if not re.fullmatch(r"[0-9a-f]{64}", supplied):
        return False
    try:
        return hmac.compare_digest(supplied, local_token())
    except (OSError, ValueError):
        return False


# Versioned client routes deliberately share the existing validated handlers.
# Trust authorizes a browser origin, never a user: Serve identity is still
# checked on every request. Workspace delegation needs a separate contract.
CLIENT_TRUST_PATH = os.path.join(GRAVE_ROOT, "config", "secrets", "dashboard-trusted-origins.json")
CLIENT_ROUTES = {
    "GET": frozenset(("discord/models", "state", "settings", "capabilities", "t3-activity",
                      "admin/benchmark", "admin/releases", "admin/update-status",
                      "files", "download", "agent-log", "dispatch-pr", "operations", "openapi.json", "keeper", "keeper/memory",
                      "diggers", "diggers/conversation",
                      "resources/system", "resources/services", "resources/containers", "resources/sessions",
                      "resources/repositories", "resources/preferences")),
    "POST": frozenset(("discord/models", "settings", "admin/benchmark", "admin/upgrade", "admin/update-check",
                       "action", "action-stream", "fs", "upload", "session-kill",
                       "session-resume", "session-capture", "agent-job-cancel",
                       "linear-issue", "linear-dispatch", "notify-test", "operations", "resources/preferences",
                       "keeper", "keeper/turn", "keeper/cancel", "keeper/memory", "diggers/ask", "diggers/cancel",
                       "diggers/finish", "diggers/resume")),
}


def client_api_supported():
    return not (PORTABLE or BACKEND_TOKEN or REQUIRE_BACKEND_TOKEN)


def client_origin(value):
    # Exact HTTPS tailnet origins only. No paths, credentials, wildcards or
    # arbitrary internet pages with ambient access to an owner's tailnet.
    return (isinstance(value, str) and len(value) <= 253
            and re.fullmatch(r"https://[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.ts\.net", value) is not None)


def client_origins():
    try:
        with open(CLIENT_TRUST_PATH) as stream:
            values = json.load(stream)
        return [value for value in values if client_origin(value)][:32] if isinstance(values, list) else []
    except (OSError, ValueError):
        return []


def save_client_origins(data):
    values = data.get("origins")
    if set(data) != {"origins"} or not isinstance(values, list) or len(values) > 32 or not all(client_origin(v) for v in values):
        raise ValueError("Use at most 32 exact https://machine.tailnet.ts.net origins, one per line")
    values = sorted(set(values))
    os.makedirs(os.path.dirname(CLIENT_TRUST_PATH), mode=0o700, exist_ok=True)
    fd, path = tempfile.mkstemp(dir=os.path.dirname(CLIENT_TRUST_PATH), prefix=".dashboard-trust-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(values, stream)
        os.replace(path, CLIENT_TRUST_PATH)
    finally:
        if os.path.exists(path):
            os.unlink(path)
    return values


def client_routes():
    routes = {method: sorted(paths) for method, paths in CLIENT_ROUTES.items()}
    if MACOS:
        routes = {method: [p for p in paths if p in ("settings", "capabilities", "openapi.json") or p.startswith("resources/")
                  or "/api/" + p in (MACOS_GETS if method == "GET" else MACOS_POSTS)]
                  for method, paths in routes.items()}
        if MACOS_AGENTS:
            routes["POST"].append("action-stream")
    for method, paths in routes.items():
        if discord_remote is None:
            routes[method] = [p for p in paths if p != "discord/models"]
        elif MACOS_NATIVE:
            paths.append("discord/models")
    if not MACOS_NATIVE:
        routes["POST"] = [p for p in routes["POST"] if p != "admin/update-check"]
    if MACOS and not MACOS_AGENTS:
        routes["GET"] = [p for p in routes["GET"] if p != "resources/sessions"]
    return routes

UNITS = [u for u in os.environ.get(
    "GRAVEDECAY_UNITS", "t3code,gravedecay,gravedecay-term,tailscaled,sshd,docker").split(",") if u]
APPS = [{"name": name.strip(), "url": url.strip()}
        for name, _, url in (p.partition("=") for p in os.environ.get(
            "GRAVEDECAY_APPS", "⌨️ T3 Code=/").split(";"))
        if url.strip()]
if MACOS and "GRAVEDECAY_APPS" not in os.environ:
    APPS = [{"name": "📡 Network", "url": "/net/"}]
# User preferences, editable from the ⚙️ panel (writes gated to ALLOWED_USERS
# exactly like actions). Stored beside the other appliance config.
SETTINGS_PATH = os.path.join(GRAVE_ROOT, "config", "gravedecay-settings.json")
SETTINGS_LOCK = threading.RLock()
DEFAULT_SETTINGS = {
    "panel_order": ["t3activity", "tmux", "prs", "linear", "ci", "repos", "usage",
                    "scheduled", "sessions", "inbox", "stats", "services", "docker",
                    "journal", "actions", "benchmark"],
    "hidden_panels": [],   # panel ids to hide
    "hidden_apps": [],     # launcher tile names to hide
    "newtab_apps": [],     # tile names that open in a new tab instead of in-PWA
    "modal_apps": [],      # tile names that open in an iframe modal on the dashboard
    "yolo_apps": [],       # claude/codex tiles launched with permission gates OFF
    "custom_apps": [],     # extra tiles: [{"name": ..., "url": ...}]
    "t3_tile": "pwa",      # T3 tile opens: "pwa" (web UI in-app) | "app"
                           # (hand off to the official T3 Code app, t3code://)
    "poll_ms": 5000,       # dashboard refresh interval
}

# Read-only T3 shell projection.  The optional EnvironmentFile in the service
# supplies these values; keeping this a separate endpoint means a bad upstream
# can never delay /api/state (and it can never leak into the public summary).
T3_ACTIVITY_URL = os.environ.get("T3_ACTIVITY_URL", "").rstrip("/")
T3_ACTIVITY_TOKEN = os.environ.get("T3_ACTIVITY_TOKEN", "")
T3_ACTIVITY_ENVIRONMENT = os.environ.get("T3_ACTIVITY_ENVIRONMENT", "")
T3_ACTIVITY_ENVIRONMENT_ID = os.environ.get("T3_ACTIVITY_ENVIRONMENT_ID", "")
T3_ACTIVITY_TIMEOUT = 2
T3_ACTIVITY_STALE = 30
T3_ACTIVITY_AUTO_RENEW = os.environ.get("T3_ACTIVITY_AUTO_RENEW") == "1"
_activity_renewal_status = None
# The Mac companion deliberately keeps its project inventory outside its
# Application Support root.  Expand this at startup so the settings UI shows a
# useful, absolute default without requiring shell expansion from a browser.
MACOS_REPO_ROOT_DEFAULT = os.path.realpath(os.path.expanduser("~/Sites"))
if MACOS:
    DEFAULT_SETTINGS["repo_root"] = MACOS_REPO_ROOT_DEFAULT


def _t3_activity_configured():
    """Only loopback HTTP or tailnet HTTPS can be a read-only T3 source."""
    if not all((T3_ACTIVITY_URL, T3_ACTIVITY_TOKEN, T3_ACTIVITY_ENVIRONMENT,
                T3_ACTIVITY_ENVIRONMENT_ID)):
        return False
    parsed = urllib.parse.urlparse(T3_ACTIVITY_URL)
    if parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return False
    return (parsed.scheme == "https" and parsed.hostname and parsed.hostname.endswith(".ts.net")) or \
        (parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost"))


def _sanitize_custom_apps(apps):
    out = []
    for a in apps if isinstance(apps, list) else []:
        # Same check the preferences resource applies on read, so a tile saved
        # here is never dropped (and lost on the next save) over there.
        if isinstance(a, dict) and api_contract.tile_url(a.get("url")):
            out.append({"name": str(a.get("name") or "app")[:40], "url": a["url"]})
    return out[:12]


def public_scheme(headers):
    """Use Serve's forwarded HTTPS scheme, while localhost stays HTTP."""
    scheme = headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower()
    if scheme in ("http", "https"):
        return scheme
    return "https" if headers.get("Tailscale-User-Login") else "http"


def load_settings():
    try:
        with open(SETTINGS_PATH) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    s = dict(DEFAULT_SETTINGS)
    for k, default in DEFAULT_SETTINGS.items():
        if k in data and isinstance(data[k], type(default)):
            s[k] = data[k]
    s["poll_ms"] = max(2000, min(60000, int(s["poll_ms"])))
    s["custom_apps"] = _sanitize_custom_apps(s["custom_apps"])  # neutralize a poisoned file
    if s["t3_tile"] not in ("pwa", "app"):
        s["t3_tile"] = "pwa"
    return s


def save_settings(data):
    with SETTINGS_LOCK:
        return _save_settings(data)


def _save_settings(data):
    merged = load_settings()
    for k, default in DEFAULT_SETTINGS.items():
        if k in data and isinstance(data[k], type(default)):
            merged[k] = data[k]
    merged["poll_ms"] = max(2000, min(60000, int(merged["poll_ms"])))
    merged["custom_apps"] = _sanitize_custom_apps(merged["custom_apps"])
    if merged["t3_tile"] not in ("pwa", "app"):
        merged["t3_tile"] = "pwa"
    os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(SETTINGS_PATH), prefix=".dashboard-settings-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(merged, stream, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, SETTINGS_PATH)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return merged


def settings_response(merged):
    return {"ok": True, "settings": merged,
            "linear_configured": bool(linear_key()),
            "notify": None if PORTABLE else notify_state()}


def macos_repo_root(value=None):
    """Canonical Mac project root, or a clear validation error.

    The root is supplied by an owner in Settings, so never let it become an
    implicit relative path or a shell fragment.  ``realpath`` also means a
    symlinked root is checked against the directory it actually names.
    """
    root = MACOS_REPO_ROOT_DEFAULT if value is None else str(value).strip()
    if not os.path.isabs(root):
        return None, "Repository root must be an absolute path"
    root = os.path.realpath(root)
    if not os.path.isdir(root):
        return None, f"Repository root does not exist or is not a directory: {root}"
    return root, None


GRAVE = os.environ.get("GRAVEDECAY_GRAVE", "/usr/local/bin/grave")
MACOS_GRAVE = os.path.join(GRAVE_ROOT, "scripts", "grave")


def benchmark(command, mode="quick"):
    """One runner shared by the CLI and dashboard; no shell or supplied paths."""
    args = [sys.executable, os.path.join(os.path.dirname(__file__), "benchmark.py"),
            "--root", GRAVE_ROOT, command, "--mode", mode]
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=5)
        if p.returncode:
            return 409, {"ok": False, "output": p.stderr.strip() or "Benchmark unavailable"}
        return 200, json.loads(p.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 503, {"ok": False, "output": "Benchmark runner unavailable; update gravedecay"}


# On a managed-toolchain host (SteamOS) t3 shares grave's durable bin dir
# (~/.local/bin), but package hosts diverge: grave installs to /usr/local/bin
# while npm puts t3 in /usr/bin, so grave's sibling alone is not enough.
# Resolution order: explicit override, grave's sibling, then PATH (raise.sh
# threads the toolchain bin dirs into every service's PATH).


def _resolve_t3():
    override = os.environ.get("GRAVEDECAY_T3")
    if override:
        return override
    sibling = os.path.join(os.path.dirname(GRAVE), "t3")
    if os.path.exists(sibling):
        return sibling
    return shutil.which("t3") or sibling


T3 = _resolve_t3()
# grave runs AS THE SERVICE USER (it sudo -n's internally where needed):
# under sudo it would be root, whose tmux lives in /tmp/tmux-0 — freeze/kill
# of agent sessions would silently no-op.
ACTIONS = {
    "gaming": [GRAVE, "gaming"],                 # 🧊 freeze sessions
    "gaming-kill": [GRAVE, "gaming", "--kill"],  # ☠️ destroy them
    "developer": [GRAVE, "developer"],
    "restart-t3": ["sudo", "-n", "systemctl", "restart", "t3code"],
    "update-t3": [GRAVE, "t3", "update"],
    # Detached system unit: `grave upgrade` re-raises and restarts this
    # dashboard, so it must not run inside gravedecay.service's cgroup.
    "update-grave": ["sudo", "-n", "systemctl", "--no-block", "start",
                     "gravedecay-upgrade.service"],
    "doctor": [GRAVE, "doctor"],
    # End-to-end digger check an agent can run unattended (docs/DIGGERS.md "Selftest").
    "digger-selftest": [GRAVE, "digger", "selftest"],
    # Same for the Discord remote: one real T3 turn and a token check (docs/DISCORD.md).
    "discord-selftest": [GRAVE, "discord", "selftest"],
    # one-time device pairing token for T3 (viewer-gated like everything
    # else); --base-url is appended per-request from the Host header so the
    # printed /pair#token=... link lands on the right origin
    "t3-pair": [T3, "auth", "pairing", "create",
                "--base-dir", T3_BASE_DIR,
                "--ttl", "15m", "--label", "gravedecay-dashboard"],
    # non-interactive Connect teardown; enabling (publish/full) is an OAuth
    # flow, so those run in the web terminal (auth-t3publish / auth-t3full)
    "t3connect-off": [GRAVE, "t3", "connect", "off"],
    "reboot": ["sudo", "-n", "systemctl", "reboot"],
    "bootmode-developer": [GRAVE, "bootmode", "developer"],
    "bootmode-gaming": [GRAVE, "bootmode", "gaming"],
    "gamewatch-on": [GRAVE, "gamewatch", "on"],    # auto-throttle: freeze on game launch
    "gamewatch-off": [GRAVE, "gamewatch", "off"],
    "keepalive-on": [GRAVE, "keepalive", "on"],    # 🟢 "always alive": warm tailnet relay paths
    "keepalive-off": [GRAVE, "keepalive", "off"],
}
# The source macOS companion is intentionally observability-only.  Keep this
# gate server-side: hiding buttons is not an authorization boundary.  The
# opt-in agents layer reopens exactly pairing — no sudo/systemd action ever
# exists on a Mac.
if MACOS:
    ACTIONS = {"t3-pair": ACTIONS["t3-pair"]} if MACOS_AGENTS else {}
elif PORTABLE:
    # A portable workspace has no authority over its Docker host. Pairing and
    # tmux session endpoints stay useful; every host-mutating grave action is
    # absent at the server boundary, not merely hidden by the PWA.
    ACTIONS = {"t3-pair": ACTIONS["t3-pair"]}
ANSI = re.compile(r"\x1b\[[0-9;]*m")
# Only one grave action at a time: concurrent mode flips race each other
# (instrumentation caught a developer run failing mid gaming-kill).
_operations_spec = importlib.util.spec_from_file_location("grave_operations", os.path.join(os.path.dirname(__file__), "operations.py"))
operations = importlib.util.module_from_spec(_operations_spec)
_operations_spec.loader.exec_module(operations)
_contract_spec = importlib.util.spec_from_file_location("grave_api_contract", os.path.join(os.path.dirname(__file__), "api_contract.py"))
api_contract = importlib.util.module_from_spec(_contract_spec)
_contract_spec.loader.exec_module(api_contract)
API_DOCUMENT = api_contract.document(CLIENT_ROUTES, BASE)
API_DOCUMENT_HASH = api_contract.digest(API_DOCUMENT)

OPERATION_PATH = os.path.join(GRAVE_ROOT, "config", "secrets", "operations")
ACTION_LOCK = (operations.ActionLock(os.path.join(OPERATION_PATH, "action.lock"))
               if client_api_supported() and not MACOS else threading.Lock())
OPERATIONS = operations.Store(OPERATION_PATH, ACTION_LOCK)


# Only hosts shipping the remote may expose the owner-only model picker.
discord_remote = None
if client_api_supported() and (not MACOS or MACOS_NATIVE) and TMUX_SOCKET == "agents":
    _directory = os.path.dirname(os.path.abspath(__file__))
    _remote = os.path.join(_directory, "t3-discord.py")
    if os.path.basename(_directory) == "dashboard":
        _remote = os.path.join(os.path.dirname(_directory), "libexec", "t3-discord.py")
    if os.path.isfile(_remote):
        _spec = importlib.util.spec_from_file_location("grave_discord", _remote)
        discord_remote = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(discord_remote)


def keeper_supported():
    return client_api_supported() and not MACOS


# The Gravekeeper: single-owner Linux only, like durable operations. Other
# deployments (macOS companion, portable Docker) do not ship keeper.py.
keeper = KEEPER = None
if keeper_supported():
    _keeper_spec = importlib.util.spec_from_file_location("grave_keeper", os.path.join(os.path.dirname(__file__), "keeper.py"))
    keeper = importlib.util.module_from_spec(_keeper_spec)
    _keeper_spec.loader.exec_module(keeper)
    KEEPER = keeper.Runner(os.path.join(GRAVE_ROOT, "config", "secrets", "keeper"), HOST,
                           script=os.path.join(os.path.dirname(__file__), "keeper.py"), grave=GRAVE,
                           api=f"http://127.0.0.1:{PORT}{BASE}", work_dir=os.path.join(GRAVE_ROOT, "config", "keeper"))

# Diggers (docs/DIGGERS.md): the dashboard is channel zero. It only reads digger
# records and writes requests into a digger's inbox; the digger's own unit runs
# every turn, so nothing here launches a provider.
diggers = None
if keeper_supported():
    for _candidate in (os.path.join(os.path.dirname(__file__), "diggers.py"),
                       os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "libexec", "diggers.py")):
        if os.path.isfile(_candidate):
            _diggers_spec = importlib.util.spec_from_file_location("grave_diggers", _candidate)
            diggers = importlib.util.module_from_spec(_diggers_spec)
            _diggers_spec.loader.exec_module(diggers)
            break


def digger_definition(name):
    """A valid definition by name, or DiggerError (an unknown name reads as not found)."""
    if not isinstance(name, str) or name not in diggers.names():
        raise diggers.DiggerError("no such digger")
    return diggers.load(name)[0]


def digger_list():
    rows, invalid = [], []
    for name in diggers.names():
        try:
            rows.append(diggers.summary(diggers.load(name)[0]))
        except (diggers.DiggerError, OSError, ValueError) as error:
            invalid.append({"name": name, "error": str(error)[:300]})
    return {"diggers": rows, "invalid": invalid}


def operation_actions():
    # Pairing output contains credentials. Updater/benchmark have dedicated jobs.
    if MACOS or not client_api_supported():
        return []
    return sorted(set(ACTIONS) & {"doctor", "digger-selftest", "discord-selftest", "gaming", "gaming-kill", "developer",
                  "restart-t3", "update-t3", "t3connect-off", "reboot"})



@functools.cache
def icon_png(size):
    """Home-screen icon from the installed gravedecay PNG. Never returns 404."""
    # Bundled exports work on every appliance, including portable images
    # without Pillow. An explicit custom icon keeps its existing override.
    bundled = static_asset_path(f"icon-{size}.png")
    if bundled and not os.environ.get("GRAVEDECAY_ICON"):
        with open(bundled, "rb") as source:
            return source.read()
    try:
        from PIL import Image
        with Image.open(ICON_PATH) as src:
            src = src.convert("RGB")
            src.thumbnail((size, size), Image.LANCZOS)
            img = Image.new("RGB", (size, size), "#000000")
            img.paste(src, ((size - src.width) // 2, (size - src.height) // 2))
    except Exception:
        try:
            with open(ICON_PATH, "rb") as f:
                return f.read()
        except OSError:
            pass
        from struct import pack
        import zlib
        row = b"\x00" + bytes.fromhex("000000") * size
        idat = zlib.compress(row * size)
        def chunk(tag, data):
            c = pack(">I", len(data)) + tag + data
            return c + pack(">I", zlib.crc32(tag + data))
        return (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", idat) + chunk(b"IEND", b""))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# Relative URLs throughout so the app works both bare (127.0.0.1:4712/) and
# mounted (https://box/grave/) without caring which.
MANIFEST = json.dumps({
    # The installed app is the front door for the whole appliance origin:
    # /grave/ (dashboard), / (T3), /term/ and /pair/.  A /grave/-only scope
    # makes those launcher destinations leave the standalone app in standards-
    # compliant browsers.  id remains stable across manifest revisions.
    "id": f"{BASE or '/grave'}/", "name": "gravedecay", "short_name": "gravedecay",
    "start_url": "./", "scope": "/",
    "display": "standalone", "background_color": "#070907", "theme_color": "#070907",
    "icons": [{"src": "icon-192.png?v=@ICON@", "sizes": "192x192", "type": "image/png"},
              {"src": "icon-512.png?v=@ICON@", "sizes": "512x512", "type": "image/png"}],
})

# Network-first navigation only.  The dashboard is a remote control, so stale
# API/system data must never be cached or presented as live.  The tiny offline
# document merely keeps an installed Safari web app useful enough to explain
# that the box/Tailscale is unreachable and retry without dropping to a blank
# WebKit error page.  The worker is allowed to cover the entire origin because
# the manifest intentionally does too; non-navigation requests pass through.
SERVICE_WORKER = r"""const CACHE='gravedecay-shell-@OFFLINE@';
const OFFLINE=new URL('offline.html',self.location.href).href;
self.addEventListener('install',event=>{
  event.waitUntil(caches.open(CACHE).then(cache=>cache.add(new Request(OFFLINE,{cache:'reload'}))).then(()=>self.skipWaiting()));
});
self.addEventListener('activate',event=>{
  event.waitUntil(caches.keys().then(keys=>Promise.all(
    keys.filter(key=>key!==CACHE).map(key=>caches.delete(key)))).then(()=>self.clients.claim()));
});
self.addEventListener('fetch',event=>{
  if(event.request.mode!=='navigate')return;
  event.respondWith(fetch(event.request).catch(()=>caches.match(OFFLINE)));
});
self.addEventListener('push',event=>{
  let d={};
  try{d=event.data?event.data.json():{};}
  catch(e){d={body:event.data&&event.data.text()};}
  event.waitUntil(self.registration.showNotification(d.title||'gravedecay',{
    body:d.body||'',icon:'icon-192.png',badge:'icon-192.png',
    tag:d.tag||'gravedecay',data:{url:d.url||'./'}}));
});
self.addEventListener('notificationclick',event=>{
  event.notification.close();
  const url=new URL((event.notification.data&&event.notification.data.url)||'./',self.location.href).href;
  event.waitUntil(clients.matchAll({type:'window',includeUncontrolled:true}).then(list=>{
    for(const c of list){if(c.url===url&&'focus'in c)return c.focus();}
    return clients.openWindow(url);
  }));
});
"""

OFFLINE_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#070907"><title>gravedecay · offline</title>
<style>*{box-sizing:border-box}body{margin:0;min-height:100dvh;display:grid;place-items:center;
padding:max(24px,env(safe-area-inset-top)) max(18px,env(safe-area-inset-right))
max(24px,env(safe-area-inset-bottom)) max(18px,env(safe-area-inset-left));background:#070907;
color:#a8e6a3;font:15px/1.6 ui-monospace,Menlo,monospace}.box{width:min(34rem,100%);
border:1px solid #2e4a2e;padding:22px}h1{margin:0 0 10px;color:#d6ffd0;font-size:20px}
p{margin:8px 0;color:#557a55}button{margin-top:12px;min-height:44px;padding:8px 16px;
border:1px solid #2e4a2e;background:transparent;color:#d6ffd0;font:700 14px ui-monospace,Menlo,monospace}
</style></head><body><main class="box"><h1>🪦 gravedecay is unreachable</h1>
<p>The dashboard needs a live path to the box. Check that Tailscale is connected and the machine is awake.</p>
<button onclick="location.reload()">↻ retry connection</button></main></body></html>"""


def static_asset_path(name):
    """Resolve a PWA shell file from the source tree or the installed copy."""
    here = os.path.dirname(os.path.abspath(__file__))
    for directory in (os.path.join(here, "static"),
                      os.path.join(here, "dashboard-static")):
        path = os.path.join(directory, name)
        if os.path.isfile(path):
            return path
    return None


def static_asset(name, fallback):
    """Read source-tree or installed dashboard assets, with an embedded
    fallback so an interrupted/older upgrade never makes the UI unbootable."""
    path = static_asset_path(name)
    if path:
        with open(path, encoding="utf-8") as f:
            return f.read()
    return fallback


def static_asset_sha(name):
    """sha256 of the on-disk asset bytes — same digest `sha256sum` prints.

    Captured at import as SHELL_ID so /healthz reports what this process
    loaded, not whatever is on disk now. None if the file is missing
    (fallback is being served); that is also a doctor fail."""
    path = static_asset_path(name)
    if not path:
        return None
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


# Tiny last-resort page if raise copied the Python without index.html.
# Doctor's shell-hash check fails in that state; this only keeps HTTP up.
MISSING_SHELL = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>gravedecay · shell missing</title>
<style>body{margin:2rem;background:#070907;color:#a8e6a3;font:15px/1.6 ui-monospace,Menlo,monospace}</style>
</head><body><h1>🪦 dashboard shell missing</h1>
<p>index.html was not installed next to the dashboard. Re-run raise.sh (or macos/install.sh).</p>
</body></html>"""


ICON_VERSION = (static_asset_sha("icon-512.png") or "legacy")[:12]
MANIFEST = MANIFEST.replace("@ICON@", ICON_VERSION)

# Fixed local assets only; peer-supplied paths/markup are never rendered.
OS_ICONS = frozenset("alpine apple archlinux debian docker fedora linuxmint nixos opensuse redhat tux ubuntu".split())


def os_identity():
    if PORTABLE:
        return {"os_icon": "docker", "os_name": "Container"}
    if MACOS:
        return {"os_icon": "apple", "os_name": "macOS"}
    release = {}
    for path in ("/etc/os-release", "/usr/lib/os-release"):
        try:
            with open(path, encoding="utf-8") as source:
                for line in source.read(16384).splitlines():
                    key, sep, value = line.partition("=")
                    if sep and key in ("ID", "ID_LIKE", "NAME", "PRETTY_NAME"):
                        try:
                            release[key] = " ".join(shlex.split(value, comments=True))[:256]
                        except ValueError:
                            pass
            break
        except (OSError, UnicodeError):
            continue
    aliases = {"arch": "archlinux", "omarchy": "archlinux", "steamos": "archlinux",
               "cachyos": "archlinux", "opensuse-leap": "opensuse", "opensuse-tumbleweed": "opensuse",
               "suse": "opensuse", "sles": "opensuse", "rhel": "redhat", "centos": "redhat"}
    candidates = [release.get("ID", "")] + release.get("ID_LIKE", "").split()
    icon = next((aliases.get(key, key) for key in candidates
                 if aliases.get(key, key) in OS_ICONS - {"apple", "docker"}), "tux")
    return {"os_icon": icon, "os_name": release.get("PRETTY_NAME") or release.get("NAME") or "Linux"}


OS_IDENTITY = os_identity()


def load_page():
    return static_asset("index.html", MISSING_SHELL).replace(
        "@HOST@", HOST).replace("@BASE@", BASE or "/grave").replace("@ICON@", ICON_VERSION).replace(
        "@OS_LOGOS@", static_asset("os-logos.svg", ""))


PAGE = load_page()
# Import-time digest of the file we loaded, not a live re-read. Same contract
# as BUILD_ID: after raise replaces the file, a process that was not
# restarted still reports the old hash and doctor fails.
SHELL_ID = static_asset_sha("index.html")


def load_service_worker():
    """Stamp the worker's cache name with a digest of the offline page it
    pre-caches. sw.js is otherwise byte-stable, and browsers only re-install
    a worker whose bytes changed — without the stamp an upgrade that touched
    offline.html would leave the old copy in CacheStorage forever."""
    offline = static_asset("offline.html", OFFLINE_PAGE)
    stamp = hashlib.sha256(offline.encode()).hexdigest()[:12]
    return static_asset("sw.js", SERVICE_WORKER).replace("@OFFLINE@", stamp).replace("@ICON@", ICON_VERSION), stamp


SW, SW_ID = load_service_worker()


def sh(cmd, timeout=10):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except Exception as e:
        return 1, "", str(e)


def unit_state(unit):
    rc, out, _ = sh(["systemctl", "show", unit, "-p", "ActiveState,SubState"])
    kv = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)
    return {"unit": unit, "active": kv.get("ActiveState", "?"), "sub": kv.get("SubState", "?")}


def launchagent_state(label):
    rc, out, _ = sh(["launchctl", "print", f"gui/{os.getuid()}/{label}"], timeout=3)
    return {"unit": label, "active": "active" if rc == 0 else "inactive",
            "sub": "launchd" if rc == 0 else "not loaded"}


def collect_services():
    if MACOS_NATIVE:
        return [{"unit": "Gravedecay app", "active": "active", "sub": "dashboard + network"}]
    if MACOS:
        return [launchagent_state("io.gravedecay.dashboard"),
                launchagent_state("io.gravedecay.network")]
    return [unit_state(u) for u in UNITS]


def collect_docker():
    def fetch():
        cmd = ["docker", "ps", "-a", "--format",
               "{{.Names}}\t{{.State}}\t{{.Status}}\t{{.Label \"com.docker.compose.project\"}}"]
        rc, out, err = sh(cmd, timeout=3) if MACOS else sh(cmd)
        if rc != 0:
            error = "not managed on macOS" if MACOS else "docker unavailable (gaming mode?)"
            return {"error": error, "containers": []}
        rows = []
        for line in out.splitlines():
            f = line.split("\t")
            if len(f) >= 3:
                rows.append({"name": f[0], "state": f[1], "status": f[2],
                             "project": f[3] if len(f) > 3 else ""})
        return {"error": None, "containers": sorted(rows, key=lambda r: (r["project"], r["name"]))}
    return cached("macos-docker", 15, fetch) if MACOS else fetch()


def agent_worktree_metadata(name):
    """Owner/workspace session metadata; never included in the public summary."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", name):
        return {}
    try:
        with open(os.path.join(GRAVE_ROOT, "agents", name, "meta.json")) as f:
            meta = json.load(f)
        if not isinstance(meta, dict) or meta.get("worktree") is not True:
            return {}
        if not all(isinstance(meta.get(key), str) for key in ("repo", "branch", "dir")):
            return {}
        result = {"worktree": {key: meta.get(key) for key in ("repo", "branch", "dir", "pruned")}}
        dispatch = meta.get("dispatch")
        if isinstance(dispatch, dict) and isinstance(dispatch.get("issue"), dict):
            issue = dispatch["issue"]
            if all(isinstance(issue.get(k), str) for k in ("id", "title", "url")) \
                    and re.fullmatch(r"https://linear\.app/[^\s\x00-\x1f]+", issue["url"]):
                result["dispatch"] = {"agent": dispatch.get("agent"), "issue": issue,
                                      "status": "session created"}
                try:
                    with open(os.path.join(GRAVE_ROOT, "agents", name, "task-result.json")) as f:
                        status = json.load(f)
                    if status.get("status") in ("running", "exited"):
                        result["dispatch"].update({k: status.get(k) for k in ("status", "exit_code")})
                except (OSError, ValueError, AttributeError):
                    pass
        return result
    except (OSError, ValueError):
        return {}


def collect_tmux(strict=False):
    if strict and not shutil.which("tmux"):
        raise RuntimeError("tmux is unavailable")
    rc, out, error = sh(["tmux", "-L", TMUX_SOCKET, "list-sessions", "-F",
                     "#{session_name}\t#{session_windows}\t#{?session_attached,attached,detached}\t#{t:session_activity}"])
    if rc != 0:
        if strict and not re.search(r"no server running|no sessions|no such file or directory", error, re.I):
            raise RuntimeError("Session collection failed")
        return []
    rows = []
    for line in out.splitlines():
        f = line.split("\t")
        if len(f) >= 3:
            rows.append({"name": f[0], "windows": f[1], "attached": f[2],
                         "activity": f[3] if len(f) > 3 else ""})
    return rows


def collect_repos(strict=False):
    # /api/state polls as fast as every 2 s and this forks 3 git processes PER
    # repo; without a TTL cache a few read-only viewers (or a many-repo box)
    # saturate CPU/PIDs. Cache like the github/ci/linear collectors do.
    def fetch():
        if strict and not shutil.which("git"):
            raise RuntimeError("Git is unavailable")
        repos = []
        base = f"{GRAVE_ROOT}/repos"
        try:
            entries = sorted(os.listdir(base))
        except OSError:
            if strict:
                raise
            return repos
        for name in entries:
            path = f"{base}/{name}"
            if not os.path.isdir(f"{path}/.git"):
                continue
            _, branch, _ = sh(["git", "-C", path, "rev-parse", "--abbrev-ref", "HEAD"])
            _, porcelain, _ = sh(["git", "-C", path, "status", "--porcelain"])
            _, last, _ = sh(["git", "-C", path, "log", "-1", "--format=%cr\t%s"])
            when, _, subject = last.strip().partition("\t")
            repos.append({"name": name, "branch": branch.strip(),
                          "dirty": len(porcelain.splitlines()),
                          "last_when": when, "last_subject": subject[:60]})
        return repos
    return cached("repos-strict" if strict else "repos", 15, fetch)


MACOS_REPO_SCAN_MAX_DEPTH = 4
MACOS_REPO_SCAN_MAX_DIRS = 400
MACOS_REPO_SCAN_MAX_REPOS = 40
MACOS_GITHUB_REPO_LIMIT = 12
MACOS_GITHUB_ITEMS_PER_REPO = 3
MACOS_GITHUB_WORKERS = 4


def github_remote(value):
    """Return an owner/repository slug for a normal github.com remote only."""
    value = value.strip()
    m = re.search(r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", value)
    if not m:
        return None
    slug = f"{m.group(1)}/{m.group(2)}"
    return slug if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug) else None


def collect_macos_repo_inventory():
    """Discover a bounded set of nested local Git repositories under ~/Sites.

    No repo-provided string becomes a command: every git invocation is an argv
    list and the walker never follows symlinked directories.  A typical
    ``~/Sites/owner/repo`` layout is covered while an accidentally broad root
    cannot turn a dashboard refresh into an unbounded filesystem crawl.
    """
    configured = load_settings().get("repo_root", MACOS_REPO_ROOT_DEFAULT)
    root, error = macos_repo_root(configured)
    if error:
        return {"root": os.path.realpath(str(configured)), "repos": [], "error": error}
    cache_key = f"macos-repo-inventory:{root}"

    def fetch():
        if not shutil.which("git"):
            return {"root": root, "repos": [],
                    "error": "git is not installed or unavailable in the LaunchAgent PATH"}
        repos, seen_dirs = [], 0
        try:
            walker = os.walk(root, topdown=True, followlinks=False)
            for directory, dirs, _files in walker:
                # Do not enter hidden/tooling trees or symlinked directories;
                # a repo's own .git directory is never part of the scan.
                dirs[:] = sorted(d for d in dirs if d != ".git" and not os.path.islink(os.path.join(directory, d)))
                relative = os.path.relpath(directory, root)
                depth = 0 if relative == "." else relative.count(os.sep) + 1
                if depth > MACOS_REPO_SCAN_MAX_DEPTH:
                    dirs[:] = []
                    continue
                seen_dirs += 1
                if seen_dirs > MACOS_REPO_SCAN_MAX_DIRS:
                    break
                git_marker = os.path.join(directory, ".git")
                if not os.path.exists(git_marker):
                    continue
                rc, inside, _ = sh(["git", "-C", directory, "rev-parse", "--is-inside-work-tree"])
                if rc != 0 or inside.strip() != "true":
                    dirs[:] = []
                    continue
                _, branch, _ = sh(["git", "-C", directory, "rev-parse", "--abbrev-ref", "HEAD"])
                _, porcelain, _ = sh(["git", "-C", directory, "status", "--porcelain"])
                _, last, _ = sh(["git", "-C", directory, "log", "-1", "--format=%cr\t%s"])
                _, remote, _ = sh(["git", "-C", directory, "remote", "get-url", "origin"])
                when, _, subject = last.strip().partition("\t")
                repos.append({"name": relative if relative != "." else os.path.basename(root),
                              "branch": branch.strip() or "detached",
                              "dirty": len(porcelain.splitlines()),
                              "last_when": when, "last_subject": subject[:80],
                              "github_repo": github_remote(remote)})
                dirs[:] = []  # a nested repository is represented once
                if len(repos) >= MACOS_REPO_SCAN_MAX_REPOS:
                    break
        except OSError as e:
            return {"root": root, "repos": repos, "error": f"Repository scan failed: {e}"}
        truncated = seen_dirs > MACOS_REPO_SCAN_MAX_DIRS or len(repos) >= MACOS_REPO_SCAN_MAX_REPOS
        suffix = "repository scan limit reached" if truncated else None
        return {"root": root, "repos": sorted(repos, key=lambda repo: repo["name"]),
                "error": None, "warning": suffix, "truncated": truncated}
    return cached(cache_key, 30, fetch)


def collect_macos_work(inventory):
    """Read bounded GitHub work + CI concurrently for the local repo set."""
    root = inventory.get("root", "")
    cache_key = f"macos-work:{root}"

    def fetch():
        if inventory.get("error") and not inventory.get("repos"):
            return {"github": {"login": None, "repos": [], "error": inventory["error"]},
                    "ci": {"rows": [], "error": inventory["error"]}}
        if not shutil.which("gh"):
            error = "gh is not installed — install GitHub CLI, then run gh auth login"
            return {"github": {"login": None, "repos": [], "error": error},
                    "ci": {"rows": [], "error": error}}
        rc, out, _ = sh(["gh", "api", "user", "--jq", ".login"], timeout=10)
        login = out.strip() if rc == 0 and out.strip() else None
        if not login:
            error = "gh not authenticated — run gh auth login in Terminal"
            return {"github": {"login": None, "repos": [], "error": error},
                    "ci": {"rows": [], "error": error}}
        eligible_repos = sorted((repo for repo in inventory.get("repos", []) if repo.get("github_repo")),
                                key=lambda repo: repo["name"])
        capped = len(eligible_repos) > MACOS_GITHUB_REPO_LIMIT
        github_repos = eligible_repos[:MACOS_GITHUB_REPO_LIMIT]
        if not github_repos:
            error = "No GitHub origin remotes in the configured repository root"
            return {"github": {"login": login, "repos": [], "error": error},
                    "ci": {"rows": [], "error": error}}

        def api(repo, kind):
            slug = repo["github_repo"]
            if kind == "ci":
                return kind, repo, sh(["gh", "run", "list", "-R", slug, "-L", "1",
                                      "--json", "workflowName,conclusion,status,url,headBranch"], timeout=15)
            if kind == "issues":
                # REST /issues also includes pull requests; use gh's issue
                # endpoint so the bounded limit applies to actual issues.
                return kind, repo, sh(["gh", "issue", "list", "-R", slug, "--state", "open",
                                      "--limit", str(MACOS_GITHUB_ITEMS_PER_REPO),
                                      "--json", "number,title,url"], timeout=15)
            return kind, repo, sh(["gh", "api", "-X", "GET",
                                  f"repos/{slug}/pulls?state=open&per_page={MACOS_GITHUB_ITEMS_PER_REPO}"], timeout=15)

        results = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=MACOS_GITHUB_WORKERS) as pool:
            pending = [pool.submit(api, repo, kind) for repo in github_repos for kind in ("prs", "issues", "ci")]
            for future in concurrent.futures.as_completed(pending):
                kind, repo, result = future.result()
                results[(repo["name"], kind)] = result

        groups, ci_rows, errors = [], [], []
        for repo in github_repos:
            label, slug = repo["name"], repo["github_repo"]
            group = {"repo": label, "url": f"https://github.com/{slug}", "prs": [], "issues": []}
            for kind in ("prs", "issues"):
                rc, out, _ = results.get((label, kind), (1, "", ""))
                if rc != 0:
                    errors.append(label)
                    continue
                try:
                    rows = json.loads(out)
                except ValueError:
                    errors.append(label)
                    continue
                for row in rows[:MACOS_GITHUB_ITEMS_PER_REPO]:
                    group[kind].append({"number": row.get("number"),
                                        "title": str(row.get("title", ""))[:80],
                                        "url": row.get("url") or row.get("html_url", "")})
            rc, out, _ = results.get((label, "ci"), (1, "", ""))
            if rc == 0:
                try:
                    runs = json.loads(out)
                except ValueError:
                    runs = []
                if runs:
                    run = runs[0]
                    ci_rows.append({"repo": label, "workflow": run.get("workflowName", ""),
                                    "branch": run.get("headBranch", ""), "status": run.get("status", ""),
                                    "conclusion": run.get("conclusion") or "", "url": run.get("url", "")})
            else:
                errors.append(label)
            if group["prs"] or group["issues"]:
                groups.append(group)
        warnings = []
        if capped:
            warnings.append(f"remote work limited to first {MACOS_GITHUB_REPO_LIMIT} GitHub repositories")
        if errors:
            warnings.append("GitHub data unavailable for " + ", ".join(sorted(set(errors))[:3]))
        warning = "; ".join(warnings) or None
        return {"github": {"login": login, "repos": groups, "error": None, "warning": warning},
                "ci": {"rows": ci_rows, "error": None, "warning": warning}}
    return cached(cache_key, 120, fetch)


def collect_journal():
    rc, out, _ = sh(["journalctl", "-q", "--system", "-p", "3", "-n", "12",
                     "--no-pager", "--since", "-24 hours", "-o", "short-iso"])
    if rc != 0:
        return ["(journal not readable)"]
    lines = [l for l in out.splitlines() if l.strip()]
    return lines or ["no errors in the last 24 h"]


def collect_temps():
    """Best-effort, vendor-agnostic: Intel coretemp or AMD k10temp for CPU,
    any amdgpu chip for GPU, any hwmon fans."""
    temps = {"cpu": None, "gpu": None, "gpu_mhz": None, "gpu_state": None, "fans": []}
    rc, out, _ = sh(["sensors", "-j"], timeout=5)
    if rc == 0:
        try:
            s = json.loads(out)
            for chip, feats in s.items():
                if not isinstance(feats, dict):
                    continue
                if temps["cpu"] is None and chip.startswith(("coretemp", "k10temp")):
                    for label in ("Package id 0", "Tctl", "Tdie"):
                        v = feats.get(label, {})
                        if isinstance(v, dict):
                            t = next((x for k, x in v.items() if k.endswith("_input")), None)
                            if t is not None:
                                temps["cpu"] = t
                                break
                if temps["gpu"] is None and chip.startswith("amdgpu"):
                    v = feats.get("edge", {}) or feats.get("junction", {})
                    if isinstance(v, dict):
                        temps["gpu"] = next((x for k, x in v.items() if k.endswith("_input")), None)
                for label, vals in feats.items():
                    if isinstance(vals, dict):
                        for k, v in vals.items():
                            if re.fullmatch(r"fan\d+_input", k) and v:
                                temps["fans"].append(round(v))
            temps["fans"] = temps["fans"][:4]
        except (ValueError, TypeError):
            pass
    # If a host profile pins the GPU DPM level, surface the pinned sclk; the
    # table reads "0Mhz *" while runtime-suspended — report that as state.
    # (glob "card*" would also match connector dirs like card1-DP-1)
    for path in glob.glob("/sys/class/drm/card*/device/pp_dpm_sclk"):
        dev = os.path.dirname(path)
        try:
            with open(f"{dev}/power/runtime_status") as f:
                temps["gpu_state"] = f.read().strip()
            with open(path) as f:
                for line in f:
                    if "*" in line:
                        m = re.search(r"(\d+)\s*[Mm]hz", line)
                        if m and int(m.group(1)) > 0:
                            temps["gpu_mhz"] = int(m.group(1))
        except OSError:
            pass
    return temps


def _read_proc_stat():
    """{"cpu": (idle_ticks, total_ticks), "cpu0": …} — the aggregate plus one
    entry per logical cpu. Ticks are monotonic counters since boot."""
    stats = {}
    with open("/proc/stat") as f:
        for line in f:
            if not line.startswith("cpu"):
                break            # cpu lines come first; intr/ctxt/… follow
            parts = line.split()
            vals = [int(x) for x in parts[1:]]
            if len(vals) < 4:
                continue
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)  # idle + iowait
            stats[parts[0]] = (idle, sum(vals))
    return stats


# Utilisation is a rate, so it only exists between two samples: keep the
# previous /proc/stat snapshot module-wide and diff against it. Primed at
# import so the first poll already reports something.
try:
    _cpu_prev = _read_proc_stat()
except OSError:
    _cpu_prev = {}
_cpu_prev_t = time.monotonic()
_cpu_last = {"pct": None, "cores": []}

CPU_MIN_WINDOW = 1.0   # s


def collect_cpu():
    """Busy percentage for the whole package and for every logical cpu, over
    the window since the last call (the dashboard polls every 5 s). Two
    clients polling at once would otherwise race to a ~0 ms window and read
    pure noise, so anything inside CPU_MIN_WINDOW replays the last reading."""
    global _cpu_prev, _cpu_prev_t, _cpu_last
    now = time.monotonic()
    # A zero timestamp is the deliberate "sample now" sentinel used during
    # startup/tests; do not mistake an early process monotonic clock for a
    # sub-window poll.
    if _cpu_prev_t and now - _cpu_prev_t < CPU_MIN_WINDOW:
        return _cpu_last
    try:
        cur = _read_proc_stat()
    except OSError:
        return _cpu_last
    prev, _cpu_prev, _cpu_prev_t = _cpu_prev, cur, now

    def busy(key):
        if key not in prev or key not in cur:
            return None
        d_idle = cur[key][0] - prev[key][0]
        d_total = cur[key][1] - prev[key][1]
        if d_total <= 0:
            return None
        return round(min(100.0, max(0.0, (1 - d_idle / d_total) * 100)), 1)

    # sorted by cpu index, not by string, so cpu10 doesn't land next to cpu1
    keys = sorted((k for k in cur if k != "cpu" and k[3:].isdigit()),
                  key=lambda k: int(k[3:]))
    cores = [busy(k) for k in keys]
    _cpu_last = {"pct": busy("cpu"), "cores": [c for c in cores if c is not None]}
    return _cpu_last


def parse_macos_top_cpu(output):
    """Parse the one-line CPU summary emitted by ``top -l 1 -n 0 -F -R``."""
    m = re.search(r"CPU usage:\s*([\d.]+)%\s*user,\s*([\d.]+)%\s*sys,\s*([\d.]+)%\s*idle", output, re.I)
    if not m:
        return None
    try:
        return round(max(0.0, min(100.0, float(m.group(1)) + float(m.group(2)))), 1)
    except ValueError:
        return None


def parse_macos_memory_pressure(output):
    m = re.search(r"System-wide memory free percentage:\s*(\d+(?:\.\d+)?)%", output, re.I)
    if not m:
        return None
    try:
        return round(max(0.0, min(100.0, 100.0 - float(m.group(1)))), 1)
    except ValueError:
        return None


def parse_macos_vm_stat(output, page_size=None):
    """Return vm_stat pages and its reported page size, if either is usable."""
    pages = {}
    for name, value in re.findall(r"Pages ([^:]+):\s*(\d+)", output):
        try:
            pages[name.strip().lower()] = int(value)
        except ValueError:
            pass
    m = re.search(r"page size of\s*(\d+)\s*bytes", output, re.I)
    if m:
        page_size = int(m.group(1))
    return pages, page_size


def parse_macos_pmset_therm(output):
    values = {}
    for key, value in re.findall(r"(CPU_(?:Scheduler_Limit|Available_CPUs|Speed_Limit))\s*=\s*(\d+)", output):
        values[key] = int(value)
    limits = [values[k] for k in ("CPU_Scheduler_Limit", "CPU_Speed_Limit") if k in values]
    if not limits:
        return {"state": None, "speed_limit": None, "scheduler_limit": None, "available_cpus": None}
    return {"state": "throttled" if any(x < 100 for x in limits) else "nominal",
            "speed_limit": values.get("CPU_Speed_Limit"),
            "scheduler_limit": values.get("CPU_Scheduler_Limit"),
            "available_cpus": values.get("CPU_Available_CPUs")}


def parse_macos_pmset_batt(output):
    source = re.search(r"Now drawing from '([^']+)'", output, re.I)
    battery = re.search(r"\b(\d{1,3})%;\s*([^;\n]+)", output)
    if not battery:
        return None
    try:
        pct = max(0, min(100, int(battery.group(1))))
    except ValueError:
        return None
    return {"pct": pct, "state": battery.group(2).strip(),
            "power_source": source.group(1) if source else None}


def parse_macos_swapusage(output):
    values = {}
    for key, value in re.findall(r"\b(total|used|free)\s*=\s*([\d.]+)M", output, re.I):
        values[key.lower()] = float(value)
    if "total" not in values or "used" not in values:
        return {"total_mb": None, "used_mb": None, "free_mb": None}
    return {"total_mb": values["total"], "used_mb": values["used"],
            "free_mb": values.get("free")}


def _collect_macos_system():
    """Native, unprivileged Mac vitals. Kept together for one short TTL cache."""
    load = [0.0, 0.0, 0.0]
    rc, out, _ = sh(["uptime"])
    if rc == 0:
        m = re.search(r"load averages?:\s*([\d.]+)[, ]+\s*([\d.]+)[, ]+\s*([\d.]+)", out)
        if m:
            load = [float(x) for x in m.groups()]
    rc, out, _ = sh(["sysctl", "-n", "kern.boottime"])
    m = re.search(r"sec\s*=\s*(\d+)", out)
    uptime = int(time.time()) - int(m.group(1)) if m else 0

    rc, top_out, _ = sh(["top", "-l", "1", "-n", "0", "-F", "-R", "-stats", "cpu"], timeout=3)
    cpu_pct = parse_macos_top_cpu(top_out) if rc == 0 else None
    rc, pressure_out, _ = sh(["memory_pressure", "-Q"], timeout=3)
    pressure_pct = parse_macos_memory_pressure(pressure_out) if rc == 0 else None
    rc, vm_out, _ = sh(["vm_stat"])
    rc2, page_out, _ = sh(["sysctl", "-n", "hw.pagesize"])
    page_size = int(page_out.strip()) if rc2 == 0 and page_out.strip().isdigit() else None
    pages, page_size = parse_macos_vm_stat(vm_out if rc == 0 else "", page_size)
    rc, out, _ = sh(["sysctl", "-n", "hw.memsize"])
    total = int(out.strip()) if rc == 0 and out.strip().isdigit() else None
    compressed = pages.get("occupied by compressor", 0) * (page_size or 0)
    rc, therm_out, _ = sh(["pmset", "-g", "therm"])
    thermal = parse_macos_pmset_therm(therm_out) if rc == 0 else parse_macos_pmset_therm("")
    rc, batt_out, _ = sh(["pmset", "-g", "batt"])
    battery = parse_macos_pmset_batt(batt_out) if rc == 0 else None
    rc, swap_out, _ = sh(["sysctl", "-n", "vm.swapusage"])
    swap = parse_macos_swapusage(swap_out) if rc == 0 else parse_macos_swapusage("")
    u = shutil.disk_usage("/")
    return {"load": load, "ncpu": os.cpu_count(), "cpu": {"pct": cpu_pct, "cores": []},
            # This is reclaimability pressure, not physical RAM occupancy.
            "mem": {"total_kb": (total or 0) // 1024, "used_kb": 0,
                    "pct": pressure_pct, "pressure_pct": pressure_pct,
                    "compressed_kb": compressed // 1024},
            "disks": [{"label": "/", "total": u.total, "used": u.used,
                       "pct": round(u.used / u.total * 100, 1)}],
            "uptime_s": uptime, "temps": {"cpu": None, "gpu": None,
            "gpu_mhz": None, "gpu_state": None, "fans": []},
            "thermal": thermal, "battery": battery, "swap": swap}


def collect_system():
    if MACOS:
        # top costs about half a second on Intel Macs. Dashboard polling may be
        # as fast as 2 seconds, so share one native sample for five seconds.
        return cached("macos-system", 5, _collect_macos_system)
    with open("/proc/loadavg") as f:
        load1, load5, load15 = f.read().split()[:3]
    mem = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":", 1)
            mem[k] = int(v.split()[0])  # kB
    with open("/proc/uptime") as f:
        uptime = float(f.read().split()[0])
    # one disk tile: / covers the whole pool (GRAVE_ROOT is a subvolume of it
    # on btrfs setups; a separate tile for it was redundant noise)
    u = shutil.disk_usage("/")
    disks = [{"label": "/", "total": u.total, "used": u.used,
              "pct": round(u.used / u.total * 100, 1)}]
    mem_total = mem.get("MemTotal", 1)
    mem_avail = mem.get("MemAvailable", 0)
    return {
        "load": [float(load1), float(load5), float(load15)],
        "ncpu": os.cpu_count(), "cpu": collect_cpu(),
        "mem": {"total_kb": mem_total, "used_kb": mem_total - mem_avail,
                "pct": round((mem_total - mem_avail) / mem_total * 100, 1)},
        "disks": disks, "uptime_s": int(uptime), "temps": collect_temps(),
    }


# Remote integrations poll on a slow TTL so the 5 s dashboard refresh never
# hammers the GitHub/Linear APIs.
_ttl_cache = {}


def cached(key, ttl, fn):
    now = time.monotonic()
    hit = _ttl_cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    val = fn()
    _ttl_cache[key] = (now, val)
    return val


def _summary_links():
    """Public, origin-relative destinations.  Keep this list deliberately
    boring: it is consumed by native clients and must not expose configured
    app tiles or user-supplied URLs."""
    links = {"dashboard": (BASE or "") + "/"}
    if discord_remote is not None:
        links["discord_models"] = links["dashboard"]
    if not PORTABLE and (not MACOS or any(a.get("url") == "/net/" for a in APPS)):
        links["network"] = "/net/"
    if not MACOS or MACOS_AGENTS:
        links.update({"t3": "/", "terminal": "/term/", "t3_setup": links["dashboard"]})
    return links


T3_SERVICE_STATES = ("running", "stopped", "starting", "failed", "unknown", "not-configured")


def t3_service_status(active=None):
    """Local supervisor state, not HTTP readiness or this viewer's T3 pairing."""
    if MACOS and not MACOS_AGENTS:
        return "not-configured"
    if PORTABLE or BACKEND_TOKEN or REQUIRE_BACKEND_TOKEN:
        return "unknown"  # These instances are not the single-owner host service.
    if MACOS:
        rc, out, _ = sh(["launchctl", "print", f"gui/{os.getuid()}/io.gravedecay.t3"], timeout=2)
        if rc != 0:
            return "unknown"
        match = re.search(r"^\s*state = (.+)$", out, re.MULTILINE)
        return {"running": "running", "not running": "stopped", "waiting": "starting"}.get(
            match.group(1).strip() if match else "", "unknown")
    return {"active": "running", "inactive": "stopped", "activating": "starting",
            "failed": "failed"}.get(active, "unknown")


def _summary():
    """Small local-only status contract for thin clients.

    Do not route this through state(): state intentionally includes expensive
    collectors and owner-facing detail.  This calls only local, bounded
    collectors and omits names, logs, paths, and container/session contents.
    """
    if PORTABLE:
        tmux = collect_tmux()
        return {
            "product": "gravedecay", "api_version": 1,
            "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "node": {"host": HOST, "platform": "container", "mode": "developer", "uptime_s": None},
            "resources": {"cpu_pct": None, "memory_pct": None, "disk_pct": None,
                          "cpu_temp_c": None, "gpu_temp_c": None},
            "activity": {"sessions_live": len(tmux), "sessions_frozen": 0},
            "health": {"services_failed": 0, "containers_problem": 0, "t3": "unknown"},
            "links": _summary_links(),
        }

    system = collect_system()
    mode = "developer"
    frozen = False
    tmux = []
    services = collect_services()
    t3_active = None
    containers_problem = 0
    if MACOS:
        if MACOS_AGENTS:
            tmux = collect_tmux()
    else:
        t3_active = unit_state("t3code").get("active")
        mode = "developer" if t3_active == "active" else "gaming"
        tmux = collect_tmux()
        try:
            with open("/sys/fs/cgroup/grave-torpor/cgroup.freeze") as f:
                frozen = f.read().strip() == "1"
        except OSError:
            pass
        # Gaming deliberately stops developer services and Docker.  Only a
        # genuine systemd failure is a problem in that mode.
        if mode != "gaming":
            docker = collect_docker()
            containers_problem = sum(1 for row in docker["containers"]
                                     if row.get("state") != "running"
                                     or "(unhealthy)" in row.get("status", ""))
    disks = system.get("disks") or []
    temps = system.get("temps") or {}
    return {
        "product": "gravedecay", "api_version": 1,
        "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "node": {"host": HOST, "platform": "macos" if MACOS else "linux",
                 "mode": mode, "uptime_s": system.get("uptime_s")},
        "resources": {"cpu_pct": (system.get("cpu") or {}).get("pct"),
                      "memory_pct": (system.get("mem") or {}).get("pct"),
                      "disk_pct": disks[0].get("pct") if disks else None,
                      "cpu_temp_c": temps.get("cpu"), "gpu_temp_c": temps.get("gpu")},
        "activity": {"sessions_live": 0 if frozen else len(tmux),
                     "sessions_frozen": len(tmux) if frozen else 0},
        "health": {"services_failed": sum(1 for row in services if row.get("active") == "failed"),
                   "containers_problem": containers_problem, "t3": t3_service_status(t3_active)},
        "links": _summary_links(),
    }


def summary():
    def collect():
        result = _summary()
        result["node"].update(OS_IDENTITY)
        return result
    return cached("summary", 5, collect)


# The browser cannot read other plots' origins. This owner-only collector
# reads just their public summary, never forwards identity or fetches work.
GRAVEYARD_LOCK = threading.Lock()
GRAVEYARD = {"state": "idle", "plots": [], "checked_at": 0, "limited": False}


def graveyard_candidates(status):
    if not isinstance(status, dict) or status.get("BackendState") != "Running":
        return []
    peers = status.get("Peer", {})
    nodes = [status.get("Self")] + (list(peers.values()) if isinstance(peers, dict) else [])
    found = {}
    for node in nodes:
        if not isinstance(node, dict) or node.get("Online") is not True:
            continue
        dns = node.get("DNSName", "")
        identifier = node.get("ID") or node.get("StableID") or node.get("NodeID")
        if not isinstance(dns, str) or not isinstance(identifier, str) or not 0 < len(identifier) <= 256:
            continue
        dns = dns.lower().rstrip(".")
        if len(dns) > 253 or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", dns):
            continue
        name = node.get("HostName")
        found.setdefault(identifier, {"id": identifier, "dns": dns,
                         "name": name[:256] if isinstance(name, str) and name else dns})
    return sorted(found.values(), key=lambda node: (node["name"].lower(), node["id"]))


def graveyard_summary(raw):
    """Allowlist the v1 fields; a peer cannot smuggle private content through."""
    if len(raw) > 65536:
        return None
    try:
        value = json.loads(raw)
        if not isinstance(value, dict) or value.get("product") != "gravedecay" or value.get("api_version") != 1:
            return None
        if not all(isinstance(value.get(key), dict) for key in ("node", "resources", "activity", "health", "links")):
            return None
        if value["node"].get("platform") not in ("linux", "macos", "container"):
            return None
        result = {"product": "gravedecay", "api_version": 1,
                  "node": {key: str(value["node"].get(key, ""))[:256] for key in ("host", "platform", "mode")},
                  "links": {key: path for key, path in value["links"].items()
                            if key in ("dashboard", "t3", "terminal", "network") and
                            isinstance(path, str) and path in ("/", "/grave", "/grave/", "/term", "/term/", "/net", "/net/")}}
        icon = value["node"].get("os_icon")
        if isinstance(icon, str) and icon in OS_ICONS:
            result["node"]["os_icon"] = icon
        name = value["node"].get("os_name")
        if isinstance(name, str):
            result["node"]["os_name"] = name[:256]
        for section, keys in (("resources", ("cpu_pct", "memory_pct", "disk_pct")),
                              ("activity", ("sessions_live", "sessions_frozen")),
                              ("health", ("services_failed", "containers_problem"))):
            result[section] = {}
            for key in keys:
                number = value[section].get(key)
                result[section][key] = number if type(number) in (int, float) and 0 <= number <= 1e12 else None
        t3 = value["health"].get("t3")
        result["health"]["t3"] = t3 if t3 in T3_SERVICE_STATES else "unknown"
        # Setup is a dashboard hand-off, never a token or remote action URL.
        for key in ("t3_setup", "discord_models"):
            setup = value["links"].get(key)
            if setup in ("/", "/grave", "/grave/"):
                result["links"][key] = setup
        return result
    except (ValueError, TypeError):
        return None


def graveyard_probe(candidate):
    # -q ignores ~/.curlrc; no redirects, proxies, cookies, or identity headers.
    rc, out, _ = sh(["curl", "-q", "--silent", "--fail", "--noproxy", "*",
                     "--connect-timeout", "2", "--max-time", "3", "--max-filesize", "65536",
                     "https://" + candidate["dns"] + "/grave/api/v1/summary"], timeout=4)
    value = graveyard_summary(out) if rc == 0 else None
    return dict(candidate, summary=value, lastSeen=time.time()) if value else None


def _scan_graveyard():
    plots, state, limited = [], "unavailable", False
    try:
        executable = shutil.which("tailscale")
        if not executable and MACOS:
            executable = next((p for p in ("/usr/local/bin/tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale") if os.access(p, os.X_OK)), None)
        if executable:
            rc, raw, _ = sh(["env", "TAILSCALE_BE_CLI=1", executable, "status", "--json"], timeout=4)
            status = json.loads(raw) if rc == 0 and len(raw) <= 1048576 else {}
            if isinstance(status, dict) and status.get("BackendState") == "Running":
                candidates = graveyard_candidates(status)
                limited = len(candidates) > 64
                # ponytail: bounded scan of 64 nodes; explicit discovery tags if the tailnet grows.
                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                    plots = [plot for plot in pool.map(graveyard_probe, candidates[:64]) if plot]
                state = "ready"
            else:
                state = "tailscale-unavailable"
    except (OSError, ValueError, TypeError):
        pass
    finally:
        with GRAVEYARD_LOCK:
            GRAVEYARD.update(state=state, plots=plots, checked_at=time.time(), limited=limited)


def graveyard():
    # An appliance-to-appliance call represents the collector's Tailscale
    # principal. Multi-user delegation needs its own contract before enabling.
    if PORTABLE or BACKEND_TOKEN or REQUIRE_BACKEND_TOKEN:
        return {"state": "unsupported", "plots": [], "checked_at": 0, "limited": False}
    with GRAVEYARD_LOCK:
        if GRAVEYARD["state"] != "scanning" and time.time() - GRAVEYARD["checked_at"] >= 45:
            GRAVEYARD["state"] = "scanning"
            threading.Thread(target=_scan_graveyard, daemon=True).start()
        return dict(GRAVEYARD)


def collect_github():
    def fetch():
        rc, out, _ = sh(["gh", "api", "user", "--jq", ".login"], timeout=10)
        login = out.strip() if rc == 0 and out.strip() else None
        if not login:
            return {"login": None, "prs": [],
                    "error": "gh not authenticated — ⚙️ settings → Re-auth GitHub"}
        def search(*extra):
            rc, out, _ = sh(["gh", "search", "prs", "--state=open", *extra,
                             "--json", "number,title,repository,url"], timeout=15)
            rows = []
            if rc == 0:
                try:
                    for p in json.loads(out):
                        repo = (p.get("repository") or {}).get("nameWithOwner", "?")
                        rows.append({"repo": repo.split("/")[-1], "number": p.get("number"),
                                     "title": str(p.get("title", ""))[:80], "url": p.get("url", "")})
                except ValueError:
                    pass
            return rows[:15]
        more = (f"https://github.com/search?q=owner%3A{login}+is%3Apr+is%3Aopen"
                "&type=pullrequests")
        # one merged list: my repos' open PRs, flagged 👀 where my review is
        # requested — plus review requests from OTHER people's repos on top
        reviews = search(f"--review-requested={login}")
        rurls = {r["url"] for r in reviews}
        prs = search("--owner", login)
        purls = {p["url"] for p in prs}
        for p in prs:
            p["mine"] = p["url"] in rurls
        prs = [dict(r, mine=True) for r in reviews if r["url"] not in purls] + prs
        return {"login": login, "error": None, "prs": prs[:15], "more_url": more}
    return cached("github", 120, fetch)


def collect_ci():
    """Latest workflow run per repo under $GRAVE_ROOT/repos with a GitHub remote."""
    def fetch():
        rows = []
        base = f"{GRAVE_ROOT}/repos"
        try:
            entries = sorted(os.listdir(base))
        except OSError:
            entries = []
        for name in entries[:12]:
            path = f"{base}/{name}"
            if not os.path.isdir(f"{path}/.git"):
                continue
            rc, out, _ = sh(["git", "-C", path, "remote", "get-url", "origin"])
            m = re.search(r"github\.com[:/]([^/\s]+/[^/.\s]+)", out)
            if rc != 0 or not m:
                continue
            rc, out, _ = sh(["gh", "run", "list", "-R", m.group(1), "-L", "1",
                             "--json", "workflowName,conclusion,status,url,headBranch"],
                            timeout=15)
            try:
                runs = json.loads(out) if rc == 0 else []
            except ValueError:
                runs = []
            if runs:
                r = runs[0]
                rows.append({"repo": name, "workflow": r.get("workflowName", ""),
                             "branch": r.get("headBranch", ""), "status": r.get("status", ""),
                             "conclusion": r.get("conclusion") or "", "url": r.get("url", "")})
        return {"rows": rows}
    return cached("ci", 180, fetch)


LINEAR_ENV = os.path.join(GRAVE_ROOT, "config", "secrets", "linear.env")


def linear_key():
    try:
        with open(LINEAR_ENV) as f:
            for line in f:
                if line.startswith("LINEAR_API_KEY="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return None


def collect_linear():
    def fetch():
        key = linear_key()
        if not key:
            return {"configured": False, "issues": [], "error": None}
        query = json.dumps({"query": """{ organization { urlKey }
          viewer { assignedIssues(
            first: 15, filter: {state: {type: {nin: ["completed", "canceled"]}}}
        ) { nodes { identifier title url state { name } } } } }"""})
        try:
            req = urllib.request.Request(
                "https://api.linear.app/graphql", data=query.encode(),
                headers={"Authorization": key, "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                data = json.load(r)["data"]
            nodes = data["viewer"]["assignedIssues"]["nodes"]
            slug = (data.get("organization") or {}).get("urlKey")
        except Exception as e:
            return {"configured": True, "issues": [], "error": f"linear: {e}"}
        return {"configured": True, "error": None,
                "more_url": f"https://linear.app/{slug}/my-issues" if slug else "https://linear.app",
                "issues": [
            {"id": n["identifier"], "title": n["title"][:80], "url": n["url"],
             "state": (n.get("state") or {}).get("name", "")} for n in nodes]}
    return cached("linear", 120, fetch)


def linear_gql(payload):
    req = urllib.request.Request(
        "https://api.linear.app/graphql", data=json.dumps(payload).encode(),
        headers={"Authorization": linear_key() or "", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        response = json.load(r)
    if response.get("errors") or not isinstance(response.get("data"), dict):
        raise ValueError("Linear query failed")
    return response["data"]


DISPATCH_LOCK = threading.Lock()


def dispatch_supported():
    # Workspace backends must never invoke the owner's global grave.conf.
    return not (MACOS or PORTABLE or REQUIRE_BACKEND_TOKEN or TMUX_SOCKET != "agents")


def dispatch_capabilities():
    return {"available": dispatch_supported() and os.path.isfile(os.path.join(GRAVE_ROOT, "scripts", "agent-task.py")),
            "agents": [a for a in ("codex", "claude") if shutil.which(a)]}


def dispatch_repo(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}", name):
        raise ValueError("choose a repository from this appliance")
    path = os.path.join(GRAVE_ROOT, "repos", name)
    if os.path.realpath(path) != path or not os.path.isdir(os.path.join(path, ".git")) \
            or os.path.islink(os.path.join(path, ".git")):
        raise ValueError("repository must be a primary checkout under this appliance's repos directory")
    return path


def dispatch_linear(data):
    if not dispatch_supported():
        return 404, {"ok": False, "output": "dispatch is available on the single-owner Linux appliance"}
    identifier, repo, agent = (data.get(k) for k in ("issue", "repo", "agent"))
    if set(data) != {"issue", "repo", "agent"} or not isinstance(identifier, str) \
            or not re.fullmatch(r"[A-Z][A-Z0-9]{0,15}-[1-9][0-9]{0,9}", identifier) \
            or agent not in ("codex", "claude"):
        return 400, {"ok": False, "output": "choose a Linear issue, repository, and agent"}
    try:
        dispatch_repo(repo)
    except ValueError as error:
        return 400, {"ok": False, "output": str(error)}
    if not DISPATCH_LOCK.acquire(blocking=False):
        return 409, {"ok": False, "output": "another issue is being started; try again shortly"}
    try:
        if not linear_key():
            return 409, {"ok": False, "output": "configure Linear in settings first"}
        # Fetch trusted API data; the browser cannot supply a prompt or command.
        try:
            issue = linear_gql({"query": """query($id: String!) {
                issue(id: $id) { id identifier title description url }
            }""", "variables": {"id": identifier}}).get("issue")
            if not isinstance(issue, dict) or issue.get("identifier") != identifier \
                    or not isinstance(issue.get("id"), str):
                raise ValueError("missing issue")
        except Exception:
            return 502, {"ok": False, "output": "could not fetch this issue from Linear; nothing started"}
        suffix = hashlib.sha256((issue["id"] + ":" + repo).encode()).hexdigest()[:10]
        name = "linear-" + identifier.lower() + "-" + suffix
        session = {"name": name, "url": "/term/?arg=" + name}
        directory = os.path.join(GRAVE_ROOT, "agents", name)
        if os.path.lexists(directory):
            meta = agent_worktree_metadata(name)
            if meta.get("dispatch", {}).get("issue", {}).get("id") == identifier \
                    and meta.get("worktree", {}).get("repo") == repo:
                if meta["worktree"].get("pruned"):
                    return 409, {"ok": False, "output": "this session's checkout was pruned; recover it or start a new named task from the terminal"}
                return 200, {"ok": True, "existing": True, "session": session,
                             "output": "session already recorded; its work is retained"}
            return 409, {"ok": False, "output": "session path already exists; inspect it before retrying"}
        caps = dispatch_capabilities()
        if not caps["available"] or agent not in caps["agents"]:
            return 409, {"ok": False, "output": "install the task runner and selected CLI, then sign in as the appliance owner"}
        task = {"agent": agent, "issue": {"id": identifier, "title": issue.get("title"),
                "description": issue.get("description") or "", "url": issue.get("url")}}
        # A private file keeps issue content out of the command string. grave
        # validates it before creating any worktree and copies it into the session.
        with tempfile.TemporaryDirectory(prefix="grave-dispatch-") as tmp:
            task_path = os.path.join(tmp, "task.json")
            with open(task_path, "w") as f:
                json.dump(task, f)
            os.chmod(task_path, 0o600)
            rc, out, err = sh([GRAVE, "agents", "new", name, "--repo", repo,
                               "--task", task_path], timeout=30)
        if rc:
            return 502, {"ok": False, "output": "agent launch failed; any created worktree is retained. "
                         + ANSI.sub("", out + err).strip()[:1500]}
        return 201, {"ok": True, "existing": False, "session": session,
                     "output": "session started; open it for login or permission prompts"}
    except OSError:
        return 500, {"ok": False, "output": "could not save the issue task; check appliance storage"}
    finally:
        DISPATCH_LOCK.release()


def dispatch_pr(name):
    meta = agent_worktree_metadata(name)
    if "dispatch" not in meta:
        return None
    worktree = meta["worktree"]
    try:
        path = dispatch_repo(worktree["repo"])
    except ValueError:
        return None
    def fetch():
        rc, origin, _ = sh(["git", "-C", path, "remote", "get-url", "origin"], timeout=3)
        slug = github_remote(origin) if not rc else None
        if not slug:
            return None
        rc, out, _ = sh(["gh", "pr", "list", "--repo", slug, "--head", worktree["branch"],
                         "--state", "all", "--limit", "1", "--json", "number,url,state"], timeout=5)
        try:
            rows = json.loads(out) if not rc else []
            pr = rows[0] if rows else None
            if pr and re.fullmatch(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[0-9]+", pr.get("url", "")):
                return pr
        except (ValueError, TypeError, KeyError):
            pass
        return None
    return cached("dispatch-pr:" + name, 120, fetch)


def linear_meta():
    """Viewer id + default (first) team, for quick-create. Cached an hour."""
    def fetch():
        if not linear_key():
            return None
        try:
            v = linear_gql({"query":
                "{ viewer { id teams(first: 1) { nodes { id key } } } }"})["viewer"]
            return {"viewer_id": v["id"], "team_id": v["teams"]["nodes"][0]["id"]}
        except Exception:
            return None
    return cached("linear-meta", 3600, fetch)


def linear_create(title):
    meta = linear_meta()
    if not meta:
        return {"ok": False, "output": "linear not configured"}
    try:
        res = linear_gql({
            "query": """mutation($input: IssueCreateInput!) {
                issueCreate(input: $input) { success issue { identifier url } } }""",
            "variables": {"input": {"teamId": meta["team_id"], "title": title[:200],
                                    "assigneeId": meta["viewer_id"]}}})["issueCreate"]
    except Exception as e:
        return {"ok": False, "output": f"linear: {e}"}
    if not res.get("success"):
        return {"ok": False, "output": "issue create failed"}
    _ttl_cache.pop("linear", None)
    return {"ok": True, "issue": res["issue"]}


def save_linear_key(key):
    os.makedirs(os.path.dirname(LINEAR_ENV), mode=0o700, exist_ok=True)
    fd = os.open(LINEAR_ENV, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"LINEAR_API_KEY={key.strip()}\n")
    _ttl_cache.pop("linear", None)


# ---------- notifications: ntfy channel + Web Push (docs/NOTIFICATIONS.md) ----------
# grave notify owns delivery to ntfy; the dashboard owns Web Push to enrolled
# PWA devices (it holds the VAPID key and the subscription store) and exposes
# /api/push-send on loopback so grave's push leg is one curl away.
NOTIFY_ENV = os.path.join(GRAVE_ROOT, "config", "secrets", "notify.env")
# Event-class override written by the ⚙️ checkboxes. grave prefers this file
# over grave.conf's NOTIFY_EVENTS because the dashboard runs unprivileged and
# must not need sudo to flip a notification preference (same reasoning as the
# gamewatch flag file).
NOTIFY_EVENTS_PATH = os.path.join(GRAVE_ROOT, "config", "notify-events")
NOTIFY_CLASSES = ["session-exit", "bell", "agent-done", "unit-failure", "doctor",
                  "digest"]
GRAVE_CONF = os.environ.get("GRAVE_CONF", "/etc/gravedecay/grave.conf")
VAPID_PEM = os.path.join(GRAVE_ROOT, "config", "secrets", "vapid.pem")
PUSH_SUBS_PATH = os.path.join(GRAVE_ROOT, "config", "push-subscriptions.json")
PUSH_SUBS_MAX = 10
_PUSH_LOCK = threading.Lock()


@functools.cache
def _webpush_crypto():
    """cryptography primitives for Web Push (VAPID ES256 + RFC 8291 aes128gcm).
    Optional exactly like PIL: without python3-cryptography the dashboard runs
    fine and Web Push reports itself unsupported (ntfy is unaffected).
    Hand-rolling EC/AES-GCM in stdlib is the one thing we refuse to do here."""
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        return {"hashes": hashes, "serialization": serialization, "ec": ec,
                "decode_dss": decode_dss_signature, "AESGCM": AESGCM, "HKDF": HKDF}
    except Exception:
        return None


def _b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64u_dec(s):
    s = str(s).strip()
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def vapid_private_key():
    """Load-or-create the appliance's VAPID signing key (P-256, PEM, 600 in the
    secret store). One key per box: rotating it orphans every subscription."""
    c = _webpush_crypto()
    if not c:
        return None
    ser, ec = c["serialization"], c["ec"]
    try:
        with open(VAPID_PEM, "rb") as f:
            return ser.load_pem_private_key(f.read(), password=None)
    except (OSError, ValueError):
        pass
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())
    os.makedirs(os.path.dirname(VAPID_PEM), mode=0o700, exist_ok=True)
    fd = os.open(VAPID_PEM, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(pem)
    return key


def vapid_public_b64():
    key = vapid_private_key()
    if not key:
        return None
    ser = _webpush_crypto()["serialization"]
    raw = key.public_key().public_bytes(ser.Encoding.X962, ser.PublicFormat.UncompressedPoint)
    return _b64u(raw)


def _load_push_subs():
    try:
        with open(PUSH_SUBS_PATH) as f:
            subs = json.load(f).get("subscriptions", [])
        return [s for s in subs if isinstance(s, dict) and s.get("endpoint")]
    except (OSError, ValueError):
        return []


def _save_push_subs(subs):
    tmp = PUSH_SUBS_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"subscriptions": subs}, f, indent=2)
    os.replace(tmp, PUSH_SUBS_PATH)


def _sub_id(endpoint):
    """Stable opaque device id. The endpoint itself is a push-service
    capability URL — it never leaves the box (the UI sees only this hash)."""
    return hashlib.sha256(endpoint.encode()).hexdigest()[:12]


def push_subscribe(data):
    sub = data.get("subscription") or {}
    endpoint = str(sub.get("endpoint", ""))
    keys = sub.get("keys") or {}
    if not endpoint.startswith("https://") or len(endpoint) > 1024:
        return {"ok": False, "output": "bad endpoint"}
    try:
        p256dh = _b64u_dec(keys.get("p256dh", ""))
        auth = _b64u_dec(keys.get("auth", ""))
    except (ValueError, binascii.Error):
        return {"ok": False, "output": "bad subscription keys"}
    if len(p256dh) != 65 or p256dh[:1] != b"\x04" or len(auth) != 16:
        return {"ok": False, "output": "bad subscription keys"}
    label = re.sub(r"[^\w .,/()\-]", "", str(data.get("label", "")))[:40] or "device"
    entry = {"endpoint": endpoint, "p256dh": _b64u(p256dh), "auth": _b64u(auth),
             "label": label, "added": time.strftime("%Y-%m-%d %H:%M")}
    with _PUSH_LOCK:
        subs = [s for s in _load_push_subs() if s["endpoint"] != endpoint]
        subs.append(entry)
        subs = subs[-PUSH_SUBS_MAX:]
        _save_push_subs(subs)
    return {"ok": True, "id": _sub_id(endpoint), "devices": len(subs)}


def push_unsubscribe(data):
    endpoint, sid = str(data.get("endpoint", "")), str(data.get("id", ""))
    with _PUSH_LOCK:
        subs = _load_push_subs()
        kept = [s for s in subs
                if s["endpoint"] != endpoint and _sub_id(s["endpoint"]) != sid]
        _save_push_subs(kept)
    return {"ok": True, "removed": len(subs) - len(kept)}


def _webpush_encrypt(p256dh, auth, payload, _salt=None, _eph=None):
    """RFC 8291 aes128gcm message encryption (single record, minimal padding).
    _salt/_eph exist ONLY so the test suite can pin the RFC's Appendix A
    vector; production callers never pass them."""
    c = _webpush_crypto()
    ec, hashes, HKDF, AESGCM = c["ec"], c["hashes"], c["HKDF"], c["AESGCM"]
    ser = c["serialization"]
    ua_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), p256dh)
    eph = _eph or ec.generate_private_key(ec.SECP256R1())
    as_pub = eph.public_key().public_bytes(ser.Encoding.X962, ser.PublicFormat.UncompressedPoint)
    shared = eph.exchange(ec.ECDH(), ua_pub)
    prk = HKDF(algorithm=hashes.SHA256(), length=32, salt=auth,
               info=b"WebPush: info\x00" + p256dh + as_pub).derive(shared)
    salt = _salt or os.urandom(16)
    cek = HKDF(algorithm=hashes.SHA256(), length=16, salt=salt,
               info=b"Content-Encoding: aes128gcm\x00").derive(prk)
    nonce = HKDF(algorithm=hashes.SHA256(), length=12, salt=salt,
                 info=b"Content-Encoding: nonce\x00").derive(prk)
    body = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    header = salt + (4096).to_bytes(4, "big") + bytes([len(as_pub)]) + as_pub
    return header + body


# RFC 8292 contact claim. MUST be a real-shaped contact: Apple validates it
# and answers 403 BadJwtToken for e.g. a hostname-derived mailto with no TLD
# (#97) — Chrome/Firefox don't care, so only iOS devices went dark. Both this
# URL and a syntactically valid mailto are verified accepted by Apple.
VAPID_SUB = "https://github.com/projectmushroom/gravedecay"


def _vapid_auth(endpoint):
    """RFC 8292 Authorization header: ES256 JWT audienced to the push service."""
    c = _webpush_crypto()
    key = vapid_private_key()
    origin = urllib.parse.urlparse(endpoint)
    claims = {"aud": f"{origin.scheme}://{origin.netloc}",
              "exp": int(time.time()) + 12 * 3600,
              "sub": VAPID_SUB}
    head = _b64u(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
    body = _b64u(json.dumps(claims).encode())
    der = key.sign(f"{head}.{body}".encode(), c["ec"].ECDSA(c["hashes"].SHA256()))
    r, s = c["decode_dss"](der)
    sig = _b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={head}.{body}.{sig}, k={vapid_public_b64()}"


PUSH_URGENCY = {"min": "very-low", "low": "low", "default": "normal",
                "high": "high", "urgent": "high"}


def push_send(data):
    """Deliver one notification to every enrolled device. Callers: grave
    notify's push leg (loopback curl) and the ⚙️ test button. 404/410 from the
    push service means the subscription is dead — prune it so the store
    self-heals when a device revokes permission or reinstalls the PWA."""
    if not _webpush_crypto():
        return {"ok": False, "output": "python3-cryptography missing — Web Push unavailable"}
    with _PUSH_LOCK:
        subs = _load_push_subs()
    if not subs:
        return {"ok": False, "output": "no devices enrolled"}
    title = str(data.get("title", ""))[:120] or "gravedecay"
    body = str(data.get("body", ""))[:500]
    url = str(data.get("url", ""))
    if not url.startswith("/") or url.startswith("//"):
        url = ""   # deep links must stay on this origin; anything else is dropped
    tag = re.sub(r"[^\w-]", "", str(data.get("tag", "")))[:40] or "gravedecay"
    payload = json.dumps({"title": title, "body": body,
                          "url": url or None, "tag": tag}).encode()
    urgency = PUSH_URGENCY.get(str(data.get("priority", "default")), "normal")
    sent, gone, errors = 0, [], []
    for sub in subs:
        try:
            message = _webpush_encrypt(_b64u_dec(sub["p256dh"]), _b64u_dec(sub["auth"]), payload)
            req = urllib.request.Request(sub["endpoint"], data=message, method="POST", headers={
                "TTL": "86400", "Urgency": urgency,
                "Content-Encoding": "aes128gcm",
                "Content-Type": "application/octet-stream",
                "Authorization": _vapid_auth(sub["endpoint"]),
            })
            with urllib.request.urlopen(req, timeout=10):
                sent += 1
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                gone.append(sub["endpoint"])
            else:
                # Keep the service's reason body: a bare "HTTP 403" hides the
                # difference between BadJwtToken, VapidPkHashMismatch, … (#97)
                try:
                    detail = " " + e.read(200).decode("utf-8", "replace").strip()
                except Exception:
                    detail = ""
                errors.append(f"{sub['label']}: HTTP {e.code}{detail}")
        except Exception as e:
            errors.append(f"{sub['label']}: {e}")
    if gone:
        with _PUSH_LOCK:
            _save_push_subs([s for s in _load_push_subs() if s["endpoint"] not in gone])
    summary = f"pushed to {sent}/{len(subs)} device(s)"
    if errors:
        summary += " — " + "; ".join(errors[:2])
    return {"ok": sent > 0, "sent": sent, "pruned": len(gone), "errors": errors[:5],
            "output": summary}


def _read_env_file(path):
    vals = {}
    try:
        with open(path) as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k and v:
                    vals[k] = v
    except OSError:
        pass
    return vals


def ntfy_configured():
    return _read_env_file(NOTIFY_ENV).get("NTFY_URL", "").startswith("http")


def save_ntfy(url=None, token=None, clear=False):
    """Write the ntfy channel into the secret store. Empty fields keep the
    existing value (matching the UI's 'leave empty to keep' contract)."""
    if clear:
        try:
            os.remove(NOTIFY_ENV)
        except OSError:
            pass
        return
    vals = _read_env_file(NOTIFY_ENV)
    if url:
        if not re.fullmatch(r"https?://[^\s\"'`\\]+", url):
            raise ValueError("bad ntfy url")
        vals["NTFY_URL"] = url
    if token:
        if not re.fullmatch(r"[\w.\-]{1,200}", token):
            raise ValueError("bad ntfy token")
        vals["NTFY_TOKEN"] = token
    if not vals.get("NTFY_URL"):
        raise ValueError("ntfy url required")
    os.makedirs(os.path.dirname(NOTIFY_ENV), mode=0o700, exist_ok=True)
    fd = os.open(NOTIFY_ENV, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        for k in ("NTFY_URL", "NTFY_TOKEN"):
            if vals.get(k):
                f.write(f"{k}={vals[k]}\n")


def notify_events():
    """Enabled event classes: the ⚙️ override file wins, else grave.conf's
    NOTIFY_EVENTS, else all classes (grave defaults the same way)."""
    try:
        with open(NOTIFY_EVENTS_PATH) as f:
            return [w for w in f.read().split() if w in NOTIFY_CLASSES]
    except OSError:
        pass
    try:
        with open(GRAVE_CONF) as f:
            for line in f:
                m = re.match(r'NOTIFY_EVENTS="([^"]*)"', line.strip())
                if m:
                    return [w for w in m.group(1).split() if w in NOTIFY_CLASSES]
    except OSError:
        pass
    return list(NOTIFY_CLASSES)


def save_notify_events(words):
    if not isinstance(words, list):
        raise ValueError("bad events")
    words = [w for w in words if w in NOTIFY_CLASSES]
    tmp = NOTIFY_EVENTS_PATH + ".tmp"
    with open(tmp, "w") as f:
        f.write(" ".join(words) + "\n")
    os.replace(tmp, NOTIFY_EVENTS_PATH)


def notify_state():
    """Settings-panel view of the notification stack (owner-only in state())."""
    crypto = _webpush_crypto() is not None
    subs = _load_push_subs()
    return {
        "ntfy": ntfy_configured(),
        "events": notify_events(),
        "classes": NOTIFY_CLASSES,
        "push": {
            "supported": crypto,
            "reason": None if crypto else "python3-cryptography not installed on the box",
            "devices": [{"id": _sub_id(s["endpoint"]), "label": s["label"],
                         "added": s.get("added", "")} for s in subs],
        },
    }


HOME = os.path.expanduser("~")
# $/MTok (input, output) by model-id substring, first match wins. Cache read
# bills 0.1x input; cache write 1.25x (5m TTL) / 2x (1h TTL).
CLAUDE_PRICES = [
    ("fable", (10, 50)), ("mythos", (10, 50)), ("opus-4-1", (15, 75)),
    ("opus", (5, 25)), ("sonnet", (3, 15)), ("haiku", (1, 5)),
]


def claude_price(model):
    """$/MTok (input, output). A model missing from the table bills at the most
    expensive known price, so an estimate for it errs high, never low."""
    return next((v for k, v in CLAUDE_PRICES if k in (model or "")), max(v for _, v in CLAUDE_PRICES))


def _claude_cost(model, u):
    p = claude_price(model)
    cc = u.get("cache_creation") or {}
    w5, w1 = cc.get("ephemeral_5m_input_tokens"), cc.get("ephemeral_1h_input_tokens")
    if w5 is None and w1 is None:
        w5, w1 = u.get("cache_creation_input_tokens", 0), 0
    return (u.get("input_tokens", 0) * p[0]
            + u.get("output_tokens", 0) * p[1]
            + u.get("cache_read_input_tokens", 0) * p[0] * 0.1
            + (w5 or 0) * p[0] * 1.25 + (w1 or 0) * p[0] * 2) / 1e6


def _codex_cost(model, u):
    """Codex models are absent from the price table, so they bill at its most
    expensive row; cached input counts as a cache read."""
    p = claude_price(model)
    cached_in = u.get("cached_input_tokens", 0)
    return (max(0, u.get("input_tokens", 0) - cached_in) * p[0] + cached_in * p[0] * 0.1
            + u.get("output_tokens", 0) * p[1]) / 1e6


def claude_transcript(path, seen):
    """Priced assistant messages in one Claude Code transcript as (timestamp,
    model, usage, cwd), deduplicated across retries by message and request id."""
    import datetime
    with open(path, errors="replace") as fh:
        for line in fh:
            if '"usage"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("type") != "assistant":
                continue
            m = d.get("message") or {}
            u = m.get("usage") or {}
            if not (u.get("output_tokens") or u.get("input_tokens")):
                continue
            key = (m.get("id"), d.get("requestId"))
            if key in seen:
                continue
            seen.add(key)
            try:
                ts = datetime.datetime.fromisoformat(
                    d.get("timestamp", "").replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            yield ts, m.get("model"), u, d.get("cwd")


def codex_quota(limits):
    """The account-wide ChatGPT-plan quota in one Codex `rate_limits` event, or
    None. A rollout carries entries for several limits; only `limit_id`
    "codex" with a non-null `primary` describes the plan (a trailing "premium"
    or credits entry has no windows and must not replace it). Windows are
    labelled by their `window_minutes` (a weekly-only plan reports the week as
    `primary`, so the primary/secondary slots say nothing about the window).
    Rollouts older than `limit_id` carry only the codex limit."""
    if not isinstance(limits, dict) or limits.get("limit_id", "codex") != "codex" or not isinstance(limits.get("primary"), dict):
        return None
    windows = []
    for name in ("primary", "secondary"):
        w = limits.get(name)
        if not isinstance(w, dict):
            continue
        minutes, pct, resets = w.get("window_minutes"), w.get("used_percent"), w.get("resets_at")
        if type(minutes) is int and minutes > 0 and type(pct) in (int, float) and type(resets) is int and resets > 0:
            windows.append({"window_minutes": minutes, "used_percent": pct, "resets_at": resets})
    if not windows:
        return None
    windows.sort(key=lambda w: w["window_minutes"])
    plan = limits.get("plan_type")
    return {"provider": "codex", "account_wide": True, "windows": windows,
            "plan": plan if isinstance(plan, str) else None}


def codex_rollout(path):
    """One Codex rollout as (cwd, model, cumulative usage, latest plan quota).
    Totals are cumulative per session file, so the last token_count wins; the
    quota is the newest `rate_limits` event that codex_quota() accepts."""
    cwd = model = last_u = last_rl = None
    with open(path, errors="replace") as fh:
        for line in fh:
            if '"token_count"' not in line and '"session_meta"' not in line and '"turn_context"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            p = d.get("payload") or {}
            if d.get("type") == "session_meta":
                cwd = p.get("cwd") or cwd
            elif d.get("type") == "turn_context":
                cwd, model = p.get("cwd") or cwd, p.get("model") or model
            elif p.get("type") == "token_count":
                info = p.get("info") or {}
                if info.get("total_token_usage"):
                    last_u = info["total_token_usage"]
                last_rl = codex_quota(p.get("rate_limits")) or last_rl
    return cwd, model, last_u, last_rl


def collect_agent_usage():
    """Local-first usage stats: Claude Code transcripts (~/.claude/projects,
    per-message usage with dedupe) and Codex rollouts (~/.codex/sessions,
    cumulative totals per session + the latest rate-limit windows)."""
    def fetch():
        now = time.time()
        cutoffs = {"today": now - 86400, "week": now - 7 * 86400}
        claude = {k: {"in": 0, "out": 0, "cache": 0, "cost": 0.0, "msgs": 0}
                  for k in cutoffs}
        seen = set()
        for f in glob.glob(f"{HOME}/.claude/projects/*/*.jsonl"):
            try:
                if os.path.getmtime(f) < cutoffs["week"]:
                    continue
                for ts, model, u, _cwd in claude_transcript(f, seen):
                    cost = _claude_cost(model, u)
                    for k, cut in cutoffs.items():
                        if ts >= cut:
                            b = claude[k]
                            b["in"] += u.get("input_tokens", 0)
                            b["out"] += u.get("output_tokens", 0)
                            b["cache"] += u.get("cache_read_input_tokens", 0)
                            b["cost"] += cost
                            b["msgs"] += 1
            except OSError:
                continue
        codex = {k: {"in": 0, "cached": 0, "out": 0, "sessions": 0} for k in cutoffs}
        limits, newest = None, 0
        for f in glob.glob(f"{HOME}/.codex/sessions/*/*/*/rollout-*.jsonl"):
            try:
                mt = os.path.getmtime(f)
                if mt < cutoffs["week"]:
                    continue
                _cwd, _model, last_u, last_rl = codex_rollout(f)
                if last_u:  # cumulative per session file — count the final total
                    for k, cut in cutoffs.items():
                        if mt >= cut:
                            b = codex[k]
                            b["in"] += last_u.get("input_tokens", 0)
                            b["cached"] += last_u.get("cached_input_tokens", 0)
                            b["out"] += last_u.get("output_tokens", 0)
                            b["sessions"] += 1
                if last_rl and mt > newest:
                    newest, limits = mt, last_rl
            except OSError:
                continue
        slim = None
        if limits:  # windows labelled by length, never by the primary/secondary slot they came from
            slim = {"plan": limits["plan"], "windows": [{"pct": w["used_percent"], "mins": w["window_minutes"],
                                                        "resets_at": w["resets_at"]} for w in limits["windows"]]}
        return {"claude": claude, "codex": codex, "codex_limits": slim}
    return cached("agent-usage", 300, fetch)


def _modified_since(path, since):
    try:
        return os.path.getmtime(path) >= since
    except OSError:
        return False


def _claude_files(cwd, since, claude_dir=None):
    """Claude Code files a transcript under a directory named after its cwd."""
    project, claude_dir = re.sub(r"[^A-Za-z0-9]", "-", cwd), claude_dir or f"{HOME}/.claude"
    return glob.glob(f"{claude_dir}/projects/{project}/*.jsonl") \
        or [f for f in glob.glob(f"{claude_dir}/projects/*/*.jsonl") if _modified_since(f, since)]


def transcript_cost(cwd, since=0, claude_dir=None, codex_dir=None):
    """Estimated spend of the agent sessions that worked in one directory (a
    scheduled run's worktree), from the same transcripts as the Usage panel.
    None when no transcript ran there; otherwise always marked estimated.
    When the run's own Codex rollout carries a plan quota (codex_quota), the
    newest one is returned under `quota`: an account-wide snapshot at the
    time of the run, not this run's share of it. A digger with its own login
    passes its CLAUDE_CONFIG_DIR / CODEX_HOME instead of the owner's."""
    targets = {cwd, os.path.realpath(cwd)}
    usd, models, seen = 0.0, {}, set()
    for f in _claude_files(cwd, since, claude_dir):
        try:
            for _ts, model, u, where in claude_transcript(f, seen):
                if where in targets:
                    cost = _claude_cost(model, u)
                    usd += cost
                    models[model] = models.get(model, 0.0) + cost
        except OSError:
            continue
    quota, newest = None, 0
    for f in glob.glob(f"{codex_dir or HOME + '/.codex'}/sessions/*/*/*/rollout-*.jsonl"):
        if not _modified_since(f, since):
            continue
        try:
            where, model, last_u, last_rl = codex_rollout(f)
            mt = os.path.getmtime(f)
        except OSError:
            continue
        if where in targets and last_u:
            cost = _codex_cost(model, last_u)
            usd += cost
            models[model] = models.get(model, 0.0) + cost
            if last_rl and mt >= newest:
                quota, newest = last_rl, mt
    if not models:
        return None
    value = {"usd": round(usd, 4), "estimated": True, "model": max(models, key=models.get)}
    if quota:
        value["quota"] = quota
    return value


def claude_rate_limit(cwd, since=0):
    """When the Claude Code session that worked in `cwd` ended on a usage-limit
    429, the reset time it recorded: {"resets_at": epoch seconds, "window":
    rateLimitType or None}. Claude Code writes the refused request as an
    assistant message with isApiErrorMessage, error "rate_limit" and the
    `quotaLimits` it read from the response headers (resetsAt). A later
    priced assistant message in the same worktree means the session carried
    on, so nothing is returned. The usage endpoint and the credential file are
    never read: the transcript is the only source."""
    targets = {cwd, os.path.realpath(cwd)}
    latest, latest_ts = None, ""
    for f in _claude_files(cwd, since):
        try:
            with open(f) as fh:
                lines = fh.readlines()
        except OSError:
            continue
        ended = None
        for line in lines:
            if '"assistant"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("type") != "assistant" or d.get("cwd") not in targets:
                continue
            if d.get("isApiErrorMessage"):
                if d.get("error") != "rate_limit" and d.get("apiErrorStatus") != 429:
                    continue
                limits = d.get("quotaLimits") if isinstance(d.get("quotaLimits"), dict) else {}
                resets = limits.get("resetsAt", d.get("resetsAt"))
                if type(resets) is int and resets > 0:
                    window = limits.get("rateLimitType")
                    ended = ({"resets_at": resets, "window": window if isinstance(window, str) else None}, d.get("timestamp") or "")
                else:
                    ended = None
            elif ((d.get("message") or {}).get("usage") or {}).get("output_tokens"):
                ended = None
        if ended and ended[1] >= latest_ts:
            latest, latest_ts = ended
    return latest


def collect_backups():
    base = f"{GRAVE_ROOT}/backups"
    try:
        entries = sorted(d for d in os.listdir(base) if os.path.isdir(f"{base}/{d}"))
    except OSError:
        entries = []
    return {"count": len(entries), "latest": entries[-1] if entries else None}


def _rel(ts):
    d = max(0, int(time.time() - ts))
    if d < 90:
        return f"{d}s ago"
    if d < 5400:
        return f"{d // 60}m ago"
    if d < 172800:
        return f"{d // 3600}h ago"
    return f"{d // 86400}d ago"


def collect_inbox(limit=50):
    """Durable copy of delivered pages (#119), written by `grave notify` to
    logs/notifications.jsonl — pushes are ephemeral on every channel, this is
    where a dismissed or truncated one can still be read. Owner-only: bodies
    carry private detail (session names, doctor output)."""
    items = []
    try:
        with open(f"{GRAVE_ROOT}/logs/notifications.jsonl") as f:
            lines = f.readlines()[-limit:]
    except OSError:
        return items
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        items.append({"when": _rel(int(d.get("ts", 0))), "event": d.get("event", ""),
                      "title": d.get("title", ""), "body": d.get("body", ""),
                      "link": d.get("link") or "/grave/",
                      "delivered": bool(d.get("delivered"))})
    items.reverse()
    return items


def collect_agent_history(limit=20):
    """Past agent sessions (#110): the pipe-pane logs under agents/<name>/
    survive tmux death. agents/t3code is T3 server state, not a session dir;
    the name allowlist also keeps hostile dir names out of the UI and the
    /api/agent-log path join."""
    out = []
    base = f"{GRAVE_ROOT}/agents"
    try:
        names = os.listdir(base)
    except OSError:
        return out
    for name in names:
        d = os.path.join(base, name)
        if name == "t3code" or not re.fullmatch(r"[A-Za-z0-9_-]+", name) \
           or not os.path.isdir(d):
            continue
        logs = sorted(g for g in os.listdir(d)
                      if re.fullmatch(r"session-\d{8}\.log", g))
        if not logs:
            continue
        try:
            last = int(os.path.getmtime(os.path.join(d, logs[-1])))
            size = sum(os.path.getsize(os.path.join(d, g)) for g in logs)
        except OSError:
            continue
        out.append({"name": name, "last": last, "last_when": _rel(last),
                    "logs": logs[::-1], "size_kb": size // 1024})
    out.sort(key=lambda x: -x["last"])
    return out[:limit]


def boot_mode():
    rc, _, _ = sh(["systemctl", "is-enabled", "--quiet", "t3code"])
    return "developer" if rc == 0 else "gaming"


def gamewatch_state():
    """Game-mode auto-throttle: installed? on? watcher running? (Steam Machine)."""
    installed = sh(["systemctl", "cat", "gravedecay-gamewatch.service"])[0] == 0
    on = os.path.exists(os.path.join(GRAVE_ROOT, "config", "gamewatch.on"))
    running = sh(["systemctl", "is-active", "--quiet", "gravedecay-gamewatch"])[0] == 0
    return {"installed": installed, "on": on, "running": running}


def keepalive_state():
    """"Always alive" tailnet keepalive: installed? on? loop running?"""
    installed = sh(["systemctl", "cat", "gravedecay-keepalive.service"])[0] == 0
    on = os.path.exists(os.path.join(GRAVE_ROOT, "config", "keepalive.on"))
    running = sh(["systemctl", "is-active", "--quiet", "gravedecay-keepalive"])[0] == 0
    return {"installed": installed, "on": on, "running": running}


def t3_connect_state():
    """T3 Connect: the declared mode (config/t3-connect.mode, the operator's
    intent — read fresh) plus the T3 CLI's persisted link state for the
    appliance instance (a ~1 s node spawn, so cached). Doctor enforces the
    match; this only paints it in settings."""
    mode = "off"
    try:
        with open(os.path.join(GRAVE_ROOT, "config", "t3-connect.mode")) as f:
            m = f.read().strip()
        if m in ("publish", "full"):
            mode = m
    except OSError:
        pass

    def fetch():
        rc, out, _ = sh([T3, "connect", "status", "--json",
                         "--base-dir", T3_BASE_DIR], timeout=20)
        if rc != 0:
            return None
        try:
            return json.loads(out)
        except ValueError:
            return None
    st = cached("t3connect", 20, fetch)
    return {"mode": mode, "ok": st is not None,
            "desired": bool(st and st.get("desired")),
            "linked": bool(st and st.get("linked")),
            "publish": bool(st and st.get("publishAgentActivity"))}


def _t3_phase(thread):
    """T3's published attention → failure → running → completion precedence."""
    # Protocol 2 separates a pending human request from a run that is
    # waiting on other work. Only the former needs an attention badge.
    pending = (thread.get("pendingRuntimeRequest") or {}).get("kind")
    if pending == "user_input":
        return "waiting_input"
    if pending and pending != "auth_refresh":
        return "waiting_approval"
    tasks = thread.get("pendingBackgroundTasks") or []
    if any(task.get("needsUserAction") for task in tasks):
        return "waiting_input"
    status = thread.get("activityRunStatus") or thread.get("status")
    if status in ("preparing", "starting"):
        return "starting"
    if status in ("running", "waiting"):
        return "working"
    if status == "completed" and any(task.get("kind") in ("subagent", "background_task")
                                     for task in tasks):
        return "working"
    if status in ("completed", "failed"):
        if thread.get("settledAt") or (status == "completed" and thread.get("latestRunStopRequested")):
            return None
        return status

    # Legacy shells expose session and latestTurn instead.
    turn = thread.get("latestTurn") or {}
    session = thread.get("session") or {}
    if thread.get("hasPendingApprovals"):
        return "waiting_approval"
    if thread.get("hasPendingUserInput"):
        return "waiting_input"
    if session.get("status") == "error" or turn.get("state") == "error":
        return "failed"
    if session.get("status") == "starting":
        return "starting"
    if session.get("status") == "running" or turn.get("state") == "running" or \
       thread.get("backgroundLiveness") in ("working", "monitoring"):
        return "working"
    if turn.get("state") == "completed" or \
       (turn.get("state") == "interrupted" and turn.get("completedAt")) or \
       session.get("status") in ("ready", "idle"):
        return "completed"
    return None


def normalize_t3_activity(snapshot):
    """Project the shell-only T3 response; unknown/additive fields stay inert."""
    if not isinstance(snapshot, dict):
        return []
    projects = {p.get("id"): p.get("title", "project") for p in snapshot.get("projects", [])
                if isinstance(p, dict)}
    host = urllib.parse.urlparse(T3_ACTIVITY_URL).hostname
    origin = "" if host in ("127.0.0.1", "localhost") else T3_ACTIVITY_URL
    prefix = origin + "/threads/" + urllib.parse.quote(T3_ACTIVITY_ENVIRONMENT_ID, safe="") + "/"
    rows = []
    for thread in snapshot.get("threads", []):
        if not isinstance(thread, dict) or thread.get("archivedAt") or thread.get("deletedAt"):
            continue
        phase = _t3_phase(thread)
        tid = thread.get("id")
        if not phase or not isinstance(tid, str) or not tid or len(tid) > 256 or tid in (".", ".."):
            continue
        session = thread.get("session") or {}
        model = thread.get("modelSelection") or {}
        liveness = thread.get("backgroundLiveness")
        progress = thread.get("planProgress")
        progress = progress if isinstance(progress, dict) else {}
        completed, total = progress.get("completedSteps"), progress.get("totalSteps")
        updated = thread.get("updatedAt")
        rows.append({
            "environment": T3_ACTIVITY_ENVIRONMENT[:160],
            "project": str(projects.get(thread.get("projectId"), "project"))[:160],
            "title": str(thread.get("title", "thread"))[:160],
            "provider": str(session.get("providerName") or thread.get("providerInstanceId") or
                            model.get("instanceId") or model.get("provider", ""))[:80],
            "model": str(model.get("model", ""))[:120],
            "phase": phase,
            "liveness": liveness if liveness in ("working", "monitoring") else None,
            "plan": {"step": str(progress["step"])[:240],
                     "completed": completed if type(completed) is int else None,
                     "total": total if type(total) is int else None}
                    if progress.get("step") else None,
            "updated_at": updated[:64] if isinstance(updated, str) else None,
            "link": prefix + urllib.parse.quote(tid, safe=""),
        })
    # The standalone widget accepts 50 records and a 128 KiB response.
    # T3 can send the currently running thread last, after years of history.
    rows.sort(key=lambda row: row["updated_at"] or "", reverse=True)
    rows.sort(key=lambda row: row["phase"] in ("failed", "completed"))
    result = []
    remaining = 127 * 1024  # reserve room for the envelope and counts
    for row in rows[:50]:
        remaining -= len(json.dumps(row)) + 2
        if remaining < 0:
            break
        result.append(row)
    return result


def _t3_activity_result(status, threads=None, updated_at=None):
    """Stable, bounded owner-client projection; never includes transcripts."""
    threads = threads or []
    counts = {"working": 0, "attention": 0, "failed": 0, "completed": 0}
    for thread in threads:
        phase = thread.get("phase")
        if phase in ("working", "starting"):
            counts["working"] += 1
        elif phase in ("waiting_approval", "waiting_input"):
            counts["attention"] += 1
        elif phase in ("failed", "completed"):
            counts[phase] += 1
    counts["active"] = counts["working"] + counts["attention"]
    result = {"product": "gravedecay", "api_version": 1, "status": status,
              "counts": counts, "threads": threads}
    if updated_at:
        result["updated_at"] = updated_at
    return result


class _NoActivityRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        # Never forward a bearer to another origin.
        return None


_T3_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoActivityRedirect)


def _activity_snapshot(token, *, allow_expired=False):
    request = urllib.request.Request(T3_ACTIVITY_URL + "/api/orchestration/shell",
                                     headers={"Authorization": "Bearer " + token,
                                              "X-T3-Orchestration-Protocol": "2",
                                              "Accept": "application/json"})
    try:
        with _T3_OPENER.open(request, timeout=T3_ACTIVITY_TIMEOUT) as response:
            limit = 8 * 1024 * 1024
            raw = response.read(limit + 1)
    except urllib.error.HTTPError as error:
        with error:
            if allow_expired and error.code == 401:
                reason = json.loads(error.read(4096))
                if isinstance(reason, dict) and reason.get("credentialFailureReason") == "session_expired":
                    return None
        raise
    if len(raw) > limit:
        raise ValueError("oversized T3 shell")
    snapshot = json.loads(raw)
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("projects"), list) \
       or not isinstance(snapshot.get("threads"), list):
        raise ValueError("invalid T3 shell")
    return snapshot


def _renew_activity():
    global T3_ACTIVITY_TOKEN, _activity_renewal_status
    while True:
        try:
            from activity_renewal import renew
            token = renew(GRAVE_ROOT, T3, T3_ACTIVITY_TOKEN, _activity_snapshot)
            if token != T3_ACTIVITY_TOKEN:
                T3_ACTIVITY_TOKEN = token
                _ttl_cache.pop("t3-activity", None)
            _activity_renewal_status = "ok"
        except Exception as error:
            # Never log CLI output, the contents of the file, or request headers.
            print("T3 activity renewal failed:", type(error).__name__, file=sys.stderr)
            _activity_renewal_status = "failed"
        time.sleep(3600 if _activity_renewal_status == "failed" else 6 * 3600)


def _start_activity_renewal():
    global _activity_renewal_status
    if not T3_ACTIVITY_AUTO_RENEW:
        return
    if (PLATFORM != "linux" or BACKEND_TOKEN or REQUIRE_BACKEND_TOKEN
            or T3_BASE_DIR != f"{GRAVE_ROOT}/agents/t3code"
            or T3_ACTIVITY_URL != "http://127.0.0.1:4711" or not _t3_activity_configured()):
        _activity_renewal_status = "unsupported"
        return
    _activity_renewal_status = "starting"
    threading.Thread(target=_renew_activity, name="t3-activity-renewal", daemon=True).start()


def t3_activity():
    """Fetch the owner-client T3 shell model, never a transcript/detail API."""
    if not _t3_activity_configured():
        return _t3_activity_result("disabled")
    def fetch():
        try:
            snapshot = _activity_snapshot(T3_ACTIVITY_TOKEN)
        except urllib.error.HTTPError as error:
            error.close()
            return _t3_activity_result("unauthorized" if error.code in (401, 403) else "unreachable")
        except (OSError, ValueError, RecursionError):
            return _t3_activity_result("unreachable")
        updated = snapshot.get("updatedAt")
        # A v2 snapshot is current as of the read. Its individual thread
        # timestamps measure activity, not the age of the snapshot.
        if updated is None and snapshot.get("schemaVersion") == 2:
            updated = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if not isinstance(updated, str) or len(updated) > 64:
            return _t3_activity_result("unreachable")
        try:
            updated_at = calendar.timegm(time.strptime(updated[:19], "%Y-%m-%dT%H:%M:%S"))
        except (TypeError, ValueError):
            return _t3_activity_result("unreachable")
        stale = time.time() - updated_at > T3_ACTIVITY_STALE
        try:
            threads = normalize_t3_activity(snapshot)
        except (AttributeError, TypeError, ValueError):
            return _t3_activity_result("unreachable")
        return _t3_activity_result("stale" if stale else "ok", threads, updated)
    return cached("t3-activity", 3, fetch)


def private_json(path):
    """An owner-private (0600, regular, not a symlink) JSON object of at most 64 KiB."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 65536:
            raise ValueError("invalid job report file")
        value = json.load(stream)
        if not isinstance(value, dict):
            raise ValueError("invalid job report object")
        return value


DIFF_LIMIT = 256 * 1024


def run_diff(session):
    """The committed work of one scheduled run (base..HEAD of its worktree) as
    text, capped at DIFF_LIMIT. The worktree and base come from the run's own
    private meta.json, never from the request. Git runs in the worktree as the
    owner, like the runner's own base reads: no external diff or textconv
    drivers, no replace refs."""
    directory = os.path.join(GRAVE_ROOT, "agents", session)
    if os.path.islink(directory):
        raise ValueError("no such run")
    meta = private_json(os.path.join(directory, "meta.json"))
    worktree, base = meta.get("dir"), meta.get("base")
    if (not meta.get("scheduled_job") or not isinstance(worktree, str) or not isinstance(base, str)
            or not re.fullmatch(r"[0-9a-f]{40}", base) or os.path.islink(worktree)
            or os.path.dirname(os.path.dirname(worktree)) != os.path.join(GRAVE_ROOT, "worktrees")):
        raise ValueError("not a scheduled run")
    command = ["git", "-C", worktree, "-c", "core.pager=cat", "diff", "--no-color", "--no-ext-diff", "--no-textconv", base, "HEAD"]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                          env=dict(os.environ, GIT_NO_REPLACE_OBJECTS="1")) as proc:
        data = proc.stdout.read(DIFF_LIMIT + 1)
        if len(data) > DIFF_LIMIT:
            proc.kill()
        elif proc.wait(timeout=30):
            raise ValueError("diff unavailable")
    text = data[:DIFF_LIMIT].decode("utf-8", "replace")
    if len(data) > DIFF_LIMIT:
        text += "\n[diff truncated at 256 KiB; open the worktree for the rest]\n"
    return text or "(no committed changes since the base commit)\n"


def collect_scheduled_runs():
    """Owner-only metadata and output; saved prompt files stay in the secret store."""
    if not dispatch_supported():
        return {"available": False, "jobs": [], "runs": []}
    def fetch():
        result = {"available": os.path.isfile(os.path.join(GRAVE_ROOT, "scripts", "agent-jobs.py")),
                  "jobs": [], "runs": []}
        root = os.path.join(GRAVE_ROOT, "config", "secrets", "agent-jobs")
        paths = []
        try:
            for name in os.listdir(root):
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,20}", name):
                    continue
                directory = os.path.join(root, name)
                if os.path.islink(directory):
                    continue
                job = private_json(os.path.join(directory, "job.json"))
                result["jobs"].append({key: job.get(key) for key in
                    ("name", "repo", "agent", "schedule", "enabled", "next_due")})
                runs_dir = os.path.join(directory, "runs")
                if not os.path.islink(runs_dir):
                    paths.extend(glob.glob(os.path.join(runs_dir, "*.json")))
            for path in sorted(paths, key=os.path.basename, reverse=True)[:20]:
                if os.lstat(path).st_size > 48 * 1024:  # doctor's run record limit; skip, never fail the report
                    result["error"] = "Run record " + os.path.basename(path) + " is oversized; run grave doctor."
                    continue
                run = private_json(path)
                row = {key: run.get(key) for key in ("name", "repo", "agent", "status", "reason",
                    "started", "finished", "exit_code", "session", "log", "result")}
                row["tail"] = ""
                session, log = row.get("session"), row.get("log")
                if isinstance(session, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,50}", session) and isinstance(log, str) and re.fullmatch(r"session-[0-9]{8}\.log", log):
                    directory = os.path.join(GRAVE_ROOT, "agents", session)
                    if not os.path.islink(directory):
                        try:
                            fd = os.open(os.path.join(directory, log), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                            with os.fdopen(fd, "rb") as stream:
                                info = os.fstat(stream.fileno())
                                if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077:
                                    stream.seek(max(0, info.st_size - 4000))
                                    row["tail"] = ANSI.sub("", stream.read(4000).decode("utf-8", "replace"))
                        except OSError:
                            pass
                else:
                    row["session"] = row["log"] = None
                result["runs"].append(row)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            result["error"] = "A job record needs repair; run grave doctor."
        return result
    return cached("scheduled-runs", 3, fetch)


PUBLIC_STATE_KEYS = frozenset({"access", "host", "platform", "mode", "now", "viewer", "resources"})
PUBLIC_RESOURCE_KEYS = frozenset({"uptime_s", "cpu_pct", "memory_pct", "disk_pct", "cpu_temp_c", "gpu_temp_c"})


def public_state(headers):
    """Explicit public telemetry; never collect owner configuration/inventory."""
    system = {} if PORTABLE else collect_system()
    disks = system.get("disks") or []
    temps = system.get("temps") or {}
    resources = {
        "uptime_s": system.get("uptime_s"),
        "cpu_pct": (system.get("cpu") or {}).get("pct"),
        "memory_pct": (system.get("mem") or {}).get("pct"),
        "disk_pct": disks[0].get("pct") if disks else None,
        "cpu_temp_c": temps.get("cpu"), "gpu_temp_c": temps.get("gpu"),
    }
    # Collector additions, names, paths, error strings and non-finite values
    # cannot become public by accident, even inside an otherwise public field.
    resources = {key: value if type(value) in (int, float) and math.isfinite(value) else None
                 for key, value in resources.items()}
    mode = "developer"
    if not (MACOS or PORTABLE):
        mode = "developer" if unit_state("t3code").get("active") == "active" else "gaming"
    return {"access": "read-only", "host": HOST,
            "platform": "container" if PORTABLE else "macos" if MACOS else "linux",
            "mode": mode, "now": time.strftime("%H:%M:%S"),
            "viewer": headers.get("Tailscale-User-Login") or "local",
            "resources": resources}


def validate_public_state(result):
    """Doctor checks the live response against the same closed contract."""
    assert set(result) == PUBLIC_STATE_KEYS, "public state contains unexpected fields"
    assert result["access"] == "read-only", "public state is not restricted"
    assert set(result["resources"]) == PUBLIC_RESOURCE_KEYS, "public resources contain unexpected fields"
    assert all(value is None or (type(value) in (int, float) and math.isfinite(value))
               for value in result["resources"].values()), "public resources contain private/non-numeric detail"


def state(headers):
    if not owner_request(headers):
        return public_state(headers)
    result = _state(headers)
    result.update(OS_IDENTITY)
    result["dispatch"] = dispatch_capabilities()
    result["scheduled"] = collect_scheduled_runs()
    for row in result.get("tmux", []) + result.get("agent_history", []):
        row.update(agent_worktree_metadata(row["name"]))
    return result


def _state(headers):
    if MACOS:
        # No T3, terminal, Docker management, privileged controls, or Linux
        # data on Mac.
        # Unlike machine vitals, project names, commit subjects and integration
        # data are owner-private. A Serve viewer must
        # exactly match the installer-configured local Tailscale login.
        viewer = headers.get("Tailscale-User-Login")
        settings = load_settings()
        inventory = collect_macos_repo_inventory()
        work = collect_macos_work(inventory)
        private = {"github": work["github"], "linear": collect_linear(), "ci": work["ci"],
                   "repos": inventory["repos"],
                   "repo_scan": {"root": inventory["root"], "error": inventory.get("error"),
                                 "warning": inventory.get("warning"),
                                 "truncated": inventory.get("truncated", False)}}
        return {"host": HOST, "now": time.strftime("%H:%M:%S"),
                "viewer": viewer or "local", "platform": "macos",
                "macos_agents": MACOS_AGENTS, "macos_native": MACOS_NATIVE,
                "mode": "developer", "boot_mode": None, "gamewatch": None,
                "keepalive": None, "apps": list(APPS), "settings": settings,
                "github": private["github"], "linear": private["linear"], "ci": private["ci"],
                "usage": None, "notify": None, "services": collect_services(),
                "docker": collect_docker(),
                # Session names are owner-private like the rest of the work
                # plane; killing them is POST-gated separately.
                "tmux": collect_tmux() if MACOS_AGENTS else [],
                "torpor": 0, "repos": private["repos"], "repo_scan": private["repo_scan"], "journal": [], "system": collect_system(),
                "backups": {"count": 0, "latest": None}, "inbox": [], "agent_history": []}
    if PORTABLE:
        # Deliberately work-plane only: do not read systemd, the host Docker
        # daemon, journald, cgroups, or host hardware from a container.
        viewer = headers.get("Tailscale-User-Login")
        gh = collect_github()
        private = {"github": gh, "linear": collect_linear(), "ci": collect_ci(),
                   "usage": collect_agent_usage(), "repos": collect_repos(),
                   "inbox": collect_inbox(), "agent_history": collect_agent_history()}
        return {"host": HOST, "now": time.strftime("%H:%M:%S"),
                "viewer": viewer or "local", "platform": "container", "mode": "developer",
                "boot_mode": None, "gamewatch": None, "keepalive": None,
                "apps": list(APPS), "settings": load_settings(), "notify": None,
                "github": private["github"], "linear": private["linear"], "ci": private["ci"],
                "usage": private["usage"], "services": [],
                "docker": {"error": "not managed by portable workspace", "containers": []},
                "tmux": collect_tmux(), "torpor": 0, "repos": private["repos"], "journal": [],
                "system": {"uptime_s": 0, "temps": {"cpu": None, "gpu": None,
                           "gpu_mhz": None, "gpu_state": None, "fans": []},
                           "cpu": {"pct": None, "cores": []}, "load": [0, 0, 0], "ncpu": 0,
                           "mem": {"pct": 0, "used_kb": 0, "total_kb": 0}, "disks": []},
                "backups": {"count": 0, "latest": None}, "inbox": private["inbox"],
                "agent_history": private["agent_history"]}
    t3 = unit_state("t3code")
    mode = "developer" if t3["active"] == "active" else "gaming"
    tmux = collect_tmux()
    try:  # sessions parked in the kernel freezer (grave gaming, pause tier)
        with open("/sys/fs/cgroup/grave-torpor/cgroup.freeze") as f:
            frozen = f.read().strip() == "1"
    except OSError:
        frozen = False
    viewer = headers.get("Tailscale-User-Login")
    if mode == "gaming":
        # Minimal footprint while gaming: no remote API calls, no git walks —
        # just vitals. The client also slows its poll to 30 s.
        return {
            "host": HOST, "now": time.strftime("%H:%M:%S"),
            "viewer": headers.get("Tailscale-User-Login", "local"),
            "mode": mode, "apps": list(APPS), "settings": load_settings(),
            "boot_mode": boot_mode(), "gamewatch": gamewatch_state(),
            "keepalive": keepalive_state(), "notify": notify_state(),
            "tmux": tmux, "torpor": len(tmux) if frozen else 0,
            "system": collect_system(),
            "github": {"login": None, "prs": [], "error": "paused in game mode"},
            "linear": {"configured": False, "issues": [], "error": None},
            "ci": {"rows": []}, "usage": None, "services": [], "repos": [],
            "docker": {"error": "docker stopped (gaming)", "containers": []},
            "journal": [], "backups": {"count": 0, "latest": None},
            "inbox": collect_inbox(), "agent_history": collect_agent_history(),
        }
    gh = collect_github()
    apps = list(APPS)
    if gh["login"]:
        apps.append({"name": "🐙 GitHub",
                     "url": f"https://github.com/{gh['login']}?tab=repositories"})
    return {
        "host": HOST,
        "now": time.strftime("%H:%M:%S"),
        "viewer": headers.get("Tailscale-User-Login", "local"),
        "mode": mode,
        "boot_mode": boot_mode(),
        "gamewatch": gamewatch_state(),
        "keepalive": keepalive_state(),
        "apps": apps,
        "github": gh,
        "ci": collect_ci(),
        "linear": collect_linear(),
        "usage": collect_agent_usage(),
        "settings": load_settings(),
        "notify": notify_state(),
        "t3_connect": t3_connect_state(),
        "services": collect_services(),
        "docker": collect_docker(),
        "tmux": tmux,
        "torpor": 0,
        "repos": collect_repos(),
        "journal": collect_journal(),
        "system": collect_system(),
        "backups": collect_backups(),
        "inbox": collect_inbox(),
        "agent_history": collect_agent_history(),
    }


# Independent resources never call _state(): vitals must not trigger GitHub,
# Linear, token usage scans or a complete dashboard collection.
_RESOURCE_LOCKS = {name: threading.Lock() for name in api_contract.RESOURCE_NAMES}
_RESOURCE_CACHE = {}
_RESOURCE_TTLS = {"system": 5, "services": 5, "containers": 5, "sessions": 2, "repositories": 15}


def preference_snapshot():
    # Legacy load_settings deliberately tolerates damaged files for recovery.
    # The revisioned resource must instead refuse to overwrite corrupt state.
    try:
        with open(SETTINGS_PATH) as stream:
            if not isinstance(json.load(stream), dict):
                raise ValueError("Invalid settings file")
    except FileNotFoundError:
        pass
    return api_contract.preferences(load_settings(), DEFAULT_SETTINGS)


def resource_envelope(name, data, status="ready", error=None, truncated=False):
    return {"api_version": 1, "kind": name,
            "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "status": status, "data": data, "error": error, "truncated": truncated}


def resource_preferences():
    with SETTINGS_LOCK:
        return resource_envelope("preferences", preference_snapshot())


def patch_preferences(payload):
    if (not isinstance(payload, dict) or set(payload) != {"revision", "changes"}
            or not isinstance(payload["revision"], str) or not re.fullmatch(r"[0-9a-f]{64}", payload["revision"])):
        raise ValueError("Supply a preference revision and changes object")
    changes = api_contract.validate_preferences(payload["changes"])
    with SETTINGS_LOCK:
        try:
            current = preference_snapshot()
        except (ValueError, TypeError) as error:
            raise OSError("Cannot read preferences") from error
        if current["revision"] != payload["revision"]:
            return 409, {"ok": False, "error": "revision_conflict",
                         "output": "Preferences changed on this grave. Reopen Dashboard preferences and review before saving."}
        if changes:
            save_settings(changes)
        return 200, resource_preferences()


def resource_paused():
    return not MACOS and unit_state("t3code").get("active") != "active"


def resource_read(name):
    if name == "preferences":
        return resource_preferences()
    with _RESOURCE_LOCKS[name]:
        cached_result = _RESOURCE_CACHE.get(name)
        now = time.monotonic()
        if cached_result and now - cached_result[0] < _RESOURCE_TTLS[name]:
            return cached_result[1]
        status, problem, truncated = "ready", None, False
        try:
            if name in ("containers", "repositories") and resource_paused():
                result = resource_envelope(name, None, "paused", {"code": "gaming_mode", "message": "Collection paused in gaming mode"})
            elif name == "system":
                raw_system = collect_system()
                truncated = len(raw_system.get("disks") or []) > 32
                value = api_contract.system(raw_system, {"hostname": HOST,
                    "platform": "macos" if MACOS else "linux", **OS_IDENTITY})
                if truncated or any(v is None for v in (value["uptime_seconds"], value["cpu"]["usage_percent"],
                                           value["memory"]["total_bytes"], value["memory"]["usage_percent"])):
                    status = "partial"
                result = resource_envelope(name, value, status, truncated=truncated)
            else:
                manager = "native" if MACOS_NATIVE else "launchd" if MACOS else "systemd"
                frozen = False
                if name == "services":
                    rows = collect_services()
                elif name == "containers":
                    raw = collect_docker()
                    if raw.get("error"):
                        raise RuntimeError("Container collector unavailable")
                    rows = raw["containers"]
                elif name == "sessions":
                    rows = collect_tmux(strict=True)
                    if not MACOS:
                        try:
                            with open("/sys/fs/cgroup/grave-torpor/cgroup.freeze") as stream:
                                frozen = stream.read().strip() == "1"
                        except OSError:
                            pass
                else:
                    if MACOS:
                        inventory = collect_macos_repo_inventory()
                        rows = inventory["repos"]
                        truncated = bool(inventory.get("truncated"))
                        if inventory.get("error"):
                            status = "partial" if rows else "unavailable"
                            problem = {"code": "repository_scan_failed", "message": "Repository scan failed; check the configured root and Git"}
                    else:
                        rows = collect_repos(strict=True)
                value = api_contract.items(name, rows, manager, frozen)
                truncated = truncated or len(rows) > api_contract.LIST_LIMIT
                if status == "ready" and (truncated or len(value) < min(len(rows), api_contract.LIST_LIMIT)):
                    status = "partial"
                result = resource_envelope(name, None if status == "unavailable" else value, status, problem, truncated)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, AttributeError, OverflowError):
            result = resource_envelope(name, None, "unavailable", {"code": "collector_unavailable", "message": "Resource collection failed; check the grave"})
        _RESOURCE_CACHE[name] = (time.monotonic(), result)
        return result


# ---------- file manager ----------

def _safe_path(rel):
    """Resolve a client-supplied relative path inside the FILES_ROOT jail.
    Returns an absolute realpath, or None if it escapes the root (via `..` or a
    symlink) or lands in a denied subtree (the appliance's secret store).
    realpath resolves symlinks, so a link pointing outside the tree is refused
    — that is deliberate: it also means the repos/gravedecay recovery symlink
    (→ ~/dev/gravedecay) is invisible here; edit that repo via git/T3."""
    rel = (rel or "").replace("\\", "/").lstrip("/")
    full = os.path.realpath(os.path.join(FILES_ROOT, rel))
    if full != FILES_ROOT and not full.startswith(FILES_ROOT + os.sep):
        return None
    for deny in FILES_DENY:
        if full == deny or full.startswith(deny + os.sep):
            return None
    return full


def _clean_name(name):
    """A single path component, safe to join onto a directory. No separators,
    no traversal, no NUL; capped at 255 bytes like most filesystems."""
    name = os.path.basename((name or "").strip())
    if name in ("", ".", "..") or "/" in name or "\x00" in name:
        return ""
    return name[:255]


def fs_op(data):
    """Mutating file ops (mkdir / rename / delete), each re-jailed via
    _safe_path so a crafted payload can't reach outside FILES_ROOT."""
    op = str(data.get("op", ""))
    rel = str(data.get("path", ""))
    if op in ("delete", "rename"):
        # Act on the entry itself, never a symlink's target: jail the parent
        # and leave the last component unresolved.
        rel = os.path.normpath(rel.replace("\\", "/").lstrip("/"))
        parent, base = _safe_path(os.path.dirname(rel)), os.path.basename(rel)
        full = None if parent is None or base == ".." else os.path.normpath(os.path.join(parent, base))
    else:
        full = _safe_path(rel)
    if full is None:
        return {"ok": False, "output": "path not allowed"}
    if op in ("delete", "rename") and any(deny == full or deny.startswith(full + os.sep) for deny in FILES_DENY):
        return {"ok": False, "output": "cannot modify a protected directory"}
    try:
        if op == "mkdir":
            if not os.path.isdir(full):
                return {"ok": False, "output": "no such directory"}
            name = _clean_name(data.get("name", ""))
            if not name:
                return {"ok": False, "output": "bad folder name"}
            target = _safe_path(os.path.join(rel, name))
            if target is None:
                return {"ok": False, "output": "path not allowed"}
            os.mkdir(target)
            return {"ok": True, "output": f"created {name}/"}
        if op == "delete":
            if full == FILES_ROOT:
                return {"ok": False, "output": "refusing to delete the root"}
            if os.path.isdir(full) and not os.path.islink(full):
                shutil.rmtree(full)
            else:
                os.remove(full)
            return {"ok": True, "output": "deleted"}
        if op == "rename":
            if full == FILES_ROOT:
                return {"ok": False, "output": "cannot rename the root"}
            name = _clean_name(data.get("name", ""))
            if not name:
                return {"ok": False, "output": "bad name"}
            target = os.path.join(os.path.dirname(full), name)
            if os.path.lexists(target):
                return {"ok": False, "output": "name already exists"}
            if any(deny == target or deny.startswith(target + os.sep) for deny in FILES_DENY):
                return {"ok": False, "output": "cannot replace a protected directory"}
            os.rename(full, target)
            return {"ok": True, "output": f"renamed to {name}"}
    except OSError as e:
        return {"ok": False, "output": str(e)}
    return {"ok": False, "output": "unknown op"}


class Handler(BaseHTTPRequestHandler):
    server_version = "gravedecay/1"
    # HTTP/1.1: _send always sets Content-Length (keep-alive works), and the
    # SSE stream omits it so the handler auto-closes the connection at end.
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # journald gets enough from systemd
        pass

    def end_headers(self):
        # Apply to every response path, including redirects, downloads, streams
        # and BaseHTTPRequestHandler errors. This controls who can embed us;
        # it does not prevent the dashboard from embedding its own app tiles.
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("X-Frame-Options", "DENY")
        if getattr(self, "_client_cors", None):
            self.send_header("Access-Control-Allow-Origin", self._client_cors)
            self.send_header("Vary", "Origin")
        super().end_headers()

    def _send(self, code, body, ctype="application/json", cache="no-store", headers=None):
        if code >= 400 and self.command == "POST":
            # A gate may refuse a request before consuming its body.
            self.close_connection = True
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _forbidden(self):
        """Gate owner-private reads and writes, including headerless traffic."""
        viewer = self.headers.get("Tailscale-User-Login")
        if not owner_request(self.headers):
            self._send(403, json.dumps({
                "ok": False,
                "output": f"forbidden for {viewer} — add to GRAVEDECAY_ALLOWED_USERS"}))
            return True
        return False

    def _activity_forbidden(self):
        # The identity gateway has already selected this workspace and stripped
        # the spoofable tailnet headers.  Owner dashboards retain their normal
        # exact-login gate; neither path is a public/read-only status route.
        if BACKEND_TOKEN and self.headers.get("X-Grave-Workspace"):
            return False
        return self._forbidden()

    def _backend_forbidden(self, path):
        if path == "/healthz":
            return False
        if REQUIRE_BACKEND_TOKEN and len(BACKEND_TOKEN) < 32:
            self._send(401, '{"error":"gateway capability required"}')
            return True
        if not BACKEND_TOKEN:
            return False
        if hmac.compare_digest(self.headers.get("X-Grave-Backend-Token", ""), BACKEND_TOKEN):
            return False
        self._send(401, '{"error":"gateway capability required"}')
        return True

    def _cross_site(self):
        """True (and a 403 already sent) if this state-changing request looks
        cross-site. Auth here is ambient — tailscale serve stamps the requesting
        node's login on EVERY browser request, including one forged by a
        malicious page — so without this a cross-site <img>/form/fetch to a GET
        action or a text/plain POST runs with the victim's identity (CSRF).

        Modern browsers stamp Sec-Fetch-Site and a cross-origin page cannot forge
        it; note another *.ts.net box is 'same-site', so only 'same-origin' (the
        dashboard's own fetch) and 'none' (a user typing the URL) are accepted.
        Requests without the header are non-browser clients (curl, local tooling)
        — allowed, but an Origin whose host mismatches is refused as an
        older-browser fallback."""
        if getattr(self, "_client_authorized", False):
            return False
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None:
            ok = site in ("same-origin", "none")
        else:
            origin = self.headers.get("Origin")
            ok = (not origin) or urllib.parse.urlparse(origin).netloc == self.headers.get("Host", "")
        if not ok:
            self._send(403, json.dumps({"ok": False, "output": "cross-site request refused"}))
        return not ok

    def _query(self, key, default=""):
        qs = self.path.split("?", 1)[1] if "?" in self.path else ""
        return urllib.parse.parse_qs(qs).get(key, [default])[0]

    def _files_list(self):
        full = _safe_path(self._query("path"))
        if full is None or not os.path.isdir(full):
            self._send(404, json.dumps({"ok": False, "output": "no such directory"}))
            return
        entries = []
        try:
            names = os.listdir(full)
        except OSError as e:
            self._send(500, json.dumps({"ok": False, "output": str(e)}))
            return
        for name in names:
            fp = os.path.join(full, name)
            # hide denied subtrees and symlinks that escape the jail
            if _safe_path(os.path.relpath(fp, FILES_ROOT)) is None:
                continue
            try:
                st = os.stat(fp)
            except OSError:
                continue
            isdir = os.path.isdir(fp)
            entries.append({"name": name, "type": "dir" if isdir else "file",
                            "size": 0 if isdir else st.st_size,
                            "mtime": int(st.st_mtime), "link": os.path.islink(fp)})
        entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
        rel = os.path.relpath(full, FILES_ROOT)
        self._send(200, json.dumps({"ok": True, "path": "" if rel == "." else rel,
                                    "root": os.path.basename(FILES_ROOT) or "/",
                                    "entries": entries}))

    def _files_download(self):
        full = _safe_path(self._query("path"))
        if full is None or not os.path.isfile(full):
            self._send(404, json.dumps({"ok": False, "output": "no such file"}))
            return
        try:
            size = os.path.getsize(full)
            f = open(full, "rb")
        except OSError as e:
            self._send(500, json.dumps({"ok": False, "output": str(e)}))
            return
        # ASCII-safe filename for the header; non-ascii names still download,
        # just with the fallback label (the browser's own Save dialog wins).
        safe = os.path.basename(full).encode("ascii", "ignore").decode() or "download"
        safe = safe.replace('"', "")
        with f:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", f'attachment; filename="{safe}"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            shutil.copyfileobj(f, self.wfile)

    def _files_upload(self):
        """Single file per request: bytes are the raw body, target dir + name
        ride in the query string. Avoids multipart parsing (cgi is gone in
        3.13+) and streams straight to disk instead of buffering in RAM."""
        rel = self._query("path")
        d = _safe_path(rel)
        if d is None or not os.path.isdir(d):
            self._send(404, json.dumps({"ok": False, "output": "no such directory"}))
            return
        name = _clean_name(self._query("name"))
        if not name:
            self._send(400, json.dumps({"ok": False, "output": "bad filename"}))
            return
        dest = _safe_path(os.path.join(rel, name))
        if dest is None:
            self._send(400, json.dumps({"ok": False, "output": "path not allowed"}))
            return
        length = int(self.headers.get("Content-Length", 0))
        if length < 0:
            self._send(400, json.dumps({"ok": False, "output": "bad length"}))
            return
        if length > MAX_UPLOAD:
            self._send(413, json.dumps({"ok": False, "output": "file too large"}))
            return
        tmp = None
        try:
            # A unique temp name: concurrent uploads don't collide and a planted
            # `.part` symlink is never followed.
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest), prefix="." + name[:200] + ".", suffix=".part")
            remaining = length
            with os.fdopen(fd, "wb") as out:
                os.fchmod(fd, 0o666 & ~UMASK)   # an upload gets the mode open() would give it
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 1 << 20))
                    if not chunk:
                        break
                    out.write(chunk)
                    remaining -= len(chunk)
            if remaining:
                raise OSError("upload incomplete")
            os.replace(tmp, dest)
        except OSError as e:
            try:
                if tmp:
                    os.remove(tmp)
            except OSError:
                pass
            self._send(500, json.dumps({"ok": False, "output": str(e)}))
            return
        self._send(200, json.dumps({"ok": True, "output": f"uploaded {name}"}))

    def _route(self):
        """Path with the optional BASE mount prefix stripped; None if a
        redirect was already sent (relative URLs need the trailing slash)."""
        self._client_authorized = False
        self._client_cors = None
        p = self.path.split("?", 1)[0]
        if BASE and p == BASE:
            self.send_response(301)
            self.send_header("Location", BASE + "/")
            self.end_headers()
            return None
        if BASE and p.startswith(BASE + "/"):
            p = p[len(BASE):]
        if p.startswith("/api/v1/") and p != "/api/v1/summary":
            if self._backend_forbidden(p):
                return None
            if not client_api_supported():
                self._client_error(501, "unsupported", "Client API requires a single-owner Linux or macOS grave")
                return None
            origin = self.headers.get("Origin")
            same = origin == f"{public_scheme(self.headers)}://{self.headers.get('Host', '')}"
            if origin and not same:
                if origin not in client_origins():
                    self._client_error(403, "untrusted_origin", "Trust this dashboard origin on the destination grave first")
                    return None
                self._client_cors = origin
            if not owner_request(self.headers):
                self._client_error(403, "forbidden", "The connected Tailscale identity is not authorized on this grave")
                return None
            route = p[len("/api/v1/"):]
            method = self.headers.get("Access-Control-Request-Method", "") if self.command == "OPTIONS" else self.command
            if route not in client_routes().get(method, ()):
                self._client_error(404, "unsupported_route", "This method or operation is unavailable on this grave")
                return None
            if self.command != "OPTIONS" and self.headers.get("X-Grave-Client") != "1":
                self._client_error(403, "client_header_required", "X-Grave-Client: 1 is required")
                return None
            if not origin and self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
                self._client_error(403, "untrusted_origin", "A browser client must supply its trusted origin")
                return None
            self._client_authorized = True
            return "/api/" + route
        return p

    def _client_error(self, code, error, message):
        self.close_connection = True
        self._send(code, json.dumps({"ok": False, "error": error, "output": message}))

    def _keeper_owner(self):
        # Conversations bind to the authenticated owner; local maintenance is its own owner.
        return self.headers.get("Tailscale-User-Login") or "local"

    def do_OPTIONS(self):
        p = self._route()
        if p is None:
            return
        if not self._client_authorized:
            self._send(403, '{"error":"preflight unavailable"}')
            return
        requested = {h.strip().lower() for h in self.headers.get("Access-Control-Request-Headers", "").split(",") if h.strip()}
        if not requested <= {"content-type", "x-grave-client"}:
            self._client_error(403, "headers_refused", "Unsupported client headers")
            return
        self._send(204, "", headers={
            "Access-Control-Allow-Methods": self.headers["Access-Control-Request-Method"],
            "Access-Control-Allow-Headers": "Content-Type, X-Grave-Client",
        })

    def _stream_action(self):
        """SSE boot console: runs a grave action and streams its output live
        (data: <json line> events, then event: done with the exit code)."""
        viewer = self.headers.get("Tailscale-User-Login")
        if not owner_request(self.headers):
            self._send(403, json.dumps({"ok": False, "output": f"forbidden for {viewer}"}))
            return
        if self._cross_site():   # actions run on a GET, so <img src=…?action=reboot> is CSRF
            return
        qs = self.path.split("?", 1)[1] if "?" in self.path else ""
        action = dict(kv.split("=", 1) for kv in qs.split("&") if "=" in kv).get("action", "")
        cmd = ACTIONS.get(action)
        if not cmd:
            self._send(400, json.dumps({"ok": False, "output": "unknown action"}))
            return
        if action == "t3-pair":
            host = self.headers.get("Host", "")
            if re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", host or ""):
                cmd = cmd + ["--base-url", f"{public_scheme(self.headers)}://{host}"]
        import sys
        if not ACTION_LOCK.acquire(blocking=False):
            self._send(409, json.dumps({"ok": False,
                                        "output": "another action is already running — wait for it"}))
            return
        print(f"stream: start action={action} viewer={viewer} proto={self.request_version}",
              file=sys.stderr, flush=True)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        sent = 0
        proc = None
        try:
            # Popen MUST be inside the try: a spawn failure (e.g. binary not on
            # the service PATH) would otherwise skip the finally and leak
            # ACTION_LOCK, wedging every later action behind a 409.
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, bufsize=1)
            for line in proc.stdout:
                payload = json.dumps(ANSI.sub("", line.rstrip("\n")))
                self.wfile.write(f"data: {payload}\n\n".encode())
                self.wfile.flush()
                sent += 1
            rc = proc.wait(timeout=180)
            self.wfile.write(f"event: done\ndata: {rc}\n\n".encode())
            self.wfile.flush()
            print(f"stream: done action={action} rc={rc} lines={sent}",
                  file=sys.stderr, flush=True)
        except (BrokenPipeError, ConnectionResetError) as e:
            # Client went away mid-stream. NEVER kill the action — a
            # half-finished mode switch is worse than a lost console — and
            # keep draining stdout so the action isn't SIGPIPE'd either.
            print(f"stream: client gone action={action} after {sent} lines: {e}",
                  file=sys.stderr, flush=True)
            for _ in proc.stdout:
                pass
            proc.wait(timeout=180)
        except subprocess.TimeoutExpired:
            print(f"stream: TIMEOUT action={action}", file=sys.stderr, flush=True)
            proc.kill()
        except OSError as e:
            # Command never launched (missing binary, exec error). Report it on
            # the stream instead of 500'ing; the lock still releases below.
            print(f"stream: spawn failed action={action}: {e}", file=sys.stderr, flush=True)
            try:
                self.wfile.write(f"data: {json.dumps('error: ' + str(e))}\n\n".encode())
                self.wfile.write(b"event: done\ndata: 127\n\n")
                self.wfile.flush()
            except OSError:
                pass
        finally:
            # Close the connection so the client sees EOF. Without this,
            # HTTP/1.1 keep-alive leaves the socket open after the stream —
            # iOS Safari buffers small streamed bodies until EOF, so the
            # console showed one line and then "hung" forever on iPhone.
            self.close_connection = True
            ACTION_LOCK.release()

    def _discord_models(self):
        try:
            if self.command == "POST":
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= 4096:
                    raise ValueError("Invalid channel settings size.")
                discord_remote.update_channel(json.loads(self.rfile.read(size)))
            self._send(200, json.dumps(discord_remote.model_view()))
        except discord_remote.Conflict as error:
            self._client_error(409, "conflict", str(error))
        except (ValueError, RecursionError):
            self._client_error(400, "invalid", "Check the Discord configuration, channel and model choices.")
        except OSError:
            self._client_error(503, "unavailable", "Cannot access Discord settings on this grave.")

    def do_GET(self):
        p = self._route()
        if p is None:
            return
        if self._backend_forbidden(p):
            return
        if self._client_authorized and p == "/api/discord/models":
            return self._discord_models()
        if p == "/api/client-trust":
            if not client_api_supported():
                self._send(501, '{"error":"unsupported"}'); return
            if self._forbidden() or self._cross_site():
                return
            self._send(200, json.dumps({"origins": client_origins()})); return
        if self._client_authorized and p == "/api/capabilities":
            self._send(200, json.dumps({"product": "gravedecay", "api_version": 1,
                "host": HOST, "platform": PLATFORM, "routes": client_routes(),
                "actions": sorted(ACTIONS), "operations": {"protocol": 1, "actions": operation_actions(),
                "retention_seconds": operations.RETENTION, "new_id_max_age_seconds": operations.KEY_AGE},
                "keeper": ({**keeper.conf(), "tools": [tool["name"] for tool in keeper.TOOLS], "memory_limit": keeper.MAX_MEMORY} if keeper_supported() else {}),
                "resource_contract": {"version": api_contract.VERSION, "schema": "openapi.json", "sha256": API_DOCUMENT_HASH, "build": api_contract.BUILD_ID,
                                      "resources": [p.split("/", 1)[1] for p in client_routes()["GET"] if p.startswith("resources/")]}})); return
        if self._client_authorized and p == "/api/openapi.json":
            self._send(200, json.dumps(API_DOCUMENT)); return
        if self._client_authorized and p.startswith("/api/resources/"):
            try:
                self._send(200, json.dumps(resource_read(p.rsplit("/", 1)[1]), allow_nan=False))
            except (OSError, ValueError, TypeError):
                self._client_error(503, "resource_unavailable", "Cannot read this resource; check the grave")
            return
        if self._client_authorized and p == "/api/settings":
            self._send(200, json.dumps({"settings": load_settings()})); return
        if self._client_authorized and p in ("/api/keeper", "/api/keeper/memory"):
            if not keeper_supported():
                self._client_error(501, "unsupported", "The Gravekeeper requires a single-owner Linux grave"); return
            try:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                if p == "/api/keeper/memory":
                    result = KEEPER.memory()
                elif "id" in query:
                    cursor = query.get("after", ["0"])[0]
                    if not re.fullmatch(r"[0-9]{1,10}", cursor):
                        raise keeper.KeeperError(400, "invalid_cursor", "Invalid progress cursor")
                    result = KEEPER.get(query["id"][0], self._keeper_owner(), int(cursor))
                else:
                    result = {"conversations": KEEPER.list(self._keeper_owner()), **keeper.conf()}
                self._send(200, json.dumps(result))
            except keeper.KeeperError as error:
                self._client_error(error.status, error.code, str(error))
            except (OSError, ValueError, KeyError, AssertionError):
                self._client_error(503, "history_unavailable", "Cannot read Keeper conversations; run grave doctor")
            return
        if self._client_authorized and p in ("/api/diggers", "/api/diggers/conversation"):
            if diggers is None:
                self._client_error(501, "unsupported", "Diggers require a single-owner Linux grave"); return
            try:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                name = query.get("name", [None])[0]
                if p == "/api/diggers":
                    result = {"conversations": diggers.conversation_rows(digger_definition(name))} if name else digger_list()
                else:
                    cursor = query.get("after", ["0"])[0]
                    if not re.fullmatch(r"[0-9]{1,10}", cursor):
                        raise ValueError("Invalid progress cursor")
                    result = diggers.conversation_view(digger_definition(name), query.get("id", [""])[0], int(cursor))
                    if result is None:
                        self._client_error(404, "not_found", "No such conversation for this digger, or it expired"); return
                self._send(200, json.dumps(result))
            except diggers.DiggerError as error:
                self._client_error(404 if "no such digger" in str(error) else 400, "invalid_request", str(error))
            except ValueError as error:
                self._client_error(400, "invalid_request", str(error))
            except OSError:
                self._client_error(503, "history_unavailable", "Cannot read digger records; run grave doctor")
            return
        if p == "/api/operations":
            if not client_api_supported() or MACOS:
                self._client_error(501, "unsupported", "Durable actions require a single-owner Linux grave"); return
            if self._forbidden() or self._cross_site():
                return
            try:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                if query == {"health": ["1"]}:
                    result = OPERATIONS.health()
                else:
                    cursor = query.get("after", ["0"])[0]
                    if not re.fullmatch(r"[0-9]{1,10}", cursor):
                        raise operations.OperationError(400, "invalid_cursor", "Invalid progress cursor")
                    result = OPERATIONS.get(query.get("id", [""])[0], int(cursor))
                self._send(200, json.dumps(result))
            except operations.OperationError as error:
                self._client_error(error.status, error.code, str(error))
            except (OSError, ValueError, KeyError, AssertionError):
                self._client_error(503, "history_unavailable", "Cannot read operation history; run grave doctor")
            return
        if MACOS and p not in MACOS_GETS:
            self._send(404, '{"error":"unavailable in macOS companion"}')
            return
        if p == "/api/action-stream":
            self._stream_action()
            return
        if p == "/healthz":
            # build = running Python; shell = on-disk index.html. Doctor
            # compares both to the installed files so a stale UI is visible
            # even after the page left this source file.
            self._send(200, json.dumps({
                "ok": True,
                "build": BUILD_ID,
                "shell": SHELL_ID,
                "sw": SW_ID,
                **({"hosting": "native-app"} if MACOS_NATIVE else {}),
            }))
        elif p == "/api/auth-check":
            if self._forbidden():
                return
            result = {"ok": True}
            if _activity_renewal_status:
                result["activity_renewal"] = _activity_renewal_status
            self._send(200, json.dumps(result))
        elif p == "/api/state":
            self._send(200, json.dumps(state(self.headers)))
        elif p == "/api/graveyard":
            if self._forbidden():
                return
            self._send(200, json.dumps(graveyard()))
        elif p == "/api/admin/benchmark":
            if PORTABLE:
                self._send(404, '{"error":"unavailable in portable workspace"}')
                return
            if self._forbidden():
                return
            code, result = benchmark("status")
            self._send(code, json.dumps(result))
        elif p == "/api/t3-activity":
            if self._activity_forbidden():
                return
            self._send(200, json.dumps(t3_activity()))
        elif p == "/api/dispatch-pr":
            if self._forbidden():
                return
            if not dispatch_supported():
                self._send(404, '{"error":"dispatch unavailable"}')
                return
            name = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("name", [""])[0]
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", name):
                self._send(400, '{"error":"invalid session"}')
                return
            self._send(200, json.dumps({"pr": dispatch_pr(name)}))
        elif p == "/api/v1/summary":
            self._send(200, json.dumps(summary()))
        elif p == "/api/admin/releases":
            if PORTABLE:
                self._send(404, '{"error":"unavailable in portable workspace"}')
                return
            if self._forbidden():
                return
            if MACOS_NATIVE:
                import native_updates
                self._send(200, json.dumps(native_updates.status()))
                return
            rc, out, err = sh([MACOS_GRAVE if MACOS else GRAVE, "releases", "--json"], timeout=30)
            if rc:
                self._send(502, json.dumps({"ok": False, "output": ANSI.sub("", out + err)}))
            else:
                self._send(200, out)
        elif p == "/api/admin/update-status":
            if PORTABLE: self._send(404, '{"error":"unavailable in portable workspace"}'); return
            if self._forbidden(): return
            if MACOS_NATIVE:
                import native_updates
                self._send(200, json.dumps(native_updates.status()))
                return
            rc, out, err = sh([MACOS_GRAVE if MACOS else GRAVE, "update-status"], timeout=10)
            if rc:
                self._send(502, json.dumps({"ok": False, "output": ANSI.sub("", out + err)})); return
            try:
                result = json.loads(out)
                if not isinstance(result, dict) or result.get("state") not in ("idle", "queued", "running", "ok", "failed"):
                    raise ValueError("invalid update status")
                with open(__file__, "rb") as source:
                    result["dashboard_current"] = (hashlib.sha256(source.read()).hexdigest() == BUILD_ID
                                                   and static_asset_sha("index.html") == SHELL_ID)
                # Owner-only, fixed path, bounded output. Installer errors must
                # remain visible even when the dashboard restarted mid-update.
                path = os.path.join(GRAVE_ROOT, "logs", "updater.log" if MACOS else "upgrade.log")
                result["log"] = ""
                if os.path.isfile(path):
                    with open(path, "rb") as log_file:
                        log_file.seek(max(0, os.fstat(log_file.fileno()).st_size - 8192))
                        result["log"] = ANSI.sub("", log_file.read(8192).decode("utf-8", errors="replace"))
            except (OSError, ValueError, TypeError):
                self._send(502, '{"error":"update status unavailable"}'); return
            self._send(200, json.dumps(result))
        elif p == "/api/agent-log":
            # Session transcript viewer (#110). Owner-gated like the file
            # manager — transcripts show everything an agent saw or did. Both
            # params land in a filesystem path, so allowlist their shape (the
            # same charsets `grave agents new` enforces and pipe-pane writes).
            if self._forbidden():
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = q.get("name", [""])[0]
            fname = q.get("file", [""])[0]
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", name) \
               or not re.fullmatch(r"session-\d{8}\.log", fname):
                self._send(400, json.dumps({"ok": False, "output": "bad session or file name"}))
                return
            path = os.path.join(GRAVE_ROOT, "agents", name, fname)
            try:
                with open(path, "rb") as f:
                    f.seek(max(0, os.path.getsize(path) - 65536))
                    text = f.read().decode("utf-8", "replace")
            except OSError:
                self._send(404, json.dumps({"ok": False, "output": "no such log"}))
                return
            # Raw terminal capture: strip full CSI/OSC escape sequences (ANSI
            # only matches SGR color codes), then leftover control bytes.
            text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(\x07|\x1b\\\\)?|\x1b.", "", text)
            text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text)
            self._send(200, json.dumps({"ok": True, "name": name, "file": fname,
                                        "text": text}))
        elif p == "/api/run-diff":
            # Review card diff (docs/DASHBOARD.md): one scheduled run's committed
            # work against its recorded base. Owner-gated like the transcript;
            # the session name is allowlisted and everything else comes from
            # the run's private meta.json. text/plain, 256 KiB cap, no-store.
            if self._forbidden():
                return
            name = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("name", [""])[0]
            if not re.fullmatch(r"job-[A-Za-z0-9_-]{1,46}", name):
                self._send(400, json.dumps({"ok": False, "output": "bad session name"}))
                return
            try:
                text = run_diff(name)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                self._send(404, json.dumps({"ok": False, "output": "no diff for this run"}))
                return
            self._send(200, text, ctype="text/plain; charset=utf-8")
        elif p == "/api/digger-diff":
            # A finished digger conversation's committed work, written beside its
            # record by the digger (whose checkout the owner may not read).
            # Owner-gated like /api/run-diff; text/plain, 256 KiB cap, no-store.
            if self._forbidden():
                return
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                if diggers is None:
                    raise ValueError("unsupported")
                text = diggers.diff_text(digger_definition(query.get("name", [""])[0]), query.get("id", [""])[0])
            except (OSError, ValueError, diggers.DiggerError if diggers else ValueError):
                self._send(404, json.dumps({"ok": False, "output": "no diff for this conversation"}))
                return
            self._send(200, text, ctype="text/plain; charset=utf-8")
        elif p == "/api/push-key":
            # The VAPID public key a device needs to subscribe. Gated like the
            # file manager: only allowed viewers (and authenticated local maintenance) may enroll.
            if self._forbidden():
                return
            key = vapid_public_b64()
            if key:
                self._send(200, json.dumps({"ok": True, "key": key}))
            else:
                self._send(501, json.dumps({
                    "ok": False,
                    "output": "python3-cryptography not installed — Web Push unavailable"}))
        elif p == "/api/files":
            if self._forbidden():
                return
            self._files_list()
        elif p == "/api/download":
            if self._forbidden():
                return
            self._files_download()
        elif p == "/":
            boot = json.dumps(state(self.headers)).replace("</", "<\\/")
            self._send(200, PAGE.replace("/*BOOT*/null", boot), "text/html; charset=utf-8")
        elif p == "/manifest.webmanifest":
            self._send(200, MANIFEST, "application/manifest+json", "no-cache")
        elif p == "/sw.js":
            self._send(200, SW,
                       "text/javascript; charset=utf-8", "no-cache",
                       {"Service-Worker-Allowed": "/"})
        elif p == "/offline.html":
            self._send(200, static_asset("offline.html", OFFLINE_PAGE),
                       "text/html; charset=utf-8", "public, max-age=86400")
        elif p in ("/apple-touch-icon.png", "/icon-180.png"):
            self._send(200, icon_png(180), "image/png", "public, max-age=86400")
        elif p == "/icon-192.png":
            self._send(200, icon_png(192), "image/png", "public, max-age=86400")
        elif p == "/icon-512.png":
            self._send(200, icon_png(512), "image/png", "public, max-age=86400")
        elif p in ("/icon-16.png", "/icon-32.png"):
            self._send(200, icon_png(16 if p == "/icon-16.png" else 32), "image/png", "public, max-age=86400")
        elif p == "/favicon.ico":
            path = static_asset_path("favicon.ico")
            if path:
                with open(path, "rb") as icon:
                    self._send(200, icon.read(), "image/x-icon", "public, max-age=86400")
            else:
                self._send(404, '{"error":"favicon missing"}')
        else:
            self._send(404, '{"error":"not found"}')

    def do_POST(self):
        p = self._route()
        if p is None:
            return
        if self._backend_forbidden(p):
            return
        if self._client_authorized and p == "/api/discord/models":
            return self._discord_models()
        if p == "/api/client-trust":
            if not client_api_supported():
                self._send(501, '{"error":"unsupported"}'); return
            if self._forbidden() or self._cross_site():
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 16384:
                    raise ValueError("Invalid trust payload size")
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("JSON object required")
                origins = save_client_origins(data)
            except (ValueError, TypeError, OSError) as error:
                self._send(400, json.dumps({"ok": False, "output": str(error)})); return
            self._send(200, json.dumps({"ok": True, "origins": origins})); return
        if self._client_authorized and p == "/api/resources/preferences":
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 65536:
                    raise ValueError("Preference payload must be between 1 and 65536 bytes")
                payload = json.loads(self.rfile.read(length))
                code, result = patch_preferences(payload)
                self._send(code, json.dumps(result, allow_nan=False))
            except (ValueError, TypeError) as error:
                self._client_error(400, "invalid_preferences", str(error))
            except OSError:
                self._client_error(503, "resource_unavailable", "Cannot read or save preferences; check the grave")
            return
        if self._client_authorized and p in ("/api/keeper", "/api/keeper/turn", "/api/keeper/cancel", "/api/keeper/memory"):
            if not keeper_supported():
                self._client_error(501, "unsupported", "The Gravekeeper requires a single-owner Linux grave"); return
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 65536:
                    raise ValueError("Invalid Keeper payload size")
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("JSON object required")
                owner, created = self._keeper_owner(), False
                if p == "/api/keeper":
                    if not set(data) <= {"id", "provider"} or "id" not in data:
                        raise ValueError("Supply the conversation ID and optionally a provider")
                    result, created = KEEPER.create(data["id"], owner, data.get("provider"))
                elif p == "/api/keeper/turn":
                    if set(data) != {"conversation", "turn", "message"}:
                        raise ValueError("Supply conversation, turn and message")
                    result, created = KEEPER.send(data["conversation"], data["turn"], data["message"], owner)
                elif p == "/api/keeper/memory":
                    if set(data) != {"text", "revision"}:
                        raise ValueError("Supply the memory text and the revision you read")
                    result = KEEPER.set_memory(data["text"], data["revision"])
                else:
                    if set(data) != {"conversation"}:
                        raise ValueError("Supply the conversation ID")
                    result = KEEPER.cancel(data["conversation"], owner)
                self._send(202 if created else 200, json.dumps(result))
            except keeper.KeeperError as error:
                self._client_error(error.status, error.code, str(error))
            except (ValueError, TypeError) as error:
                self._client_error(400, "invalid_request", str(error))
            except OSError:
                self._client_error(503, "history_unavailable", "Cannot save Keeper conversations; run grave doctor")
            return
        if self._client_authorized and p == "/api/diggers/resume":
            # Restart a budget-paused digger's daily window: one request in its inbox.
            if diggers is None:
                self._client_error(501, "unsupported", "Diggers require a single-owner Linux grave"); return
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 4096:
                    raise ValueError("Invalid digger payload size")
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict) or set(data) != {"name", "request"}:
                    raise ValueError("Supply name, request")
                definition = digger_definition(data["name"])
                _, created = diggers.submit(definition, "resume-budget", diggers.new_id(), requested_by="owner",
                                            request_id=data["request"])
                self._send(202 if created else 200, json.dumps({"name": data["name"], "request": data["request"]}))
            except diggers.DiggerError as error:
                self._client_error(404 if "no such digger" in str(error) else 400, "invalid_request", str(error))
            except (ValueError, TypeError) as error:
                self._client_error(400, "invalid_request", str(error))
            except OSError:
                self._client_error(503, "history_unavailable", "Cannot write to the digger's inbox; run grave doctor")
            return
        if self._client_authorized and p in ("/api/diggers/ask", "/api/diggers/cancel", "/api/diggers/finish"):
            if diggers is None:
                self._client_error(501, "unsupported", "Diggers require a single-owner Linux grave"); return
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 65536:
                    raise ValueError("Invalid digger payload size")
                data = json.loads(self.rfile.read(length))
                op = p.rsplit("/", 1)[1]
                fields = {"name", "conversation", "request", "message"} if op == "ask" else {"name", "conversation", "request"}
                if not isinstance(data, dict) or set(data) != fields:
                    raise ValueError("Supply " + ", ".join(sorted(fields)))
                definition = digger_definition(data["name"])
                if not definition["enabled"]:
                    self._client_error(409, "disabled", f"{data['name']} is disabled; enable it with grave digger enable"); return
                record = diggers.read_conversation(definition, data["conversation"])
                if record is not None and record.get("phase") != "open":
                    self._client_error(409, "finished", "This conversation has finished; start a new one"); return
                if op != "ask" and record is None:
                    self._client_error(404, "not_found", "No such conversation for this digger"); return
                _, created = diggers.submit(definition, op, data["conversation"], data.get("message", ""),
                                            requested_by="owner", request_id=data["request"])
                view = diggers.conversation_view(definition, data["conversation"]) or {"id": data["conversation"], "state": "queued"}
                self._send(202 if created else 200, json.dumps(dict(view, request=data["request"])))
            except diggers.DiggerError as error:
                code = 404 if "no such digger" in str(error) else 409 if "waiting" in str(error) else 400
                self._client_error(code, "invalid_request", str(error))
            except (ValueError, TypeError) as error:
                self._client_error(400, "invalid_request", str(error))
            except OSError:
                self._client_error(503, "history_unavailable", "Cannot write to the digger's inbox; run grave doctor")
            return
        if p == "/api/operations":
            if not client_api_supported() or MACOS:
                self._client_error(501, "unsupported", "Durable actions require a single-owner Linux grave"); return
            if self._forbidden() or self._cross_site():
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 2048:
                    raise ValueError("Invalid operation payload size")
                data = json.loads(self.rfile.read(length))
                if (not isinstance(data, dict) or set(data) != {"id", "action"}
                        or not isinstance(data["action"], str) or data["action"] not in operation_actions()):
                    raise ValueError("Choose an advertised durable action and supply its operation ID")
                result, created = OPERATIONS.start(data["id"], data["action"], ACTIONS[data["action"]])
                self._send(202 if created else 200, json.dumps(result))
            except operations.OperationError as error:
                self._client_error(error.status, error.code, str(error))
            except (ValueError, TypeError) as error:
                self._client_error(400, "invalid_operation", str(error))
            except OSError:
                self._client_error(503, "history_unavailable", "Cannot save operation history; run grave doctor")
            return
        if self._client_authorized and p == "/api/action-stream":
            self._stream_action(); return
        if MACOS and p not in MACOS_POSTS:
            self._send(404, '{"error":"unavailable in macOS companion"}')
            return
        viewer = self.headers.get("Tailscale-User-Login")
        if not owner_request(self.headers):
            self._send(403, json.dumps({
                "ok": False,
                "output": f"forbidden for {viewer} — add to GRAVEDECAY_ALLOWED_USERS"}))
            return
        if self._cross_site():
            return
        # Upload is a raw-body PUT-style POST — handle it BEFORE the JSON parse
        # below would try to json.loads() a multi-gigabyte file body.
        if p == "/api/upload":
            self._files_upload()
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if p == "/api/linear-dispatch" and not 0 <= length <= 2048:
                self._send(413, '{"output":"dispatch request too large"}')
                return
            data = json.loads(self.rfile.read(length)) if length else {}
        except ValueError:
            self._send(400, json.dumps({"ok": False, "output": "bad payload"}))
            return
        if not isinstance(data, dict):
            self._send(400, json.dumps({"ok": False, "output": "JSON object required"}))
            return
        if p == "/api/admin/benchmark":
            if PORTABLE:
                self._send(404, '{"error":"unavailable in portable workspace"}')
                return
            if data not in ({"action": "cancel"}, *({"action": "start", "mode": m}
                                                    for m in ("quick", "capacity", "sustained"))):
                self._send(400, '{"output":"Choose quick, capacity or sustained, or cancel"}')
                return
            code, result = benchmark(data["action"], data.get("mode", "quick"))
            self._send(code, json.dumps(result))
            return
        if p == "/api/fs":
            self._send(200, json.dumps(fs_op(data)))
            return
        if p == "/api/settings":
            try:
                if MACOS:
                    # t3_tile/yolo_apps are UI preferences the settings modal
                    # always includes in its payload (they ride in
                    # DEFAULT_SETTINGS) — rejecting them made every real ⚙️
                    # save 400 on macOS.
                    allowed = {"panel_order", "hidden_panels", "hidden_apps", "newtab_apps",
                               "modal_apps", "custom_apps", "poll_ms", "repo_root", "linear_key",
                               "t3_tile", "yolo_apps"}
                    if set(data) - allowed:
                        raise ValueError("macOS settings only accept UI preferences")
                    if "repo_root" in data:
                        root, error = macos_repo_root(data["repo_root"])
                        if error:
                            raise ValueError(error)
                        data["repo_root"] = root
                key = data.pop("linear_key", "")
                if isinstance(key, str) and key.strip():
                    save_linear_key(key)
                # Notification prefs ride the same save: ntfy channel into the
                # secret store, event classes into the grave-readable override.
                if data.pop("ntfy_clear", False):
                    save_ntfy(clear=True)
                else:
                    ntfy_url = str(data.pop("ntfy_url", "") or "").strip()
                    ntfy_token = str(data.pop("ntfy_token", "") or "").strip()
                    if ntfy_url or ntfy_token:
                        save_ntfy(ntfy_url or None, ntfy_token or None)
                events = data.pop("notify_events", None)
                if events is not None:
                    save_notify_events(events)
                merged = save_settings(data)
            except (ValueError, TypeError, OSError) as e:
                # Validation messages are intentionally actionable (notably the
                # Mac project root); no secret value is ever included in them.
                self._send(400, json.dumps({"ok": False, "output": str(e) or "bad settings payload"}))
                return
            self._send(200, json.dumps(settings_response(merged)))
        elif p == "/api/linear-issue":
            title = str(data.get("title", "")).strip()
            if not title:
                self._send(400, json.dumps({"ok": False, "output": "title required"}))
                return
            self._send(200, json.dumps(linear_create(title)))
        elif p == "/api/linear-dispatch":
            code, result = dispatch_linear(data)
            self._send(code, json.dumps(result))
        elif p == "/api/push-subscribe":
            self._send(200, json.dumps(push_subscribe(data)))
        elif p == "/api/push-unsubscribe":
            self._send(200, json.dumps(push_unsubscribe(data)))
        elif p == "/api/push-send":
            # grave notify's push leg (loopback) and the ⚙️ test path. 502 on
            # zero deliveries so grave's `curl -f` sees the truth.
            result = push_send(data)
            self._send(200 if result["ok"] else 502, json.dumps(result))
        elif p == "/api/notify-test":
            if PORTABLE:
                self._send(404, '{"error":"unavailable in portable workspace"}')
                return
            # Exercise THE production path end-to-end: grave notify fans out to
            # ntfy and (via loopback push-send) back through this dashboard.
            rc, out, err = sh([GRAVE, "notify", "--priority", "default",
                               "📣 test: the box can reach you",
                               f"sent from ⚙️ settings on {HOST}"], timeout=30)
            self._send(200, json.dumps({"ok": rc == 0,
                                        "output": ANSI.sub("", (out + err)).strip()}))
        elif p == "/api/session-kill":
            name = str(data.get("name", ""))
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", name):
                self._send(400, json.dumps({"ok": False, "output": "bad session name"}))
                return
            rc, out, err = sh(["tmux", "-L", TMUX_SOCKET, "kill-session", "-t", "=" + name])
            self._send(200, json.dumps({"ok": rc == 0, "output": out + err}))
        elif p == "/api/session-resume":
            if PORTABLE:
                self._send(404, '{"error":"unavailable in portable workspace"}')
                return
            # ▶ on a dead session (#110): grave recreates it in its recorded
            # dir (meta.json) and re-attaches the pipe-pane log.
            name = str(data.get("name", ""))
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", name):
                self._send(400, json.dumps({"ok": False, "output": "bad session name"}))
                return
            rc, out, err = sh([GRAVE, "agents", "resume", name], timeout=30)
            self._send(200, json.dumps({"ok": rc == 0,
                                        "output": ANSI.sub("", out + err).strip()}))
        elif p == "/api/agent-job-cancel":
            if not isinstance(data, dict):
                self._send(400, '{"output":"invalid job request"}')
                return
            name = data.get("name")
            if not dispatch_supported():
                self._send(404, '{"output":"scheduled runs unavailable"}')
                return
            if set(data) != {"name"} or not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,20}", name):
                self._send(400, '{"output":"invalid job name"}')
                return
            rc, out, err = sh([GRAVE, "agents", "jobs", "cancel", name], timeout=15)
            self._send(200 if rc == 0 else 409, json.dumps({"ok": rc == 0, "output": ANSI.sub("", out + err)}))
        elif p == "/api/session-capture":
            # Session scrollback into a textarea — the copy path that works
            # even where the in-terminal one can't (no touch selection in
            # xterm.js, WebKit clipboard gesture rules). See docs/TERMINAL.md.
            name = str(data.get("name", ""))
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", name):
                self._send(400, json.dumps({"ok": False, "output": "bad session name"}))
                return
            # =name: exact-match target (bare names prefix-match). -J joins
            # wrapped lines; -S -2000 reaches back into scrollback.
            rc, out, err = sh(["tmux", "-L", TMUX_SOCKET, "capture-pane", "-p", "-J",
                               "-t", "=" + name, "-S", "-2000"])
            self._send(200, json.dumps(
                {"ok": rc == 0, "output": out if rc == 0 else out + err}))
        elif p == "/api/admin/update-check":
            if not MACOS_NATIVE:
                self._send(404, '{"error":"unavailable"}'); return
            import native_updates
            code, result = native_updates.request(data, check=True)
            self._send(code, json.dumps(result))
        elif p == "/api/admin/upgrade":
            if PORTABLE:
                self._send(404, '{"error":"unavailable in portable workspace"}')
                return
            if MACOS_NATIVE:
                import native_updates
                code, result = native_updates.request(data)
                self._send(code, json.dumps(result))
                return
            if MACOS:
                if set(data) == {"tag"} and isinstance(data["tag"], str) and re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", data["tag"]): cmd = [MACOS_GRAVE, "upgrade", "--tag", data["tag"]]
                elif set(data) == {"channel"} and data["channel"] in ("release", "edge"): cmd = [MACOS_GRAVE, "upgrade", "--" + data["channel"]]
                else: self._send(400, json.dumps({"ok":False,"output":"invalid release request"})); return
                rc, out, err = sh(cmd, timeout=15)
            else:
                tag = str(data.get("tag", ""))
                if data == {"channel": "configured"}: unit = "gravedecay-upgrade.service"
                elif set(data) == {"tag"} and re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag): unit = f"gravedecay-upgrade@{tag}.service"
                else: self._send(400, json.dumps({"ok":False,"output":"invalid release tag"})); return
                rc, out, err = sh(["sudo", "-n", "systemctl", "--no-block", "start", unit])
            self._send(200 if rc == 0 else 500, json.dumps({
                "ok": rc == 0,
                "output": "upgrade queued; the dashboard will reconnect" if rc == 0
                else ANSI.sub("", out + err),
            }))
        elif p == "/api/action":
            try:
                cmd = ACTIONS[data["action"]]
            except KeyError:
                self._send(400, json.dumps({"ok": False, "output": "unknown action"}))
                return
            if not ACTION_LOCK.acquire(blocking=False):
                self._send(409, json.dumps({"ok": False,
                                            "output": "another action is already running"}))
                return
            try:
                rc, out, err = sh(cmd, timeout=120)
            finally:
                ACTION_LOCK.release()
            self._send(200, json.dumps({"ok": rc == 0, "output": ANSI.sub("", out + err)}))
        else:
            self._send(404, '{"error":"not found"}')



def maintenance_request(path, data=None, authenticated=True, extra_headers=None):
    headers = {"Content-Type": "application/json"}
    if path.startswith("/api/v1/"):
        headers["X-Grave-Client"] = "1"
    headers.update(extra_headers or {})
    if authenticated:
        headers["X-Grave-Local-Token"] = local_token()
    if BACKEND_TOKEN:
        headers["X-Grave-Backend-Token"] = BACKEND_TOKEN
    request = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=data, headers=headers)
    return urllib.request.urlopen(request, timeout=15)


if __name__ == "__main__":
    if sys.argv[1:] == ["--check-auth"]:
        local_token()
        for path in ("/api/auth-check", "/api/graveyard", "/api/t3-activity"):
            try:
                maintenance_request(path, authenticated=False)
            except urllib.error.HTTPError as error:
                if error.code != 403:
                    raise
            else:
                sys.exit("headerless dashboard request unexpectedly authorized")
        with maintenance_request("/api/state", authenticated=False) as response:
            validate_public_state(json.load(response))
        with maintenance_request("/api/auth-check") as response:
            assert response.status == 200
            renewal = json.load(response).get("activity_renewal")
            assert renewal in (None, "starting", "ok"), "T3 activity renewal: " + str(renewal)
        with maintenance_request("/api/t3-activity") as response:
            raw = response.read(131073)
            assert len(raw) <= 131072 and response.headers.get("Cache-Control") == "no-store"
            activity = json.loads(raw)
            assert activity["product"] == "gravedecay" and activity["api_version"] == 1
            assert len(activity["threads"]) <= 50
            assert activity["counts"] == _t3_activity_result(activity["status"], activity["threads"])["counts"]
        if client_api_supported():
            with maintenance_request("/api/v1/capabilities") as response:
                capabilities = json.load(response)
                assert capabilities["api_version"] == 1
                assert "state" in capabilities["routes"]["GET"]
                assert "settings" in capabilities["routes"]["POST"]
                assert "client-trust" not in capabilities["routes"]["POST"]
                assert response.headers.get("Access-Control-Allow-Origin") is None
            assert capabilities["resource_contract"]["version"] == api_contract.VERSION
            assert capabilities["resource_contract"]["build"] == api_contract.BUILD_ID, "resource implementation is stale; restart dashboard"
            assert capabilities["resource_contract"]["sha256"] == API_DOCUMENT_HASH, "resource contract is stale; restart dashboard"
            with maintenance_request("/api/v1/openapi.json") as response:
                schema = json.load(response)
                assert schema["openapi"] == "3.1.1"
                assert api_contract.digest(schema) == API_DOCUMENT_HASH
                for name in capabilities["resource_contract"]["resources"]:
                    assert "/resources/" + name in schema["paths"], "resource missing from OpenAPI"
            with maintenance_request("/api/v1/resources/preferences") as response:
                preferences = json.load(response)
                assert preferences["kind"] == "preferences" and preferences["status"] == "ready"
                assert set(preferences["data"]["values"]) == set(api_contract.PREFERENCE_KEYS)
                api_contract.validate_preferences(preferences["data"]["values"])
            if discord_remote is not None:
                assert all("discord/models" in capabilities["routes"][m] for m in ("GET", "POST"))
                with maintenance_request("/api/v1/discord/models") as response:
                    assert isinstance(json.load(response)["channels"], list), "Discord channel settings unreadable"
            if not MACOS:
                assert "operations" in capabilities["routes"]["GET"]
                assert "operations" in capabilities["routes"]["POST"]
                assert capabilities["operations"]["protocol"] == 1
                assert "t3-pair" not in capabilities["operations"]["actions"]
                with maintenance_request("/api/v1/operations?health=1") as response:
                    operation_health = json.load(response)
                    assert operation_health["ok"], "operation history is unreadable"
                    assert operation_health["build"] == operations.BUILD_ID, "operation runner is stale; restart dashboard"
                assert "keeper" in capabilities["routes"]["GET"] and "keeper/turn" in capabilities["routes"]["POST"]
                assert capabilities["keeper"]["provider"] in keeper.PROVIDERS, "Keeper provider is not configured"
                with maintenance_request("/api/v1/keeper") as response:
                    assert isinstance(json.load(response)["conversations"], list), "Keeper conversations are unreadable"
                assert KEEPER.health()["build"] == keeper.BUILD_ID
            for authenticated, extra in ((False, {}), (True, {"Origin": "https://untrusted.invalid"})):
                try:
                    maintenance_request("/api/v1/state", authenticated=authenticated, extra_headers=extra)
                except urllib.error.HTTPError as error:
                    assert error.code == 403, "client API must refuse unauthorized requests"
                    assert error.headers.get("Access-Control-Allow-Origin") is None
                else:
                    sys.exit("client API unexpectedly authorized an untrusted request")
        # Keep local app navigation inside one installed PWA. Another plot's
        # origin necessarily uses the browser's external-navigation UI.
        with maintenance_request("/manifest.webmanifest") as response:
            manifest = json.load(response)
            assert manifest["scope"] == "/" and manifest["display"] == "standalone", "PWA must own the local app origin"
            assert manifest["start_url"] == "./" and manifest["id"] == f"{BASE or '/grave'}/", "PWA must launch at this dashboard"
        for size in (180, 192, 512):
            with maintenance_request(f"/icon-{size}.png") as response:
                png = response.read(24)
                assert png[:8] == b"\x89PNG\r\n\x1a\n" and png[16:24] == size.to_bytes(4, "big") * 2, "invalid PWA icon dimensions"
        if not PORTABLE and not MACOS_NATIVE:
            with maintenance_request("/api/admin/update-status") as response:
                update = json.load(response)
                assert update["state"] in ("idle", "queued", "running", "ok", "failed"), "invalid updater status"
                assert update["dashboard_current"], "dashboard has not loaded the installed update"
        with maintenance_request("/api/v1/summary") as response:
            summary_result = json.load(response)
            assert summary_result["node"]["os_icon"] == OS_IDENTITY["os_icon"], "dashboard OS identity is stale"
            assert summary_result["node"]["os_name"], "dashboard OS name is missing"
            sprite = static_asset("os-logos.svg", "")
            assert all(f'id="os-{icon}"' in sprite for icon in OS_ICONS), "bundled OS logos are missing; re-raise"
            assert summary_result["health"]["t3"] in T3_SERVICE_STATES, "T3 service status is missing or invalid"
            links = summary_result["links"]
            assert links.get("t3_setup") == (links["dashboard"] if "t3" in links else None), "T3 setup capability does not match this plot"
        with maintenance_request("/api/graveyard") as response:
            result = json.load(response)
            assert result["state"] in ("idle", "scanning", "ready", "unavailable", "tailscale-unavailable", "unsupported")
            assert isinstance(result["plots"], list)
            assert response.headers["Cache-Control"] == "no-store"
            assert response.headers.get("Access-Control-Allow-Origin") is None
    elif sys.argv[1:] in (["--local-request", "/api/auth-check"], ["--local-request", "/api/state"], ["--local-request", "/api/push-send"], ["--local-request", "/api/push-key"]):
        path = sys.argv[2]
        data = sys.stdin.buffer.read(65537) if path == "/api/push-send" else None
        try:
            with maintenance_request(path, data) as response:
                sys.stdout.buffer.write(response.read())
        except urllib.error.HTTPError as error:
            sys.stdout.buffer.write(error.read())
            sys.exit(1)
    elif sys.argv[1:]:
        sys.exit("unknown dashboard command")
    else:
        local_token(create=True)
        os.environ.pop("T3_ACTIVITY_TOKEN", None)
        with ThreadingHTTPServer((BIND_HOST, PORT), Handler) as server:
            _start_activity_renewal()
            server.serve_forever()

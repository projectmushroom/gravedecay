import importlib.util
import hashlib
import json
import os
import pathlib
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request


ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("gravedecay_dashboard", ROOT / "dashboard/gravedecay.py")
DASHBOARD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DASHBOARD)
DASHBOARD.ALLOWED_USERS = {"owner@example.test"}
OWNER = {"Tailscale-User-Login": "owner@example.test"}


def load_dashboard(env):
    """Load a fresh gravedecay module instance under a patched environment.

    Module-level config (GRAVE_ROOT, TMUX_SOCKET, T3_BASE_DIR, …) is read from
    os.environ at import, so a workspace instance is simulated by loading with
    that workspace's env. Importing is side-effect-free (the server starts only
    under __main__)."""
    old = dict(os.environ)
    os.environ.update(env)
    try:
        spec = importlib.util.spec_from_file_location("gravedecay_probe", ROOT / "dashboard/gravedecay.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        os.environ.clear()
        os.environ.update(old)


class DashboardContractTests(unittest.TestCase):
    def test_gamewatch_off_presents_a_dev_only_dashboard(self):
        # The persistent gamewatch preference is the UI feature gate. Keep one
        # Settings control to opt back in, but hide every routine mode control;
        # the existing game banner remains the recovery path if already buried.
        shell = (ROOT / "dashboard/static/index.html").read_text()
        self.assertIn('let throttleOn=null,gamingFeatures=false;', shell)
        self.assertIn("gamingFeatures=show&&!!g.on;paintGamingControls();", shell)
        self.assertIn("$('mode').style.display=gamingFeatures?'':'none';", shell)
        self.assertIn("$('boot-mode-row').style.display=gamingFeatures?'':'none';", shell)
        self.assertIn("document.querySelectorAll('[data-gaming-control]')", shell)
        self.assertNotIn("$('game-banner').style.display=gamingFeatures", shell)

    @classmethod
    def setUpClass(cls):
        cls.server = DASHBOARD.ThreadingHTTPServer(("127.0.0.1", 0), DASHBOARD.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.origin = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def get(self, path):
        return urllib.request.urlopen(urllib.request.Request(self.origin + path, headers=OWNER), timeout=2)

    def post(self, path, data):
        return urllib.request.urlopen(urllib.request.Request(
            self.origin + path,
            data=json.dumps(data).encode(),
            headers={"Content-Type": "application/json", **OWNER},
            method="POST",
        ), timeout=2)

    def test_manifest_owns_the_appliance_origin(self):
        manifest = json.loads(DASHBOARD.MANIFEST)
        self.assertEqual(manifest["scope"], "/")
        self.assertEqual(manifest["display"], "standalone")
        self.assertTrue(manifest["id"].endswith("/grave/"))
        self.assertEqual(manifest["start_url"], "./")
        for icon in manifest["icons"]:
            self.assertIn("?v=" + DASHBOARD.ICON_VERSION, icon["src"])
            with self.get("/" + icon["src"]) as response:
                png = response.read()
                self.assertEqual(response.headers["Content-Type"], "image/png")
            size = int(icon["sizes"].split("x")[0])
            self.assertEqual(png[16:24], size.to_bytes(4, "big") * 2)
            self.assertEqual(png, (ROOT / f"dashboard/static/icon-{size}.png").read_bytes())
        for size in (16, 32, 180):
            with self.get(f"/icon-{size}.png?v=" + DASHBOARD.ICON_VERSION) as response:
                self.assertEqual(response.read()[16:24], size.to_bytes(4, "big") * 2)
        with self.get("/apple-touch-icon.png") as response:
            self.assertEqual(response.read(), (ROOT / "dashboard/static/icon-180.png").read_bytes())
        with self.get("/favicon.ico") as response:
            self.assertEqual(response.read()[:6], b"\x00\x00\x01\x00\x02\x00")
        self.assertNotIn("@ICON@", DASHBOARD.PAGE)
        self.assertNotIn("@ICON@", DASHBOARD.SW)

    def test_frame_policy_covers_success_errors_and_base_handler_errors(self):
        import http.client
        from urllib.parse import urlsplit
        origin = urlsplit(self.origin)
        for method, path, expected in (("GET", "/", 200),
                                       ("GET", "/offline.html", 200),
                                       ("GET", "/healthz", 200),
                                       ("GET", "/sw.js", 200),
                                       ("GET", "/does-not-exist", 404),
                                       ("HEAD", "/", 501)):
            with self.subTest(method=method, path=path), mock.patch.object(DASHBOARD, "state", return_value={}):
                connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=5)
                try:
                    connection.request(method, path, headers=OWNER)
                    response = connection.getresponse()
                    self.assertEqual(response.status, expected)
                    self.assertEqual(response.getheader("Content-Security-Policy"), "frame-ancestors 'none'")
                    self.assertEqual(response.getheader("X-Frame-Options"), "DENY")
                    response.read()
                finally:
                    connection.close()

    def test_frame_policy_covers_redirects(self):
        import http.client
        from urllib.parse import urlsplit
        origin = urlsplit(self.origin)
        with mock.patch.object(DASHBOARD, "BASE", "/grave"):
            connection = http.client.HTTPConnection(origin.hostname, origin.port, timeout=5)
            try:
                connection.request("GET", "/grave", headers=OWNER)
                response = connection.getresponse()
                self.assertEqual(response.status, 301)
                self.assertEqual(response.getheader("Content-Security-Policy"), "frame-ancestors 'none'")
                self.assertEqual(response.getheader("X-Frame-Options"), "DENY")
            finally:
                connection.close()

    def test_frame_policy_covers_downloads_and_streamed_actions(self):
        import sys
        with tempfile.NamedTemporaryFile() as artifact:
            artifact.write(b"download content")
            artifact.flush()
            with mock.patch.object(DASHBOARD, "_safe_path", return_value=artifact.name):
                with self.get("/api/download?path=artifact") as response:
                    self.assertEqual(response.read(), b"download content")
                    self.assertEqual(response.headers["Content-Security-Policy"], "frame-ancestors 'none'")
                    self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        command = [sys.executable, "-c", "print('policy test')"]
        with tempfile.TemporaryDirectory() as root, mock.patch.object(DASHBOARD, "ACTION_LOCK", DASHBOARD.operations.ActionLock(pathlib.Path(root) / "action.lock")), mock.patch.dict(DASHBOARD.ACTIONS, {"frame-test": command}):
            with self.get("/api/action-stream?action=frame-test") as response:
                self.assertIn(b"event: done", response.read())
                self.assertEqual(response.headers["Content-Security-Policy"], "frame-ancestors 'none'")
                self.assertEqual(response.headers["X-Frame-Options"], "DENY")

    def test_multi_user_backend_requires_gateway_capability_except_health(self):
        secured = load_dashboard({"GRAVEDECAY_BACKEND_TOKEN": "a" * 64})
        server = secured.ThreadingHTTPServer(("127.0.0.1", 0), secured.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        origin = f"http://127.0.0.1:{server.server_port}"
        try:
            with urllib.request.urlopen(origin + "/healthz", timeout=2) as response:
                self.assertEqual(response.status, 200)
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(origin + "/manifest.webmanifest", timeout=2)
            self.assertEqual(error.exception.code, 401)
            request = urllib.request.Request(origin + "/manifest.webmanifest",
                                             headers={"X-Grave-Backend-Token": "a" * 64})
            with urllib.request.urlopen(request, timeout=2) as response:
                self.assertEqual(response.status, 200)
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=2)

    def test_required_backend_mode_denies_missing_or_short_capability(self):
        for token in (None, "short"):
            env = {"GRAVEDECAY_REQUIRE_BACKEND_TOKEN": "1"}
            if token is not None:
                env["GRAVEDECAY_BACKEND_TOKEN"] = token
            secured = load_dashboard(env)
            server = secured.ThreadingHTTPServer(("127.0.0.1", 0), secured.Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
            try:
                origin = f"http://127.0.0.1:{server.server_port}"
                with urllib.request.urlopen(origin + "/healthz", timeout=2) as response:
                    self.assertEqual(response.status, 200)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(origin + "/manifest.webmanifest", timeout=2)
                self.assertEqual(error.exception.code, 401)
            finally:
                server.shutdown(); server.server_close(); thread.join(timeout=2)

    def test_single_user_without_required_mode_remains_compatible(self):
        dashboard = load_dashboard({})
        server = dashboard.ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/manifest.webmanifest", timeout=2) as response:
                self.assertEqual(response.status, 200)
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=2)

    def test_service_worker_can_control_the_root_but_not_cache_api_data(self):
        with self.get("/sw.js") as response:
            worker = response.read().decode()
            self.assertEqual(response.headers["Service-Worker-Allowed"], "/")
            self.assertEqual(response.headers["Cache-Control"], "no-cache")
        self.assertIn("request.mode !== 'navigate'", worker)
        self.assertNotIn("/api/", worker)
        # The served worker carries the offline-page digest in its cache
        # name; the raw @OFFLINE@ placeholder must never reach a browser.
        offline_stamp = hashlib.sha256(
            (ROOT / "dashboard/static/offline.html").read_bytes()).hexdigest()[:12]
        self.assertIn(f"gravedecay-shell-{offline_stamp}", worker)
        self.assertNotIn("@OFFLINE@", worker)
        with self.get("/healthz") as response:
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            health = json.loads(response.read())
        self.assertEqual(health["build"], hashlib.sha256(
            (ROOT / "dashboard/gravedecay.py").read_bytes()).hexdigest())
        self.assertEqual(health["shell"], hashlib.sha256(
            (ROOT / "dashboard/static/index.html").read_bytes()).hexdigest())
        self.assertEqual(health["sw"], hashlib.sha256(
            (ROOT / "dashboard/static/offline.html").read_bytes()).hexdigest()[:12])

    def test_summary_is_small_cached_and_mount_aware(self):
        names = ("collect_system", "collect_services", "collect_tmux", "unit_state", "collect_docker")
        saved = {name: getattr(DASHBOARD, name) for name in names}
        DASHBOARD._ttl_cache.pop("summary", None)
        calls = []
        DASHBOARD.collect_system = lambda: {"uptime_s": 12, "cpu": {"pct": 1.5},
                                             "mem": {"pct": 2.5}, "disks": [{"pct": 3.5}],
                                             "temps": {"cpu": None, "gpu": 4.5}}
        DASHBOARD.collect_services = lambda: [{"unit": "private-name", "active": "failed"}]
        DASHBOARD.collect_tmux = lambda: [{"name": "secret"}]
        DASHBOARD.unit_state = lambda unit: {"active": "active"}
        DASHBOARD.collect_docker = lambda: (calls.append(1) or {"containers": [{"name": "secret", "state": "created"}, {"name": "secret", "state": "running", "status": "Up 1 minute (unhealthy)"}]})
        try:
            with self.get("/grave/api/v1/summary") as response:
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                body = json.loads(response.read())
            again = DASHBOARD.summary()
        finally:
            for name, fn in saved.items():
                setattr(DASHBOARD, name, fn)
        self.assertEqual(body["product"], "gravedecay")
        self.assertEqual(body["api_version"], 1)
        self.assertEqual(body["links"]["dashboard"], "/grave/")
        self.assertEqual(body["activity"], {"sessions_live": 1, "sessions_frozen": 0})
        self.assertEqual(body["health"], {"services_failed": 1, "containers_problem": 2, "t3": "running"})
        self.assertNotIn("secret", json.dumps(body))
        self.assertEqual(len(calls), 1)
        self.assertIs(again, DASHBOARD.summary())
        self.assertEqual(again["product"], "gravedecay")

    def test_summary_gaming_and_macos_are_not_failures(self):
        linux = DASHBOARD
        names = ("collect_system", "collect_services", "collect_tmux", "unit_state", "collect_docker")
        saved = {name: getattr(linux, name) for name in names}
        linux._ttl_cache.pop("summary", None)
        linux.collect_system = lambda: {"uptime_s": 1, "cpu": {}, "mem": {}, "disks": [], "temps": {}}
        linux.collect_services = lambda: [{"active": "inactive"}]
        linux.collect_tmux = lambda: []
        linux.unit_state = lambda unit: {"active": "inactive"}
        linux.collect_docker = lambda: (_ for _ in ()).throw(AssertionError("gaming must not call docker"))
        try:
            body = linux.summary()
        finally:
            for name, fn in saved.items(): setattr(linux, name, fn)
        self.assertEqual(body["node"]["mode"], "gaming")
        self.assertEqual(body["health"], {"services_failed": 0, "containers_problem": 0, "t3": "stopped"})
        mac = load_dashboard({"GRAVEDECAY_PLATFORM": "macos"})
        mac._ttl_cache.pop("summary", None)
        mac.collect_system = lambda: {"uptime_s": 1, "cpu": {}, "mem": {}, "disks": [], "temps": {}}
        mac.collect_services = lambda: [{"active": "inactive"}]
        body = mac.summary()
        self.assertEqual(body["links"], {"dashboard": "/grave/", "network": "/net/"})
        self.assertEqual(body["health"], {"services_failed": 0, "containers_problem": 0, "t3": "not-configured"})

    def test_pwa_shell_is_a_file_raise_installs_beside_the_python(self):
        # The dashboard page is the existing dashboard-static/ install, not a
        # 1600-line string inside the Python. raise.sh already copies static/*
        # there; doctor hashes that file separately from gravedecay.py.
        src = (ROOT / "dashboard/gravedecay.py").read_text()
        ritual = (ROOT / "raise.sh").read_text()
        self.assertTrue((ROOT / "dashboard/static/index.html").is_file())
        self.assertIn("PAGE = load_page()", src)
        # OFFLINE_PAGE still embeds a tiny HTML fallback; the live page must not.
        self.assertNotIn("\nPAGE = r\"\"\"<!doctype html>", src)
        self.assertIn('static_asset("index.html"', src)
        self.assertIn("SHELL_ID = static_asset_sha", src)
        self.assertIn('"$REPO_DIR/dashboard/static/"*', ritual)
        self.assertIn("scripts/dashboard-static", ritual)
        self.assertEqual(DASHBOARD.SHELL_ID, hashlib.sha256(
            (ROOT / "dashboard/static/index.html").read_bytes()).hexdigest())
        self.assertIn("@HOST@", (ROOT / "dashboard/static/index.html").read_text())
        self.assertNotIn("@HOST@", DASHBOARD.PAGE)
        self.assertIn(DASHBOARD.HOST, DASHBOARD.PAGE)

    def test_raise_restarts_services_after_installing_their_files(self):
        ritual = (ROOT / "raise.sh").read_text()
        self.assertIn("enable_restart gravedecay", ritual)
        self.assertIn("enable_restart gravedecay-term", ritual)
        self.assertIn("enable_restart t3code", ritual)
        self.assertNotIn("systemctl enable --now gravedecay\n", ritual)

    def test_raise_reads_multi_user_from_conf_before_gating_on_it(self):
        # Regression for the keystone multi-user bug: raise.sh gates the gateway
        # + workspace-unit install on ${MULTI_USER}, which lives ONLY in
        # grave.conf. sudo scrubs the environment, so raise.sh must read the
        # value back from the installed conf — otherwise `grave multiuser enable`
        # silently leaves the box on single-user ports with no gateway.
        ritual = (ROOT / "raise.sh").read_text()
        read = ritual.find(". /etc/gravedecay/grave.conf")
        self.assertNotEqual(read, -1, "raise.sh never sources grave.conf to load MULTI_USER")
        self.assertIn('MULTI_USER=$(. /etc/gravedecay/grave.conf', ritual)
        gate = ritual.find('if [[ "${MULTI_USER:-0}" == 1 ]]')
        self.assertNotEqual(gate, -1)
        self.assertLess(read, gate, "MULTI_USER must be read from the conf before it gates the install")

    def test_raise_does_not_blanket_chown_multi_user_subtrees(self):
        # Regression #41: a recursive chown of the whole GRAVE_ROOT steals the
        # ownership of workspaces/<slug> (grave-<slug>) and the root-owned
        # config/workspace-services/*.env on every re-raise, crash-looping the
        # @-units. The claim must prune those subtrees.
        ritual = (ROOT / "raise.sh").read_text()
        self.assertNotIn('chown -R "$RUN_USER:$RUN_USER" "$GRAVE_ROOT"', ritual)
        self.assertIn('-path "$GRAVE_ROOT/workspaces"', ritual)
        self.assertIn('-path "$GRAVE_ROOT/config/workspace-services"', ritual)

    def test_raise_health_probes_cannot_abort_the_ritual(self):
        # Regression #51: bare `curl … && ok` probes race the socket bind and,
        # under `set -e`, abort the whole ritual. All probes go through wait_http.
        ritual = (ROOT / "raise.sh").read_text()
        self.assertIn("wait_http()", ritual)
        for url in ("http://127.0.0.1:$DASH_PORT/healthz",
                    "http://127.0.0.1:$TERM_PORT/",
                    "http://127.0.0.1:$T3_PORT/",
                    "http://127.0.0.1:${GATEWAY_PORT:-4710}/healthz"):
            self.assertNotIn(f'curl -sf -o /dev/null "{url}" && ok', ritual)

    def test_multi_user_serve_and_gateway_ordering(self):
        ritual = (ROOT / "raise.sh").read_text()
        # Regression #42: stale single-user /grave and /term mounts bypass the
        # identity gateway; the multi-user branch must remove them.
        self.assertIn("__multiuser-serve", ritual)
        serve = (ROOT / "bin/grave").read_text()
        self.assertIn("for mount in /grave /grave/ /term /term/ /net /net/", serve)
        self.assertIn('--set-path="$mount" off', serve)
        self.assertIn("cmd_multiuser_serve_check", serve)
        # Regression #51: the gateway reads workspaces.json, created by
        # `__users reapply`, so it must start AFTER reapply.
        reapply = ritual.find("__users reapply")
        gateway_start = ritual.find("enable_restart gravedecay-gateway")
        self.assertNotEqual(reapply, -1)
        self.assertNotEqual(gateway_start, -1)
        self.assertLess(reapply, gateway_start)
        # No per-file bind: it fails on a missing registry and pins a replaced one.
        unit = (ROOT / "systemd/gravedecay-gateway.service.tmpl").read_text()
        self.assertNotIn("ReadOnlyPaths=", unit)
        self.assertIn("gravedecay-boundary.service", unit)
        self.assertIn("multi-user loopback boundary active", ritual)
        self.assertIn("legacy web terminal disabled in multi-user mode", ritual)
        self.assertIn("legacy T3 Code disabled in multi-user mode", ritual)
        self.assertIn("multi-user loopback boundary reapplied after firewall", ritual)
        self.assertIn("__multiuser-cleanup", ritual)
        self.assertNotIn("requires mutable /usr", ritual)
        boundary = (ROOT / "systemd/gravedecay-boundary.service.tmpl").read_text()
        self.assertIn("ExecStart=@GRAVE_BIN@ __boundary-apply", boundary)

    def test_multi_user_migration_runs_raise_as_the_owner_not_the_root_helper(self):
        grave = (ROOT / "bin/grave").read_text()
        self.assertIn('env -u SUDO_USER -u SUDO_UID -u SUDO_GID USER="$owner"', grave)

    def test_multi_user_migration_only_grants_provider_when_a_key_exists(self):
        grave = (ROOT / "bin/grave").read_text()
        self.assertIn('[[ -n "$provider_lines" ]] || provider_arg=(--no-llm)', grave)
        self.assertIn('"${provider_arg[@]}"', grave)

    def test_multi_user_migration_prepares_dropin_before_headless_owner_raise(self):
        grave = (ROOT / "bin/grave").read_text()
        prepare = grave.index('      cmd_multiuser_prepare')
        self.assertIn('install -d -m 755 -o root -g root /etc/systemd/system/gravedecay.service.d /etc/systemd/system/gravedecay-net.service.d', grave)
        owner_raise = grave.index('sudo -u "$owner" -H env -u SUDO_USER')
        self.assertLess(prepare, owner_raise)

    def test_multi_user_raise_uses_the_root_dashboard_maintenance_probe(self):
        ritual = (ROOT / "raise.sh").read_text()
        self.assertIn('sudo -n "$GRAVE_BIN" __dashboard-health', ritual)
        self.assertIn('refusing multi-user raise', ritual)

    def test_workspace_dashboard_targets_its_own_socket_and_pairing_dir(self):
        # Regression #43/#44: a workspace dashboard hardcoded the owner's tmux
        # socket ("agents") and t3 base-dir (agents/t3code), so the sessions
        # panel/kill and the pairing-token button acted on paths the workspace's
        # own T3/terminal never use. Both must come from the environment.
        saved = {k: os.environ.pop(k, None) for k in ("TMUX_SOCKET", "GRAVEDECAY_T3_BASE_DIR")}
        try:
            single = load_dashboard({"GRAVE_ROOT": "/srv/dev"})
        finally:
            for key, value in saved.items():
                if value is not None:
                    os.environ[key] = value
        self.assertEqual(single.TMUX_SOCKET, "agents")
        self.assertIn("/srv/dev/agents/t3code", single.ACTIONS["t3-pair"])

        ws = load_dashboard({"GRAVE_ROOT": "/srv/dev/workspaces/alice",
                             "TMUX_SOCKET": "grave-alice",
                             "GRAVEDECAY_T3_BASE_DIR": "/srv/dev/workspaces/alice/state/t3"})
        self.assertEqual(ws.TMUX_SOCKET, "grave-alice")
        self.assertIn("/srv/dev/workspaces/alice/state/t3", ws.ACTIONS["t3-pair"])
        self.assertNotIn("/srv/dev/workspaces/alice/agents/t3code", ws.ACTIONS["t3-pair"])

    def test_t3_resolution_covers_package_hosts_and_steamos(self):
        # Regression: the pairing action execed dirname(GRAVE)/t3, which only
        # exists on managed-toolchain hosts (SteamOS) where grave and t3 share
        # ~/.local/bin. On package hosts npm installs t3 to /usr/bin while
        # grave lives in /usr/local/bin, so the button died with ENOENT.
        saved = os.environ.pop("GRAVEDECAY_T3", None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                toolchain = pathlib.Path(tmp, "local-bin")
                toolchain.mkdir()
                for name in ("grave", "t3"):
                    tool = toolchain / name
                    tool.write_text("#!/bin/sh\n")
                    tool.chmod(0o755)
                # SteamOS shape: t3 sits next to grave — the sibling wins
                # without consulting PATH.
                steam = load_dashboard({"GRAVEDECAY_GRAVE": str(toolchain / "grave"),
                                        "PATH": "/usr/bin"})
                self.assertEqual(steam.T3, str(toolchain / "t3"))
                # Package-host shape: no t3 next to grave — fall back to PATH,
                # which raise.sh threads the toolchain bin dirs into.
                pkg = load_dashboard({"GRAVEDECAY_GRAVE": str(pathlib.Path(tmp, "usr-local-bin", "grave")),
                                      "PATH": str(toolchain)})
                self.assertEqual(pkg.T3, str(toolchain / "t3"))
                # Explicit override beats both.
                forced = load_dashboard({"GRAVEDECAY_GRAVE": str(toolchain / "grave"),
                                         "GRAVEDECAY_T3": "/opt/t3"})
                self.assertEqual(forced.T3, "/opt/t3")
        finally:
            if saved is not None:
                os.environ["GRAVEDECAY_T3"] = saved
        # Wiring: raise.sh threads the resolved t3 into the single-user unit,
        # grave-workspaces into every workspace dashboard's env file.
        self.assertIn("Environment=GRAVEDECAY_T3=@T3@",
                      (ROOT / "systemd/gravedecay.service.tmpl").read_text())
        self.assertIn('"s|@T3@|$T3_BIN|g"', (ROOT / "raise.sh").read_text())
        self.assertIn('t3_bin=os.environ.get("GRAVE_T3_BIN") or shutil.which("t3") or "/usr/bin/t3"',
                      (ROOT / "bin/grave-workspaces").read_text())

    def test_workspace_dashboard_unit_wires_socket_dir_and_shares_tmp(self):
        dash = (ROOT / "systemd/gravedecay-dashboard@.service.tmpl").read_text()
        term = (ROOT / "systemd/gravedecay-term@.service.tmpl").read_text()
        # The dashboard's socket must equal the terminal's, and both are grave-%i.
        self.assertIn("Environment=TMUX_SOCKET=grave-%i", dash)
        self.assertIn("Environment=TMUX_SOCKET=grave-%i", term)
        self.assertIn("Environment=GRAVEDECAY_T3_BASE_DIR=@GRAVE_ROOT@/workspaces/%i/state/t3", dash)
        # A private /tmp would hide the terminal's socket from the dashboard.
        self.assertNotIn("PrivateTmp=yes", dash)

    def test_custom_tile_urls_reject_dangerous_schemes(self):
        # Regression #60: tiles render as <a href> and iframe src, so a
        # javascript:/data: URL would be stored XSS in the dashboard origin.
        kept = DASHBOARD._sanitize_custom_apps([
            {"name": "evil", "url": "javascript:alert(1)"},
            {"name": "data", "url": "data:text/html,x"},
            {"name": "ok", "url": "https://ok.test"},
            {"name": "internal", "url": "/grave/"},
            # The preferences resource drops these on read, so settings must too.
            {"name": "netpath", "url": "//evil.test/"},
            {"name": "space", "url": "/a b"},
            {"name": "backslash", "url": "/a\\b"},
        ])
        self.assertEqual([a["url"] for a in kept], ["https://ok.test", "/grave/"])

    def test_transcripts_with_a_bad_byte_still_yield_usage(self):
        # One stray byte must not crash the usage panel on every poll.
        with tempfile.TemporaryDirectory() as tmp:
            claude, codex = os.path.join(tmp, "t.jsonl"), os.path.join(tmp, "rollout.jsonl")
            line = json.dumps({"type": "assistant", "timestamp": "2026-10-01T00:00:00Z", "requestId": "r",
                               "message": {"id": "m", "model": "claude-x", "usage": {"output_tokens": 5}}})
            pathlib.Path(claude).write_bytes(b'{"junk": "\xff"}\n' + line.encode() + b"\n")
            self.assertEqual(len(list(DASHBOARD.claude_transcript(claude, set()))), 1)
            event = {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 3}}}}
            pathlib.Path(codex).write_bytes(b"\xff\n" + json.dumps(event).encode() + b"\n")
            self.assertEqual(DASHBOARD.codex_rollout(codex)[2], {"input_tokens": 3})

    def test_admin_releases_requires_authorization(self):
        # Regression #47: a read-only tailnet viewer (login not in ALLOWED_USERS)
        # must not be able to run `grave releases` via this endpoint.
        request = urllib.request.Request(
            self.origin + "/api/admin/releases",
            headers={"Tailscale-User-Login": "eve@example.com"})
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=2)
        self.assertEqual(error.exception.code, 403)

    def test_state_withholds_owner_private_data_from_read_only_viewers(self):
        # Regression #47: /api/state leaked open PRs, Linear backlog, agent spend,
        # repo commit subjects, and journal errors to any tailnet viewer. Force
        # developer mode (t3code inactive in CI would take the gaming branch) and
        # stub the collectors so the assertion is deterministic.
        names = ("unit_state", "collect_github", "collect_ci", "collect_linear",
                 "collect_agent_usage", "collect_repos", "collect_journal",
                 "collect_services", "collect_docker", "collect_system",
                 "collect_backups", "collect_tmux")
        saved = {n: getattr(DASHBOARD, n) for n in names}
        DASHBOARD.unit_state = lambda u: {"active": "active"}
        DASHBOARD.collect_github = lambda: {"login": "owner", "prs": [{"title": "secret"}], "error": None}
        DASHBOARD.collect_ci = lambda: {"rows": [{"repo": "x"}]}
        DASHBOARD.collect_linear = lambda: {"configured": True, "issues": [{"title": "secret"}], "error": None}
        DASHBOARD.collect_agent_usage = lambda: {"cost": 42}
        DASHBOARD.collect_repos = lambda: [{"name": "secret-repo"}]
        DASHBOARD.collect_journal = lambda: ["secret error line"]
        DASHBOARD.collect_services = lambda: []
        DASHBOARD.collect_docker = lambda: {"containers": []}
        DASHBOARD.collect_system = lambda: {}
        DASHBOARD.collect_backups = lambda: {"count": 0, "latest": None}
        DASHBOARD.collect_tmux = lambda: []
        try:
            owner = DASHBOARD.state(OWNER)
            viewer = DASHBOARD.state({"Tailscale-User-Login": "eve@example.com"})
        finally:
            for name, fn in saved.items():
                setattr(DASHBOARD, name, fn)
        self.assertEqual(owner["github"]["prs"], [{"title": "secret"}])
        self.assertEqual(owner["repos"], [{"name": "secret-repo"}])
        DASHBOARD.validate_public_state(viewer)
        for key in ("settings", "apps", "repos", "journal", "linear", "usage"):
            self.assertNotIn(key, viewer)

    def test_t3_activity_normalizes_shell_states_without_detail_reads(self):
        saved = {name: getattr(DASHBOARD, name) for name in
                 ("T3_ACTIVITY_URL", "T3_ACTIVITY_ENVIRONMENT", "T3_ACTIVITY_ENVIRONMENT_ID")}
        DASHBOARD.T3_ACTIVITY_URL = "https://mac.ts.net"
        DASHBOARD.T3_ACTIVITY_ENVIRONMENT = "Mac"
        DASHBOARD.T3_ACTIVITY_ENVIRONMENT_ID = "env-1"
        snapshot = {"projects": [{"id": "p", "title": "Grave"}], "threads": [
            {"id": "start", "projectId": "p", "title": "Starting", "modelSelection": {"instanceId": "codex", "model": "gpt"}, "session": {"status": "starting", "providerName": "OpenAI"}},
            {"id": "approval", "projectId": "p", "title": "Approve", "hasPendingApprovals": True, "session": {"status": "running"}},
            {"id": "input", "projectId": "p", "title": "Input", "hasPendingUserInput": True, "modelSelection": {"instanceId": "claude"}},
            {"id": "failed", "projectId": "p", "title": "Fail", "latestTurn": {"state": "error"}},
            {"id": "done", "projectId": "p", "title": "Done", "latestTurn": {"state": "completed"}},
            {"id": "bg", "projectId": "p", "title": "Background", "backgroundLiveness": "working", "latestTurn": {"state": "completed"}, "planProgress": {"step": "tests", "completedSteps": 2, "totalSteps": 3}},
            {"id": "monitor", "projectId": "p", "title": "Monitor", "backgroundLiveness": "monitoring"},
        ]}
        try:
            rows = {row["title"]: row for row in DASHBOARD.normalize_t3_activity(snapshot)}
            DASHBOARD.T3_ACTIVITY_URL = "http://127.0.0.1:4711"
            local_row = DASHBOARD.normalize_t3_activity({
                "projects": [], "threads": [{"id": "local", "latestTurn": {"state": "running"}}]
            })[0]
        finally:
            for name, value in saved.items(): setattr(DASHBOARD, name, value)
        self.assertEqual(rows["Starting"]["phase"], "starting")
        self.assertEqual(rows["Starting"]["provider"], "OpenAI")
        self.assertEqual(rows["Approve"]["phase"], "waiting_approval")
        self.assertEqual(rows["Input"]["phase"], "waiting_input")
        self.assertEqual(rows["Input"]["provider"], "claude")
        self.assertEqual(rows["Fail"]["phase"], "failed")
        self.assertEqual(rows["Done"]["phase"], "completed")
        self.assertEqual(rows["Background"]["liveness"], "working")
        self.assertEqual(rows["Background"]["phase"], "working")
        self.assertEqual(rows["Background"]["plan"]["completed"], 2)
        self.assertEqual(rows["Monitor"]["liveness"], "monitoring")
        self.assertEqual(rows["Done"]["link"], "https://mac.ts.net/threads/env-1/done")
        self.assertEqual(local_row["link"], "/threads/env-1/local")
        result = DASHBOARD._t3_activity_result("ok", list(rows.values()), "2026-09-02T00:00:00Z")
        self.assertEqual(result["product"], "gravedecay")
        self.assertEqual(result["api_version"], 1)
        self.assertEqual(result["counts"], {
            "working": 3, "attention": 2, "failed": 1, "completed": 1, "active": 5,
        })

    def test_t3_protocol_two_widget_projection(self):
        dash = load_dashboard({"T3_ACTIVITY_URL": "http://127.0.0.1:4711",
                               "T3_ACTIVITY_TOKEN": "test", "T3_ACTIVITY_ENVIRONMENT": "Local",
                               "T3_ACTIVITY_ENVIRONMENT_ID": "env"})
        snapshot = {"schemaVersion": 2, "projects": [{"id": "p", "title": "Project"}],
                    "threads": [
                        {"id": "run", "projectId": "p", "status": "idle", "activityRunStatus": "running",
                         "providerInstanceId": "codex", "latestVisibleMessage": {"text": "PRIVATE"}},
                        {"id": "start", "status": "preparing"},
                        {"id": "input", "pendingRuntimeRequest": {"kind": "user_input", "prompt": "PRIVATE"}},
                        {"id": "approval", "status": "waiting", "pendingRuntimeRequest": {"kind": "command"}},
                        {"id": "bg", "status": "completed", "pendingBackgroundTasks": [{"kind": "subagent"}]},
                        {"id": "wait", "status": "waiting", "pendingRuntimeRequest": {"kind": "auth_refresh"}},
                        {"id": "failed", "status": "failed", "lastError": "PRIVATE"},
                        {"id": "done", "status": "completed", "updatedAt": "2021-01-01T00:00:00Z"},
                        {"id": "old", "status": "completed", "settledAt": "2021-01-01T00:00:00Z"},
                        {"id": "archived", "status": "failed", "archivedAt": "2021-01-01T00:00:00Z"},
                        {"id": "idle", "status": "idle"}]}
        with mock.patch.object(dash._T3_OPENER, "open") as fetch:
            fetch.return_value.__enter__.return_value.read.return_value = json.dumps(snapshot).encode()
            result = dash.t3_activity()
            self.assertEqual(dash.t3_activity(), result)
            fetch.assert_called_once()
            request = fetch.call_args.args[0]
            self.assertEqual(request.full_url, "http://127.0.0.1:4711/api/orchestration/shell")
            self.assertEqual(request.get_header("X-t3-orchestration-protocol"), "2")
        self.assertEqual(result["status"], "ok")
        self.assertNotIn("PRIVATE", json.dumps(result))
        self.assertEqual(result["counts"], {"working": 4, "attention": 2, "active": 6,
                                            "completed": 1, "failed": 1})
        rows = {r["link"].split("/")[-1]: r for r in result["threads"]}
        self.assertEqual(rows["run"]["project"], "Project")
        self.assertEqual(rows["run"]["provider"], "codex")
        self.assertEqual(rows["approval"]["phase"], "waiting_approval")
        self.assertEqual(rows["input"]["phase"], "waiting_input")
        self.assertEqual(rows["start"]["phase"], "starting")
        self.assertEqual(rows["wait"]["phase"], "working")

    def test_t3_activity_refuses_redirects_and_oversized_snapshots(self):
        paths = []

        class Redirect(DASHBOARD.BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                self.send_response(302 if len(paths) == 1 else 403)
                self.send_header("Location", "/unexpected")
                self.end_headers()

            def log_message(self, *args):
                pass

        with DASHBOARD.ThreadingHTTPServer(("127.0.0.1", 0), Redirect) as server:
            dash = load_dashboard({"T3_ACTIVITY_URL": f"http://127.0.0.1:{server.server_port}",
                                   "T3_ACTIVITY_TOKEN": "test", "T3_ACTIVITY_ENVIRONMENT": "Local",
                                   "T3_ACTIVITY_ENVIRONMENT_ID": "env"})
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                self.assertEqual(dash.t3_activity()["status"], "unreachable")
                self.assertEqual(paths, ["/api/orchestration/shell"])
            finally:
                server.shutdown()
                thread.join()
        dash._ttl_cache.clear()
        with mock.patch.object(dash._T3_OPENER, "open") as fetch:
            limit = 8 * 1024 * 1024
            response = fetch.return_value.__enter__.return_value
            response.read.return_value = b'{"schemaVersion":2,"threads":[],"projects":[]}'.ljust(limit + 1)
            self.assertEqual(dash.t3_activity()["status"], "unreachable")
            response.read.assert_called_once_with(limit + 1)

    def test_widget_limits_keep_active_threads_before_history(self):
        history = [{"id": str(i), "status": "completed"} for i in range(80)]
        snapshot = {"projects": [], "threads": history + [{"id": "active", "status": "running"}]}
        rows = DASHBOARD.normalize_t3_activity(snapshot)
        self.assertEqual(len(rows), 50)
        self.assertEqual(rows[0]["phase"], "working")
        for thread in history:
            thread.update(title="🪦" * 160, planProgress={"step": "🪦" * 240})
        rows = DASHBOARD.normalize_t3_activity(snapshot)
        result = DASHBOARD._t3_activity_result("ok", rows)
        self.assertLessEqual(len(json.dumps(result)), 131072)
        self.assertEqual(result["counts"]["active"], 1)
        self.assertEqual(result["counts"]["completed"], len(rows) - 1)

    def test_t3_activity_handles_auth_timeout_stale_and_absent_fields(self):
        saved = {name: getattr(DASHBOARD, name) for name in
                 ("T3_ACTIVITY_URL", "T3_ACTIVITY_TOKEN", "T3_ACTIVITY_ENVIRONMENT", "T3_ACTIVITY_ENVIRONMENT_ID", "T3_ACTIVITY_STALE", "time")}
        DASHBOARD.T3_ACTIVITY_URL = "http://127.0.0.1:4711"
        DASHBOARD.T3_ACTIVITY_TOKEN = "read-only"
        DASHBOARD.T3_ACTIVITY_ENVIRONMENT = "Local"
        DASHBOARD.T3_ACTIVITY_ENVIRONMENT_ID = "env"
        DASHBOARD.T3_ACTIVITY_STALE = 30
        class Clock:
            time = staticmethod(lambda: 1000)
            strptime = staticmethod(__import__("time").strptime)
            monotonic = staticmethod(__import__("time").monotonic)
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, *args): return b'{"updatedAt":"1970-01-01T00:00:00Z","projects":[],"threads":[{}]}'
        original = DASHBOARD._T3_OPENER.open
        try:
            DASHBOARD.time = Clock
            DASHBOARD._ttl_cache.pop("t3-activity", None)
            DASHBOARD._T3_OPENER.open = lambda request, timeout: Response()
            self.assertEqual(DASHBOARD.t3_activity()["status"], "stale")
            DASHBOARD._ttl_cache.pop("t3-activity", None)
            DASHBOARD._T3_OPENER.open = lambda request, timeout: (_ for _ in ()).throw(
                urllib.error.HTTPError(request.full_url, 401, "no", {}, None))
            self.assertEqual(DASHBOARD.t3_activity()["status"], "unauthorized")
            DASHBOARD._ttl_cache.pop("t3-activity", None)
            DASHBOARD._T3_OPENER.open = lambda request, timeout: (_ for _ in ()).throw(TimeoutError())
            self.assertEqual(DASHBOARD.t3_activity()["status"], "unreachable")
            DASHBOARD._ttl_cache.pop("t3-activity", None)
            DASHBOARD._T3_OPENER.open = lambda request, timeout: Response()
            Response.read = lambda self, *args: b'{"updatedAt":"not-a-time","projects":{},"threads":[]}'
            self.assertEqual(DASHBOARD.t3_activity()["status"], "unreachable")
            DASHBOARD._ttl_cache.pop("t3-activity", None)
            Response.read = lambda self, *args: b'{"updatedAt":"1970-01-01T00:00:00Z","projects":[],"threads":[{"session":"malformed"}]}'
            self.assertEqual(DASHBOARD.t3_activity()["status"], "unreachable")
        finally:
            DASHBOARD._T3_OPENER.open = original
            for name, value in saved.items(): setattr(DASHBOARD, name, value)
            DASHBOARD._ttl_cache.pop("t3-activity", None)
        self.assertNotIn("t3_activity", DASHBOARD.summary())

    def test_t3_activity_workspace_header_requires_a_validated_backend(self):
        single = load_dashboard({"GRAVEDECAY_ALLOWED_USERS": "owner@example.com"})
        single.t3_activity = lambda: {"status": "ok", "threads": [{"title": "private"}]}
        server = single.ThreadingHTTPServer(("127.0.0.1", 0), single.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        origin = f"http://127.0.0.1:{server.server_port}"
        try:
            untrusted = urllib.request.Request(origin + "/api/t3-activity", headers={
                "Tailscale-User-Login": "eve@example.com", "X-Grave-Workspace": "eve"})
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(untrusted, timeout=2)
            self.assertEqual(error.exception.code, 403)
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=2)
        workspace = load_dashboard({"GRAVEDECAY_ALLOWED_USERS": "owner@example.com",
                                    "GRAVEDECAY_BACKEND_TOKEN": "a" * 64})
        workspace.t3_activity = lambda: {"status": "ok", "threads": [{"title": "private"}]}
        server = workspace.ThreadingHTTPServer(("127.0.0.1", 0), workspace.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        origin = f"http://127.0.0.1:{server.server_port}"
        try:
            trusted = urllib.request.Request(origin + "/api/t3-activity", headers={
                "X-Grave-Workspace": "eve", "X-Grave-Backend-Token": "a" * 64})
            with urllib.request.urlopen(trusted, timeout=2) as response:
                self.assertEqual(json.loads(response.read())["threads"][0]["title"], "private")
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=2)

    def test_collect_repos_is_ttl_cached(self):
        # Regression #48: collect_repos forks 3 git procs per repo on every
        # /api/state poll; it must go through the same TTL cache as the other
        # collectors. A cache hit returns the same object it stored.
        DASHBOARD._ttl_cache.pop("repos", None)
        first = DASHBOARD.collect_repos()
        self.assertIn("repos", DASHBOARD._ttl_cache)
        self.assertIs(DASHBOARD.collect_repos(), first)

    def _stub_proc_stat(self, samples):
        """Feed collect_cpu canned /proc/stat snapshots, restoring the real
        reader and the module's sampling state afterwards."""
        state = (DASHBOARD._cpu_prev, DASHBOARD._cpu_prev_t, DASHBOARD._cpu_last,
                 DASHBOARD._read_proc_stat)

        def restore():
            (DASHBOARD._cpu_prev, DASHBOARD._cpu_prev_t,
             DASHBOARD._cpu_last, DASHBOARD._read_proc_stat) = state
        self.addCleanup(restore)
        calls = []
        DASHBOARD._read_proc_stat = lambda: (calls.append(1), samples.pop(0))[1]
        return calls

    def test_cpu_usage_reports_one_percentage_per_logical_core(self):
        # The CPU tile draws every core, so /api/state carries a percentage per
        # logical cpu in index order (cpu10 after cpu1, not next to it). Ticks
        # are (idle, total): cpu0 goes fully idle, cpu1 pegs, cpu10 sits at half.
        self._stub_proc_stat([
            {"cpu": (100, 200), "cpu0": (50, 100), "cpu1": (50, 100), "cpu10": (50, 100)},
            {"cpu": (250, 600), "cpu0": (150, 200), "cpu1": (50, 200), "cpu10": (100, 200)},
        ])
        DASHBOARD._cpu_prev_t = 0.0      # first call primes the previous sample
        DASHBOARD.collect_cpu()
        DASHBOARD._cpu_prev_t = 0.0      # second one measures the window
        cpu = DASHBOARD.collect_cpu()
        self.assertEqual(cpu["cores"], [0.0, 100.0, 50.0])
        self.assertEqual(cpu["pct"], 62.5)

    def test_cpu_usage_replays_the_last_reading_inside_the_sample_window(self):
        # Utilisation is a rate: two clients polling at once would otherwise
        # diff a ~0 ms window and read pure noise.
        calls = self._stub_proc_stat([{"cpu": (1, 2)}])
        DASHBOARD._cpu_last = {"pct": 12.5, "cores": [12.5]}
        DASHBOARD._cpu_prev_t = time.monotonic()
        self.assertEqual(DASHBOARD.collect_cpu(), {"pct": 12.5, "cores": [12.5]})
        self.assertEqual(calls, [])

    def _send_with_site(self, path, method, site, data=None):
        body = json.dumps(data).encode() if data is not None else None
        headers = {"Sec-Fetch-Site": site, **OWNER}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.origin + path, data=body,
                                         method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=2) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()

    def test_state_changing_routes_reject_cross_site_requests(self):
        # Regression #46 (CSRF): the GET action runner and the POSTs must refuse
        # cross-site requests, even though the ambient Tailscale identity is valid.
        code, body = self._send_with_site("/api/action-stream?action=reboot", "GET", "cross-site")
        self.assertEqual(code, 403)
        self.assertIn("cross-site", body)
        code, _ = self._send_with_site("/api/session-kill", "POST", "cross-site", {"name": "x"})
        self.assertEqual(code, 403)
        # another *.ts.net box is same-site, not same-origin — also refused
        code, _ = self._send_with_site("/api/session-kill", "POST", "same-site", {"name": "x"})
        self.assertEqual(code, 403)

    def test_same_origin_requests_pass_the_csrf_gate(self):
        # same-origin (the dashboard's own fetch) reaches the handler's own
        # validation rather than being refused as cross-site.
        code, body = self._send_with_site("/api/action-stream?action=__nope__", "GET", "same-origin")
        self.assertEqual(code, 400)
        self.assertIn("unknown action", body)
        code, body = self._send_with_site("/api/session-kill", "POST", "same-origin", {"name": "!!bad!!"})
        self.assertEqual(code, 400)
        self.assertIn("bad session name", body)

    def test_offline_shell_contains_no_machine_state(self):
        with self.get("/offline.html") as response:
            page = response.read().decode()
        self.assertIn("Tailscale", page)
        self.assertNotIn("api/state", page)
        self.assertNotIn("BOOT", page)

    def test_compact_layout_reflows_instead_of_clipping(self):
        page = DASHBOARD.PAGE
        self.assertIn("@media(max-width:520px)", page)
        self.assertIn("@media(max-width:500px)", page)
        self.assertIn(".panel table,.panel tbody,.panel tr,.panel td{display:block", page)
        self.assertIn("table,tbody,tr,td{display:block", page)
        self.assertIn("height:100dvh", page)
        self.assertNotIn("html{-webkit-text-size-adjust:100%;overflow-x:hidden}", page)
        self.assertIn("id=\"connection\"", page)

    def test_self_upgrade_is_detached_from_the_dashboard_service(self):
        command = DASHBOARD.ACTIONS["update-grave"]
        self.assertIn("--no-block", command)
        self.assertEqual(command[-1], "gravedecay-upgrade.service")
        self.assertIn('id="update-open"', DASHBOARD.PAGE)
        self.assertNotIn('data-act="update-grave"', DASHBOARD.PAGE)
        unit = (ROOT / "systemd/gravedecay-upgrade.service.tmpl").read_text()
        self.assertIn("Type=oneshot", unit)
        self.assertIn("ExecStart=@GRAVE_BIN@ upgrade", unit)
        selected = (ROOT / "systemd/gravedecay-upgrade@.service.tmpl").read_text()
        self.assertIn("ExecStart=@GRAVE_BIN@ upgrade --tag %i", selected)
        self.assertIn('id="grave-release"', DASHBOARD.PAGE)
        self.assertIn('id="install-grave-release"', DASHBOARD.PAGE)
        self.assertIn('p == "/api/admin/releases"', pathlib.Path(
            ROOT / "dashboard/gravedecay.py").read_text())

    def test_release_upgrade_validates_and_queues_a_detached_instance(self):
        calls = []
        original = DASHBOARD.sh
        DASHBOARD.sh = lambda cmd, timeout=10: (calls.append(cmd) or (0, "", ""))
        try:
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.post("/api/admin/upgrade", {"tag": "v0.5.0;reboot"})
            self.assertEqual(error.exception.code, 400)
            self.assertEqual(calls, [])
            with self.post("/api/admin/upgrade", {"tag": "v0.5.0"}) as response:
                payload = json.loads(response.read())
            self.assertTrue(payload["ok"])
            with self.post("/api/admin/upgrade", {"channel": "configured"}) as response:
                self.assertEqual(response.status, 200)
            with self.assertRaises(urllib.error.HTTPError):
                self.post("/api/admin/upgrade", {"tag": "v0.5.0", "channel": "edge"})
        finally:
            DASHBOARD.sh = original
        self.assertEqual(calls, [["sudo", "-n", "systemctl", "--no-block", "start", unit]
                                for unit in ("gravedecay-upgrade@v0.5.0.service", "gravedecay-upgrade.service")])

    def test_update_status_is_owner_only_and_checks_loaded_dashboard(self):
        original, shell = DASHBOARD.sh, DASHBOARD.SHELL_ID
        DASHBOARD.sh = lambda cmd, timeout=10: (0, '{"state":"ok","attempt":"one"}', "")
        try:
            with self.assertRaises(urllib.error.HTTPError) as denied:
                urllib.request.urlopen(self.origin + "/api/admin/update-status")
            self.assertEqual(denied.exception.code, 403)
            request = urllib.request.Request(self.origin + "/api/admin/update-status",
                                            headers={"Tailscale-User-Login": "owner@example.test"})
            with urllib.request.urlopen(request) as response:
                result = json.load(response)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertTrue(result["dashboard_current"])
            DASHBOARD.SHELL_ID = "old-shell"
            with urllib.request.urlopen(request) as response:
                self.assertFalse(json.load(response)["dashboard_current"])
        finally:
            DASHBOARD.sh, DASHBOARD.SHELL_ID = original, shell

    def test_session_capture_validates_name_and_targets_exactly(self):
        # Issue #104: the universal copy path. Names are charset-gated (same
        # rule as kill) and the tmux target uses =name so a session named
        # "claude" can never prefix-match "claude-yolo"'s scrollback.
        calls = []
        original = DASHBOARD.sh
        DASHBOARD.sh = lambda cmd, timeout=10: (calls.append(cmd) or (0, "line1\nline2", ""))
        try:
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.post("/api/session-capture", {"name": "bad name; rm -rf"})
            self.assertEqual(error.exception.code, 400)
            self.assertEqual(calls, [])
            with self.post("/api/session-capture", {"name": "claude"}) as response:
                payload = json.loads(response.read())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["output"], "line1\nline2")
        finally:
            DASHBOARD.sh = original
        self.assertEqual(calls, [["tmux", "-L", DASHBOARD.TMUX_SOCKET, "capture-pane",
                                  "-p", "-J", "-t", "=claude", "-S", "-2000"]])

    def test_session_copy_ui_and_iframe_clipboard_delegation(self):
        # The 📋 capture dialog must exist and be wired, and the app modal
        # iframe must delegate clipboard permissions — an embedded terminal
        # cannot write the clipboard without it (issue #104).
        page = DASHBOARD.PAGE
        self.assertIn('allow="clipboard-read; clipboard-write"', page)
        self.assertIn('id="capture-dlg"', page)
        self.assertIn("api/session-capture", page)
        self.assertIn("data-capture=", page)

    def test_term_units_serve_the_clipboard_frontend(self):
        # Stock packaged ttyd (1.7.7) drops OSC 52 — every terminal unit must
        # serve the raise.sh-built frontend, and doctor must enforce it
        # (docs/TERMINAL.md).
        for unit in ("gravedecay-term.service.tmpl", "gravedecay-term@.service.tmpl"):
            self.assertIn("-I @GRAVE_ROOT@/web/term/index.html",
                          (ROOT / "systemd" / unit).read_text(), unit)
        self.assertIn("gravedecay-term-frontend",
                      (ROOT / "web/term/index.tmpl.html").read_text())
        app = (ROOT / "web/term/app.js").read_text()
        self.assertIn("registerOscHandler(52", app)
        self.assertIn("if (b64 === '?') return true;", app)  # never leak clipboard reads
        self.assertIn("gravedecay-term-frontend", (ROOT / "bin/grave").read_text())
        self.assertIn("web/term/index.html", (ROOT / "raise.sh").read_text())


if __name__ == "__main__":
    unittest.main()

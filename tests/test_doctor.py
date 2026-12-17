import pathlib
import re
import subprocess
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
GRAVE = (ROOT / "bin/grave").read_text()
RAISE = (ROOT / "raise.sh").read_text()


class DoctorContractTests(unittest.TestCase):
    def test_review_card_and_diff_route_are_checked_together(self):
        # Night Shift M3: a verdict nobody can see is worth nothing, so doctor
        # requires the installed shell to carry the card and the dashboard the
        # diff route it links to.
        self.assertIn('check "overnight review card installed" dashboard_review_card_ok', GRAVE)
        self.assertIn("grep -q 'data-verdict=' \"$GRAVE_ROOT/scripts/dashboard-static/index.html\"", GRAVE)
        self.assertIn("grep -q '\"/api/run-diff\"' \"$GRAVE_ROOT/scripts/gravedecay.py\"", GRAVE)

    def test_doctor_pages_on_state_change_and_levels_warn_before_failing(self):
        # Checkmk-style: WARN passes and never pages; a CRIT or failing check
        # pages once per change of the failing set, and once on recovery.
        helpers = "\n".join(re.search(rf"^{name}\(\) \{{.*?^\}}", GRAVE, re.S | re.M).group(0)
                             for name in ("fail", "levels", "doctor_page"))
        with tempfile.TemporaryDirectory() as root:
            (pathlib.Path(root) / "logs").mkdir()
            script = helpers + """
ok() { :; }; bad() { :; }; warn() { WARNINGS=$((WARNINGS+1)); }
cmd_notify() { local p=default; [[ "$*" == *"--priority high"* ]] && p=high; printf '%s %s\\n' "$p" "${@: -2:1}" >> "$GRAVE_ROOT/pages"; exit 0; }
run() { FAILURES=0; WARNINGS=0; FAILED=""; "$@"; doctor_page; echo "$FAILURES $WARNINGS"; }
GRAVE_ROOT="$1"; HOSTNAME=box
run levels disk 80 85 95
run levels disk 90 85 95
run levels disk 96 85 95
run levels disk 97 85 95
run eval 'levels disk 97 85 95; fail other'
run levels disk 50 85 95
run levels disk 50 85 95
"""
            out = subprocess.run(["bash", "-c", script, "t", root], capture_output=True, text=True, check=True).stdout
            self.assertEqual(out.split("\n")[:7], ["0 0", "0 1", "1 0", "1 0", "2 0", "0 0", "0 0"])
            pages = (pathlib.Path(root) / "pages").read_text().splitlines()
            self.assertEqual(pages, ["high doctor: 1 check(s) failed", "high doctor: 2 check(s) failed",
                                     "default doctor: recovered"])
        self.assertIn("(( no_page )) || doctor_page", GRAVE)

    def test_firewall_check_requires_default_deny_not_just_running(self):
        # Regression #55: a running firewall that defaults to allow-in still
        # violates the 127.0.0.1+tailnet boundary. The check must assert the
        # default-deny policy, not merely "Status: active".
        self.assertIn('grep -qE "Default: (deny|reject) \\(incoming\\)"', GRAVE)
        self.assertIn("--get-default-zone", GRAVE)
        self.assertNotIn('if command -v ufw >/dev/null; then sudo ufw status | grep -q "Status: active"', GRAVE)

    def test_reboot_readiness_does_not_fail_gaming_boot_mode(self):
        # Regression #56: `grave bootmode gaming` disables DEV_SERVICES on
        # purpose, so their enablement is the boot-mode toggle — not a
        # reboot-readiness invariant. Only ALWAYS_ON is hard-checked; DEV_SERVICES
        # is reported.
        self.assertNotIn('for u in "${ALWAYS_ON[@]}" "${DEV_SERVICES[@]}"; do', GRAVE)
        self.assertIn('for u in "${ALWAYS_ON[@]}"; do', GRAVE)
        self.assertIn('for u in "${DEV_SERVICES[@]}"; do', GRAVE)
        self.assertIn("boot mode: gaming", GRAVE)

    def test_gamewatch_doctor_only_hard_fails_when_unit_installed(self):
        # A partial/legacy install can still have a stale flag without the now-
        # universal watcher unit. Give an actionable message instead of bare
        # active/enabled failures; `gamewatch on` also refuses without the unit.
        self.assertIn("systemctl cat gravedecay-gamewatch.service >/dev/null 2>&1", GRAVE)
        self.assertIn("gravedecay-gamewatch.service not installed", GRAVE)

    def test_raise_installs_optional_gamewatch_on_every_host(self):
        # Gaming is optional policy, not a host-profile capability. Generic dev
        # boxes default off but must be able to opt in without re-profiling.
        self.assertIn('step "Optional game-mode watcher"', RAISE)
        self.assertIn('enable_restart gravedecay-gamewatch', RAISE)
        self.assertNotIn('if [[ "$IMMUTABLE" == 1 || "$PROFILE" == steam-machine ]]; then', RAISE)

    def test_doctor_compares_the_running_shell_to_the_installed_file(self):
        # The PWA page left gravedecay.py; a stale index.html is the same
        # class of bug as a stale Python process. healthz.shell is the
        # import-time sha256 of that file, matching sha256sum on disk.
        self.assertIn('check "dashboard serving installed shell"', GRAVE)
        self.assertIn("dashboard-static/index.html", GRAVE)
        self.assertIn("jq -r .shell", GRAVE)

    def test_mobile_navigation_check_rejects_incomplete_installs(self):
        function = re.search(r"dashboard_layout_ok\(\) \{.*?^\}", GRAVE, re.S | re.M).group(0)
        current = (ROOT / "dashboard/static/index.html").read_text()
        with tempfile.TemporaryDirectory() as directory:
            shell = pathlib.Path(directory) / "scripts/dashboard-static/index.html"
            shell.parent.mkdir(parents=True)
            def check(content):
                shell.write_text(content)
                return subprocess.run(["bash", "-c", function + '\nGRAVE_ROOT="$1"; dashboard_layout_ok',
                                       "check", directory], capture_output=True).returncode
            self.assertEqual(check(current), 0)
            self.assertNotEqual(check(current.replace('id="configuration"', 'id="legacy-settings"')), 0)
            self.assertNotEqual(check(current.replace('aria-label="Dashboard"', 'aria-label="Legacy"')), 0)
            self.assertNotEqual(check(current.replace('id="keeper"', 'id="crypt"')), 0)

    def test_doctor_compares_the_worker_stamp_to_the_installed_offline_page(self):
        # sw.js embeds a digest of offline.html in its cache name; a mismatch
        # means installed PWAs still pre-cache an outdated offline page.
        self.assertIn('check "dashboard serving installed offline page"', GRAVE)
        self.assertIn("dashboard-static/offline.html", GRAVE)
        self.assertIn("jq -r .sw", GRAVE)

    def test_doctor_checks_the_versioned_summary_contract(self):
        self.assertIn('check "dashboard summary API contract"', GRAVE)
        self.assertIn('/api/v1/summary', GRAVE)
        self.assertIn('.product == \\"gravedecay\\" and .api_version == 1', GRAVE)

    def test_doctor_checks_that_tracked_edits_will_not_block_upgrade(self):
        self.assertIn('upgrade_tracked_status()', GRAVE)
        self.assertIn('status --short --untracked-files=no', GRAVE)
        self.assertIn('check "gravedecay upgrade checkout has no tracked changes" upgrade_checkout_clean', GRAVE)

    def test_t3_activity_doctor_keeps_the_source_boundary_and_bearer_off_argv(self):
        self.assertIn('t3_activity_configured()', GRAVE)
        self.assertIn('127\\.0\\.0\\.1|localhost', GRAVE)
        self.assertIn('\\.ts\\.net', GRAVE)
        probe = re.search(r"^t3_activity_ok\(\) \{.*?^\}", GRAVE, re.S | re.M).group(0)
        self.assertIn('--header @-', probe)
        self.assertIn('X-T3-Orchestration-Protocol: 2', probe)
        self.assertIn('(.threads | type == "array")', probe)
        self.assertNotIn('curl -fsS --max-time 3 -H "Authorization: Bearer $token"', GRAVE)
        self.assertIn('if [[ -e "$T3_ACTIVITY_ENV" ]]; then', GRAVE)
        self.assertIn('check "T3 activity configuration valid" t3_activity_configured', GRAVE)
        self.assertIn('check "T3 activity automatic renewal" t3_activity_renewal_ok', GRAVE)
        self.assertIn('--local-request /api/auth-check', GRAVE)

    def test_workspace_doctor_runs_through_the_root_helper(self):
        # Regression #45: run unprivileged the workspace doctor hits root-owned
        # 0700 paths and fails on a healthy box. Route it through sudo like every
        # other `grave users` operation.
        self.assertIn('workspace_doctor_ok; then ok "workspace registry and ownership"', GRAVE)
        self.assertIn('report=$(sudo -n "$0" __users doctor 2>&1) && return', GRAVE)
        self.assertNotIn('"$(dirname "$0")/grave-workspaces" doctor', GRAVE)

    def test_multi_user_doctor_enforces_the_root_loopback_boundary(self):
        self.assertIn('check "multi-user loopback boundary active"', GRAVE)
        self.assertIn('check "multi-user loopback boundary enabled"', GRAVE)
        self.assertIn('check "identity gateway enabled"', GRAVE)
        self.assertIn('check "multi-user loopback boundary rules"', GRAVE)
        self.assertIn('check "legacy T3 disabled"', GRAVE)
        self.assertIn('check "legacy terminal disabled"', GRAVE)
        self.assertIn('__boundary-status', GRAVE)
        self.assertIn('"${MULTI_USER:-0}" == 1 && "$u" == gravedecay-term', GRAVE)

    def test_legacy_disable_checks_execute_shell_negation(self):
        for name, unit in (("legacy_t3_disabled", "t3code"),
                           ("legacy_terminal_disabled", "gravedecay-term")):
            body = re.search(rf"^{name}\(\) \{{.*?^\}}", GRAVE, re.S | re.M).group(0)
            disabled = subprocess.run(["bash", "-c", f"systemctl() {{ return 1; }}\n{body}\n{name}"], capture_output=True)
            enabled = subprocess.run(["bash", "-c", f"systemctl() {{ return 0; }}\n{body}\n{name}"], capture_output=True)
            self.assertEqual(disabled.returncode, 0, unit)
            self.assertNotEqual(enabled.returncode, 0, unit)


class UpgradeReadinessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = pathlib.Path(self.tmp.name) / "checkout with spaces"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.repo / "tracked.txt").write_text("original\n")
        self.git("add", "tracked.txt")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                 "commit", "-qm", "initial")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True)

    def readiness(self):
        helpers = "\n".join(
            re.search(rf"^{name}\(\) \{{.*?^\}}", GRAVE, re.S | re.M).group(0)
            for name in ("upgrade_tracked_status", "upgrade_checkout_clean")
        )
        # Doctor invokes predicates in an if-condition, where errexit cannot
        # propagate a failed git command for us. Exercise that exact context.
        return subprocess.run(
            ["bash", "-eu", "-c", helpers + '\nREPO_DIR="$1"\n'
             'if upgrade_checkout_clean; then exit 0; else exit 1; fi',
             "doctor-test", str(self.repo)], capture_output=True, text=True,
        )

    def test_clean_checkout_and_untracked_directory_are_ready(self):
        self.assertEqual(self.readiness().returncode, 0)
        (self.repo / "notes").mkdir()
        (self.repo / "notes/local.txt").write_text("keep me\n")
        self.assertEqual(self.readiness().returncode, 0)

    def test_unstaged_and_staged_edits_are_not_ready(self):
        (self.repo / "tracked.txt").write_text("edited\n")
        self.assertNotEqual(self.readiness().returncode, 0)
        self.git("add", "tracked.txt")
        self.assertNotEqual(self.readiness().returncode, 0)

    def test_missing_checkout_is_not_ready(self):
        self.repo = self.repo / "missing"
        self.assertNotEqual(self.readiness().returncode, 0)

    def test_git_status_failure_is_not_ready(self):
        # Keep .git present so this reaches Git, which returns no status stdout
        # on failure. Empty stdout must not be mistaken for a clean checkout.
        (self.repo / ".git/HEAD").unlink()
        result = self.readiness()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fatal:", result.stderr)


if __name__ == "__main__":
    unittest.main()

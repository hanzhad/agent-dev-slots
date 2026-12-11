import json
import os
import pty
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import unittest

if os.path.dirname(__file__) not in sys.path:
    sys.path.insert(0, os.path.dirname(__file__))

from engine_stub import FORBIDDEN_STUB, SSH_FORBIDDEN_TOOLS
from harness import (
    DevContainerTestCase,
    OWNER_PORTS,
    PROJECT_PREFIX,
    REPO_ROOT,
    SLOT_PORT_BLOCK,
    project_env_text,
    slot_port,
    wait_until,
)

MAIN_ENV = (
    "GIT_USER_NAME=demo-agent\n"
    "GIT_USER_EMAIL=demo-agent@example.com\n"
)
EXPOSE_LIB = os.path.join(REPO_ROOT, "lib", "expose.sh")
THIN = os.path.join(REPO_ROOT, "scripts", "dev-container-thin")
GLOBAL = os.path.join(REPO_ROOT, "scripts", "dev-container-global")


class TestExposePureCore(unittest.TestCase):
    """Pure Core unit tests for lib/expose.sh."""

    def test_expose_lib_defines_required_pure_core_functions(self):
        self.assertTrue(os.path.isfile(EXPOSE_LIB), f"missing {EXPOSE_LIB}")
        probe = subprocess.run(
            [
                "bash",
                "-c",
                '. "$1" && declare -F expose_parse_target >/dev/null && declare -F expose_candidate_ports >/dev/null',
                "test",
                EXPOSE_LIB,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
        )
        self.assertEqual(
            probe.returncode,
            0,
            f"expose_parse_target/expose_candidate_ports missing in {EXPOSE_LIB}: {probe.stderr.decode()}",
        )

    def test_expose_parse_target_table(self):
        self.assertTrue(os.path.isfile(EXPOSE_LIB), f"missing {EXPOSE_LIB}")
        probe = subprocess.run(
            ["bash", "-c", '. "$1" && declare -F expose_parse_target >/dev/null', "test", EXPOSE_LIB],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr.decode())

        valid_cases = [
            ("3000", "127.0.0.1 3000"),
            ("1", "127.0.0.1 1"),
            ("80", "127.0.0.1 80"),
            ("65535", "127.0.0.1 65535"),
            ("app:3000", "app 3000"),
            ("vite-dev:5173", "vite-dev 5173"),
            ("api_v2:8080", "api_v2 8080"),
            ("db.primary:5432", "db.primary 5432"),
        ]
        for raw, expected in valid_cases:
            with self.subTest(valid=raw):
                res = subprocess.run(
                    ["bash", "-c", '. "$1" && expose_parse_target "$2"', "test", EXPOSE_LIB, raw],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=15,
                )
                self.assertEqual(res.returncode, 0, res.stderr.decode())
                self.assertEqual(res.stdout.decode().strip(), expected)

        invalid_cases = [
            "",
            "0",
            "-1",
            "65536",
            "70000",
            "abc",
            "3000 ",
            ":3000",
            "app:",
            "app:0",
            "app:65536",
            "app:-1",
            "app:abc",
            "a:b:3000",
            "-bad:3000",
            ".bad:3000",
            "app/x:3000",
            "app 3000",
        ]
        for raw in invalid_cases:
            with self.subTest(invalid=raw):
                res = subprocess.run(
                    ["bash", "-c", '. "$1" && expose_parse_target "$2"', "test", EXPOSE_LIB, raw],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=15,
                )
                self.assertNotEqual(res.returncode, 0, f"{raw!r} was accepted: {res.stdout.decode()!r}")


class TestExposePlanEngine(DevContainerTestCase):

    def _acquire(self, holder="expose-holder", project_env=None):
        self.harness.build_fixture_repo(with_parent_env=MAIN_ENV, project_env=project_env)
        res = self.harness.run("acquire", "--for", holder, "--as", "Agent [exp1]")
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        return self.harness.acquired_slot_name(res)

    @staticmethod
    def _kv(text):
        out = {}
        host_ports = []
        for line in text.splitlines():
            if "=" in line:
                k, _, v = line.partition("=")
                if k == "host_port":
                    host_ports.append(int(v))
                else:
                    out[k] = v
        out["host_ports"] = host_ports
        return out

    @staticmethod
    def _ports_in_text(text):
        return {int(m) for m in re.findall(r"\b(\d{1,5})\b", text)}

    def test_expose_plan_resolves_app_cid_selects_bridge_port_and_stamps_activity(self):
        since = 1700000000
        self.harness.set_now(since)
        name = self._acquire("expose-holder")
        sid = self.harness.slot_project_of(name)
        idx = int(name.rsplit("-", 1)[1])

        self.harness.set_now(since + 45)
        res_local = self.harness.run("expose-plan", name, "3000", "--for", "expose-holder")
        self.assertEqual(res_local.returncode, 0, res_local.stderr.decode())
        out_local = res_local.stdout.decode()
        kv_local = self._kv(out_local)

        self.assertTrue(kv_local.get("app_cid"), out_local)
        self.assertTrue(str(kv_local.get("bridge_port", "")).isdigit(), out_local)
        self.assertEqual(kv_local.get("target_host"), "127.0.0.1")
        self.assertEqual(kv_local.get("target_port"), "3000")

        unused_block = {slot_port(idx, k) for k in range(3, SLOT_PORT_BLOCK)}
        self.assertTrue(set(kv_local["host_ports"]) & unused_block, out_local)
        self.assertNotIn(slot_port(idx, 1), kv_local["host_ports"])
        self.assertNotIn(slot_port(idx, 2), kv_local["host_ports"])

        act_file = os.path.join(self.harness.state_dir, "activity", f"{sid}.run")
        self.assertTrue(os.path.isfile(act_file))
        with open(act_file, encoding="utf-8") as handle:
            self.assertEqual(handle.read().strip(), str(since + 45))

        res_svc = self.harness.run("expose-plan", name, "api:8080")
        self.assertEqual(res_svc.returncode, 0, res_svc.stderr.decode())
        kv_svc = self._kv(res_svc.stdout.decode())
        self.assertTrue(kv_svc.get("app_cid"))
        self.assertTrue(str(kv_svc.get("bridge_port", "")).isdigit())
        self.assertEqual(kv_svc.get("target_host"), "api")
        self.assertEqual(kv_svc.get("target_port"), "8080")
        self.assertTrue(set(kv_svc["host_ports"]) & unused_block)

    def test_expose_plan_refuses_stopped_container(self):
        name = self._acquire("expose-stopped")
        self.harness.mark_stopped(name)
        res = self.harness.run("expose-plan", name, "3000")
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn("Usage:", res.stderr.decode())

    def test_expose_plan_refuses_invalid_slot_lease_holder_or_target(self):
        limits_path = os.path.join(self.harness.state_dir, "limits.json")
        with open(limits_path, "w", encoding="utf-8") as handle:
            json.dump({"machine_max": 20, "idle_limit": 60}, handle)

        since = 1700000000
        self.harness.set_now(since)
        name = self._acquire("real-holder")

        def assert_refused(*args):
            res = self.harness.run("expose-plan", *args)
            err = res.stderr.decode()
            self.assertNotEqual(res.returncode, 0, f"{args}: {res.stdout.decode() + err}")
            self.assertNotIn("Usage:", err, args)
            self.assertTrue(err.strip(), args)

        assert_refused("slot-99", "3000")
        assert_refused(name, "3000", "--for", "wrong-holder")
        assert_refused(name, "3000", "--for")
        for bad_target in ("0", "65536", ":3000", "app:", "abc", "-bad:3000"):
            assert_refused(name, bad_target)

        other = self.harness.__class__()
        self.addCleanup(other.cleanup)
        shutil.rmtree(other.state_dir)
        shutil.rmtree(other.docker_state)
        other.state_dir = self.harness.state_dir
        other.docker_state = self.harness.docker_state
        other.docker_log = self.harness.docker_log
        other.fixture_repo = os.path.join(other.tmp, "other-repo")
        other.build_fixture_repo(
            with_parent_env="GIT_USER_NAME=other-agent\nGIT_USER_EMAIL=other-agent@example.com\n",
            project_env=project_env_text(PROJECT="other"),
        )
        subprocess.run(
            [other.real_git_bin, "-C", other.fixture_repo, "remote", "set-url", "origin", "https://example.invalid/other.git"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        other_res = other.run("expose-plan", name, "3000")
        self.assertNotEqual(other_res.returncode, 0)
        self.assertNotIn("Usage:", other_res.stderr.decode())

        self.harness.set_now(since + 60)
        assert_refused(name, "3000")

        self.harness.set_now(since + 10)
        lease_path = self.harness.lease_path(name)
        with open(lease_path, encoding="utf-8") as handle:
            lease_data = json.load(handle)
        with open(lease_path, "w", encoding="utf-8") as handle:
            json.dump(dict(lease_data, setup="creating", pid=os.getpid()), handle)
        assert_refused(name, "3000")

        os.remove(lease_path)
        assert_refused(name, "3000")

        parked_path = self.harness.parked_path(name)
        os.makedirs(os.path.dirname(parked_path), exist_ok=True)
        with open(parked_path, "w", encoding="utf-8") as handle:
            json.dump({"holder": "real-holder", "project": self.harness.slot_project_of(name), "since": since, "reason": "dirty"}, handle)
        assert_refused(name, "3000")

    def test_expose_plan_excludes_forbidden_ports_and_refuses_exhausted_block(self):
        forbidden = list(OWNER_PORTS.values()) + [str(slot_port(1, 3)), str(slot_port(1, 4))]
        name = self._acquire(
            "forb-holder",
            project_env=project_env_text(SLOT_FORBIDDEN_PORTS=" ".join(forbidden)),
        )
        res = self.harness.run("expose-plan", name, "3000")
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        nums = self._ports_in_text(res.stdout.decode())
        self.assertNotIn(slot_port(1, 3), nums)
        self.assertNotIn(slot_port(1, 4), nums)
        allowed = {slot_port(1, k) for k in range(5, SLOT_PORT_BLOCK)}
        self.assertTrue(nums & allowed, res.stdout.decode())

        all_forbidden = list(OWNER_PORTS.values()) + [str(slot_port(1, k)) for k in range(3, SLOT_PORT_BLOCK)]
        with open(os.path.join(self.harness.fixture_repo, "project.env"), "w", encoding="utf-8") as handle:
            handle.write(project_env_text(SLOT_FORBIDDEN_PORTS=" ".join(all_forbidden)))
        exhausted = self.harness.run("expose-plan", name, "3000")
        self.assertNotEqual(exhausted.returncode, 0, exhausted.stdout.decode())
        self.assertNotIn("Usage:", exhausted.stderr.decode())

        sixteen_names = ["SSH_PORT", "NOVNC_PORT", "VITE_DEV_PORT"] + [f"P{k}" for k in range(3, SLOT_PORT_BLOCK)]
        with open(os.path.join(self.harness.fixture_repo, "project.env"), "w", encoding="utf-8") as handle:
            handle.write(project_env_text(SLOT_PORTS=" ".join(sixteen_names)))
        full_block = self.harness.run("expose-plan", name, "3000")
        self.assertNotEqual(full_block.returncode, 0, full_block.stdout.decode())
        self.assertNotIn("Usage:", full_block.stderr.decode())


class TestExposeHoldAndCleanup(DevContainerTestCase):
    """expose-hold netns helper lifecycle and cleanup in teardown_dir / cmd_restart / cmd_up."""

    def _acquire(self, holder="hold-user"):
        self.harness.build_fixture_repo(with_parent_env=MAIN_ENV)
        res = self.harness.run("acquire", "--for", holder, "--as", "Agent [eh1]")
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        return self.harness.acquired_slot_name(res)

    def test_expose_hold_runs_netns_helper_with_security_flags_and_cleans_only_own_session(self):
        name = self._acquire()
        sid = self.harness.slot_project_of(name)
        plan = self.harness.run("expose-plan", name, "3000")
        self.assertEqual(plan.returncode, 0, plan.stderr.decode())

        res = self.harness.run("expose-hold", name, "3000")
        self.assertEqual(res.returncode, 0, res.stderr.decode())

        with open(self.harness.docker_log, encoding="utf-8") as handle:
            dlog = handle.read()
        self.assertIn("--network container:", dlog)
        self.assertIn("--cap-drop ALL", dlog)
        self.assertIn("--security-opt no-new-privileges", dlog)
        self.assertIn(f"dev-container.expose-sid={sid}", dlog)
        self.assertIn("dev-container.expose-session=", dlog)
        self.assertNotIn("rm -f", "\n".join(ln for ln in dlog.splitlines() if f"expose-sid={sid}" in ln))

    def test_teardown_restart_and_up_clean_expose_sid_helpers(self):
        self.harness.build_fixture_repo(with_parent_env=MAIN_ENV)
        for action in ("release", "restart", "up"):
            with self.subTest(action=action):
                acq = self.harness.run("acquire", "--for", f"holder-{action}", "--as", "Agent [eh2]")
                self.assertEqual(acq.returncode, 0, acq.stderr.decode())
                name = self.harness.acquired_slot_name(acq)
                sid = self.harness.slot_project_of(name)
                if os.path.exists(self.harness.docker_log):
                    os.remove(self.harness.docker_log)

                if action == "release":
                    res = self.harness.run("release", name, "--for", f"holder-{action}")
                elif action == "restart":
                    res = self.harness.run("restart", name)
                else:
                    res = self.harness.run("up", name)
                self.assertEqual(res.returncode, 0, res.stderr.decode())

                with open(self.harness.docker_log, encoding="utf-8") as handle:
                    dlog = handle.read()
                self.assertIn(f"dev-container.expose-sid={sid}", dlog, f"{action} did not clean expose-sid helpers:\n{dlog}")
                if action != "release":
                    rel = self.harness.run("release", name, "--for", f"holder-{action}")
                    self.assertEqual(rel.returncode, 0, rel.stderr.decode())


class TestExposeThinAndGlobal(DevContainerTestCase):

    def setUp(self):
        super().setUp()
        self.fake_bin = os.path.join(self.harness.tmp, "expose-fake-bin")
        self.remote_bin = os.path.join(self.harness.tmp, "expose-remote-bin")
        os.makedirs(self.fake_bin, exist_ok=True)
        os.makedirs(self.remote_bin, exist_ok=True)
        self.forbidden_log = os.path.join(self.harness.tmp, "expose-forbidden.log")
        self.ssh_cap_dir = os.path.join(self.harness.tmp, "ssh-cap")
        self.dc_log = os.path.join(self.harness.tmp, "expose-dc.log")
        os.makedirs(self.ssh_cap_dir, exist_ok=True)

        for tool in SSH_FORBIDDEN_TOOLS:
            self._write_exe(os.path.join(self.fake_bin, tool), FORBIDDEN_STUB)

        dc_wrapper = f"""#!/bin/sh
{{ echo "@@DC@@"; for a in "$@"; do printf '%s\\n' "$a"; done; }} >> "{self.dc_log}"
PATH="$ORIG_ENGINE_PATH" exec bash "$ENGINE_SCRIPT" "$@"
"""
        self._write_exe(os.path.join(self.remote_bin, "dev-container"), dc_wrapper)

        remote_projects = os.path.dirname(self.harness.fixture_repo)
        ssh_stub = f"""#!/bin/sh
idx=0
while [ -e "$SSH_CAPTURE_DIR/$idx.argv" ]; do
  idx=$((idx + 1))
done
printf '%s\\0' "$@" > "$SSH_CAPTURE_DIR/$idx.argv"

is_tunnel=0
for arg in "$@"; do
  case "$arg" in
    -L|-L*) is_tunnel=1 ;;
  esac
done

if [ "$is_tunnel" = "1" ]; then
  if [ -n "${{SSH_TUNNEL_FAIL_COUNT:-}}" ]; then
    t_idx=0
    [ -e "$SSH_CAPTURE_DIR/tunnel_count" ] && t_idx=$(cat "$SSH_CAPTURE_DIR/tunnel_count")
    echo $((t_idx + 1)) > "$SSH_CAPTURE_DIR/tunnel_count"
    if [ "$t_idx" -lt "$SSH_TUNNEL_FAIL_COUNT" ]; then
      exit 255
    fi
  fi
  if [ "${{SSH_TUNNEL_FAIL_ALL:-0}}" = "1" ]; then
    exit 255
  fi
  exit 0
fi

while [ "$#" -gt 0 ]; do
  case "$1" in
    -t|-T|-N|-q|-v|-4|-6) shift ;;
    -o|-i|-p|-l|-L|-F|-W|-J) shift 2 ;;
    -o*|-i*|-p*|-l*|-L*|-F*) shift ;;
    --) shift; break ;;
    -*) shift ;;
    *) break ;;
  esac
done
[ "$#" -gt 0 ] && shift
PATH="{self.remote_bin}:$ORIG_ENGINE_PATH" DEV_CONTAINER_PROJECTS_ROOT="{remote_projects}" exec /bin/sh -c "$*"
"""
        self._write_exe(os.path.join(self.fake_bin, "ssh"), ssh_stub)
        self.elsewhere = os.path.join(self.harness.tmp, "not-a-project")
        os.makedirs(self.elsewhere, exist_ok=True)

    def _write_exe(self, path, body):
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

    def _thin_env(self, **extra):
        engine_env = self.harness._env(None)
        env = dict(engine_env)
        env["ORIG_ENGINE_PATH"] = engine_env["PATH"]
        env["ENGINE_SCRIPT"] = self.harness.script
        env["PATH"] = self.fake_bin + os.pathsep + "/usr/bin" + os.pathsep + "/bin"
        env["FAKE_FORBIDDEN_LOG"] = self.forbidden_log
        env["SSH_CAPTURE_DIR"] = self.ssh_cap_dir
        env.update(extra)
        return env

    def _run_thin(self, *args, cwd=None, use_pty=False, script=THIN, **extra):
        stdin = subprocess.DEVNULL
        master = slave = None
        if use_pty:
            master, slave = pty.openpty()
            stdin = slave
        try:
            res = subprocess.run(
                ["/bin/sh", script, *args],
                cwd=cwd or self.harness.fixture_repo,
                env=self._thin_env(**extra),
                stdin=stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=60,
            )
        finally:
            if slave is not None:
                os.close(slave)
            if master is not None:
                os.close(master)
        return res

    def _ssh_calls(self):
        files = sorted(
            (f for f in os.listdir(self.ssh_cap_dir) if f.endswith(".argv")),
            key=lambda fn: int(fn.split(".")[0]),
        )
        out = []
        for fn in files:
            with open(os.path.join(self.ssh_cap_dir, fn), "rb") as handle:
                raw = handle.read()
            parts = raw.split(b"\x00")
            if parts and parts[-1] == b"":
                parts = parts[:-1]
            out.append([p.decode("utf-8", errors="replace") for p in parts])
        return out

    def _clear_ssh_calls(self):
        for fn in os.listdir(self.ssh_cap_dir):
            os.remove(os.path.join(self.ssh_cap_dir, fn))

    def _dc_calls(self):
        if not os.path.isfile(self.dc_log):
            return []
        with open(self.dc_log, encoding="utf-8") as handle:
            blocks = handle.read().split("@@DC@@\n")
        return [b.splitlines() for b in blocks if b.strip()]

    def _forbidden_calls(self):
        if not os.path.isfile(self.forbidden_log):
            return []
        with open(self.forbidden_log, encoding="utf-8") as handle:
            return handle.read().splitlines()

    def _assert_tunnel_ssh_call(self, args, expected_target="dev-engine"):
        self.assertIn("-T", args)
        self.assertNotIn("-t", args)
        opts = []
        fwd = None
        i = 0
        while i < len(args):
            a = args[i]
            if a == "-o" and i + 1 < len(args):
                opts.append(args[i + 1])
                i += 2
                continue
            if a.startswith("-o") and len(a) > 2:
                opts.append(a[2:])
            elif a == "-L" and i + 1 < len(args):
                fwd = args[i + 1]
                i += 2
                continue
            elif a.startswith("-L") and len(a) > 2:
                fwd = a[2:]
            i += 1

        self.assertIn("ExitOnForwardFailure=yes", opts, opts)
        self.assertIn("ServerAliveInterval=15", opts, opts)
        self.assertIn(expected_target, args)
        self.assertTrue(any("expose-hold" in a for a in args), args)
        self.assertIsNotNone(fwd, args)
        self.assertTrue(fwd.startswith("127.0.0.1:"), fwd)
        hp_s, bh, bp_s = fwd[len("127.0.0.1:"):].split(":", 2)
        self.assertEqual(bh, "127.0.0.1")
        self.assertTrue(bp_s.isdigit(), fwd)
        return int(hp_s), int(bp_s)

    def test_thin_expose_runs_plan_then_ssh_tunnel_with_expose_hold(self):
        self.harness.build_fixture_repo(with_parent_env=MAIN_ENV)
        acq = self.harness.run("acquire", "--for", "exp-1", "--as", "Agent [e1]")
        self.assertEqual(acq.returncode, 0, acq.stderr.decode())
        name = self.harness.acquired_slot_name(acq)

        res1 = self._run_thin("expose", name, "3000", use_pty=True)
        self.assertEqual(res1.returncode, 0, res1.stderr.decode())
        calls1 = self._ssh_calls()
        self.assertEqual(len(calls1), 2)
        self.assertIn("-T", calls1[0])
        hp1, _bp1 = self._assert_tunnel_ssh_call(calls1[1])
        unused_block = {slot_port(1, k) for k in range(3, SLOT_PORT_BLOCK)}
        self.assertIn(hp1, unused_block)
        self.assertEqual(self._forbidden_calls(), [])

        self._clear_ssh_calls()
        res2 = self._run_thin("expose", name, "api:8080", "--for", "exp-1")
        self.assertEqual(res2.returncode, 0, res2.stderr.decode())
        calls2 = self._ssh_calls()
        self.assertEqual(len(calls2), 2)
        hp2, _bp2 = self._assert_tunnel_ssh_call(calls2[1])
        self.assertIn(hp2, unused_block)
        self.assertEqual(self._forbidden_calls(), [])

    def test_thin_expose_retries_next_candidate_on_bind_failure_and_fails_when_all_fail(self):
        self.harness.build_fixture_repo(with_parent_env=MAIN_ENV)
        acq = self.harness.run("acquire", "--for", "exp-retry", "--as", "Agent [er]")
        self.assertEqual(acq.returncode, 0, acq.stderr.decode())
        name = self.harness.acquired_slot_name(acq)

        res = self._run_thin("expose", name, "3000", SSH_TUNNEL_FAIL_COUNT="1")
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        calls = self._ssh_calls()
        self.assertEqual(len(calls), 3)
        hp1, _ = self._assert_tunnel_ssh_call(calls[1])
        hp2, _ = self._assert_tunnel_ssh_call(calls[2])
        self.assertNotEqual(hp1, hp2)

        self._clear_ssh_calls()
        fail_all = self._run_thin("expose", name, "3000", SSH_TUNNEL_FAIL_ALL="1")
        self.assertNotEqual(fail_all.returncode, 0)

    def test_thin_expose_refuses_wrong_holder_without_opening_tunnel(self):
        self.harness.build_fixture_repo(with_parent_env=MAIN_ENV)
        acq = self.harness.run("acquire", "--for", "real-holder", "--as", "Agent [ew]")
        self.assertEqual(acq.returncode, 0, acq.stderr.decode())
        name = self.harness.acquired_slot_name(acq)

        res = self._run_thin("expose", name, "3000", "--for", "wrong-holder")
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn("Usage:", res.stderr.decode())
        self.assertTrue(res.stderr.decode().strip())
        self.assertEqual(len(self._ssh_calls()), 1)

    def test_global_cli_expose_works_on_client_mirror_without_local_project_env(self):
        self.harness.build_fixture_repo(with_parent_env=MAIN_ENV)
        refused = self._run_thin("expose", "slot-1", "3000", cwd=self.elsewhere, script=GLOBAL)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(len(self._ssh_calls()), 1)

        self._clear_ssh_calls()
        acq = self.harness.run("acquire", "--for", "glob-exp", "--as", "Agent [ge]")
        self.assertEqual(acq.returncode, 0, acq.stderr.decode())
        name = self.harness.acquired_slot_name(acq)
        mirror_dir = os.path.join(self.harness.tmp, "client-mirrors", os.path.basename(self.harness.fixture_repo), "sub")
        os.makedirs(mirror_dir, exist_ok=True)
        ok = self._run_thin("expose", name, "3000", cwd=mirror_dir, script=GLOBAL)
        self.assertEqual(ok.returncode, 0, ok.stderr.decode())
        self.assertEqual(len(self._ssh_calls()), 2)

    def test_thin_expose_forwards_for_holder_regardless_of_flag_position(self):
        self.harness.build_fixture_repo(with_parent_env=MAIN_ENV)
        acq = self.harness.run("acquire", "--for", "h", "--as", "Agent [ef]")
        self.assertEqual(acq.returncode, 0, acq.stderr.decode())
        name = self.harness.acquired_slot_name(acq)

        for cmd_args in (
            ("expose", "--for", "h", name, "3000"),
            ("expose", name, "3000", "--for", "h"),
        ):
            with self.subTest(cmd_args=cmd_args):
                self._clear_ssh_calls()
                res = self._run_thin(*cmd_args)
                self.assertEqual(res.returncode, 0, res.stderr.decode())
                calls = self._ssh_calls()
                self.assertEqual(len(calls), 2)
                self.assertIn(f"'{name}' '3000' '--for' 'h'", calls[1][-1])

    def test_expose_hold_keeps_bridge_listening_while_stdin_open_and_exits_on_eof(self):
        self.harness.build_fixture_repo(with_parent_env=MAIN_ENV)
        acq = self.harness.run("acquire", "--for", "hold-open", "--as", "Agent [ho]")
        self.assertEqual(acq.returncode, 0, acq.stderr.decode())
        name = self.harness.acquired_slot_name(acq)

        orig_docker = shutil.which("docker", path=self.harness._env(None)["PATH"])
        stub_bin = os.path.join(self.harness.tmp, "hold-stub-bin")
        os.makedirs(stub_bin, exist_ok=True)
        docker_stub = (
            "#!/bin/sh\n"
            "case \"$*\" in\n"
            "  *\"dev-container.expose-sid=\"*) echo fake-helper-cid; exit 0 ;;\n"
            "  *\"{{.Config.Image}}\"*) echo alpine:latest; exit 0 ;;\n"
            "  *\"fake-helper-cid\"*) exit 0 ;;\n"
            "esac\n"
            f'exec "{orig_docker}" "$@"\n'
        )
        self._write_exe(os.path.join(stub_bin, "docker"), docker_stub)

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe_sock:
            probe_sock.bind(("127.0.0.1", 0))
            bridge_port = probe_sock.getsockname()[1]

        env = self.harness._env(None)
        env["PATH"] = stub_bin + os.pathsep + env["PATH"]
        proc = subprocess.Popen(
            [self.harness.script, "expose-hold", name, "3000", "--bridge-port", str(bridge_port)],
            cwd=self.harness.fixture_repo,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        def cleanup_proc():
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe and not pipe.closed:
                    pipe.close()
        self.addCleanup(cleanup_proc)

        def can_connect():
            if proc.poll() is not None:
                raise AssertionError(f"expose-hold exited early ({proc.returncode}): {proc.stderr.read().decode()}")
            try:
                with socket.create_connection(("127.0.0.1", bridge_port), timeout=0.5):
                    return True
            except OSError:
                return False

        wait_until(can_connect, timeout=10.0, interval=0.05, message="expose-hold never opened bridge_port")
        time.sleep(1.0)
        self.assertIsNone(proc.poll(), "expose-hold exited prematurely while stdin was open")
        self.assertTrue(can_connect(), "bridge_port stopped accepting connections after 1s")

        proc.stdin.close()
        rc = proc.wait(timeout=10)
        err = proc.stderr.read()
        self.assertEqual(rc, 0, err.decode())

    def test_expose_hold_streams_small_payload_immediately_without_closing_connection(self):
        self.harness.build_fixture_repo(with_parent_env=MAIN_ENV)
        acq = self.harness.run("acquire", "--for", "echo-relay", "--as", "Agent [er]")
        self.assertEqual(acq.returncode, 0, acq.stderr.decode())
        name = self.harness.acquired_slot_name(acq)

        echo_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        echo_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        echo_srv.bind(("127.0.0.1", 0))
        echo_srv.listen(4)
        echo_port = echo_srv.getsockname()[1]
        echo_stop = threading.Event()

        def serve_echo():
            echo_srv.settimeout(0.2)
            while not echo_stop.is_set():
                try:
                    conn, _ = echo_srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    while not echo_stop.is_set():
                        data = conn.recv(4096)
                        if not data:
                            break
                        conn.sendall(data)

        echo_thread = threading.Thread(target=serve_echo, daemon=True)
        echo_thread.start()
        self.addCleanup(lambda: (echo_stop.set(), echo_srv.close()))

        orig_docker = shutil.which("docker", path=self.harness._env(None)["PATH"])
        stub_bin = os.path.join(self.harness.tmp, "echo-stub-bin")
        os.makedirs(stub_bin, exist_ok=True)
        docker_stub = (
            "#!/bin/sh\n"
            "if [ \"$1\" = \"exec\" ] && [ \"$2\" = \"-i\" ] && [ \"$3\" = \"fake-helper-cid\" ]; then\n"
            "  shift 3\n"
            "  exec \"$@\"\n"
            "fi\n"
            "case \"$*\" in\n"
            "  *\"dev-container.expose-sid=\"*) echo fake-helper-cid; exit 0 ;;\n"
            "  *\"{{.Config.Image}}\"*) echo alpine:latest; exit 0 ;;\n"
            "  *\"fake-helper-cid\"*) exit 0 ;;\n"
            "esac\n"
            f'exec "{orig_docker}" "$@"\n'
        )
        self._write_exe(os.path.join(stub_bin, "docker"), docker_stub)

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe_sock:
            probe_sock.bind(("127.0.0.1", 0))
            bridge_port = probe_sock.getsockname()[1]

        env = self.harness._env(None)
        env["PATH"] = stub_bin + os.pathsep + env["PATH"]
        proc = subprocess.Popen(
            [self.harness.script, "expose-hold", name, str(echo_port), "--bridge-port", str(bridge_port)],
            cwd=self.harness.fixture_repo,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        def cleanup_proc():
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe and not pipe.closed:
                    pipe.close()

        self.addCleanup(cleanup_proc)

        def can_connect():
            if proc.poll() is not None:
                raise AssertionError(f"expose-hold exited early ({proc.returncode}): {proc.stderr.read().decode()}")
            try:
                with socket.create_connection(("127.0.0.1", bridge_port), timeout=0.5):
                    return True
            except OSError:
                return False

        wait_until(can_connect, timeout=10.0, interval=0.05, message="expose-hold never opened bridge_port")

        with socket.create_connection(("127.0.0.1", bridge_port), timeout=3.0) as client:
            client.settimeout(3.0)
            client.sendall(b"0123456789")
            received = b""
            while len(received) < 10:
                chunk = client.recv(10 - len(received))
                self.assertTrue(chunk, "bridge closed before returning echoed payload")
                received += chunk
            self.assertEqual(received, b"0123456789")

            client.sendall(b"hello")
            received2 = b""
            while len(received2) < 5:
                chunk = client.recv(5 - len(received2))
                self.assertTrue(chunk, "bridge closed before returning second payload")
                received2 += chunk
            self.assertEqual(received2, b"hello")

        proc.stdin.close()
        rc = proc.wait(timeout=10)
        err = proc.stderr.read()
        self.assertEqual(rc, 0, err.decode())

    def test_expose_hold_preserves_target_reply_after_client_half_close(self):
        self.harness.build_fixture_repo(with_parent_env=MAIN_ENV)
        acq = self.harness.run("acquire", "--for", "half-close", "--as", "Agent [hc]")
        self.assertEqual(acq.returncode, 0, acq.stderr.decode())
        name = self.harness.acquired_slot_name(acq)

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        srv_port = srv.getsockname()[1]
        stop_ev = threading.Event()

        def serve_after_eof():
            srv.settimeout(0.2)
            while not stop_ev.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    chunks = []
                    while True:
                        data = conn.recv(4096)
                        if not data:
                            break
                        chunks.append(data)
                    conn.sendall(b"REPLY:" + b"".join(chunks))

        srv_thread = threading.Thread(target=serve_after_eof, daemon=True)
        srv_thread.start()
        self.addCleanup(lambda: (stop_ev.set(), srv.close()))

        orig_docker = shutil.which("docker", path=self.harness._env(None)["PATH"])
        stub_bin = os.path.join(self.harness.tmp, "hc-stub-bin")
        os.makedirs(stub_bin, exist_ok=True)
        docker_stub = (
            "#!/bin/sh\n"
            "if [ \"$1\" = \"exec\" ] && [ \"$2\" = \"-i\" ] && [ \"$3\" = \"fake-helper-cid\" ]; then\n"
            "  shift 3\n"
            "  exec \"$@\"\n"
            "fi\n"
            "case \"$*\" in\n"
            "  *\"dev-container.expose-sid=\"*) echo fake-helper-cid; exit 0 ;;\n"
            "  *\"{{.Config.Image}}\"*) echo alpine:latest; exit 0 ;;\n"
            "  *\"fake-helper-cid\"*) exit 0 ;;\n"
            "esac\n"
            f'exec "{orig_docker}" "$@"\n'
        )
        self._write_exe(os.path.join(stub_bin, "docker"), docker_stub)

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe_sock:
            probe_sock.bind(("127.0.0.1", 0))
            bridge_port = probe_sock.getsockname()[1]

        env = self.harness._env(None)
        env["PATH"] = stub_bin + os.pathsep + env["PATH"]
        proc = subprocess.Popen(
            [self.harness.script, "expose-hold", name, str(srv_port), "--bridge-port", str(bridge_port)],
            cwd=self.harness.fixture_repo,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        def cleanup_proc():
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe and not pipe.closed:
                    pipe.close()

        self.addCleanup(cleanup_proc)

        def can_connect():
            if proc.poll() is not None:
                raise AssertionError(f"expose-hold exited early ({proc.returncode}): {proc.stderr.read().decode()}")
            try:
                with socket.create_connection(("127.0.0.1", bridge_port), timeout=0.5):
                    return True
            except OSError:
                return False

        wait_until(can_connect, timeout=10.0, interval=0.05, message="expose-hold never opened bridge_port")

        with socket.create_connection(("127.0.0.1", bridge_port), timeout=3.0) as client:
            client.settimeout(3.0)
            client.sendall(b"half-close-payload")
            client.shutdown(socket.SHUT_WR)
            reply_chunks = []
            while True:
                chunk = client.recv(4096)
                if not chunk:
                    break
                reply_chunks.append(chunk)
            self.assertEqual(b"".join(reply_chunks), b"REPLY:half-close-payload")

        proc.stdin.close()
        rc = proc.wait(timeout=10)
        err = proc.stderr.read()
        self.assertEqual(rc, 0, err.decode())


if __name__ == "__main__":
    unittest.main()

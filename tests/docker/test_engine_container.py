import json
import os
import re
import socket
import subprocess
import sys
import time
import unittest

from dockerkit import ENGINE, REPO_ROOT, THIN, RealEngineCase, docker, needs_docker, write

_TESTS_DIR = os.path.join(REPO_ROOT, "tests")
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from harness import wait_until

SOCKET = "/var/run/docker.sock"
ALLOW_LIST = os.path.join(REPO_ROOT, "image", "tools.txt")
DOCKERFILE = os.path.join(REPO_ROOT, "image", "Dockerfile")
MARK = "mark"


def listed_tools():
    with open(ALLOW_LIST, encoding="utf-8") as handle:
        lines = [line.split("#")[0].strip() for line in handle.read().splitlines()]
    return {line for line in lines if line}


def base_image():
    with open(DOCKERFILE, encoding="utf-8") as handle:
        return re.search(r"(?m)^FROM\s+(\S+)", handle.read()).group(1)


@needs_docker
class ListedTools(RealEngineCase):
    def test_the_packages_added_to_the_base_are_exactly_the_allow_list(self):
        world = set(self.inside("cat", "/etc/apk/world").stdout.split())
        base_ref = base_image()
        if docker("image", "inspect", base_ref, check=False).returncode != 0:
            # containerd-snapshotter can transiently fail with "lease does not exist"
            # right after BuildKit cache import/export in CI.
            for attempt in range(3):
                pulled = docker("pull", base_ref, check=False)
                if pulled.returncode == 0:
                    break
                if "lease does not exist" not in pulled.stderr or attempt == 2:
                    raise AssertionError(f"docker pull {base_ref} failed: {pulled.stderr}")
                time.sleep(1)
        base = set(docker("run", "--rm", "--entrypoint", "cat", base_ref, "/etc/apk/world").stdout.split())
        self.assertEqual(world - base, listed_tools())

    def test_every_listed_package_is_installed(self):
        installed = set(self.inside("apk", "info").stdout.split())
        self.assertEqual(listed_tools() - installed, set())

    def test_the_tools_the_engine_calls_are_there_and_work(self):
        for tool in ("bash", "jq", "git", "gh", "docker", "ssh-keygen", "openssl", "curl", "tar", "tini", "realpath", "perl"):
            self.assertEqual(self.inside("sh", "-c", "command -v " + tool, check=False).returncode, 0, tool)
        self.assertEqual(self.inside("docker", "compose", "version", check=False).returncode, 0)
        self.assertEqual(self.inside("docker", "buildx", "version", check=False).returncode, 0)
        self.assertEqual(self.inside("realpath", "-m", "/a/../b").stdout.strip(), "/b")

    def test_the_engine_is_on_the_path_and_prints_its_usage(self):
        result = self.inside("dev-container", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Usage:", result.stderr)


def put(path, text):
    return ["sh", "-c", 'printf "%s\n" "$1" > "$2"', "sh", text, path]


@needs_docker
class EngineContainer(RealEngineCase):
    def test_it_registers_the_host_user_with_a_passwd_entry(self):
        uid = str(os.getuid())
        self.assertEqual(self.inside("id", "-u", user=uid).stdout.strip(), uid)
        named = self.inside("id", "-un", user=uid, check=False)
        self.assertEqual(named.returncode, 0, named.stderr)
        key = os.path.join(self.home, "k")
        made = self.inside("ssh-keygen", "-q", "-N", "", "-t", "ed25519", "-f", key, user=uid, check=False)
        self.assertEqual(made.returncode, 0, made.stderr)

    def test_home_is_a_named_volume_at_the_host_path_with_ssh_environment(self):
        uid = str(os.getuid())
        self.assertEqual(self.inside("sh", "-c", "echo $HOME", user=uid).stdout.strip(), self.home)
        vol_mounts = [m for m in self.inspect()["Mounts"] if m["Destination"] == self.home]
        self.assertEqual(len(vol_mounts), 1, vol_mounts)
        self.assertEqual(vol_mounts[0]["Type"], "volume")
        self.assertEqual(self.inside("test", "-f", self.home + "/.ssh/environment", user=uid, check=False).returncode, 0)

    def test_run_dev_container_is_a_private_noexec_tmpfs(self):
        self.assertEqual(self.inside("stat", "-c", "%a", "/run/dev-container").stdout.strip(), "700")
        mounts = [m for m in self.inside("cat", "/proc/mounts").stdout.splitlines() if " /run/dev-container " in m]
        self.assertEqual(len(mounts), 1, mounts)
        self.assertIn("noexec", mounts[0])

    def test_state_the_projects_root_and_machine_limits_are_the_same_paths_inside(self):
        self.inside(*put(os.path.join(self.state, MARK), "from-engine"))
        self.inside(*put(os.path.join(self.projects, MARK), "from-engine"))
        self.assertTrue(os.path.isfile(os.path.join(self.state, MARK)))
        self.assertEqual(os.stat(os.path.join(self.projects, MARK)).st_uid, os.getuid())
        self.assertEqual(self.inside("cat", self.limits + "/memory-floor-mb").stdout.strip(), "2048")
        refused = self.inside(*put(self.limits + "/memory-floor-mb", "x"), check=False)
        self.assertNotEqual(refused.returncode, 0, "machine-limits is writable from the engine")

    def test_state_survives_removing_the_container(self):
        self.inside(*put(os.path.join(self.state, MARK), "kept"))
        docker("rm", "-f", self.name)
        self.install()
        self.assertEqual(self.inside("cat", os.path.join(self.state, MARK)).stdout.strip(), "kept")
        with open(os.path.join(self.state, MARK), encoding="utf-8") as handle:
            self.assertEqual(handle.read().strip(), "kept")

    def test_uninstall_removes_the_container_and_leaves_state(self):
        self.inside(*put(os.path.join(self.state, MARK), "kept"))
        result = self.script(ENGINE, "uninstall")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(docker("inspect", self.name, check=False).returncode, 0)
        self.assertTrue(os.path.isfile(os.path.join(self.state, MARK)))

    def test_the_docker_socket_is_the_only_privilege(self):
        info = self.inspect()
        host = info["HostConfig"]
        self.assertFalse(host["Privileged"])
        self.assertNotEqual(host["NetworkMode"], "host")
        self.assertIn(host["PidMode"], ("", "private"))
        self.assertNotEqual(host["IpcMode"], "host")
        self.assertFalse(host.get("CapAdd"))
        self.assertFalse(host.get("Devices"))
        self.assertFalse(host.get("SecurityOpt"))
        self.assertEqual(host["RestartPolicy"]["Name"], "unless-stopped")
        sources = {m["Source"] for m in info["Mounts"] if m["Type"] == "bind"}
        allowed = {self.state, self.projects, self.limits, SOCKET}
        self.assertEqual(sources - allowed, set())
        self.assertIn(SOCKET, sources)
        self.assertNotIn(self.home, host.get("Tmpfs") or {})


@needs_docker
class ThinAgainstARealEngine(RealEngineCase):
    def thin_stdin(self, *args, cwd, text):
        return subprocess.run(
            ["/bin/sh", THIN, *args],
            cwd=cwd,
            env=self.env(PWD=cwd),
            input=text,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=900,
        )

    def checkout(self, parent, name):
        path = os.path.join(parent, name)
        os.makedirs(path)
        origin = os.path.join(self.tmp, name + "-origin.git")
        commit = ["-C", path, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "first"]
        for args in (
            ["init", "-q", "--bare", origin],
            ["-C", path, "init", "-q", "-b", "main"],
            commit,
            ["-C", path, "remote", "add", "origin", origin],
        ):
            subprocess.run(["git", *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return path

    def test_a_stopped_engine_is_refused_with_a_command_that_works(self):
        docker("stop", self.name)
        result = self.thin("list", cwd=self.tmp)
        self.assertNotEqual(result.returncode, 0)
        wanted = "docker start " + self.name
        printed = [line for line in result.stderr.splitlines() if wanted in line]
        self.assertTrue(printed, result.stderr)
        command = printed[0][printed[0].index("docker start"):].strip()
        started = subprocess.run(command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(started.returncode, 0, started.stderr)
        self._wait_until_ready()
        again = self.thin(cwd=self.tmp)
        self.assertIn("Usage:", again.stderr)

    def test_the_usage_the_engine_prints_names_the_thin(self):
        result = self.thin(cwd=self.tmp)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dev-container-thin", result.stderr)

    def test_a_checkout_inside_the_projects_root_is_found_from_the_passed_directory(self):
        path = self.checkout(self.projects, "inside")
        sub = os.path.join(path, "nested")
        os.makedirs(sub)
        result = self.thin("list", "--brief", cwd=sub)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_checkout_outside_the_projects_root_is_refused_with_the_install_command(self):
        path = self.checkout(os.path.join(self.tmp, "elsewhere"), "outside")
        result = self.thin("list", "--brief", cwd=path)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("engine install --projects-root", result.stderr)

    def test_unlock_stores_the_token_on_tmpfs_unlocks_check_and_a_restart_locks_it_again(self):
        token = "forge-read-SENTINEL_11_CONTAINER"
        before = self.thin("check", cwd=self.tmp)
        self.assertIn("locked", (before.stdout + before.stderr).lower())

        unlocked = self.thin_stdin("unlock", cwd=self.tmp, text=token + "\n")
        self.assertEqual(unlocked.returncode, 0, unlocked.stderr)
        self.assertNotIn(token, unlocked.stdout + unlocked.stderr)

        entries = self.inside(
            "sh", "-c", 'for f in /run/dev-container/*; do [ -f "$f" ] && printf "%s:%s:%s\n" "$f" "$(stat -c %a "$f")" "$(cat "$f")"; done'
        ).stdout.splitlines()
        self.assertEqual(len(entries), 1, entries)
        _, mode, stored = entries[0].split(":", 2)
        self.assertEqual(mode, "600")
        self.assertEqual(stored.strip(), token)

        for root, _, names in os.walk(self.state):
            for name in names:
                with open(os.path.join(root, name), encoding="utf-8", errors="replace") as handle:
                    self.assertNotIn(token, handle.read())

        checked = self.thin("check", cwd=self.tmp)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertNotIn("locked", (checked.stdout + checked.stderr).lower())

        docker("restart", self.name)
        after_entries = self.inside(
            "sh", "-c", 'for f in /run/dev-container/*; do [ -e "$f" ] && echo "$f"; done; true'
        ).stdout.splitlines()
        self.assertEqual(after_entries, [])
        after = self.thin("check", cwd=self.tmp)
        self.assertIn("locked", (after.stdout + after.stderr).lower())

    def test_killing_host_thin_acquire_client_rolls_back_slot_and_reacquires_slot_1_under_session_cap(self):
        fixture = self.ensure_fixture_image()
        checkout = os.path.join(self.projects, "lifeline-proj")
        compose_dir = os.path.join(checkout, ".devcontainer")
        origin = os.path.join(self.projects, "lifeline-origin.git")
        proj_prefix = f"dct{self.uid}ll"
        sid = f"0-slot-1-{proj_prefix}"
        vol = f"{sid}-workspace"

        def cleanup_slot():
            self.inside(
                "docker", "compose", "-p", sid, "down", "-v", "--remove-orphans",
                workdir=compose_dir, check=False,
            )
            docker("volume", "rm", "-f", vol, check=False)
            imgs = docker(
                "image", "ls", "--filter", f"label=dev-container.compose-project={sid}", "-q", check=False
            ).stdout.split()
            if imgs:
                docker("rmi", "-f", *imgs, check=False)

        self.addCleanup(cleanup_slot)

        host_tmp = os.path.join(self.tmp, "host-tmp")
        os.makedirs(host_tmp, mode=0o1777)
        coord_dir = os.path.join(self.state, "lifeline-coord")
        os.makedirs(coord_dir, exist_ok=True)
        hold_file = os.path.join(coord_dir, "hold-install")
        held_file = os.path.join(coord_dir, "install-held")
        child_pid_file = os.path.join(coord_dir, "child.pid")
        write(hold_file, "1\n")
        write(os.path.join(self.state, "limits.json"), json.dumps({"default": 1}))

        compose_yml = (
            "services:\n"
            "  app:\n"
            "    build: ./ctx\n"
            "    user: node\n"
            "    working_dir: /workspace\n"
            "    volumes:\n"
            "      - ${WORKSPACE_DIR:-..}:/workspace\n"
            "    ports:\n"
            "      - \"127.0.0.1:${SSH_PORT}:22\"\n"
        )
        write(
            os.path.join(checkout, "project.env"),
            "\n".join([
                f"PROJECT={proj_prefix}",
                "DEFAULT_BRANCH=main",
                "SLOT_PORTS=SSH_PORT",
                "COMPOSE_FILES=docker-compose.yml",
                "SLOT_REPOS_FILE=.devcontainer/repos.json",
                "",
            ]),
        )
        write(
            os.path.join(compose_dir, ".env"),
            "GIT_USER_NAME=demo-agent\nGIT_USER_EMAIL=demo-agent@example.com\n",
            mode=0o600,
        )
        write(os.path.join(compose_dir, "repos.json"), json.dumps({"version": 1, "repos": []}))
        write(os.path.join(compose_dir, "docker-compose.yml"), compose_yml)
        write(
            os.path.join(compose_dir, "ctx", "Dockerfile"),
            "\n".join([
                f"FROM {fixture}",
                "USER root",
                "RUN cp /bin/bash /usr/local/bin/sshd && mkdir -p /etc/ssh/authorized_keys.d && chown node /etc/ssh/authorized_keys.d",
                "USER node",
                'CMD ["/usr/local/bin/sshd", "-c", "while :; do sleep 3600; done"]',
                "",
            ]),
        )
        write(
            os.path.join(compose_dir, "install.sh"),
            "\n".join([
                "#!/usr/bin/env bash",
                "set -euo pipefail",
                f'if [ -f "{hold_file}" ]; then',
                f'  sleep 300 & echo $! > "{child_pid_file}"',
                f'  : > "{held_file}"',
                "  wait",
                "fi",
                "",
            ]),
            mode=0o755,
        )
        write(os.path.join(checkout, ".gitignore"), ".devcontainer/.env\n")
        write(os.path.join(checkout, "README.md"), "lifeline e2e\n")

        subprocess.run(["git", "init", "-q", "--bare", origin], check=True)
        subprocess.run(["git", "-C", origin, "symbolic-ref", "HEAD", "refs/heads/main"], check=True)
        for gargs in (
            ["init", "-q", "-b", "main"],
            [
                "add", "project.env", ".gitignore", "README.md",
                ".devcontainer/repos.json", ".devcontainer/docker-compose.yml",
                ".devcontainer/ctx/Dockerfile", ".devcontainer/install.sh",
            ],
            ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "init"],
            ["remote", "add", "origin", origin],
            ["push", "-q", "origin", "main"],
            ["fetch", "-q", "origin"],
        ):
            subprocess.run(["git", "-C", checkout, *gargs], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        proc = subprocess.Popen(
            ["/bin/sh", THIN, "acquire", "--for", "first-caller", "--as", "Caller [s1]"],
            cwd=checkout,
            env=self.env(PWD=checkout, TMPDIR=host_tmp),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(lambda: proc.poll() is None and proc.kill() or proc.wait(timeout=30))

        wait_until(
            lambda: os.path.isfile(held_file) and os.path.isfile(child_pid_file),
            timeout=90.0,
            interval=0.05,
            message="real-docker acquire never reached install.sh",
        )
        self.assertEqual(os.listdir(host_tmp), [], "host lifeline FIFO or dir leaked past exec")
        lease_file = os.path.join(self.state, "leases", f"{sid}.json")
        self.assertTrue(os.path.isfile(lease_file))
        self.assertEqual(docker("volume", "inspect", vol, check=False).returncode, 0)
        child_pid = open(child_pid_file, encoding="utf-8").read().strip()

        proc.kill()
        proc.wait(timeout=30)

        wait_until(
            lambda: (
                not os.path.exists(lease_file)
                and docker("volume", "inspect", vol, check=False).returncode != 0
                and self.inside("sh", "-c", f"[ ! -e /proc/{child_pid} ]", check=False).returncode == 0
            ),
            timeout=20.0,
            interval=0.05,
            message="engine did not abort create_slot, kill child, and roll back slot after host client kill",
        )
        self.assertFalse(os.path.exists(os.path.join(self.state, "ports", f"{sid}.ports")))
        self.assertFalse(os.path.exists(os.path.join(self.state, "env", f"{sid}.env")))
        self.assertFalse(os.path.exists(os.path.join(self.state, "lock")))
        self.assertEqual(os.listdir(host_tmp), [])

        os.remove(hold_file)
        second = self.script(
            THIN, "acquire", "--for", "second-caller", "--as", "Caller [s1]",
            cwd=checkout, env=self.env(PWD=checkout, TMPDIR=host_tmp),
        )
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn(f'"id": "{sid}"', second.stdout)
        self.assertEqual(os.listdir(host_tmp), [])

        released = self.thin("release", "slot-1", "--for", "second-caller", cwd=checkout)
        self.assertEqual(released.returncode, 0, released.stdout + released.stderr)


@needs_docker
class ScheduleInTheEngineContainer(RealEngineCase):
    checkout = ThinAgainstARealEngine.checkout

    def env(self, **extra):
        base = super().env(
            DEV_CONTAINER_SCHEDULE_FAST="10",
            DEV_CONTAINER_SCHEDULE_SLOW="3600",
            DEV_CONTAINER_SCHEDULE_TICK="1",
        )
        base.update(extra)
        return base

    def stamp_path(self, job):
        return os.path.join(self.state, "schedule", job + ".last")

    def read_stamp(self, job):
        path = self.stamp_path(job)
        if not os.path.isfile(path):
            return 0
        with open(path, encoding="utf-8") as handle:
            text = handle.read().strip()
        return int(text) if text.isdigit() else 0

    def wait_for_stamp(self, job, at_least=1, timeout=20):
        return wait_until(
            lambda: val if (val := self.read_stamp(job)) >= at_least else 0,
            timeout=timeout,
            interval=0.05,
            message=f"{job}.last never reached {at_least}",
        )

    def read_boot_id(self):
        path = os.path.join(self.state, "boot-id")
        if not os.path.isfile(path):
            return ""
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()

    def wait_for_boot_id(self, different_from="", timeout=20):
        return wait_until(
            lambda: cur if ((cur := self.read_boot_id()) and cur != different_from) else "",
            timeout=timeout,
            interval=0.05,
            message=lambda: f"boot-id stayed {self.read_boot_id()!r}",
        )

    def test_stopping_past_several_intervals_and_starting_again_runs_one_makeup_pass(self):
        self.wait_for_stamp("fast")
        cmdline = self.inside("sh", "-c", "tr '\\0' ' ' </proc/1/cmdline").stdout
        self.assertIn("tini", cmdline)

        docker("stop", self.name)
        write(self.stamp_path("fast"), f"{int(time.time()) - 30}\n")
        before = int(time.time())
        docker("start", self.name)

        makeup = self.wait_for_stamp("fast", at_least=before)
        seen_ticks = set()

        def observed_ticks():
            res = self.inside(
                "sh",
                "-c",
                "for p in /proc/[0-9]*; do [ -r \"$p/comm\" ] && [ \"$(cat \"$p/comm\" 2>/dev/null)\" = sleep ] && echo \"${p##*/}\"; done; true",
                check=False,
            )
            for pid in res.stdout.split():
                seen_ticks.add(pid)
            return len(seen_ticks) >= 3

        wait_until(
            observed_ticks,
            timeout=10.0,
            interval=0.05,
            message="scheduler did not advance two ticks after makeup pass",
        )
        self.assertEqual(self.read_stamp("fast"), makeup)

    def test_restarting_the_container_clears_a_stale_lock_and_drops_an_old_boot_reservation(self):
        boot_before = self.wait_for_boot_id()
        path = self.checkout(self.projects, "inside")
        lock = os.path.join(self.state, "lock")
        write(lock, "")
        sched_pid = int(
            self.inside(
                "sh",
                "-c",
                'for p in /proc/[0-9]*; do pid=${p##*/}; [ "$pid" -gt 1 ] || continue; [ "$pid" -ne "$$" ] || continue; cmd=$(tr "\\0" " " <"$p/cmdline" 2>/dev/null || true); case "$cmd" in *"/dev-container schedule run"*) kill -0 "$pid" 2>/dev/null && { echo "$pid"; break; } ;; esac; done',
            ).stdout.strip()
        )
        self.assertGreater(sched_pid, 1)
        reservation = os.path.join(self.state, "leases", "demo-slot-1.json")
        write(
            reservation,
            json.dumps(
                {
                    "holder": "ghost",
                    "project": "demo-slot-1",
                    "since": int(time.time()),
                    "key": "",
                    "ssh_port": 0,
                    "owner": "-",
                    "setup": "creating",
                    "pid": sched_pid,
                    "boot_id": boot_before,
                }
            ),
        )
        probe = 'DEV_CONTAINER_LIB=1 DEV_CONTAINER_CALLER_PWD="$1" . /usr/local/bin/dev-container && live_lease_ids'
        before = self.inside("bash", "-c", probe, "sh", path)
        self.assertEqual(before.stdout.split(), ["demo-slot-1"])

        docker("restart", self.name)
        self.wait_for_boot_id(different_from=boot_before)

        self.assertFalse(os.path.exists(lock), "stale lock survived container restart")
        after = self.inside(
            "bash", "-c", probe + " && sweep_dead_reservations", "sh", path
        )
        self.assertEqual(after.stdout.split(), [])
        self.assertFalse(os.path.exists(reservation), "old-boot reservation survived sweep")

    def test_thin_commands_run_in_the_same_container_as_the_running_schedule(self):
        self.wait_for_stamp("fast")
        schedule_boot = self.wait_for_boot_id()
        ns_before = self.inside("readlink", "/proc/1/ns/pid", user="0").stdout.strip()
        os.remove(os.path.join(self.state, "boot-id"))

        path = self.checkout(self.projects, "inside")
        result = self.thin("list", "--brief", cwd=path)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read_boot_id(), schedule_boot)
        self.assertEqual(self.inside("readlink", "/proc/1/ns/pid", user="0").stdout.strip(), ns_before)


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@needs_docker
class EngineSshdBox(RealEngineCase):
    """Real-Docker tests for the self-contained SSH engine container box."""

    bind_host_dirs = False

    def setUp(self):
        self.ssh_port = _free_port()
        super().setUp()

    def install(self):
        key_dir = os.path.join(self.tmp, "ssh-client")
        os.makedirs(key_dir, mode=0o700, exist_ok=True)
        self.priv_key = os.path.join(key_dir, "id_ed25519")
        self.pub_key = self.priv_key + ".pub"
        if not os.path.exists(self.priv_key):
            subprocess.run(
                ["ssh-keygen", "-q", "-N", "", "-t", "ed25519", "-f", self.priv_key],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        result = self.script(
            ENGINE, "install",
            "--ssh-port", f"127.0.0.1:{self.ssh_port}",
            "--authorized-key", self.pub_key,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self._wait_until_ready()
        deadline = time.monotonic() + 15.0
        while True:
            try:
                with socket.create_connection(("127.0.0.1", self.ssh_port), timeout=1.0):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    raise AssertionError(f"sshd did not listen on 127.0.0.1:{self.ssh_port} within 15s")
                time.sleep(0.1)

    def ssh(self, *cmd, input_text=None, check=False):
        args = [
            "ssh", "-T",
            "-i", self.priv_key,
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            "-p", str(self.ssh_port),
            f"{os.environ.get('USER', 'user')}@127.0.0.1",
            *cmd,
        ]
        return subprocess.run(
            args,
            input=input_text,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            check=check,
        )

    def test_ssh_pubkey_login_environment_flock_and_docker_access(self):
        res = self.ssh("id -u && command -v dev-container && flock -w 1 /tmp/lk true && docker info --format '{{.ServerVersion}}'")
        self.assertEqual(res.returncode, 0, res.stderr)
        lines = res.stdout.splitlines()
        self.assertEqual(lines[0], str(os.getuid()))
        self.assertEqual(lines[1], "/usr/local/bin/dev-container")

        env_file = self.inside("cat", os.path.join(self.home, ".ssh", "environment")).stdout
        self.assertNotIn("$", env_file)
        self.assertEqual(
            self.inside("stat", "-c", "%a", os.path.join(self.home, ".ssh", "environment")).stdout.strip(),
            "600",
        )
        path_line = [l for l in env_file.splitlines() if l.startswith("PATH=")]
        self.assertTrue(path_line, env_file)
        self.assertLess(path_line[0].index("/usr/local/bin"), path_line[0].index(".local/bin"))

        host_dir = os.path.join(self.state, "ssh-host")
        self.assertEqual(self.inside("stat", "-c", "%a:%u:%g", host_dir, user="0").stdout.strip(), "700:0:0")
        self.assertEqual(
            self.inside("stat", "-c", "%a:%u:%g", os.path.join(host_dir, "ssh_host_ed25519_key"), user="0").stdout.strip(),
            "600:0:0",
        )

    def test_ssh_auth_unlock_streams_into_tmpfs_ram_only(self):
        token = "ghp_SENTINEL_SSH_BOX_UNLOCK"
        res = self.ssh("dev-container auth-unlock --gh", input_text=token + "\n")
        self.assertEqual(res.returncode, 0, res.stderr)
        stored = self.inside("sh", "-c", "stat -c %a /run/dev-container/* && cat /run/dev-container/*").stdout
        self.assertIn("600", stored)
        self.assertIn(token, stored)

    def test_non_root_helper_passthrough_skips_entrypoint_setup(self):
        res = docker(
            "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}",
            "--cap-drop", "ALL", self.image, "echo", "helper-ok",
        )
        self.assertEqual(res.stdout.strip(), "helper-ok")

    def test_killing_sshd_exits_engine_container_nonzero(self):
        wait_proc = subprocess.Popen(
            ["docker", "wait", self.name],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.inside("pkill", "-9", "sshd", user="0", check=False)
        out, err = wait_proc.communicate(timeout=30)
        self.assertNotEqual(out.strip(), "0", err)


if __name__ == "__main__":
    unittest.main()

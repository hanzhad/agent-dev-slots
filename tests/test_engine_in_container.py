import hashlib
import json
import os
import re
import socket
import subprocess
import time
import unittest

from harness import DevContainerTestCase, REPO_ROOT, SCRIPT_REL

IDENTITY = "GIT_USER_NAME=demo-agent\nGIT_USER_EMAIL=demo-agent@example.com\n"
CALLER = "/somewhere/on/the/host/dev-container-thin"


class EngineInContainer(DevContainerTestCase):
    """The engine runs from its own clone, not from the checkout it acts on.

    These run `bin/dev-container` of this repository against a fixture
    project elsewhere, with the variables the thin passes in.
    """

    def setUp(self):
        super().setUp()
        self.harness.build_fixture_repo(with_parent_env=IDENTITY)
        self.engine = os.path.join(REPO_ROOT, SCRIPT_REL)

    def engine_run(self, *args, drop=(), **extra):
        env = self.harness._env(None)
        env.update(extra)
        for name in drop:
            env.pop(name, None)
        return subprocess.run(
            ["bash", self.engine, *args], cwd=self.harness.tmp, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
        )

    def a_slot(self, port):
        self.harness.make_bare_slot(
            "shared", env_content=IDENTITY,
            ports_content=f"NOVNC_PORT={port + 1}\nSSH_PORT={port}\nVITE_DEV_PORT={port + 2}\n",
            local_identity=("demo-agent", "demo-agent@example.com"),
        )

    def test_the_repo_root_is_the_passed_working_directory(self):
        self.a_slot(39251)
        result = self.engine_run("list", "--brief")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertIn("shared", result.stdout.decode())

    def test_a_subdirectory_and_a_linked_worktree_resolve_to_the_main_checkout(self):
        self.a_slot(39254)
        worktree = os.path.join(self.harness.tmp, "linked-worktree")
        subprocess.run(
            [self.harness.real_git_bin, "-C", self.harness.fixture_repo, "worktree", "add", "-q", "-b", "wt", worktree],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        for passed in (os.path.join(self.harness.fixture_repo, ".devcontainer"), worktree):
            result = self.engine_run("list", "--brief", DEV_CONTAINER_CALLER_PWD=passed)
            self.assertEqual(result.returncode, 0, f"{passed}: {result.stderr.decode()}")
            self.assertIn("shared", result.stdout.decode(), passed)

    def test_with_no_passed_directory_it_refuses_instead_of_using_its_own_clone(self):
        self.a_slot(39257)
        result = self.engine_run("list", "--brief", drop=("DEV_CONTAINER_CALLER_PWD",))
        self.assertNotEqual(result.returncode, 0, result.stdout.decode())
        self.assertIn("dev-container-thin", result.stderr.decode())

    def test_a_checkout_outside_the_projects_root_is_refused_with_the_install_command(self):
        self.a_slot(39260)
        elsewhere = os.path.join(self.harness.tmp, "elsewhere")
        os.makedirs(elsewhere)
        # "fixture" is a string prefix of the checkout's name, "fixture-repo", but not a path ancestor.
        for root in (elsewhere, os.path.join(self.harness.tmp, "fixture")):
            result = self.engine_run("list", "--brief", DEV_CONTAINER_PROJECTS_ROOT=root)
            self.assertNotEqual(result.returncode, 0, f"{root}: {result.stdout.decode()}")
            text = result.stderr.decode()
            self.assertIn("engine install --projects-root", text, root)
            self.assertNotIn("shared", result.stdout.decode(), root)

    def test_a_checkout_that_is_the_projects_root_itself_is_refused(self):
        self.a_slot(39261)
        result = self.engine_run("list", "--brief", DEV_CONTAINER_PROJECTS_ROOT=self.harness.fixture_repo)
        self.assertNotEqual(result.returncode, 0, result.stdout.decode())
        self.assertIn("engine install --projects-root", result.stderr.decode())

    def test_a_directory_that_is_no_checkout_is_refused(self):
        plain = os.path.join(self.harness.tmp, "plain-dir")
        os.makedirs(plain)
        result = self.engine_run("list", "--brief", DEV_CONTAINER_CALLER_PWD=plain)
        self.assertNotEqual(result.returncode, 0, result.stdout.decode())

    def test_usage_names_the_caller_not_the_engines_own_path(self):
        result = self.engine_run(DEV_CONTAINER_CALLER=CALLER)
        self.assertNotEqual(result.returncode, 0)
        text = result.stderr.decode()
        self.assertIn(f"Usage: {CALLER} acquire", text)
        self.assertNotIn(self.engine, text)

    def test_verb_help_names_the_caller(self):
        self.a_slot(39263)
        result = self.engine_run("acquire", "--help", DEV_CONTAINER_CALLER=CALLER)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertIn(f"{CALLER} acquire", result.stdout.decode())
        self.assertNotIn(self.engine, result.stdout.decode())

    def test_the_slot_verbs_do_not_refuse_because_they_run_inside_a_container(self):
        self.a_slot(39266)
        marker = os.path.join(self.harness.tmp, "pretend-dockerenv")
        open(marker, "w", encoding="utf-8").close()
        refusal = re.compile(r"on the host|inside a container|not in one|from the host")
        for args in (["run", "shared", "--", "true"], ["db-target", "shared"], ["install", "shared"]):
            result = self.engine_run(*args, DEV_CONTAINER_DOCKERENV_PATH=marker)
            self.assertNotRegex(result.stderr.decode(), refusal, args)


class PortInUse(DevContainerTestCase):
    """`port_in_use` asks docker; the engine's own loopback says nothing about the host's ports."""

    def test_a_loopback_listener_is_not_a_reason_to_skip_a_port(self):
        self.harness.build_fixture_repo()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        env = self.harness._env(None)
        env["DEV_CONTAINER_LIB"] = "1"
        result = subprocess.run(
            ["bash", "-c", '. "$0"; port_in_use "$1" || echo "RC=$?"', self.harness.script, str(port)],
            cwd=self.harness.tmp, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
        )
        self.assertIn("RC=1", result.stdout.decode())

    def test_a_port_docker_publishes_is_still_in_use(self):
        self.harness.build_fixture_repo()
        stub = os.path.join(self.harness.tmp, "docker-ps-stub")
        os.makedirs(stub)
        with open(os.path.join(stub, "docker"), "w", encoding="utf-8") as handle:
            handle.write('#!/bin/sh\necho "0.0.0.0:39299->22/tcp"\n')
        os.chmod(os.path.join(stub, "docker"), 0o755)
        env = self.harness._env(None)
        env["DEV_CONTAINER_LIB"] = "1"
        env["PATH"] = stub + os.pathsep + env["PATH"]
        result = subprocess.run(
            ["bash", "-c", '. "$0"; port_in_use 39299; echo "RC=$?"', self.harness.script],
            cwd=self.harness.tmp, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
        )
        self.assertIn("RC=0", result.stdout.decode())


class CallerPwdFallback(DevContainerTestCase):
    """When engine_in_container is true and DEV_CONTAINER_CALLER_PWD is unset, caller_pwd defaults to pwd -P."""

    def setUp(self):
        super().setUp()
        self.harness.build_fixture_repo(with_parent_env=IDENTITY)
        self.engine = os.path.join(REPO_ROOT, SCRIPT_REL)
        self.harness.make_bare_slot(
            "shared", env_content=IDENTITY,
            ports_content="NOVNC_PORT=39271\nSSH_PORT=39270\nVITE_DEV_PORT=39272\n",
            local_identity=("demo-agent", "demo-agent@example.com"),
        )

    def run_in(self, cwd, *args, **extra):
        env = self.harness._env(None)
        env.pop("DEV_CONTAINER_CALLER_PWD", None)
        env.update(extra)
        return subprocess.run(
            ["bash", self.engine, *args], cwd=cwd, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
        )

    def test_pwd_strictly_under_projects_root_resolves_as_checkout(self):
        for cwd in (self.harness.fixture_repo, os.path.join(self.harness.fixture_repo, ".devcontainer")):
            res = self.run_in(cwd, "list", "--brief")
            self.assertEqual(res.returncode, 0, f"{cwd}: {res.stderr.decode()}")
            self.assertIn("shared", res.stdout.decode(), cwd)

    def test_pwd_outside_projects_root_is_refused_with_install_command(self):
        elsewhere = os.path.join(self.harness.tmp, "elsewhere")
        os.makedirs(elsewhere)
        non_ancestor = os.path.join(self.harness.tmp, "other-root")
        os.makedirs(non_ancestor)
        res = self.run_in(elsewhere, "list", "--brief", DEV_CONTAINER_PROJECTS_ROOT=non_ancestor)
        self.assertNotEqual(res.returncode, 0, res.stdout.decode())
        self.assertIn("engine install --projects-root", res.stderr.decode())

    def test_pwd_at_projects_root_itself_is_refused(self):
        res = self.run_in(self.harness.tmp, "list", "--brief")
        self.assertNotEqual(res.returncode, 0, res.stdout.decode())

    def test_adopt_and_migrate_names_default_to_pwd_when_caller_pwd_unset(self):
        adopt_res = self.run_in(self.harness.fixture_repo, "adopt", "--dry-run")
        self.assertNotIn("DEV_CONTAINER_CALLER_PWD is not set", adopt_res.stderr.decode())
        mig_res = self.run_in(self.harness.fixture_repo, "migrate-names", "--dry-run")
        self.assertNotIn("DEV_CONTAINER_CALLER_PWD is not set", mig_res.stderr.decode())


class LeaseCheck(DevContainerTestCase):
    """Repo-less `dev-container lease-check <slot> --project-root <path> --session <id> [--token-sha256 <hex64>]`."""

    def setUp(self):
        super().setUp()
        self.harness.build_fixture_repo(with_parent_env=IDENTITY)
        self.engine = os.path.join(REPO_ROOT, SCRIPT_REL)
        self.sid = "fixture-repo-slot-1"
        self.session_id = "sess-abc-123"
        self.token = "a" * 64
        self.token_sha = hashlib.sha256(self.token.encode("utf-8")).hexdigest()
        self.outside = os.path.join(self.harness.tmp, "outside-cwd")
        os.makedirs(self.outside, exist_ok=True)
        self._write_live_lease()

    def _write_live_lease(self, *, owner=None, repo_root=None, token_sha=None, since=None, idle_limit=None, setup=None, write_token=True):
        leases_dir = os.path.join(self.harness.state_dir, "leases")
        tokens_dir = os.path.join(self.harness.state_dir, "lease-tokens")
        os.makedirs(leases_dir, exist_ok=True)
        os.makedirs(tokens_dir, exist_ok=True)
        payload = {
            "holder": "agent",
            "project": self.sid,
            "since": since if since is not None else int(time.time()),
            "key": "",
            "ssh_port": 39280,
            "owner": owner if owner is not None else f"Agent [{self.session_id}]",
            "repo_root": repo_root if repo_root is not None else self.harness.fixture_repo,
            "repos": [],
            "lease_token_sha256": token_sha if token_sha is not None else self.token_sha,
        }
        if idle_limit is not None:
            payload["idle_limit"] = idle_limit
        if setup is not None:
            payload["setup"] = setup
        with open(os.path.join(leases_dir, f"{self.sid}.json"), "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        tok_path = os.path.join(tokens_dir, self.sid)
        if write_token:
            with open(tok_path, "w", encoding="utf-8") as handle:
                handle.write(self.token)
            os.chmod(tok_path, 0o600)
        elif os.path.exists(tok_path):
            os.remove(tok_path)

    def run_check(self, *args, **extra):
        env = self.harness._env(None)
        env.pop("DEV_CONTAINER_CALLER_PWD", None)
        env.update(extra)
        return subprocess.run(
            ["bash", self.engine, "lease-check", *args],
            cwd=self.outside, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
        )

    def test_valid_lease_check_succeeds_repoless_and_normalizes_project_root_variants(self):
        repo_name = os.path.basename(self.harness.fixture_repo)
        variants = [
            self.harness.fixture_repo,
            f"~/Projects/{repo_name}",
            f"/home/user/IdeaProjects/{repo_name}",
            f"C:/Users/user/IdeaProjects/{repo_name}",
            f"/Users/user/Projects/{repo_name}",
        ]
        for proj in variants:
            res = self.run_check(
                self.sid, "--project-root", proj, "--session", self.session_id,
                "--token-sha256", self.token_sha,
            )
            self.assertEqual(res.returncode, 0, f"{proj}: {res.stderr.decode()}")

    def test_strips_local_prefix_from_session_id(self):
        res = self.run_check(
            self.sid, "--project-root", self.harness.fixture_repo,
            "--session", f"local_{self.session_id}",
        )
        self.assertEqual(res.returncode, 0, res.stderr.decode())

    def test_rejects_missing_required_flags_or_unknown_slot(self):
        for args in (
            [self.sid, "--session", self.session_id],
            [self.sid, "--project-root", self.harness.fixture_repo],
            ["nonexistent-slot", "--project-root", self.harness.fixture_repo, "--session", self.session_id],
        ):
            res = self.run_check(*args)
            self.assertNotEqual(res.returncode, 0, args)

    def test_rejects_pending_setup_reservation_without_live_token_file(self):
        self._write_live_lease(setup="creating", write_token=False)
        res = self.run_check(
            self.sid, "--project-root", self.harness.fixture_repo, "--session", self.session_id,
        )
        self.assertNotEqual(res.returncode, 0, res.stdout.decode())

    def test_rejects_mismatched_repo_root_session_or_token_sha256(self):
        bad_root = self.run_check(
            self.sid, "--project-root", "/tmp/other-repo", "--session", self.session_id,
        )
        self.assertNotEqual(bad_root.returncode, 0)

        bad_sess = self.run_check(
            self.sid, "--project-root", self.harness.fixture_repo, "--session", "wrong-session",
        )
        self.assertNotEqual(bad_sess.returncode, 0)

        bad_tok = self.run_check(
            self.sid, "--project-root", self.harness.fixture_repo,
            "--session", self.session_id, "--token-sha256", "b" * 64,
        )
        self.assertNotEqual(bad_tok.returncode, 0)

    def test_rejects_expired_idle_lease(self):
        self._write_live_lease(since=1000, idle_limit=60)
        res = self.run_check(
            self.sid, "--project-root", self.harness.fixture_repo, "--session", self.session_id,
        )
        self.assertNotEqual(res.returncode, 0, res.stdout.decode())


class AuthUnlock(DevContainerTestCase):
    """Repo-less `dev-container auth-unlock [--gh | --project <name>]` writes 0600 RAM files under DEV_CONTAINER_RUN_DIR."""

    def setUp(self):
        super().setUp()
        self.harness.build_fixture_repo(with_parent_env=IDENTITY)
        self.engine = os.path.join(REPO_ROOT, SCRIPT_REL)
        self.run_dir = os.path.join(self.harness.tmp, "ram-run")
        os.makedirs(self.run_dir, mode=0o700)
        self.outside = os.path.join(self.harness.tmp, "outside-cwd")
        os.makedirs(self.outside, exist_ok=True)

    def run_unlock(self, *args, stdin_text=None, **extra):
        env = self.harness._env(None)
        env.pop("DEV_CONTAINER_CALLER_PWD", None)
        env["DEV_CONTAINER_RUN_DIR"] = self.run_dir
        env.update(extra)
        return subprocess.run(
            ["bash", self.engine, "auth-unlock", *args],
            cwd=self.outside, env=env,
            input=stdin_text.encode("utf-8") if stdin_text is not None else b"",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
        )

    def _ram_files(self):
        found = []
        for root, _, names in os.walk(self.run_dir):
            for name in names:
                found.append(os.path.join(root, name))
        return found

    def test_auth_unlock_gh_writes_0600_to_ram_dir_and_never_to_state(self):
        secret = "ghp_SENTINEL_RAM_GH_73"
        res = self.run_unlock("--gh", stdin_text=secret + "\n")
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        self.assertNotIn(secret, (res.stdout + res.stderr).decode())

        files = self._ram_files()
        self.assertTrue(files, "expected a RAM credential file in DEV_CONTAINER_RUN_DIR")
        for path in files:
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600, path)

        for root, _, names in os.walk(self.harness.state_dir):
            for name in names:
                with open(os.path.join(root, name), encoding="utf-8", errors="replace") as handle:
                    self.assertNotIn(secret, handle.read())

    def test_auth_unlock_project_writes_0600_to_ram_dir_and_never_to_state(self):
        secret = "PROJECT_SENTINEL_73=supersecret\n"
        res = self.run_unlock("--project", "demo-proj", stdin_text=secret)
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        files = self._ram_files()
        self.assertTrue(files)
        for path in files:
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600, path)
        for root, _, names in os.walk(self.harness.state_dir):
            for name in names:
                with open(os.path.join(root, name), encoding="utf-8", errors="replace") as handle:
                    self.assertNotIn("supersecret", handle.read())

    def test_rejects_empty_stdin_argv_secret_or_missing_target(self):
        self.assertNotEqual(self.run_unlock("--gh", stdin_text="").returncode, 0)
        self.assertNotEqual(self.run_unlock("--gh", "secret-in-argv", stdin_text="x").returncode, 0)
        self.assertNotEqual(self.run_unlock(stdin_text="x").returncode, 0)

    def test_forge_lookup_reads_gh_token_from_ram_dir(self):
        secret = "ghp_SENTINEL_FORGE_LOOKUP_73"
        res = self.run_unlock("--gh", stdin_text=secret + "\n")
        self.assertEqual(res.returncode, 0, res.stderr.decode())

        env = self.harness._env(None)
        env["DEV_CONTAINER_RUN_DIR"] = self.run_dir
        env["DEV_CONTAINER_LIB"] = "1"
        env["FORGE_AUTH"] = "token"
        probe = subprocess.run(
            [
                "bash", "-c",
                '. "$0"; forge_host_credential_load && printf "%s\\n" "$FORGE_HOST_SECRET"',
                self.engine,
            ],
            cwd=self.harness.fixture_repo, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr.decode())
        self.assertEqual(probe.stdout.decode().strip(), secret)


if __name__ == "__main__":
    unittest.main()

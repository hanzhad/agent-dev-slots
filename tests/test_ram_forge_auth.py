import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

from harness import (
    DevContainerHarness,
    DevContainerTestCase,
    REPO_ROOT,
    SCRIPT_REL,
    project_env_text,
)

ENGINE = os.path.join(REPO_ROOT, SCRIPT_REL)
FORGE_CRED_LIB = os.path.join(REPO_ROOT, "lib", "forge-credential.sh")
SCHEDULE_LIB = os.path.join(REPO_ROOT, "lib", "schedule.sh")
TEMPLATE_COMPOSE = os.path.join(REPO_ROOT, "templates", "docker-compose.yml")

RAM_PROJ_TOKEN = "ghp_SENTINEL_ram_proj_01"
RAM_SHARED_TOKEN = "ghp_SENTINEL_ram_shared_02"
OLD_ENV_TOKEN = "ghp_SENTINEL_old_disk_03"
IDENTITY = "GIT_USER_NAME=demo-agent\nGIT_USER_EMAIL=demo-agent@example.com\n"


def output_of(result):
    out = result.stdout.decode() if isinstance(result.stdout, bytes) else result.stdout
    err = result.stderr.decode() if isinstance(result.stderr, bytes) else result.stderr
    return out + err


def write_secret(path, text, mode=0o600):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(path, mode)


def read_text(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


class TestProjectEnvRamTokenMode(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ram-pe-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _run_project(self, text):
        pdir = tempfile.mkdtemp(dir=self.tmp)
        write_secret(os.path.join(pdir, "project.env"), text, mode=0o644)
        env = dict(os.environ, DEV_CONTAINER_HOME=os.path.join(self.tmp, "state"))
        return subprocess.run(
            ["bash", ENGINE, "project", pdir],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=self.tmp,
            timeout=30,
        )

    def test_forge_auth_token_without_forge_auth_file_is_accepted(self):
        text = project_env_text(FORGE_AUTH="token")
        res = self._run_project(text)
        out = res.stdout.decode()
        self.assertEqual(res.returncode, 0, output_of(res))
        self.assertIn("FORGE_AUTH=token", out)
        self.assertNotIn("FORGE_AUTH_FILE=", out)

    def test_forge_auth_app_without_forge_auth_file_still_fails_naming_it(self):
        text = project_env_text(FORGE_AUTH="app")
        res = self._run_project(text)
        self.assertNotEqual(res.returncode, 0, output_of(res))
        self.assertIn("FORGE_AUTH_FILE", res.stderr.decode())


class TestRunDirOf(unittest.TestCase):
    def _run_dir(self, **env_overrides):
        env = {k: v for k, v in os.environ.items() if k not in ("DEV_CONTAINER_RAM_DIR", "DEV_CONTAINER_RUN_DIR")}
        env.update(env_overrides)
        res = subprocess.run(
            ["bash", "-c", '. "$1"; run_dir_of', "bash", SCHEDULE_LIB],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        return res.stdout.strip()

    def test_run_dir_of_prefers_ram_dir_over_run_dir(self):
        self.assertEqual(
            self._run_dir(DEV_CONTAINER_RAM_DIR="/tmp/ram-dir", DEV_CONTAINER_RUN_DIR="/tmp/run-dir"),
            "/tmp/ram-dir",
        )

    def test_run_dir_of_falls_back_to_run_dir_then_default(self):
        self.assertEqual(self._run_dir(DEV_CONTAINER_RUN_DIR="/tmp/run-dir"), "/tmp/run-dir")
        self.assertEqual(self._run_dir(), "/run/dev-container")


class RamAuthHarness(DevContainerHarness):
    DOCKER_WRAPPER = r"""#!/usr/bin/env bash
set -u
cap="${RAM_AUTH_CAP:?}"
base="$(dirname "$0")/docker-base"
if [[ "${1:-}" == "compose" ]]; then
  for a in "$@"; do
    if [[ "$a" == "exec" ]]; then
      case "$*" in
        *"pgrep sshd"*|*"authorized_keys.d"*|*"dev-container-provision"*|*"command -v gh"*) ;;
        *)
          printf '%s\n' "$*" >> "$cap/exec_argv.log"
          printf '%s\n' "${GH_TOKEN-UNSET}" >> "$cap/exec_token.log"
          ;;
      esac
      break
    fi
  done
fi
exec "$base" "$@"
"""

    def __init__(self):
        self.ram_dir = None
        self.cap_dir = None
        self.gh_log_dir = None
        super().__init__()
        self.ram_dir = os.path.join(self.tmp, "ram-dir")
        self.cap_dir = os.path.join(self.tmp, "cap-dir")
        self.gh_log_dir = os.path.join(self.tmp, "gh-dir")
        os.makedirs(self.ram_dir, mode=0o700, exist_ok=True)
        os.makedirs(self.cap_dir, mode=0o700, exist_ok=True)
        os.makedirs(self.gh_log_dir, mode=0o700, exist_ok=True)

    def _build_stub_bin(self):
        super()._build_stub_bin()
        docker_path = os.path.join(self.stub_bin, "docker")
        base_path = os.path.join(self.stub_bin, "docker-base")
        shutil.move(docker_path, base_path)
        self._write_stub("docker", self.DOCKER_WRAPPER)
        self._write_stub(
            "gh",
            r"""#!/usr/bin/env bash
set -u
log="${GH_LOG_DIR:?}"
printf '%s\n' "$*" >> "$log/argv.log"
printf '%s\n' "${GH_TOKEN-UNSET}" >> "$log/token.log"
if [[ "${GH_LIVE_FAIL:-0}" == "1" ]]; then
  echo "HTTP 401: Bad credentials" >&2
  exit 1
fi
echo "octocat"
""",
        )

    def _env(self, port_overrides):
        env = super()._env(port_overrides)
        env.pop("GH_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
        env["DEV_CONTAINER_RAM_DIR"] = self.ram_dir
        env["RAM_AUTH_CAP"] = self.cap_dir
        env["GH_LOG_DIR"] = self.gh_log_dir
        return env


class RamAuthTestCase(DevContainerTestCase):
    harness_class = RamAuthHarness

    def setUp(self):
        self.harness = self.harness_class()
        self.addCleanup(self.harness.cleanup)
        self.harness.build_fixture_repo(
            with_parent_env=IDENTITY,
            project_env=project_env_text(FORGE_AUTH="token"),
        )

    def ram_project_path(self, project="demo"):
        return os.path.join(self.harness.ram_dir, f"project-{project}")

    def ram_shared_path(self):
        return os.path.join(self.harness.ram_dir, "token")

    def write_project_token(self, token=RAM_PROJ_TOKEN, project="demo", mode=0o600):
        write_secret(self.ram_project_path(project), token + "\n", mode=mode)

    def write_shared_token(self, token=RAM_SHARED_TOKEN, mode=0o600):
        write_secret(self.ram_shared_path(), token + "\n", mode=mode)

    def engine(self, *args, caller_pwd=None, **extra_env):
        overrides = dict(extra_env)
        overrides["DEV_CONTAINER_CALLER_PWD"] = caller_pwd or self.harness.fixture_repo
        return subprocess.run(
            ["bash", ENGINE, *args],
            cwd=self.harness.tmp,
            env=self.harness._env(overrides),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120,
        )

    def read_cap_lines(self, name):
        path = os.path.join(self.harness.cap_dir, name)
        if not os.path.isfile(path):
            return []
        return read_text(path).splitlines()

    def read_gh_lines(self, name):
        path = os.path.join(self.harness.gh_log_dir, name)
        if not os.path.isfile(path):
            return []
        return read_text(path).splitlines()


class TestRamTokenResolutionAndPermissions(RamAuthTestCase):
    def test_project_ram_token_takes_precedence_over_shared_token(self):
        self.write_project_token(RAM_PROJ_TOKEN)
        self.write_shared_token(RAM_SHARED_TOKEN)

        acq = self.harness.run_acquire()
        self.assertEqual(acq.returncode, 0, output_of(acq))
        slot = self.harness.acquired_slot_name(acq)
        res = self.engine("run", slot, "--", "true")
        self.assertEqual(res.returncode, 0, output_of(res))
        self.assertEqual(self.read_cap_lines("exec_token.log"), [RAM_PROJ_TOKEN])

    def test_shared_token_used_as_fallback_when_project_ram_file_absent(self):
        self.write_shared_token(RAM_SHARED_TOKEN)

        doc = self.engine("doctor")
        self.assertEqual(doc.returncode, 0, output_of(doc))
        acq = self.harness.run_acquire()
        self.assertEqual(acq.returncode, 0, output_of(acq))
        slot = self.harness.acquired_slot_name(acq)
        res = self.engine("run", slot, "--", "true")
        self.assertEqual(res.returncode, 0, output_of(res))
        self.assertEqual(self.read_cap_lines("exec_token.log"), [RAM_SHARED_TOKEN])

    def test_mode_0600_enforced_on_ram_token_file(self):
        self.write_project_token(RAM_PROJ_TOKEN, mode=0o644)

        doc = self.engine("doctor")
        self.assertNotEqual(doc.returncode, 0, output_of(doc))
        self.assertRegex(output_of(doc), r"0?600")

        acq = self.harness.run_acquire()
        self.assertNotEqual(acq.returncode, 0, output_of(acq))
        self.assertIn(self.ram_project_path(), output_of(acq))

    def test_absent_ram_token_fails_doctor_acquire_and_run_with_auth_unlock_hint(self):
        doc = self.engine("doctor")
        doc_text = output_of(doc)
        self.assertNotEqual(doc.returncode, 0, doc_text)
        self.assertIn(self.ram_project_path(), doc_text)
        self.assertIn("dev-container auth-unlock --project demo", doc_text)
        self.assertNotIn("pin-vault", doc_text.lower())

        acq = self.harness.run_acquire()
        acq_text = output_of(acq)
        self.assertNotEqual(acq.returncode, 0, acq_text)
        self.assertIn(self.ram_project_path(), acq_text)
        self.assertIn("dev-container auth-unlock --project demo", acq_text)
        self.assertNotIn("pin-vault", acq_text.lower())

        # Acquire with a token, then remove the RAM token and verify `run` fails.
        self.write_project_token(RAM_PROJ_TOKEN)
        acq_ok = self.harness.run_acquire()
        self.assertEqual(acq_ok.returncode, 0, output_of(acq_ok))
        slot = self.harness.acquired_slot_name(acq_ok)
        os.remove(self.ram_project_path())

        res = self.engine("run", slot, "--", "true")
        run_text = output_of(res)
        self.assertNotEqual(res.returncode, 0, run_text)
        self.assertIn(self.ram_project_path(), run_text)
        self.assertIn("dev-container auth-unlock --project demo", run_text)
        self.assertNotIn("pin-vault", run_text.lower())


class TestRamTokenRuntimeAndHostCredentials(RamAuthTestCase):
    def test_sync_agent_auth_env_removes_gh_token_from_slot_env(self):
        self.write_project_token(RAM_PROJ_TOKEN)
        acq = self.harness.run_acquire()
        self.assertEqual(acq.returncode, 0, output_of(acq))
        slot = self.harness.acquired_slot_name(acq)

        # Plant a stale GH_TOKEN in $STATE/env/<slot>.env and run `up` to trigger sync_agent_auth_env.
        env_file = self.harness.env_path(slot)
        with open(env_file, "a", encoding="utf-8") as handle:
            handle.write(f"GH_TOKEN={OLD_ENV_TOKEN}\n")

        up = self.engine("up", slot)
        self.assertEqual(up.returncode, 0, output_of(up))
        env_contents = read_text(env_file)
        self.assertNotIn("GH_TOKEN=", env_contents)
        self.assertNotIn(RAM_PROJ_TOKEN, env_contents)
        self.assertFalse(os.path.exists(os.path.join(self.harness.fixture_repo, ".devcontainer", "agent.env")))

    def test_cmd_run_passes_gh_token_per_exec_via_exec_e(self):
        self.write_project_token(RAM_PROJ_TOKEN)
        acq = self.harness.run_acquire()
        self.assertEqual(acq.returncode, 0, output_of(acq))
        slot = self.harness.acquired_slot_name(acq)

        res = self.engine("run", slot, "--", "true")
        text = output_of(res)
        self.assertEqual(res.returncode, 0, text)
        self.assertNotIn(RAM_PROJ_TOKEN, text)
        argv_lines = self.read_cap_lines("exec_argv.log")
        self.assertEqual(len(argv_lines), 1, argv_lines)
        self.assertRegex(argv_lines[0], r"\bexec\b.*-e GH_TOKEN\b")
        self.assertNotIn(RAM_PROJ_TOKEN, argv_lines[0])
        self.assertEqual(self.read_cap_lines("exec_token.log"), [RAM_PROJ_TOKEN])

    def test_doctor_live_verifies_ram_token_and_prints_checked_ram_file(self):
        self.write_project_token(RAM_PROJ_TOKEN)
        res = self.engine("doctor", "--live")
        text = output_of(res)
        self.assertEqual(res.returncode, 0, text)
        self.assertIn(self.ram_project_path(), text)
        self.assertNotIn(RAM_PROJ_TOKEN, text)
        self.assertEqual(self.read_gh_lines("token.log"), [RAM_PROJ_TOKEN])

        # Rejected token fails without leaking the secret.
        res_fail = self.engine("doctor", "--live", GH_LIVE_FAIL="1")
        fail_text = output_of(res_fail)
        self.assertNotEqual(res_fail.returncode, 0, fail_text)
        self.assertNotIn(RAM_PROJ_TOKEN, fail_text)


class TestForgeHostCredentialLoadRam(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ram-host-cred-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ram_dir = os.path.join(self.tmp, "ram")
        self.bin_dir = os.path.join(self.tmp, "bin")
        os.makedirs(self.ram_dir, mode=0o700)
        os.makedirs(self.bin_dir, mode=0o700)
        self.repo = os.path.join(self.tmp, "repo")
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        subprocess.run(["git", "-C", self.repo, "remote", "add", "origin", "https://github.com/example/demo.git"], check=True)

    def _sh(self, body):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "GH_", "FORGE_"))}
        env["DEV_CONTAINER_RAM_DIR"] = self.ram_dir
        env["PATH"] = self.bin_dir + os.pathsep + env.get("PATH", "")
        preamble = f"""
set -u
. "{SCHEDULE_LIB}"
. "{FORGE_CRED_LIB}"
FORGE_AUTH=token
FORGE_AUTH_FILE=""
SLOT_PROJECT_PREFIX=demo
agent_auth_file() {{ echo ""; }}
auth_value() {{ return 0; }}
"""
        return subprocess.run(
            ["bash", "-c", preamble + body],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=30,
        )

    def test_forge_git_gh_and_container_env_use_ram_token(self):
        write_secret(os.path.join(self.ram_dir, "project-demo"), RAM_PROJ_TOKEN + "\n", mode=0o600)

        r_git = self._sh(f'printf "protocol=https\\nhost=github.com\\n\\n" | forge_git -C "{self.repo}" credential fill')
        self.assertEqual(r_git.returncode, 0, r_git.stderr)
        self.assertIn("password=" + RAM_PROJ_TOKEN, r_git.stdout)

        write_secret(
            os.path.join(self.bin_dir, "gh"),
            '#!/usr/bin/env bash\nprintf "GH_TOKEN=%s\\n" "${GH_TOKEN-UNSET}"\n',
            mode=0o755,
        )
        r_gh = self._sh("forge_gh api user")
        self.assertEqual(r_gh.returncode, 0, r_gh.stderr)
        self.assertIn("GH_TOKEN=" + RAM_PROJ_TOKEN, r_gh.stdout)

        r_cenv = self._sh('forge_container_env "https://github.com/example/demo.git"; printf "SECRET=%s\\nARGS=%s\\n" "$FORGE_HOST_SECRET" "${FORGE_CONTAINER_ENV[*]}"')
        self.assertEqual(r_cenv.returncode, 0, r_cenv.stderr)
        self.assertIn("SECRET=" + RAM_PROJ_TOKEN, r_cenv.stdout)
        self.assertIn("--env=FORGE_HOST_SECRET", r_cenv.stdout)


class TestAdoptWireForgeAuthRam(RamAuthTestCase):
    def _fresh_github_repo(self, name):
        root = os.path.join(self.harness.tmp, name)
        os.makedirs(root)
        git = lambda *a: subprocess.run(
            [self.harness.real_git_bin, "-C", root, *a],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        git("init", "-q")
        git("config", "user.email", "f@example.com")
        git("config", "user.name", "f")
        git("remote", "add", "origin", f"https://github.com/example/{name}.git")
        write_secret(os.path.join(root, "package.json"), "{}\n", mode=0o644)
        git("add", "-A")
        git("commit", "-qm", "init")
        return root

    def test_adopt_wires_forge_auth_token_without_file_when_project_ram_token_exists(self):
        root = self._fresh_github_repo("proj-ram-app")
        self.write_project_token(RAM_PROJ_TOKEN, project="proj-ram-app")

        res = self.engine("adopt", root, caller_pwd=root)
        self.assertEqual(res.returncode, 0, output_of(res))
        pe = read_text(os.path.join(root, "project.env"))
        self.assertIn("FORGE_AUTH=token", pe)
        self.assertNotIn("FORGE_AUTH_FILE=", pe)
        self.assertFalse(os.path.exists(os.path.join(root, ".devcontainer", "agent.env")))

    def test_adopt_wires_forge_auth_token_without_file_when_shared_ram_token_exists(self):
        root = self._fresh_github_repo("shared-ram-app")
        self.write_shared_token(RAM_SHARED_TOKEN)

        res = self.engine("adopt", root, caller_pwd=root)
        self.assertEqual(res.returncode, 0, output_of(res))
        pe = read_text(os.path.join(root, "project.env"))
        self.assertIn("FORGE_AUTH=token", pe)
        self.assertNotIn("FORGE_AUTH_FILE=", pe)
        self.assertFalse(os.path.exists(os.path.join(root, ".devcontainer", "agent.env")))


class TestTemplateComposeSlotWorkspaceVolume(RamAuthTestCase):
    def test_template_docker_compose_declares_external_slot_workspace_volume(self):
        text = read_text(TEMPLATE_COMPOSE)
        self.assertIn("slot-workspace:", text)
        self.assertIn("external: true", text)
        self.assertIn("SLOT_WORKSPACE_VOLUME:-", text)

    def test_adopt_template_and_doctor_emit_zero_slot_workspace_warnings(self):
        root = os.path.join(self.harness.tmp, "tpl-app")
        os.makedirs(root)
        git = lambda *a: subprocess.run(
            [self.harness.real_git_bin, "-C", root, *a],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        git("init", "-q")
        git("config", "user.email", "f@example.com")
        git("config", "user.name", "f")
        write_secret(os.path.join(root, "package.json"), "{}\n", mode=0o644)
        git("add", "-A")
        git("commit", "-qm", "init")

        adopt_res = self.engine("adopt", "--template", root, caller_pwd=root)
        adopt_text = output_of(adopt_res)
        self.assertEqual(adopt_res.returncode, 0, adopt_text)
        self.assertEqual([l for l in adopt_text.splitlines() if "slot-workspace" in l], [])

        doc_res = self.engine("doctor", caller_pwd=root)
        doc_text = output_of(doc_res)
        self.assertEqual(doc_res.returncode, 0, doc_text)
        self.assertEqual([l for l in doc_text.splitlines() if "slot-workspace" in l], [])


if __name__ == "__main__":
    unittest.main()

import os
import subprocess
import tarfile
import unittest

from engine_stub import FakeSshCase, THIN
from harness import DevContainerTestCase


def _write_file(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


class TestSyncProjectClient(FakeSshCase):
    """Client-side contract for `dev-container-thin sync-project`."""

    def setUp(self):
        super().setUp()
        self.git = "/usr/bin/git"
        self.local_repo = os.path.join(self.tmp, "proto-app")
        os.makedirs(self.local_repo)
        _write_file(os.path.join(self.local_repo, "README.md"), "# proto\n")
        _write_file(os.path.join(self.local_repo, ".env.example"), "PORT=3000\n")
        _write_file(os.path.join(self.local_repo, ".env.test"), "NODE_ENV=test\n")
        _write_file(os.path.join(self.local_repo, "project.env"), "PROJECT=proto-app\n")
        # Secrets and marker that must be excluded from the stream
        _write_file(os.path.join(self.local_repo, ".env"), "SECRET=1\n")
        _write_file(os.path.join(self.local_repo, ".env.local"), "SECRET=2\n")
        _write_file(os.path.join(self.local_repo, "cert.pem"), "PEM\n")
        _write_file(os.path.join(self.local_repo, "private.key"), "KEY\n")
        _write_file(os.path.join(self.local_repo, ".dev-container-adopted"), "1\n")

    def _init_git(self, path):
        for args in (
            ["init", "-q", "-b", "main"],
            ["config", "user.name", "demo-agent"],
            ["config", "user.email", "demo-agent@example.com"],
            ["add", "README.md", ".env.example", ".env.test", "project.env"],
            ["commit", "-q", "-m", "init"],
        ):
            subprocess.run([self.git, "-C", path, *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def _install_tar_capture_ssh(self, remote_projects):
        tar_out = os.path.join(self.tmp, "streamed.tar")
        dc_log = os.path.join(self.tmp, "remote-dc.log")
        dc_env_log = os.path.join(self.tmp, "remote-dc.env")
        remote_bin = os.path.join(self.tmp, "remote-bin")
        os.makedirs(remote_bin, exist_ok=True)
        dc_stub = os.path.join(remote_bin, "dev-container")
        _write_file(
            dc_stub,
            "#!/bin/sh\n"
            f'{{ echo "@@DC@@"; for a in "$@"; do printf \'%s\\n\' "$a"; done; }} >> "{dc_log}"\n'
            f'env > "{dc_env_log}"\n'
            f'cat > "{tar_out}"\n'
            "exit 0\n",
        )
        os.chmod(dc_stub, 0o755)
        ssh_stub = (
            "#!/bin/sh\n"
            '{ echo "@@CALL@@"; for a in "$@"; do printf \'%s\\n\' "$a"; done; } >> "${FAKE_SSH_LOG:?}"\n'
            'while [ "$#" -gt 0 ]; do\n'
            '  case "$1" in\n'
            '    -t|-T|-N|-q|-v|-4|-6) shift ;;\n'
            '    -o|-i|-p|-l|-L|-F|-W|-J) shift 2 ;;\n'
            '    -o*|-i*|-p*|-l*|-L*|-F*) shift ;;\n'
            '    --) shift; break ;;\n'
            '    -*) shift ;;\n'
            '    *) break ;;\n'
            '  esac\n'
            'done\n'
            '[ "$#" -gt 0 ] && shift\n'
            f'PATH="{remote_bin}:/usr/bin:/bin" DEV_CONTAINER_PROJECTS_ROOT="{remote_projects}" exec /bin/sh -c "$*"\n'
        )
        self._stub("ssh", ssh_stub)
        return tar_out, dc_log, dc_env_log

    def test_sync_project_refuses_non_git_dir_without_autocommit(self):
        self._install_tar_capture_ssh(self.projects)
        res = self.sh(THIN, "sync-project", self.local_repo, env=self.env(PATH=f"{self.fake_bin}:/usr/bin:/bin"))
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self.ssh_calls(), [])

    def test_sync_project_refuses_dirty_git_repo_without_autocommit(self):
        self._init_git(self.local_repo)
        _write_file(os.path.join(self.local_repo, "README.md"), "# dirty\n")
        self._install_tar_capture_ssh(self.projects)
        res = self.sh(THIN, "sync-project", self.local_repo, env=self.env(PATH=f"{self.fake_bin}:/usr/bin:/bin"))
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self.ssh_calls(), [])

    def test_sync_project_autocommit_initializes_main_excludes_secrets_and_writes_marker(self):
        tar_out, dc_log, dc_env_log = self._install_tar_capture_ssh("/remote/projects")
        res = self.sh(
            THIN,
            "sync-project",
            self.local_repo,
            "--name",
            "custom-name",
            "--autocommit",
            env=self.env(PATH=f"{self.fake_bin}:/usr/bin:/bin"),
        )
        self.assertEqual(res.returncode, 0, res.stderr.decode())

        branch = subprocess.run(
            [self.git, "-C", self.local_repo, "symbolic-ref", "--short", "HEAD"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ).stdout.decode().strip()
        self.assertEqual(branch, "main")

        calls = self.ssh_calls()
        self.assertEqual(len(calls), 1)
        self.assertIn("-T", calls[0])
        self.assertNotIn("-t", calls[0])
        with open(dc_env_log, encoding="utf-8") as handle:
            self.assertIn("BASH_ENV=/dev/null", handle.read().splitlines())

        with tarfile.open(tar_out, "r:*") as tf:
            names = {m.name.removeprefix("./") for m in tf.getmembers()}
        self.assertIn("README.md", names)
        self.assertIn(".env.example", names)
        self.assertIn(".env.test", names)
        self.assertIn("project.env", names)
        for excluded in (".env", ".env.local", "cert.pem", "private.key", ".dev-container-adopted"):
            self.assertNotIn(excluded, names)

        marker = os.path.join(self.local_repo, ".dev-container-adopted")
        self.assertTrue(os.path.isfile(marker))
        status = subprocess.run(
            [self.git, "-C", self.local_repo, "status", "--porcelain"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ).stdout.decode()
        self.assertNotIn(".dev-container-adopted", status)

    def test_sync_project_autocommit_excludes_nested_secrets_from_git_and_tar(self):
        nested_secret = "super-secret-nested-sentinel-xyz"
        nested_local_secret = "super-secret-nested-local-sentinel-abc"
        _write_file(os.path.join(self.local_repo, "sub", ".env"), f"TOKEN={nested_secret}\n")
        _write_file(os.path.join(self.local_repo, "sub", ".env.local"), f"TOKEN={nested_local_secret}\n")
        _write_file(os.path.join(self.local_repo, "sub", ".env.example"), "PORT=4000\n")

        tar_out = os.path.join(self.tmp, "nested-synced.tar")
        self._stub(
            "ssh",
            "#!/bin/sh\n"
            f'cat > "{tar_out}"\n'
            "exit 0\n",
        )
        res = self.sh(
            THIN,
            "sync-project",
            self.local_repo,
            "--autocommit",
            cwd=self.tmp,
            env=self.env(DEV_CONTAINER_SSH_TARGET="dev-engine"),
        )
        self.assertEqual(res.returncode, 0, res.stderr.decode())

        tracked = subprocess.run(
            [self.git, "-C", self.local_repo, "ls-files"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ).stdout.splitlines()
        self.assertNotIn("sub/.env", tracked)
        self.assertNotIn("sub/.env.local", tracked)
        self.assertIn("sub/.env.example", tracked)

        with open(tar_out, "rb") as handle:
            raw_tar = handle.read()
        self.assertNotIn(nested_secret.encode("utf-8"), raw_tar)
        self.assertNotIn(nested_local_secret.encode("utf-8"), raw_tar)


class TestSyncProjectEngine(DevContainerTestCase):
    """Engine-side contract for `sync-project` / `cmd_adopt` with local prototypes."""

    def test_adopt_supports_local_prototype_without_remote_and_wires_forge_auth_when_present(self):
        self.harness.build_fixture_repo(with_parent_env="GIT_USER_NAME=demo-agent\nGIT_USER_EMAIL=demo-agent@example.com\n")
        proto = os.path.join(os.path.dirname(self.harness.fixture_repo), "local-proto")
        os.makedirs(proto)
        _write_file(os.path.join(proto, "package.json"), '{"name":"local-proto"}\n')
        git = self.harness.real_git_bin
        for args in (
            ["init", "-q", "-b", "main"],
            ["config", "user.name", "demo-agent"],
            ["config", "user.email", "demo-agent@example.com"],
            ["add", "package.json"],
            ["commit", "-q", "-m", "initial"],
        ):
            subprocess.run([git, "-C", proto, *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        res = self.harness.run("adopt", proto)
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        self.assertTrue(os.path.isfile(os.path.join(proto, "project.env")))

        # With GitHub remote + /run/dev-container RAM auth token, adopt wires FORGE_AUTH
        subprocess.run(
            [git, "-C", proto, "remote", "add", "origin", "https://github.com/example-org/local-proto.git"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        ram_dir = os.path.join(self.harness.tmp, "ram-auth")
        os.makedirs(ram_dir, mode=0o700, exist_ok=True)
        _write_file(os.path.join(ram_dir, "token"), "test-ram-forge-token\n")
        os.chmod(os.path.join(ram_dir, "token"), 0o600)
        os.remove(os.path.join(proto, "project.env"))

        env_gh = self.harness._env(None)
        env_gh["DEV_CONTAINER_RAM_DIR"] = ram_dir
        res_gh = subprocess.run(
            [self.harness.script, "adopt", proto],
            env=env_gh,
            cwd=proto,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )
        self.assertEqual(res_gh.returncode, 0, res_gh.stderr.decode())
        with open(os.path.join(proto, "project.env"), encoding="utf-8") as handle:
            self.assertIn("FORGE_AUTH=", handle.read())


if __name__ == "__main__":
    unittest.main()

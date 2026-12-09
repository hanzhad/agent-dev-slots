import os
import socket
import subprocess
import unittest

from dockerkit import ENGINE, RealEngineCase, docker, needs_docker


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@needs_docker
class EngineSshdBox(RealEngineCase):
    """Real-Docker tests for the self-contained SSH engine container box."""

    def setUp(self):
        self.ssh_port = free_port()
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

    def cleanup_docker(self):
        super().cleanup_docker()
        for suffix in ("projects", "state", "home"):
            docker("volume", "rm", "-f", f"{self.name}-{suffix}", check=False)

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

        # Host key permissions: 0700 root:root dir and 0600 root:root key
        host_dir = os.path.join(self.state, "ssh-host")
        self.assertEqual(self.inside("stat", "-c", "%a:%u:%g", host_dir).stdout.strip(), "700:0:0")
        self.assertEqual(
            self.inside("stat", "-c", "%a:%u:%g", os.path.join(host_dir, "ssh_host_ed25519_key")).stdout.strip(),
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
        self.inside("pkill", "-9", "sshd")
        wait_res = docker("wait", self.name, check=False)
        self.assertNotEqual(wait_res.stdout.strip(), "0")


if __name__ == "__main__":
    unittest.main()

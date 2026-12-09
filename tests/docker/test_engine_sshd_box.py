import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
import unittest

from dockerkit import ENGINE, docker, needs_docker, shared_engine_image


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@needs_docker
class EngineSshdBox(unittest.TestCase):
    """Real-docker tests for the self-contained SSH engine box (named volumes, entrypoint, sshd)."""

    def setUp(self):
        self.uid = secrets.token_hex(3)
        self.name = f"dct{self.uid}-sshbox"
        self.image = shared_engine_image()
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="dct-sshbox-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, "home")
        self.state = os.path.join(self.home, ".dev-containers")
        os.makedirs(self.home)

        self.ssh_port = _free_port()
        self.key_path = os.path.join(self.tmp, "id_ed25519")
        subprocess.run(
            ["ssh-keygen", "-q", "-N", "", "-t", "ed25519", "-f", self.key_path],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.pub_path = self.key_path + ".pub"
        self.addCleanup(self.cleanup_docker)
        self.install()

    def cleanup_docker(self):
        docker("rm", "-f", self.name, check=False)
        for suffix in ("projects", "state", "home"):
            docker("volume", "rm", "-f", f"{self.name}-{suffix}", check=False)

    def env(self, **extra):
        env = dict(os.environ)
        for name in ("DEV_CONTAINER_HOME", "DOCKER_HOST"):
            env.pop(name, None)
        env.update(HOME=self.home, DEV_CONTAINER_ENGINE_NAME=self.name, DEV_CONTAINER_ENGINE_IMAGE=self.image)
        env.update(extra)
        return env

    def install(self, *extra_args):
        res = subprocess.run(
            [
                "/bin/sh", ENGINE, "install",
                "--ssh-port", f"127.0.0.1:{self.ssh_port}",
                "--authorized-key", self.pub_path,
                *extra_args,
            ],
            cwd=self.tmp, env=self.env(),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=900,
        )
        self.assertEqual(res.returncode, 0, res.stderr)

    def inside(self, *cmd, user=None, check=True):
        flags = ["-u", user] if user else []
        return docker("exec", *flags, self.name, *cmd, check=check)

    def ssh(self, *cmd, stdin_text=None):
        user = os.environ.get("USER") or self.inside("id", "-un").stdout.strip()
        return subprocess.run(
            [
                "ssh", "-T",
                "-i", self.key_path,
                "-p", str(self.ssh_port),
                "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=no",
                "-o", "UserKnownHostsFile=/dev/null",
                f"{user}@127.0.0.1",
                *cmd,
            ],
            input=stdin_text, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
        )

    def wait_for_ssh(self):
        deadline = time.monotonic() + 20.0
        last = None
        while time.monotonic() < deadline:
            last = self.ssh("true")
            if last.returncode == 0:
                return
            time.sleep(0.25)
        self.fail(f"sshd never accepted pubkey auth on 127.0.0.1:{self.ssh_port}: {last.stderr if last else ''}")

    def test_ssh_pubkey_auth_environment_and_docker_socket_group(self):
        self.wait_for_ssh()

        # Alpine system accounts preserved, host user registered, docker socket gid in supplementary groups.
        passwd = self.inside("cat", "/etc/passwd").stdout
        self.assertRegex(passwd, r"(?m)^root:")
        self.assertRegex(passwd, r"(?m)^sshd:")
        user_id = self.ssh("id", "-u").stdout.strip()
        self.assertEqual(user_id, str(os.getuid()))
        self.assertEqual(self.ssh("docker", "info", "--format", "{{.ServerVersion}}").returncode, 0)

        # HostKey in root:root 0700 dir, 0600 root:root, and engine-box.conf present.
        host_key_dir = os.path.join(self.state, "ssh-host")
        self.assertEqual(self.inside("stat", "-c", "%u:%g:%a", host_key_dir).stdout.strip(), "0:0:700")
        self.assertEqual(
            self.inside("stat", "-c", "%u:%g:%a", os.path.join(host_key_dir, "ssh_host_ed25519_key")).stdout.strip(),
            "0:0:600",
        )
        conf = self.inside("cat", "/etc/ssh/sshd_config.d/engine-box.conf").stdout
        for directive in (
            "PubkeyAuthentication yes",
            "PasswordAuthentication no",
            "PermitRootLogin no",
            "AllowAgentForwarding no",
            "X11Forwarding no",
            "AllowTcpForwarding local",
            "GatewayPorts no",
        ):
            self.assertIn(directive, conf)

        # ~/.ssh/environment has 0600, literal values (no $VAR), and /usr/local/bin ahead of ~/.local/bin.
        env_path = os.path.join(self.home, ".ssh", "environment")
        self.assertEqual(self.inside("stat", "-c", "%a", env_path).stdout.strip(), "600")
        env_text = self.inside("cat", env_path).stdout
        self.assertNotIn("$", env_text)
        self.assertIn("DEV_CONTAINER_PROJECTS_MODE=volume", env_text)
        path_val = self.ssh("printenv", "PATH").stdout.strip()
        parts = path_val.split(":")
        self.assertLess(parts.index("/usr/local/bin"), parts.index(f"{self.home}/.local/bin"))

    def test_named_volumes_persist_across_reinstall_and_auth_unlock_stays_in_ram(self):
        self.wait_for_ssh()
        self.assertEqual(self.ssh("sh", "-c", "mkdir -p \"$DEV_CONTAINER_PROJECTS_ROOT\" && echo keep > \"$DEV_CONTAINER_PROJECTS_ROOT/marker\"").returncode, 0)

        secret = "ghp_SSH_BOX_RAM_73"
        unlocked = self.ssh("dev-container", "auth-unlock", "--gh", stdin_text=secret + "\n")
        self.assertEqual(unlocked.returncode, 0, unlocked.stderr)

        docker("rm", "-f", self.name)
        self.install()
        self.wait_for_ssh()

        marker = self.ssh("cat", "$DEV_CONTAINER_PROJECTS_ROOT/marker").stdout.strip()
        self.assertEqual(marker, "keep")
        # RAM tmpfs is wiped across container recreate.
        ram_files = self.inside("sh", "-c", "ls -A /run/dev-container").stdout.strip()
        self.assertEqual(ram_files, "")

    def test_supervisor_exits_nonzero_if_sshd_dies(self):
        self.wait_for_ssh()
        self.inside("pkill", "-9", "sshd")
        res = docker("wait", self.name, check=False)
        self.assertNotEqual(res.stdout.strip(), "0")


if __name__ == "__main__":
    unittest.main()

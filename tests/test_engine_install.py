import os
import subprocess
import unittest

from engine_stub import ENGINE, FakeDockerCase, option_values

SOCKET = "/var/run/docker.sock"


class EngineInstall(FakeDockerCase):
    """`scripts/engine install` starts the engine container; it needs docker and sh."""

    def setUp(self):
        super().setUp()
        self.state = os.path.join(self.home, ".dev-containers")
        self.limits = os.path.join(self.home, ".config", "machine-limits")
        os.makedirs(self.limits)

    def install(self, *args, env=None, stdin=None):
        kwargs = {"env": env}
        if stdin is not None:
            kwargs["stdin"] = stdin
        return self.sh(ENGINE, "install", *args, **kwargs)

    def started(self):
        runs = [c for c in self.calls_of("run") if "--rm" not in c]
        self.assertEqual(len(runs), 1, self.calls())
        return runs[0]

    def installed(self, *args, **extra):
        result = self.install(*args, env=self.env(**extra) if extra else None)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        return self.started()

    def volumes(self, call):
        return option_values(call, "-v", "--volume")

    def test_the_container_is_named_dev_container_and_restarts_unless_stopped(self):
        call = self.installed()
        self.assertIn("-d", call)
        self.assertEqual(option_values(call, "--name"), ["dev-container"])
        self.assertEqual(option_values(call, "--restart"), ["unless-stopped"])

    def test_the_container_carries_0_engine_compose_labels(self):
        call = self.installed()
        self.assertEqual(option_values(call, "--name"), ["dev-container"])
        labels = option_values(call, "-l", "--label")
        self.assertIn("com.docker.compose.project=0-engine", labels)
        self.assertIn("com.docker.compose.service=engine", labels)

    def test_the_image_is_built_locally_and_the_container_runs_that_image(self):
        call = self.installed()
        builds = self.calls_of("build")
        self.assertEqual(len(builds), 1, self.calls())
        tags = option_values(builds[0], "-t", "--tag")
        self.assertEqual(len(tags), 1, builds[0])
        self.assertIn(tags[0], call)
        self.assertNotIn("pull", [c[0] for c in self.calls()])

    def test_default_install_uses_named_volumes_scoped_to_container_name(self):
        call = self.installed()
        volumes = self.volumes(call)
        default_projects = os.path.join(self.home, "Projects")
        self.assertIn(f"dev-container-projects:{default_projects}", volumes)
        self.assertIn(f"dev-container-state:{self.state}", volumes)
        self.assertIn(f"dev-container-home:{self.home}", volumes)
        self.assertIn(f"{self.limits}:{self.limits}:ro", volumes)
        envs = option_values(call, "-e", "--env")
        self.assertIn("DEV_CONTAINER_PROJECTS_MODE=volume", envs)
        self.assertIn("DEV_CONTAINER_PROJECTS_VOLUME=dev-container-projects", envs)
        self.assertIn(f"DEV_CONTAINER_PROJECTS_ROOT={default_projects}", envs)
        self.assertIn(f"DEV_CONTAINER_HOME={self.state}", envs)
        self.assertIn(f"HOME={self.home}", envs)
        self.assertEqual([t for t in option_values(call, "--tmpfs") if t.split(":")[0] == self.home], [])
        self.assertFalse([v for v in volumes if v.endswith(":/etc/passwd:ro")], volumes)

    def test_custom_volume_names_and_nonexistent_projects_root_are_accepted_in_volume_mode(self):
        missing_root = os.path.join(self.tmp, "not-on-host", "Projects")
        call = self.installed(
            "--projects-volume", "custom-proj",
            "--state-volume", "custom-state",
            "--home-volume", "custom-home",
            "--projects-root", missing_root,
        )
        volumes = self.volumes(call)
        self.assertIn(f"custom-proj:{missing_root}", volumes)
        self.assertIn(f"custom-state:{self.state}", volumes)
        self.assertIn(f"custom-home:{self.home}", volumes)
        envs = option_values(call, "-e", "--env")
        self.assertIn("DEV_CONTAINER_PROJECTS_MODE=volume", envs)
        self.assertIn("DEV_CONTAINER_PROJECTS_VOLUME=custom-proj", envs)
        self.assertIn(f"DEV_CONTAINER_PROJECTS_ROOT={missing_root}", envs)

    def test_a_state_directory_from_the_environment_is_mounted_in_state_volume(self):
        elsewhere = os.path.join(self.tmp, "elsewhere-state")
        call = self.installed(DEV_CONTAINER_HOME=elsewhere)
        self.assertIn(f"dev-container-state:{elsewhere}", self.volumes(call))
        self.assertIn(f"DEV_CONTAINER_HOME={elsewhere}", option_values(call, "-e", "--env"))

    def test_projects_bind_mode_mounts_host_dir_and_refuses_nonexistent_dir(self):
        call = self.installed("--projects-bind", self.projects)
        self.assertIn(f"{self.projects}:{self.projects}", self.volumes(call))
        envs = option_values(call, "-e", "--env")
        self.assertIn("DEV_CONTAINER_PROJECTS_MODE=bind", envs)
        self.assertIn(f"DEV_CONTAINER_PROJECTS_ROOT={self.projects}", envs)

        bad = (
            open(self.docker_log, "w").close(),
            self.install("--projects-bind", os.path.join(self.tmp, "no-such-dir")),
        )[1]
        self.assertNotEqual(bad.returncode, 0)
        self.assertEqual([c for c in self.calls_of("run") if "--rm" not in c], [])
        self.assertIn("projects", (bad.stdout + bad.stderr).decode().lower())

    def test_ssh_port_defaults_to_loopback_2222_and_accepts_port_or_bind_ip_port(self):
        default_call = self.installed()
        self.assertIn("127.0.0.1:2222:2222", option_values(default_call, "-p", "--publish"))

        open(self.docker_log, "w").close()
        port_only = self.installed("--ssh-port", "2223")
        self.assertIn("127.0.0.1:2223:2222", option_values(port_only, "-p", "--publish"))

        open(self.docker_log, "w").close()
        with_ip = self.installed("--ssh-port", "0.0.0.0:2224")
        self.assertIn("0.0.0.0:2224:2222", option_values(with_ip, "-p", "--publish"))

        for bad_port in ("notaport", "0", "70000", "127.0.0.1:abc"):
            with self.subTest(bad_port=bad_port):
                res = self.install("--ssh-port", bad_port)
                self.assertNotEqual(res.returncode, 0)

    def test_authorized_key_seeds_state_volume_via_helper_container_from_file_or_stdin(self):
        key_file = os.path.join(self.tmp, "id_ed25519.pub")
        pub = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyMaterialForEngineBox test@example\n"
        with open(key_file, "w", encoding="utf-8") as handle:
            handle.write(pub)

        res = self.install("--authorized-key", key_file)
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        helpers = [c for c in self.calls_of("run") if "--rm" in c and "dev-container-state" in " ".join(c)]
        self.assertTrue(helpers, self.calls())

        # Also accepts '-' to read from stdin
        res_stdin = subprocess.run(
            ["/bin/sh", ENGINE, "install", "--authorized-key", "-"],
            cwd=self.tmp, env=self.env(), input=pub.encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
        )
        self.assertEqual(res_stdin.returncode, 0, res_stdin.stderr.decode())
        # Verify missing file is refused
        bad = self.install("--authorized-key", os.path.join(self.tmp, "missing.pub"))
        self.assertNotEqual(bad.returncode, 0)

    def test_schedule_intervals_are_passed_when_set(self):
        call = self.installed(
            DEV_CONTAINER_SCHEDULE_FAST="6",
            DEV_CONTAINER_SCHEDULE_SLOW="120",
            DEV_CONTAINER_SCHEDULE_TICK="1",
        )
        passed = option_values(call, "-e", "--env")
        self.assertIn("DEV_CONTAINER_SCHEDULE_FAST=6", passed)
        self.assertIn("DEV_CONTAINER_SCHEDULE_SLOW=120", passed)
        self.assertIn("DEV_CONTAINER_SCHEDULE_TICK=1", passed)

    def test_run_dev_container_is_a_private_noexec_tmpfs(self):
        call = self.installed()
        runs = [t for t in option_values(call, "--tmpfs") if t.split(":")[0] == "/run/dev-container"]
        self.assertEqual(len(runs), 1, option_values(call, "--tmpfs"))
        self.assertIn("mode=0700", runs[0])
        self.assertIn("noexec", runs[0])
        self.assertIn(f"uid={os.getuid()}", runs[0])

    def test_engine_identity_and_socket_gid_are_passed_to_entrypoint(self):
        call = self.installed(FAKE_DOCKER_GID="4242")
        envs = option_values(call, "-e", "--env")
        self.assertIn(f"ENGINE_UID={os.getuid()}", envs)
        self.assertIn(f"ENGINE_GID={os.getgid()}", envs)
        self.assertIn("DOCKER_SOCK_GID=4242", envs)
        self.assertTrue([e for e in envs if e.startswith("ENGINE_USER=") and len(e) > len("ENGINE_USER=")], envs)
        self.assertIn(f"ENGINE_HOME={self.home}", envs)

    def test_the_socket_is_the_only_privilege(self):
        call = self.installed()
        for flag in ("--privileged", "--cap-add", "--device", "--pid", "--ipc", "--userns", "--security-opt"):
            self.assertFalse([w for w in call if w == flag or w.startswith(flag + "=")], f"{flag} in {call}")
        networks = option_values(call, "--network", "--net")
        self.assertNotIn("host", networks)
        allowed = {
            "dev-container-state", "dev-container-projects", "dev-container-home",
            self.limits, SOCKET,
        }
        sources = {v.split(":")[0] for v in self.volumes(call)}
        self.assertEqual(sources - allowed, set(), self.volumes(call))
        self.assertIn(SOCKET, sources)

    def test_install_needs_docker_and_sh_only(self):
        self.installed()
        self.assertEqual(self.forbidden_calls(), [])

    def test_install_passes_dev_container_engine_image_to_container(self):
        default_envs = option_values(self.installed(), "-e", "--env")
        self.assertIn("DEV_CONTAINER_ENGINE_IMAGE=dev-container-engine:local", default_envs)

        custom_img = "dct1234-engine:local"
        res = self.install(env=self.env(DEV_CONTAINER_ENGINE_IMAGE=custom_img))
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        custom_call = self.calls_of("run")[-1]
        self.assertIn(f"DEV_CONTAINER_ENGINE_IMAGE={custom_img}", option_values(custom_call, "-e", "--env"))

    def test_it_is_a_posix_sh_script(self):
        self.assertTrue(os.path.isfile(ENGINE), "scripts/engine does not exist")
        with open(ENGINE, encoding="utf-8") as handle:
            text = handle.read()
        self.assertEqual(text.splitlines()[0], "#!/bin/sh")
        for bashism in ("[[ ", "<<<", "function ", "=("):
            self.assertNotIn(bashism, text)
        self.assertTrue(os.access(ENGINE, os.X_OK), "scripts/engine is not executable")


class EngineUninstall(FakeDockerCase):
    def test_uninstall_removes_the_container_and_leaves_state(self):
        state = os.path.join(self.home, ".dev-containers")
        os.makedirs(os.path.join(state, "leases"))
        marker = os.path.join(state, "leases", "keep.json")
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write("{}")
        result = self.sh(ENGINE, "uninstall")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        removed = [c for c in self.calls() if c[0] in ("rm", "stop", "container") and "dev-container" in c]
        self.assertTrue(removed, self.calls())
        self.assertTrue(os.path.isfile(marker), "uninstall deleted state")
        self.assertEqual(self.forbidden_calls(), [])

    def test_uninstall_does_not_remove_volumes_or_images(self):
        self.sh(ENGINE, "uninstall")
        self.assertTrue(self.calls(), "uninstall ran no docker command")
        for call in self.calls():
            self.assertNotIn(call[0], ("volume", "rmi", "image"), call)
            self.assertNotIn("-v", call, call)


if __name__ == "__main__":
    unittest.main()

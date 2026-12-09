import os
import unittest

from engine_stub import ENGINE, FakeDockerCase, option_values

SOCKET = "/var/run/docker.sock"


class EngineInstall(FakeDockerCase):
    """`scripts/engine install` starts the SSH engine box with named volumes; it needs docker and sh."""

    def setUp(self):
        super().setUp()
        self.state = os.path.join(self.home, ".dev-containers")
        self.limits = os.path.join(self.home, ".config", "machine-limits")
        os.makedirs(self.limits)

    def install(self, *args, env=None):
        return self.sh(ENGINE, "install", *args, env=env)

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

    def envs(self, call):
        return option_values(call, "-e", "--env")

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

    def test_defaults_to_scoped_named_volumes_for_projects_state_and_home(self):
        call = self.installed(DEV_CONTAINER_ENGINE_NAME="custom-box")
        volumes = self.volumes(call)
        default_projects_root = os.path.join(self.home, "Projects")
        self.assertIn(f"custom-box-projects:{default_projects_root}", volumes)
        self.assertIn(f"custom-box-state:{self.state}", volumes)
        self.assertIn(f"custom-box-home:{self.home}", volumes)
        self.assertIn(f"{self.limits}:{self.limits}:ro", volumes)

        passed = self.envs(call)
        self.assertIn("DEV_CONTAINER_PROJECTS_MODE=volume", passed)
        self.assertIn("DEV_CONTAINER_PROJECTS_VOLUME=custom-box-projects", passed)
        self.assertIn(f"DEV_CONTAINER_PROJECTS_ROOT={default_projects_root}", passed)
        self.assertIn(f"DEV_CONTAINER_HOME={self.state}", passed)
        self.assertIn(f"HOME={self.home}", passed)

        # Volatile home tmpfs and host-bound /etc/passwd are replaced by the box entrypoint + named volume.
        self.assertFalse(
            [t for t in option_values(call, "--tmpfs") if t.split(":")[0] == self.home],
            option_values(call, "--tmpfs"),
        )
        self.assertFalse([v for v in volumes if ":/etc/passwd" in v], volumes)

    def test_custom_volume_names_and_nonexistent_projects_root_are_allowed_in_volume_mode(self):
        nonexistent = os.path.join(self.tmp, "future-projects-dir")
        call = self.installed(
            "--projects-root", nonexistent,
            "--projects-volume", "my-proj-vol",
            "--state-volume", "my-state-vol",
            "--home-volume", "my-home-vol",
        )
        volumes = self.volumes(call)
        self.assertIn(f"my-proj-vol:{nonexistent}", volumes)
        self.assertIn(f"my-state-vol:{self.state}", volumes)
        self.assertIn(f"my-home-vol:{self.home}", volumes)
        passed = self.envs(call)
        self.assertIn("DEV_CONTAINER_PROJECTS_MODE=volume", passed)
        self.assertIn("DEV_CONTAINER_PROJECTS_VOLUME=my-proj-vol", passed)
        self.assertIn(f"DEV_CONTAINER_PROJECTS_ROOT={nonexistent}", passed)

    def test_projects_bind_enables_bind_mode_and_refuses_missing_host_dir(self):
        call = self.installed("--projects-bind", self.projects)
        volumes = self.volumes(call)
        self.assertIn(f"{self.projects}:{self.projects}", volumes)
        passed = self.envs(call)
        self.assertIn("DEV_CONTAINER_PROJECTS_MODE=bind", passed)
        self.assertIn(f"DEV_CONTAINER_PROJECTS_ROOT={self.projects}", passed)

        missing = os.path.join(self.tmp, "no-such-dir")
        result = self.install("--projects-bind", missing)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([c for c in self.calls_of("run") if "--rm" not in c], [])
        self.assertIn("no-such-dir", (result.stdout + result.stderr).decode())

    def test_ssh_port_defaults_to_loopback_2222_and_accepts_custom_bind_and_port(self):
        default_call = self.installed()
        self.assertIn("127.0.0.1:2222:2222", option_values(default_call, "-p", "--publish"))

        custom_call = self.installed("--ssh-port", "0.0.0.0:2223")
        self.assertIn("0.0.0.0:2223:2222", option_values(custom_call, "-p", "--publish"))

        port_only_call = self.installed("--ssh-port", "2224")
        self.assertIn("127.0.0.1:2224:2222", option_values(port_only_call, "-p", "--publish"))

    def test_authorized_key_seeds_state_volume_via_helper_container_and_refuses_missing_file(self):
        key_file = os.path.join(self.tmp, "id_ed25519.pub")
        with open(key_file, "w", encoding="utf-8") as handle:
            handle.write("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey user@host\n")

        self.installed("--authorized-key", key_file)
        helper_runs = [
            c for c in self.calls_of("run")
            if "--rm" in c and any(v.startswith("dev-container-state:") for v in self.volumes(c))
        ]
        self.assertTrue(helper_runs, self.calls())

        missing_key = os.path.join(self.tmp, "missing.pub")
        result = self.install("--authorized-key", missing_key)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([c for c in self.calls_of("run") if "--rm" not in c], [])

    def test_a_state_directory_from_the_environment_is_mounted_as_state_target(self):
        elsewhere = os.path.join(self.tmp, "elsewhere-state")
        call = self.installed(DEV_CONTAINER_HOME=elsewhere)
        self.assertIn(f"dev-container-state:{elsewhere}", self.volumes(call))

    def test_schedule_intervals_are_passed_when_set(self):
        call = self.installed(
            DEV_CONTAINER_SCHEDULE_FAST="6",
            DEV_CONTAINER_SCHEDULE_SLOW="120",
            DEV_CONTAINER_SCHEDULE_TICK="1",
        )
        passed = self.envs(call)
        self.assertIn("DEV_CONTAINER_SCHEDULE_FAST=6", passed)
        self.assertIn("DEV_CONTAINER_SCHEDULE_SLOW=120", passed)
        self.assertIn("DEV_CONTAINER_SCHEDULE_TICK=1", passed)

    def test_run_dev_container_is_a_private_noexec_tmpfs(self):
        call = self.installed()
        runs = [t for t in option_values(call, "--tmpfs") if t.split(":")[0] == "/run/dev-container"]
        self.assertEqual(len(runs), 1, option_values(call, "--tmpfs"))
        self.assertIn(f"uid={os.getuid()}", runs[0])
        self.assertIn("mode=0700", runs[0])
        self.assertIn("noexec", runs[0])
        self.assertIn("nosuid", runs[0])
        self.assertIn("nodev", runs[0])
        self.assertIn("size=16m", runs[0])

    def test_the_socket_is_the_only_privilege(self):
        call = self.installed()
        for flag in ("--privileged", "--cap-add", "--device", "--pid", "--ipc", "--userns", "--security-opt"):
            self.assertFalse([w for w in call if w == flag or w.startswith(flag + "=")], f"{flag} in {call}")
        networks = option_values(call, "--network", "--net")
        self.assertNotIn("host", networks)
        allowed_sources = {"dev-container-state", "dev-container-projects", "dev-container-home", self.limits, SOCKET}
        sources = {v.split(":")[0] for v in self.volumes(call)}
        self.assertEqual(sources - allowed_sources, set(), self.volumes(call))
        self.assertIn(SOCKET, sources)

    def test_install_needs_docker_and_sh_only(self):
        self.installed()
        self.assertEqual(self.forbidden_calls(), [])

    def test_install_passes_dev_container_engine_image_to_container(self):
        default_envs = self.envs(self.installed())
        self.assertIn("DEV_CONTAINER_ENGINE_IMAGE=dev-container-engine:local", default_envs)

        custom_img = "dct1234-engine:local"
        res = self.install(env=self.env(DEV_CONTAINER_ENGINE_IMAGE=custom_img))
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        custom_call = [c for c in self.calls_of("run") if "--rm" not in c][-1]
        self.assertIn(f"DEV_CONTAINER_ENGINE_IMAGE={custom_img}", self.envs(custom_call))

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

"""The one `dev-container` command on PATH (scripts/dev-container-global) and the
installer that puts it there (scripts/install-cli.sh). A project carries no
launcher: the command forwards to the engine over unified SSH the way
scripts/dev-container-thin does, without requiring local project.env on client mirrors."""

import os
import subprocess
import unittest

from engine_stub import FakeSshCase, THIN
from harness import REPO_ROOT

GLOBAL = os.path.join(REPO_ROOT, "scripts", "dev-container-global")
INSTALL = os.path.join(REPO_ROOT, "scripts", "install-cli.sh")
INSTALL_PS1 = os.path.join(REPO_ROOT, "scripts", "install-cli.ps1")
CLONE = os.path.realpath(REPO_ROOT)


def _install_global_ssh_stub(case, remote_projects="/remote/projects"):
    dc_log = os.path.join(case.tmp, "remote-dc.log")
    dc_env_log = os.path.join(case.tmp, "remote-dc.env")
    cli_env_log = os.path.join(case.tmp, "cli.env")
    remote_bin = os.path.join(case.tmp, "remote-bin")
    os.makedirs(remote_bin, exist_ok=True)
    dc_stub = os.path.join(remote_bin, "dev-container")
    with open(dc_stub, "w", encoding="utf-8") as handle:
        handle.write(
            "#!/bin/sh\n"
            f'{{ echo "@@DC@@"; for a in "$@"; do printf \'%s\\n\' "$a"; done; }} >> "{dc_log}"\n'
            f'env > "{dc_env_log}"\n'
            f'env | grep "^DEV_CONTAINER_CLI_" > "{cli_env_log}" || true\n'
            'exit "${FAKE_EXEC_RC:-0}"\n'
        )
    os.chmod(dc_stub, 0o755)

    ssh_stub = (
        "#!/bin/sh\n"
        '{ echo "@@CALL@@"; for a in "$@"; do printf \'%s\\n\' "$a"; done; } >> "${FAKE_SSH_LOG:?}"\n'
        'if [ "${FAKE_SSH_STATE:-running}" = "stopped" ]; then exit 255; fi\n'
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
        f'PATH="{remote_bin}:/usr/bin:/bin" DEV_CONTAINER_PROJECTS_ROOT="${{DEV_CONTAINER_PROJECTS_ROOT:-{remote_projects}}}" exec /bin/sh -c "$*"\n'
    )
    case._stub("ssh", ssh_stub)
    return dc_log, dc_env_log, cli_env_log


class ProjectsCase(FakeSshCase):
    def setUp(self):
        super().setUp()
        self.project = os.path.join(self.projects, "demo")
        self.nested = os.path.join(self.project, "src", "deep")
        os.makedirs(self.nested)
        self.mirror = os.path.join(self.projects, "mirror-without-project-env", "src")
        os.makedirs(self.mirror)
        self.bindir = os.path.join(self.tmp, "bin")
        self.dc_log, self.dc_env_log, self.cli_env_log = _install_global_ssh_stub(self)

    def command(self, *args, cwd, state="running", via=GLOBAL, **extra):
        env = self.env(FAKE_SSH_STATE=state, **extra)
        return subprocess.run(
            [via, *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
        )

    def remote_argv(self):
        if not os.path.isfile(self.dc_log):
            return []
        with open(self.dc_log, encoding="utf-8") as handle:
            blocks = handle.read().split("@@DC@@\n")
        calls = [b.splitlines() for b in blocks if b.strip()]
        return calls[-1] if calls else []

    def remote_env(self):
        if not os.path.isfile(self.dc_env_log):
            return {}
        out = {}
        with open(self.dc_env_log, encoding="utf-8") as handle:
            for line in handle:
                if "=" in line:
                    k, _, v = line.rstrip("\n").partition("=")
                    out[k] = v
        return out

    def caller_pwd(self):
        return self.remote_env().get("DEV_CONTAINER_CALLER_PWD", "")

    def install_into(self, directory=None, **extra):
        directory = directory or self.bindir
        result = subprocess.run(
            ["/bin/sh", INSTALL, "--dir", directory], env=self.env(**extra),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        return os.path.join(directory, "dev-container")


class GlobalCommand(ProjectsCase):
    def test_from_the_project_root_it_forwards_the_arguments_as_written(self):
        result = self.command("acquire", "--for", "x y", "--as", "", cwd=self.project)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(self.remote_argv(), ["acquire", "--for", "x y", "--as", ""])
        self.assertEqual(self.caller_pwd(), "/remote/projects/demo")

    def test_from_a_nested_directory_it_maps_checkout_without_requiring_local_project_env(self):
        result = self.command("list", cwd=self.mirror)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(self.caller_pwd(), "/remote/projects/mirror-without-project-env/src")

    def test_project_verbs_forward_over_ssh_without_local_project_env(self):
        for args in (("run", "slot-1", "--", "ls"), ("list",), ("expose", "--help"), ("status", "--json"), ("doctor",)):
            with self.subTest(args=args):
                if os.path.exists(self.ssh_log):
                    os.remove(self.ssh_log)
                result = self.command(*args, cwd=self.mirror)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                self.assertEqual(self.caller_pwd(), "/remote/projects/mirror-without-project-env/src")

    def test_the_engines_exit_code_is_the_commands(self):
        self.assertEqual(self.command("list", cwd=self.nested, FAKE_EXEC_RC="7").returncode, 7)

    def test_the_engine_is_told_the_command_is_called_dev_container(self):
        self.command("list", cwd=self.nested)
        self.assertEqual(self.remote_env().get("DEV_CONTAINER_CALLER"), "dev-container")

    def test_a_stopped_engine_is_refused_with_ssh_target_hint(self):
        result = self.command("list", cwd=self.nested, state="stopped")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dev-engine", result.stderr.decode())

    def test_it_needs_ssh_and_sh_only_without_docker_or_wsl(self):
        self.command("list", cwd=self.nested)
        self.command("run", "slot-1", "--", "ls", cwd=self.mirror)
        self.assertEqual(self.forbidden_calls(), [])

    def test_through_the_installed_link_it_finds_its_engine_clone_and_works_the_same(self):
        link = self.install_into()
        result = self.command("list", cwd=self.nested, via=link)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(self.caller_pwd(), "/remote/projects/demo/src/deep")
        self.assertEqual(self.remote_env().get("DEV_CONTAINER_CALLER"), "dev-container")

    def test_it_is_a_posix_sh_script_without_wslpath(self):
        self.assertTrue(os.path.isfile(GLOBAL), "scripts/dev-container-global does not exist")
        with open(GLOBAL, encoding="utf-8") as handle:
            text = handle.read()
        self.assertEqual(text.splitlines()[0], "#!/bin/sh")
        for bashism in ("[[ ", "<<<", "function ", "=(", "readlink -f", "local "):
            self.assertNotIn(bashism, text)
        for removed in ("wslpath", "wsl.exe", "docker "):
            self.assertNotIn(removed, text)
        self.assertTrue(os.access(GLOBAL, os.X_OK), "scripts/dev-container-global is not executable")


class WindowsShim(ProjectsCase):
    """WSL-free Windows runtime in scripts/install-cli.ps1."""

    def test_install_ps1_is_wsl_free_and_targets_ssh_runtime(self):
        with open(INSTALL_PS1, encoding="utf-8") as handle:
            text = handle.read()
        for removed in ("wsl.exe", "WSLENV", "wslpath"):
            self.assertNotIn(removed, text)
        self.assertIn("DEV_CONTAINER_SSH_TARGET", text)
        self.assertIn("sh.exe", text)
        for verb in ("sync-project", "put", "get", "expose"):
            self.assertIn(verb, text)


class CliFactsForDoctor(ProjectsCase):
    """The command tells `doctor` whether it is on PATH and which clone it runs from."""

    def facts(self, **extra):
        result = self.command("doctor", cwd=self.nested, **extra)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        if not os.path.isfile(self.cli_env_log):
            return {}
        with open(self.cli_env_log, encoding="utf-8") as handle:
            return dict(line.rstrip().split("=", 1) for line in handle if "=" in line)

    def on_path(self, *front):
        return os.pathsep.join([*front, self.bindir, self.fake_bin, "/usr/bin", "/bin"])

    def test_on_path_it_names_the_command_it_found_and_the_clone_behind_it(self):
        link = self.install_into()
        facts = self.facts(PATH=self.on_path(), via=link)
        self.assertEqual(facts["DEV_CONTAINER_CLI_STATE"], "path")
        self.assertEqual(facts["DEV_CONTAINER_CLI_FOUND"], link)
        self.assertEqual(facts["DEV_CONTAINER_CLI_CLONE"], CLONE)

    def test_run_by_its_path_while_not_on_path_it_says_so_and_still_names_the_clone(self):
        facts = self.facts()
        self.assertEqual(facts["DEV_CONTAINER_CLI_STATE"], "off-path")
        self.assertEqual(facts["DEV_CONTAINER_CLI_CLONE"], CLONE)

    def test_another_dev_container_earlier_on_path_is_reported_as_shadowing(self):
        link = self.install_into()
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        self._stub_in(other, "dev-container", "#!/bin/sh\nexit 0\n")
        facts = self.facts(PATH=self.on_path(other), via=link)
        self.assertEqual(facts["DEV_CONTAINER_CLI_STATE"], "shadowed")
        self.assertEqual(facts["DEV_CONTAINER_CLI_FOUND"], os.path.join(other, "dev-container"))

    def test_through_the_windows_shim_the_state_is_the_shim(self):
        facts = self.facts(DEV_CONTAINER_WINDOWS_CWD=r"C:\work\demo")
        self.assertEqual(facts["DEV_CONTAINER_CLI_STATE"], "windows-shim")
        self.assertEqual(facts["DEV_CONTAINER_CLI_CLONE"], CLONE)

    def test_adopt_gets_the_facts_too_so_it_can_say_how_to_install_the_command(self):
        result = self.command("adopt", cwd=self.mirror)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        with open(self.cli_env_log, encoding="utf-8") as handle:
            facts = dict(line.rstrip().split("=", 1) for line in handle if "=" in line)
        self.assertEqual(facts["DEV_CONTAINER_CLI_STATE"], "off-path")
        self.assertEqual(facts["DEV_CONTAINER_CLI_CLONE"], CLONE)

    def test_other_verbs_carry_no_such_facts(self):
        self.command("list", cwd=self.nested)
        self.assertFalse([k for k in self.remote_env() if k.startswith("DEV_CONTAINER_CLI_")])

    def _stub_in(self, directory, name, body):
        path = os.path.join(directory, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.chmod(path, 0o755)


class ThinForwardsWhatTheCommandSets(FakeSshCase):
    def setUp(self):
        super().setUp()
        self.cwd = os.path.join(self.projects, "demo")
        os.makedirs(self.cwd)
        self.dc_log, self.dc_env_log, _ = _install_global_ssh_stub(self)

    def thin(self, **extra):
        env = self.env(PWD=self.cwd, **extra)
        result = self.sh(THIN, "doctor", cwd=self.cwd, env=env)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        out = {}
        with open(self.dc_env_log, encoding="utf-8") as handle:
            for line in handle:
                if "=" in line:
                    k, _, v = line.rstrip("\n").partition("=")
                    out[k] = v
        return out

    def test_a_caller_name_set_by_the_command_is_the_one_the_engine_gets(self):
        self.assertEqual(self.thin(DEV_CONTAINER_CALLER="dev-container").get("DEV_CONTAINER_CALLER"), "dev-container")

    def test_the_cli_facts_are_passed_by_name_when_set_and_not_invented_when_not(self):
        passed = self.thin(DEV_CONTAINER_CLI_STATE="path", DEV_CONTAINER_CLI_CLONE="/x")
        self.assertEqual(passed.get("DEV_CONTAINER_CLI_STATE"), "path")
        self.assertEqual(passed.get("DEV_CONTAINER_CLI_CLONE"), "/x")
        self.assertNotIn("DEV_CONTAINER_CLI_FOUND", passed)
        os.remove(self.ssh_log)
        os.remove(self.dc_env_log)
        self.assertFalse([k for k in self.thin() if k.startswith("DEV_CONTAINER_CLI_")])


class InstallCli(ProjectsCase):
    def install(self, *args, **extra):
        return subprocess.run(
            ["/bin/sh", INSTALL, *args], env=self.env(**extra), cwd=self.tmp,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
        )

    def said(self, result):
        return result.stdout.decode() + result.stderr.decode()

    def target(self):
        return os.path.join(CLONE, "scripts", "dev-container-global")

    def test_a_fresh_install_links_the_command_to_the_global_script_of_this_clone(self):
        result = self.install("--dir", self.bindir)
        self.assertEqual(result.returncode, 0, self.said(result))
        link = os.path.join(self.bindir, "dev-container")
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.path.realpath(link), self.target())

    def test_with_no_directory_given_it_uses_local_bin_in_the_home_and_creates_it(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, self.said(result))
        link = os.path.join(self.home, ".local", "bin", "dev-container")
        self.assertEqual(os.path.realpath(link), self.target())

    def test_a_second_run_changes_nothing_and_says_so(self):
        self.install("--dir", self.bindir)
        link = os.path.join(self.bindir, "dev-container")
        before = os.lstat(link).st_ino
        result = self.install("--dir", self.bindir)
        self.assertEqual(result.returncode, 0, self.said(result))
        self.assertIn("already", self.said(result))
        self.assertEqual(os.lstat(link).st_ino, before)

    def test_a_link_to_another_clone_is_repointed_and_the_old_target_is_named(self):
        os.makedirs(self.bindir)
        link = os.path.join(self.bindir, "dev-container")
        os.symlink("/somewhere/else/scripts/dev-container-global", link)
        result = self.install("--dir", self.bindir)
        self.assertEqual(result.returncode, 0, self.said(result))
        self.assertIn("/somewhere/else/scripts/dev-container-global", self.said(result))
        self.assertEqual(os.path.realpath(link), self.target())

    def test_a_file_that_is_not_ours_is_refused_and_left_as_it_was(self):
        os.makedirs(self.bindir)
        path = os.path.join(self.bindir, "dev-container")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\necho a project stub\n")
        result = self.install("--dir", self.bindir)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(path, self.said(result))
        self.assertFalse(os.path.islink(path))
        with open(path, encoding="utf-8") as handle:
            self.assertIn("a project stub", handle.read())

    def test_a_directory_not_on_path_gets_the_exact_line_to_add(self):
        result = self.install("--dir", self.bindir)
        self.assertIn(f'export PATH="{self.bindir}:$PATH"', self.said(result))

    def test_the_default_directory_is_shown_with_home_not_its_expansion(self):
        result = self.install()
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', self.said(result))

    def test_a_directory_already_on_path_gets_no_hint(self):
        path = os.pathsep.join([self.bindir, self.fake_bin, "/usr/bin", "/bin"])
        result = self.install("--dir", self.bindir, PATH=path)
        self.assertEqual(result.returncode, 0, self.said(result))
        self.assertNotIn("export PATH", self.said(result))

    def test_another_dev_container_earlier_on_path_is_called_out(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        stub = os.path.join(other, "dev-container")
        with open(stub, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\nexit 0\n")
        os.chmod(stub, 0o755)
        path = os.pathsep.join([other, self.bindir, self.fake_bin, "/usr/bin", "/bin"])
        result = self.install("--dir", self.bindir, PATH=path)
        self.assertEqual(result.returncode, 0, self.said(result))
        self.assertIn(stub, self.said(result))
        self.assertRegex(self.said(result), r"(?i)shadow|first|earlier")

    def test_shell_profiles_are_never_touched(self):
        names = (".profile", ".bashrc", ".zshrc", ".bash_profile", ".zprofile")
        for name in names:
            with open(os.path.join(self.home, name), "w", encoding="utf-8") as handle:
                handle.write("# mine\n")
        self.install("--dir", self.bindir)
        self.install()
        for name in names:
            with open(os.path.join(self.home, name), encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "# mine\n", name)
        self.assertEqual(sorted(os.listdir(self.home)), sorted(names + (".local",)))

    def test_it_needs_sh_only_and_no_root(self):
        self.install("--dir", self.bindir)
        self.assertEqual(self.forbidden_calls(), [])

    def test_an_unknown_option_is_refused_with_the_usage(self):
        result = self.install("--bogus")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Usage", self.said(result))

    def test_uninstall_removes_our_link_and_only_ours(self):
        self.install("--dir", self.bindir)
        result = self.install("--uninstall", "--dir", self.bindir)
        self.assertEqual(result.returncode, 0, self.said(result))
        self.assertFalse(os.path.lexists(os.path.join(self.bindir, "dev-container")))
        path = os.path.join(self.bindir, "dev-container")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("not ours\n")
        result = self.install("--uninstall", "--dir", self.bindir)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(os.path.isfile(path))

    def test_it_is_a_posix_sh_script(self):
        self.assertTrue(os.path.isfile(INSTALL), "scripts/install-cli.sh does not exist")
        with open(INSTALL, encoding="utf-8") as handle:
            text = handle.read()
        self.assertEqual(text.splitlines()[0], "#!/bin/sh")
        for bashism in ("[[ ", "<<<", "function ", "=(", "readlink -f", "local "):
            self.assertNotIn(bashism, text)
        self.assertTrue(os.access(INSTALL, os.X_OK), "scripts/install-cli.sh is not executable")


if __name__ == "__main__":
    unittest.main()

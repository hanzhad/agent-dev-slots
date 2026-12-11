import os
import pty
import shutil
import subprocess
import unittest

from engine_stub import FAKE_SSH, FakeSshCase, THIN

SESSION_VAR = "CLAUDE_CODE_HOST_SESSION_ID"


def _install_remote_ssh_stub(case, remote_projects="/remote/projects", extra_body=""):
    """Stub `ssh` to parse ssh options, record argv, and execute the remote command
    with a fake `dev-container` that records its argv and environment."""
    dc_log = os.path.join(case.tmp, "remote-dc.log")
    dc_env_log = os.path.join(case.tmp, "remote-dc.env")
    remote_bin = os.path.join(case.tmp, "remote-bin")
    os.makedirs(remote_bin, exist_ok=True)
    dc_stub = os.path.join(remote_bin, "dev-container")
    with open(dc_stub, "w", encoding="utf-8") as handle:
        handle.write(
            "#!/bin/sh\n"
            f'{{ echo "@@DC@@"; for a in "$@"; do printf \'%s\\n\' "$a"; done; }} >> "{dc_log}"\n'
            f'env > "{dc_env_log}"\n'
            f"{extra_body}\n"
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
        'target=${1:-}\n'
        '[ "$#" -gt 0 ] && shift\n'
        f'if [ -n "${{FAKE_STDOUT_FILE:-}}" ] && [ "${{FAKE_EXEC_RC:-0}}" = "0" ]; then\n'
        f'  PATH="{remote_bin}:/usr/bin:/bin" DEV_CONTAINER_PROJECTS_ROOT="${{DEV_CONTAINER_PROJECTS_ROOT:-{remote_projects}}}" /bin/sh -c "$*" >/dev/null\n'
        '  cat "$FAKE_STDOUT_FILE"\n'
        '  exit 0\n'
        'fi\n'
        f'PATH="{remote_bin}:/usr/bin:/bin" DEV_CONTAINER_PROJECTS_ROOT="${{DEV_CONTAINER_PROJECTS_ROOT:-{remote_projects}}}" exec /bin/sh -c "$*"\n'
    )
    case._stub("ssh", ssh_stub)
    return dc_log, dc_env_log


class ThinCommand(FakeSshCase):
    """`scripts/dev-container-thin` runs the engine over unified SSH."""

    def setUp(self):
        super().setUp()
        self.cwd = os.path.join(self.projects, "some-project", "sub")
        os.makedirs(self.cwd)
        self.dc_log, self.dc_env_log = _install_remote_ssh_stub(self)

    def thin(self, *args, state="running", stdin=subprocess.DEVNULL, **extra):
        env = self.env(FAKE_SSH_STATE=state, PWD=self.cwd, **extra)
        return self.sh(THIN, *args, cwd=self.cwd, env=env, stdin=stdin)

    def ssh_call(self):
        calls = self.ssh_calls()
        self.assertEqual(len(calls), 1, calls)
        return calls[0]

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

    @staticmethod
    def _ssh_target_and_cmd(call):
        i = 0
        while i < len(call):
            a = call[i]
            if a in ("-t", "-T", "-N", "-q", "-v", "-4", "-6"):
                i += 1
            elif a in ("-o", "-i", "-p", "-l", "-L", "-F", "-W", "-J"):
                i += 2
            elif a.startswith(("-o", "-i", "-p", "-l", "-L", "-F")):
                i += 1
            elif a == "--":
                i += 1
                break
            elif a.startswith("-"):
                i += 1
            else:
                break
        target = call[i] if i < len(call) else ""
        cmd = " ".join(call[i + 1:]) if i + 1 < len(call) else ""
        return target, cmd

    def test_a_running_engine_gets_the_arguments_as_they_were_written(self):
        result = self.thin("acquire", "--for", "x y", "--as", "")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        target, _ = self._ssh_target_and_cmd(self.ssh_call())
        self.assertEqual(target, "dev-engine")
        self.assertEqual(self.remote_argv(), ["acquire", "--for", "x y", "--as", ""])

    def test_the_engines_exit_code_is_the_thins(self):
        self.assertEqual(self.thin("list", FAKE_EXEC_RC="7").returncode, 7)

    def test_ssh_target_defaults_to_dev_engine_and_can_be_overridden(self):
        self.thin("list")
        target, _ = self._ssh_target_and_cmd(self.ssh_call())
        self.assertEqual(target, "dev-engine")

        os.remove(self.ssh_log)
        self.thin("list", DEV_CONTAINER_SSH_TARGET="custom-engine")
        target2, _ = self._ssh_target_and_cmd(self.ssh_call())
        self.assertEqual(target2, "custom-engine")

    def test_client_checkout_maps_to_remote_projects_root_expanded_server_side(self):
        self.thin("list")
        _, cmd = self._ssh_target_and_cmd(self.ssh_call())
        self.assertIn("$DEV_CONTAINER_PROJECTS_ROOT", cmd)
        self.assertNotIn("'$DEV_CONTAINER_PROJECTS_ROOT", cmd)
        env = self.remote_env()
        self.assertEqual(env.get("DEV_CONTAINER_CALLER_PWD"), "/remote/projects/some-project/sub")
        caller = env.get("DEV_CONTAINER_CALLER", "")
        self.assertTrue(caller.endswith("dev-container-thin"), caller)

    def test_the_session_variable_is_passed_when_set_and_not_invented_when_not(self):
        self.thin("list", **{SESSION_VAR: "sess-1"})
        self.assertEqual(self.remote_env().get(SESSION_VAR), "sess-1")
        os.remove(self.ssh_log)
        os.remove(self.dc_env_log)
        self.thin("list")
        self.assertNotIn(SESSION_VAR, self.remote_env())

    def test_interactive_verbs_allocate_tty_only_when_stdin_is_a_tty(self):
        for verb in ("run", "evict"):
            with self.subTest(verb=verb, tty=False):
                if os.path.exists(self.ssh_log):
                    os.remove(self.ssh_log)
                self.thin(verb, "slot-1")
                call = self.ssh_call()
                self.assertNotIn("-t", call)

            with self.subTest(verb=verb, tty=True):
                if os.path.exists(self.ssh_log):
                    os.remove(self.ssh_log)
                master, slave = pty.openpty()
                self.addCleanup(os.close, master)
                try:
                    self.thin(verb, "slot-1", stdin=slave)
                finally:
                    os.close(slave)
                call = self.ssh_call()
                self.assertIn("-t", call)
                self.assertNotIn("-T", call)

    def test_streaming_verbs_force_dash_t_and_bash_env_dev_null_even_on_tty(self):
        stream_cases = [
            ("put", "slot-1", "--stdin", "stream.txt"),
            ("put", "slot-1", "--stdin-tar", "dir"),
            ("get", "slot-1", "--stdout", "shot.png"),
            ("fs", "slot-1", "--stdin-json"),
        ]
        for args in stream_cases:
            with self.subTest(args=args):
                if os.path.exists(self.ssh_log):
                    os.remove(self.ssh_log)
                if os.path.exists(self.dc_env_log):
                    os.remove(self.dc_env_log)
                master, slave = pty.openpty()
                self.addCleanup(os.close, master)
                try:
                    self.thin(*args, stdin=slave)
                finally:
                    os.close(slave)
                call = self.ssh_call()
                self.assertIn("-T", call, call)
                self.assertNotIn("-t", call, call)
                self.assertEqual(self.remote_env().get("BASH_ENV"), "/dev/null", args)

    def test_ssh_exit_255_is_refused_with_target_hint(self):
        result = self.thin("list", state="stopped")
        self.assertNotEqual(result.returncode, 0)
        err = result.stderr.decode()
        self.assertIn("dev-engine", err)

        os.remove(self.ssh_log)
        custom = self.thin("list", state="stopped", DEV_CONTAINER_SSH_TARGET="alt-engine")
        self.assertNotEqual(custom.returncode, 0)
        self.assertIn("alt-engine", custom.stderr.decode())

    def test_the_thin_needs_ssh_and_sh_without_docker_or_wsl(self):
        self.thin("list")
        self.thin("list", state="stopped")
        self.assertEqual(self.forbidden_calls(), [])
        with open(THIN, encoding="utf-8") as handle:
            text = handle.read()
        self.assertEqual(text.splitlines()[0], "#!/bin/sh")
        for bashism in ("[[ ", "<<<", "function ", "=("):
            self.assertNotIn(bashism, text)
        for removed in ("docker ", "wsl.exe", "wslpath"):
            self.assertNotIn(removed, text)
        self.assertTrue(os.access(THIN, os.X_OK), "the thin is not executable")

    def test_thin_put_streams_file_via_stdin(self):
        src = os.path.join(self.cwd, "file.txt")
        with open(src, "w", encoding="utf-8") as f:
            f.write("content\n")
        self.thin("put", "slot-1", src, "file.txt")
        call = self.ssh_call()
        self.assertIn("-T", call)
        self.assertEqual(self.remote_env().get("BASH_ENV"), "/dev/null")
        self.assertEqual(self.remote_argv(), ["put", "slot-1", "--stdin", "file.txt"])

    def test_thin_put_streams_dir_via_stdin_tar(self):
        src = os.path.join(self.cwd, "dir")
        os.makedirs(src)
        self.thin("put", "slot-1", src, "dir")
        call = self.ssh_call()
        self.assertIn("-T", call)
        self.assertEqual(self.remote_env().get("BASH_ENV"), "/dev/null")
        self.assertEqual(self.remote_argv(), ["put", "slot-1", "--stdin-tar", "dir"])

    def test_thin_put_with_stdin_flag(self):
        self.thin("put", "slot-1", "--stdin", "stream.txt")
        call = self.ssh_call()
        self.assertIn("-T", call)
        self.assertEqual(self.remote_env().get("BASH_ENV"), "/dev/null")
        self.assertEqual(self.remote_argv(), ["put", "slot-1", "--stdin", "stream.txt"])

    def test_thin_get_stdout_disables_tty_and_preserves_binary_png_bytes(self):
        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x01\x02\xff\xfe\r\n" + bytes(range(256))
        payload = os.path.join(self.tmp, "payload.png")
        with open(payload, "wb") as handle:
            handle.write(png_bytes)

        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        try:
            result = self.thin("get", "slot-1", "--stdout", "shot.png", stdin=slave, FAKE_STDOUT_FILE=payload)
        finally:
            os.close(slave)

        self.assertEqual(result.returncode, 0, result.stderr.decode())
        call = self.ssh_call()
        self.assertIn("-T", call)
        self.assertNotIn("-t", call)
        self.assertEqual(self.remote_env().get("BASH_ENV"), "/dev/null")
        self.assertEqual(self.remote_argv(), ["get", "slot-1", "--stdout", "shot.png"])
        self.assertEqual(result.stdout, png_bytes)
        self.assertEqual(self.forbidden_calls(), [])

        os.remove(self.ssh_log)
        capped = self.thin("get", "slot-1", "--stdout", "shot.png", "--max-bytes", "64", FAKE_STDOUT_FILE=payload)
        self.assertEqual(capped.returncode, 0, capped.stderr.decode())
        self.assertEqual(self.remote_argv(), ["get", "slot-1", "--stdout", "shot.png", "--max-bytes", "64"])

    def test_thin_get_to_host_dst_writes_atomically_and_cleans_tmp_on_failure(self):
        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x01\x02\xff\xfe\r\n" + bytes(range(256))
        payload = os.path.join(self.tmp, "payload.png")
        with open(payload, "wb") as handle:
            handle.write(png_bytes)

        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        dst = os.path.join(outside, "shot.png")

        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        try:
            result = self.thin("get", "slot-1", "shot.png", dst, stdin=slave, FAKE_STDOUT_FILE=payload)
        finally:
            os.close(slave)

        self.assertEqual(result.returncode, 0, result.stderr.decode())
        call = self.ssh_call()
        self.assertIn("-T", call)
        self.assertNotIn("-t", call)
        self.assertEqual(self.remote_argv(), ["get", "slot-1", "--stdout", "shot.png"])
        with open(dst, "rb") as handle:
            self.assertEqual(handle.read(), png_bytes)
        self.assertEqual(os.listdir(outside), ["shot.png"])
        self.assertEqual(self.forbidden_calls(), [])

        fail_dst = os.path.join(outside, "failed.png")
        os.remove(self.ssh_log)
        failed = self.thin("get", "slot-1", "shot.png", fail_dst, FAKE_EXEC_RC="1", FAKE_STDOUT_FILE=payload)
        self.assertNotEqual(failed.returncode, 0)
        self.assertFalse(os.path.exists(fail_dst))
        self.assertEqual(os.listdir(outside), ["shot.png"])

        keep_dst = os.path.join(outside, "keep.png")
        with open(keep_dst, "wb") as handle:
            handle.write(b"original")
        os.remove(self.ssh_log)
        kept = self.thin("get", "slot-1", "shot.png", keep_dst, FAKE_EXEC_RC="1", FAKE_STDOUT_FILE=payload)
        self.assertNotEqual(kept.returncode, 0)
        with open(keep_dst, "rb") as handle:
            self.assertEqual(handle.read(), b"original")
        self.assertEqual(sorted(os.listdir(outside)), ["keep.png", "shot.png"])

    def test_thin_expose_runs_expose_plan_over_ssh_without_tty(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        try:
            result = self.thin("expose", "slot-1", "3000", stdin=slave)
        finally:
            os.close(slave)

        self.assertNotEqual(result.returncode, 0)
        call = self.ssh_call()
        self.assertIn("-T", call)
        self.assertNotIn("-t", call)
        self.assertEqual(self.remote_argv(), ["expose-plan", "slot-1", "3000"])
        self.assertEqual(self.forbidden_calls(), [])
        with open(THIN, encoding="utf-8") as handle:
            text = handle.read()
        self.assertNotIn("node" + "@" + "127.0.0.1", text)

    def _install_lifeline_probe_stubs(self, tmpdir, *, fail_first_mkdir=False):
        real_mkfifo = shutil.which("mkfifo")
        self.assertTrue(real_mkfifo, "mkfifo is required on PATH")
        mkfifo_log = os.path.join(self.tmp, "mkfifo.log")
        self._stub(
            "mkfifo",
            "#!/bin/sh\n"
            "last=\n"
            'for a in "$@"; do last=$a; done\n'
            'dir=$(dirname "$last")\n'
            "mode=$(stat -c '%a' \"$dir\" 2>/dev/null || stat -f '%Lp' \"$dir\" 2>/dev/null || echo unknown)\n"
            f'printf \'%s|%s\\n\' "$dir" "$mode" >> "{mkfifo_log}"\n'
            f'exec "{real_mkfifo}" "$@"\n',
        )
        if fail_first_mkdir:
            real_mkdir = shutil.which("mkdir")
            self.assertTrue(real_mkdir, "mkdir is required on PATH")
            mkdir_once = os.path.join(self.tmp, "mkdir-failed-once")
            self._stub(
                "mkdir",
                "#!/bin/sh\n"
                'case "$*" in\n'
                "  *dev-container-lifeline*)\n"
                f'    if [ ! -e "{mkdir_once}" ]; then\n'
                f'      : > "{mkdir_once}"\n'
                "      echo 'mkdir: File exists' >&2\n"
                "      exit 1\n"
                "    fi ;;\n"
                "esac\n"
                f'exec "{real_mkdir}" "$@"\n',
            )
        probe_out = os.path.join(self.tmp, "exec-stdin-probe.txt")
        probe_snippet = (
            "is_pipe=0\n"
            "[ -p /dev/fd/0 ] && is_pipe=1\n"
            f'tmp_left=$(ls -A "{tmpdir}" 2>/dev/null | tr \'\\n\' \',\')\n'
            "fd_stat=\n"
            "fd_flags=\n"
            "if [ -e /proc/self/fdinfo/0 ]; then\n"
            "  fd_stat=$(stat -L -c '%F:%a:%h' /proc/self/fd/0 2>/dev/null || true)\n"
            "  fd_flags=$(awk '/^flags:/ {print $2}' /proc/self/fdinfo/0 2>/dev/null || true)\n"
            "fi\n"
            f'printf \'is_pipe=%s\\ntmp_left=%s\\nfd_stat=%s\\nfd_flags=%s\\n\' "$is_pipe" "$tmp_left" "$fd_stat" "$fd_flags" > "{probe_out}"\n'
        )
        _install_remote_ssh_stub(self, extra_body=probe_snippet)
        return mkfifo_log, probe_out

    @staticmethod
    def _read_kv(path):
        data = {}
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    if "=" in line:
                        k, _, v = line.rstrip("\n").partition("=")
                        data[k] = v
        return data

    def test_lifeline_commands_attach_unlinked_rdwr_fifo_in_0700_tmpdir_disable_tty_and_pass_env(self):
        tmpdir = os.path.join(self.tmp, "sticky-tmp")
        os.makedirs(tmpdir, mode=0o1777)
        mkfifo_log, probe_out = self._install_lifeline_probe_stubs(tmpdir)

        cases = [
            (("acquire", "--for", "holder"), {}),
            (("acquire", "--for", "holder", "--", "--help"), {}),
            (("acquire", "--for", "holder"), {SESSION_VAR: "sess-lifeline"}),
            (("resume", "slot-1"), {}),
            (("resume", "feat-branch", "--", "--help"), {}),
            (("up",), {}),
        ]
        for args, extra_env in cases:
            for use_pty in (False, True):
                with self.subTest(args=args, extra_env=extra_env, use_pty=use_pty):
                    for log_path in (self.ssh_log, mkfifo_log, probe_out, self.dc_env_log):
                        if os.path.exists(log_path):
                            os.remove(log_path)
                    if use_pty:
                        master, slave = pty.openpty()
                        self.addCleanup(os.close, master)
                        try:
                            result = self.thin(*args, stdin=slave, TMPDIR=tmpdir, **extra_env)
                        finally:
                            os.close(slave)
                    else:
                        result = self.thin(*args, stdin=subprocess.DEVNULL, TMPDIR=tmpdir, **extra_env)

                    self.assertEqual(result.returncode, 0, result.stderr.decode())
                    call = self.ssh_call()
                    self.assertIn("-T", call, call)
                    self.assertNotIn("-t", call, call)
                    passed = self.remote_env()
                    self.assertEqual(passed.get("DEV_CONTAINER_CALLER_LIFELINE"), "stdin")
                    if SESSION_VAR in extra_env:
                        self.assertEqual(passed.get(SESSION_VAR), extra_env[SESSION_VAR])

                    self.assertTrue(os.path.isfile(mkfifo_log), "mkfifo was not called")
                    with open(mkfifo_log, encoding="utf-8") as handle:
                        mk_lines = [ln.strip() for ln in handle if ln.strip()]
                    self.assertEqual(len(mk_lines), 1, mk_lines)
                    fifo_dir, dir_mode = mk_lines[0].split("|", 1)
                    self.assertTrue(
                        fifo_dir.startswith(tmpdir + os.sep + "dev-container-lifeline."),
                        fifo_dir,
                    )
                    self.assertEqual(dir_mode, "700")

                    probe = self._read_kv(probe_out)
                    self.assertEqual(probe.get("is_pipe"), "1", probe)
                    self.assertEqual(probe.get("tmp_left"), "", "FIFO or temp dir was not removed before ssh")
                    if probe.get("fd_stat"):
                        self.assertEqual(probe["fd_stat"], "fifo:600:0", probe)
                    if probe.get("fd_flags"):
                        acc_mode = int(probe["fd_flags"], 8) & os.O_ACCMODE
                        self.assertEqual(acc_mode, os.O_RDWR, probe)

                    self.assertEqual(os.listdir(tmpdir), [])
                    self.assertEqual(self.forbidden_calls(), [])

        mkfifo_log2, probe_out2 = self._install_lifeline_probe_stubs(tmpdir, fail_first_mkdir=True)
        for log_path in (self.ssh_log, mkfifo_log2, probe_out2, self.dc_env_log):
            if os.path.exists(log_path):
                os.remove(log_path)
        retried = self.thin("acquire", "--for", "holder", TMPDIR=tmpdir)
        self.assertEqual(retried.returncode, 0, retried.stderr.decode())
        self.assertEqual(self.remote_env().get("DEV_CONTAINER_CALLER_LIFELINE"), "stdin")
        with open(mkfifo_log2, encoding="utf-8") as handle:
            retry_dir, retry_mode = handle.read().strip().split("|", 1)
        self.assertTrue(retry_dir.endswith(".1"), retry_dir)
        self.assertEqual(retry_mode, "700")
        self.assertEqual(self._read_kv(probe_out2).get("tmp_left"), "")
        self.assertEqual(os.listdir(tmpdir), [])
        self.assertEqual(self.forbidden_calls(), [])

        mkfifo_log, _probe_out = self._install_lifeline_probe_stubs(tmpdir)
        non_lifeline_exec_cases = [
            ("acquire", "--help"),
            ("acquire", "--for", "holder", "--help"),
            ("resume", "--help"),
            ("resume", "slot-1", "--help"),
            ("up", "slot-1"),
            ("up", "--help"),
            ("up", "slot-1", "--toolbox"),
            ("list",),
            ("release", "slot-1", "--for", "holder"),
            ("run", "slot-1", "--", "true"),
            ("doctor",),
            (),
        ]
        for args in non_lifeline_exec_cases:
            with self.subTest(args=args):
                for log_path in (self.ssh_log, mkfifo_log, self.dc_env_log):
                    if os.path.exists(log_path):
                        os.remove(log_path)
                result = self.thin(*args, TMPDIR=tmpdir)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                self.assertNotIn("DEV_CONTAINER_CALLER_LIFELINE", self.remote_env())
                self.assertFalse(os.path.exists(mkfifo_log), f"mkfifo ran for {args}")
                self.assertEqual(os.listdir(tmpdir), [])
                self.assertEqual(self.forbidden_calls(), [])

    def test_ssh_config_flag_uses_home_ssh_config_or_override(self):
        self.thin("list")
        self.assertNotIn("-F", self.ssh_call())

        ssh_dir = os.path.join(self.home, ".ssh")
        os.makedirs(ssh_dir, exist_ok=True)
        home_cfg = os.path.join(ssh_dir, "config")
        with open(home_cfg, "w", encoding="utf-8") as handle:
            handle.write("Host dev-engine\n  HostName 127.0.0.1\n")
        os.remove(self.ssh_log)
        self.thin("list")
        call = self.ssh_call()
        idx = call.index("-F")
        self.assertEqual(call[idx + 1], home_cfg)

        override_cfg = os.path.join(self.tmp, "custom-ssh.conf")
        with open(override_cfg, "w", encoding="utf-8") as handle:
            handle.write("Host dev-engine\n  HostName 127.0.0.1\n")
        os.remove(self.ssh_log)
        self.thin("list", DEV_CONTAINER_SSH_CONFIG=override_cfg)
        call2 = self.ssh_call()
        idx2 = call2.index("-F")
        self.assertEqual(call2[idx2 + 1], override_cfg)

    def test_lifeline_commands_exec_ssh_without_leaving_shell_parent(self):
        pid_file = os.path.join(self.tmp, "ssh.pid")
        self._stub(
            "ssh",
            "#!/bin/sh\n"
            f'printf "%s\\n" "$$" > "{pid_file}"\n'
            "exit 0\n",
        )
        for args in (
            ("acquire", "--for", "holder"),
            ("resume", "slot-1"),
            ("up",),
        ):
            with self.subTest(args=args):
                if os.path.exists(pid_file):
                    os.remove(pid_file)
                proc = subprocess.Popen(
                    ["/bin/sh", THIN, *args],
                    cwd=self.cwd,
                    env=self.env(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                _, stderr = proc.communicate(timeout=10)
                self.assertEqual(proc.returncode, 0, stderr)
                with open(pid_file, encoding="utf-8") as handle:
                    ssh_pid = int(handle.read().strip())
                self.assertEqual(ssh_pid, proc.pid, f"thin did not exec ssh for {args}")


if __name__ == "__main__":
    unittest.main()

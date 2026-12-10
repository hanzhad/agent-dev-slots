import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import unittest

if os.path.dirname(__file__) not in sys.path:
    sys.path.insert(0, os.path.dirname(__file__))

from harness import (
    DevContainerHarness,
    DevContainerTestCase,
    PROJECT_PREFIX,
    REPO_ROOT,
    project_env_text,
)

MAIN_ENV = (
    "GIT_USER_NAME=demo-agent\n"
    "GIT_USER_EMAIL=demo-agent@example.com\n"
)

DOCKER_CAPTURE_WRAPPER = """#!/usr/bin/env bash
set -u
here="$(dirname "$0")"
if [[ -n "${DOCKER_CAPTURE_DIR:-}" ]]; then
  idx=0
  while [[ -e "$DOCKER_CAPTURE_DIR/$idx.argv" ]]; do
    idx=$((idx + 1))
  done
  printf '%s\\n' "$@" > "$DOCKER_CAPTURE_DIR/$idx.argv"
  env > "$DOCKER_CAPTURE_DIR/$idx.env"
  if [[ "${1:-}" == "run" ]] || [[ "${1:-}" == "compose" && " $* " == *" exec "* ]] || [[ "${1:-}" == "compose" && " $* " == *" run "* ]]; then
    cat > "$DOCKER_CAPTURE_DIR/$idx.stdin"
    exec "$here/docker-base" "$@" < "$DOCKER_CAPTURE_DIR/$idx.stdin"
  fi
fi
exec "$here/docker-base" "$@"
"""


def sha256_hex(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


class SlotFsTestCase(DevContainerTestCase):

    def _install_docker_capture_wrapper(self):
        docker_bin = os.path.join(self.harness.stub_bin, "docker")
        docker_base = os.path.join(self.harness.stub_bin, "docker-base")
        if not os.path.exists(docker_base):
            os.rename(docker_bin, docker_base)
            self.harness._write_stub("docker", DOCKER_CAPTURE_WRAPPER)

    def build_repo(self, extra_files=None, slot_copy_files=None, untracked_files=None, project_env_overrides=None):
        self._install_docker_capture_wrapper()
        overrides = dict(project_env_overrides or {})
        if slot_copy_files is not None:
            overrides["SLOT_COPY_FILES"] = slot_copy_files
        proj_env = project_env_text(**overrides)
        self.harness.build_fixture_repo(with_parent_env=MAIN_ENV, project_env=proj_env)
        if extra_files:
            for rel_path, content in extra_files.items():
                full = os.path.join(self.harness.fixture_repo, rel_path)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                mode = "wb" if isinstance(content, bytes) else "w"
                kwargs = {} if isinstance(content, bytes) else {"encoding": "utf-8"}
                with open(full, mode, **kwargs) as handle:
                    handle.write(content)
            git = self.harness.real_git_bin
            subprocess.run(
                [git, "-C", self.harness.fixture_repo, "add", "-f", "--", *extra_files.keys()],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            subprocess.run(
                [git, "-C", self.harness.fixture_repo, "commit", "-q", "-m", "seed test files"],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        if untracked_files:
            for rel_path, content in untracked_files.items():
                full = os.path.join(self.harness.fixture_repo, rel_path)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "w", encoding="utf-8") as handle:
                    handle.write(content)

    def acquire_slot(self, holder="fs-holder"):
        res = self.harness.run("acquire", "--for", holder)
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        return self.harness.acquired_slot_name(res)

    def token_path(self, name):
        sid = self.harness.slot_project_of(name)
        return os.path.join(self.harness.state_dir, "lease-tokens", f"{sid}.token")

    def read_lease_token(self, name):
        path = self.token_path(name)
        self.assertTrue(os.path.isfile(path), f"missing lease token file: {path}")
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()

    def run_fs(self, op, slot, payload, capture_dir=None, harness=None, port_overrides=None):
        target = harness or self.harness
        overrides = dict(port_overrides or {})
        if capture_dir:
            overrides["DOCKER_CAPTURE_DIR"] = capture_dir
        raw = json.dumps(payload).encode("utf-8")
        return target.run("fs", op, slot, "--stdin-json", port_overrides=overrides or None, input=raw)

    def assert_fs_ok(self, result, context=""):
        stdout = result.stdout.decode("utf-8", errors="replace")
        stderr = result.stderr.decode("utf-8", errors="replace")
        msg = f"rc={result.returncode}\nstdout={stdout}\nstderr={stderr}\n{context}"
        self.assertEqual(result.returncode, 0, msg)
        data = json.loads(stdout)
        self.assertIs(data.get("ok"), True, msg)
        return data

    def assert_fs_refused(self, result, context=""):
        stdout = result.stdout.decode("utf-8", errors="replace").strip()
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        msg = f"rc={result.returncode}\nstdout={stdout}\nstderr={stderr}\n{context}"
        self.assertNotIn("Usage:", stdout + stderr, msg)
        self.assertNotIn("unknown command", (stdout + stderr).lower(), msg)
        parsed = None
        if stdout.startswith("{"):
            try:
                parsed = json.loads(stdout)
            except json.JSONDecodeError:
                parsed = None
        if parsed is not None and "ok" in parsed:
            self.assertIs(parsed["ok"], False, msg)
            self.assertTrue(parsed.get("error"), msg)
        else:
            self.assertNotEqual(result.returncode, 0, msg)
            self.assertTrue(stderr or stdout, msg)


class LeaseTokenLifecycle(SlotFsTestCase):

    def test_acquire_writes_sha256_in_lease_and_0600_raw_token_in_tokens_dir(self):
        self.build_repo()
        name1 = self.acquire_slot("holder-1")
        lease_file = self.harness.lease_path(name1)
        tok_file = self.token_path(name1)

        self.assertTrue(os.path.isfile(tok_file), f"token file not created at {tok_file}")
        mode = stat.S_IMODE(os.stat(tok_file).st_mode)
        self.assertEqual(mode, 0o600, f"expected 0600 on {tok_file}, got {oct(mode)}")

        raw_token = self.read_lease_token(name1)
        self.assertRegex(raw_token, r"^[0-9a-f]{64}$")

        with open(lease_file, encoding="utf-8") as handle:
            raw_lease_text = handle.read()
        lease_json = json.loads(raw_lease_text)

        self.assertNotIn(raw_token, raw_lease_text, "raw lease_token leaked into leases/<sid>.json")
        self.assertNotIn("lease_token", lease_json)
        digest = lease_json.get("lease_token_sha256")
        self.assertIsNotNone(digest, "lease_token_sha256 missing from leases/<sid>.json")
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertEqual(sha256_hex(raw_token), digest)

        name2 = self.acquire_slot("holder-2")
        self.assertNotEqual(raw_token, self.read_lease_token(name2))

    def test_release_deletes_lease_token_file(self):
        self.build_repo()
        name = self.acquire_slot("holder-rel")
        tok_file = self.token_path(name)
        self.assertTrue(os.path.isfile(tok_file))

        rel = self.harness.run("release", name, "--for", "holder-rel")
        self.assertEqual(rel.returncode, 0, rel.stderr.decode())
        self.assertFalse(os.path.exists(tok_file), f"token file remained after release: {tok_file}")


class SlotFsReadOnlyOps(SlotFsTestCase):

    def test_fs_read_returns_content_lines_sha256_and_supports_offset_and_limit(self):
        body = "line-1\nline-2\nline-3\nline-4\n"
        self.build_repo(extra_files={"README.md": body})
        name = self.acquire_slot()

        full = self.assert_fs_ok(self.run_fs("read", name, {"path": "README.md"}))
        self.assertEqual(full.get("content"), body)
        self.assertEqual(full.get("total_lines"), 4)
        self.assertEqual(full.get("sha256"), sha256_hex(body))

        sliced = self.assert_fs_ok(
            self.run_fs(
                "read",
                name,
                {"path": "README.md", "offset_line": 2, "limit_lines": 2},
            )
        )
        self.assertEqual(sliced.get("content", "").splitlines(), ["line-2", "line-3"])
        self.assertEqual(sliced.get("total_lines"), 4)
        self.assertEqual(sliced.get("sha256"), sha256_hex(body))

    def test_fs_glob_returns_allowed_relative_paths_and_excludes_protected_files(self):
        self.build_repo(
            extra_files={
                "notes.txt": "top\n",
                "src/nested/alpha.txt": "nested\n",
                ".env.example": "SAFE=1\n",
            },
            slot_copy_files="config/master.key",
            untracked_files={"config/master.key": "secret-master-key\n"},
        )
        name = self.acquire_slot()
        slot_dir = self.harness.slot_dir(name)
        for rel, text in (
            (".env", "SECRET=1\n"),
            (".env.local", "SECRET_LOCAL=1\n"),
            (".devcontainer/secret.txt", "DC_SECRET=1\n"),
            (".git/extra.txt", "GIT_INTERNAL=1\n"),
        ):
            target = os.path.join(slot_dir, rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as handle:
                handle.write(text)

        txt_glob = self.assert_fs_ok(self.run_fs("glob", name, {"pattern": "**/*.txt"}))
        txt_paths = txt_glob.get("paths", [])
        self.assertIn("notes.txt", txt_paths)
        self.assertIn("src/nested/alpha.txt", txt_paths)
        for p in txt_paths:
            self.assertFalse(p.startswith(".git/") or p == ".git", p)
            self.assertFalse(p.startswith(".devcontainer/") or p == ".devcontainer", p)

        all_glob = self.assert_fs_ok(self.run_fs("glob", name, {"pattern": "**/*"}))
        env_glob = self.assert_fs_ok(self.run_fs("glob", name, {"pattern": ".env*"}))
        combined = set(all_glob.get("paths", [])) | set(env_glob.get("paths", []))

        self.assertIn("notes.txt", combined)
        self.assertIn("src/nested/alpha.txt", combined)
        self.assertIn(".env.example", combined)

        for forbidden in (".env", ".env.local", "project.env", "config/master.key"):
            self.assertNotIn(forbidden, combined)
        for p in combined:
            self.assertFalse(p.startswith(".git/"), f".git leaked in glob: {p}")
            self.assertFalse(p.startswith(".devcontainer/"), f".devcontainer leaked in glob: {p}")

    def test_fs_grep_returns_matches_and_never_searches_git_env_or_slot_copy_files(self):
        needle = "UNIQUE_GREP_NEEDLE_99"
        self.build_repo(
            extra_files={
                "src/app.txt": f"header\nfound {needle} here\nfooter\n",
                ".env.example": f"EXAMPLE={needle}\n",
            },
            slot_copy_files="config/master.key",
            untracked_files={"config/master.key": f"MASTER={needle}\n"},
        )
        name = self.acquire_slot()
        slot_dir = self.harness.slot_dir(name)
        for rel in (
            ".env",
            ".env.local",
            ".devcontainer/agent.env",
            ".git/info/exclude",
        ):
            target = os.path.join(slot_dir, rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "a", encoding="utf-8") as handle:
                handle.write(f"\n{needle}\n")
        with open(os.path.join(slot_dir, "project.env"), "a", encoding="utf-8") as handle:
            handle.write(f"# {needle}\n")

        res = self.assert_fs_ok(self.run_fs("grep", name, {"pattern": needle}))
        self.assertIs(res.get("truncated"), False)
        matches = res.get("matches", [])
        app_matches = [m for m in matches if m.get("path") == "src/app.txt"]
        self.assertEqual(len(app_matches), 1, matches)
        self.assertEqual(app_matches[0].get("line"), 2)
        self.assertIn(needle, app_matches[0].get("text", ""))

        matched_paths = {m.get("path", "") for m in matches}
        for forbidden in (".env", ".env.local", "project.env", "config/master.key"):
            self.assertNotIn(forbidden, matched_paths)
        for p in matched_paths:
            self.assertFalse(p.startswith(".git/"), f".git match leaked: {p}")
            self.assertFalse(p.startswith(".devcontainer/"), f".devcontainer match leaked: {p}")

    def test_fs_diff_returns_git_diff_after_tracked_file_modification(self):
        self.build_repo(extra_files={"tracked.txt": "before-change\n"})
        name = self.acquire_slot()
        slot_dir = self.harness.slot_dir(name)
        with open(os.path.join(slot_dir, "tracked.txt"), "w", encoding="utf-8") as handle:
            handle.write("after-change\n")

        res = self.assert_fs_ok(self.run_fs("diff", name, {"paths": []}))
        diff_text = res.get("diff", "")
        self.assertIn("tracked.txt", diff_text)
        self.assertIn("-before-change", diff_text)
        self.assertIn("+after-change", diff_text)

    def test_fs_diff_excludes_tracked_env_files_even_under_directory_paths_and_refuses_symlinks(self):
        self.build_repo(
            extra_files={
                ".env.local": "LOCAL_OLD=1\n",
                "src/.env.production": "PROD_OLD=1\n",
                "src/code.txt": "code-before\n",
                "src/[id]/route.txt": "route-before\n",
                ".env.example": "EXAMPLE_OLD=1\n",
            },
            slot_copy_files="config/master.key",
            untracked_files={"config/master.key": "MASTER_KEY_SECRET=1\n"},
        )
        name = self.acquire_slot()
        slot_dir = self.harness.slot_dir(name)
        for rel, content in (
            (".env.local", "LOCAL_SECRET_NEW=1\n"),
            ("src/.env.production", "PROD_SECRET_NEW=1\n"),
            ("src/code.txt", "code-after\n"),
            ("src/[id]/route.txt", "route-after\n"),
            (".env.example", "EXAMPLE_NEW=1\n"),
        ):
            with open(os.path.join(slot_dir, rel), "w", encoding="utf-8") as handle:
                handle.write(content)

        outside_dir = os.path.join(self.harness.tmp, "outside_diff_dir")
        os.makedirs(outside_dir, exist_ok=True)
        os.symlink("/etc/hosts", os.path.join(slot_dir, "src", "hosts_link"))
        os.symlink(outside_dir, os.path.join(slot_dir, "link_dir"))

        all_res = self.assert_fs_ok(self.run_fs("diff", name, {"paths": []}))
        self.assertIs(all_res.get("truncated"), False)
        all_diff = all_res.get("diff", "")
        self.assertIn("src/code.txt", all_diff)
        self.assertIn("+code-after", all_diff)
        self.assertIn("src/[id]/route.txt", all_diff)
        self.assertIn("+route-after", all_diff)
        self.assertIn(".env.example", all_diff)
        self.assertIn("+EXAMPLE_NEW=1", all_diff)
        for secret in (
            ".env.local",
            "LOCAL_OLD",
            "LOCAL_SECRET_NEW",
            ".env.production",
            "PROD_OLD",
            "PROD_SECRET_NEW",
            "MASTER_KEY_SECRET",
        ):
            self.assertNotIn(secret, all_diff)

        src_res = self.assert_fs_ok(self.run_fs("diff", name, {"paths": ["src"]}))
        self.assertIs(src_res.get("truncated"), False)
        src_diff = src_res.get("diff", "")
        self.assertIn("src/code.txt", src_diff)
        self.assertIn("+code-after", src_diff)
        self.assertNotIn(".env.example", src_diff)
        for secret in (".env.production", "PROD_OLD", "PROD_SECRET_NEW"):
            self.assertNotIn(secret, src_diff)

        for bad_paths in (
            [".env.local"],
            ["src/.env.production"],
            ["config/master.key"],
            ["src/hosts_link"],
            ["link_dir"],
            ["../etc/passwd"],
        ):
            self.assert_fs_refused(self.run_fs("diff", name, {"paths": bad_paths}), str(bad_paths))

    def test_fs_diff_supports_cached_and_truncates_oversized_diff_cleanly(self):
        self.build_repo(
            extra_files={
                "staged.txt": "staged-before\n",
                "unstaged.txt": "unstaged-before\n",
                ".env.local": "STAGED_ENV_OLD=1\n",
                "big.txt": "small\n",
            }
        )
        name = self.acquire_slot()
        slot_dir = self.harness.slot_dir(name)

        with open(os.path.join(slot_dir, "staged.txt"), "w", encoding="utf-8") as handle:
            handle.write("staged-after\n")
        with open(os.path.join(slot_dir, ".env.local"), "w", encoding="utf-8") as handle:
            handle.write("STAGED_ENV_SECRET=1\n")
        subprocess.run(
            [self.harness.real_git_bin, "-C", slot_dir, "add", "-f", "--", "staged.txt", ".env.local"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        with open(os.path.join(slot_dir, "unstaged.txt"), "w", encoding="utf-8") as handle:
            handle.write("unstaged-after\n")

        cached_res = self.assert_fs_ok(self.run_fs("diff", name, {"cached": True}))
        self.assertIs(cached_res.get("truncated"), False)
        cached_diff = cached_res.get("diff", "")
        self.assertIn("staged.txt", cached_diff)
        self.assertIn("+staged-after", cached_diff)
        self.assertNotIn("unstaged.txt", cached_diff)
        self.assertNotIn("+unstaged-after", cached_diff)
        for secret in (".env.local", "STAGED_ENV_OLD", "STAGED_ENV_SECRET"):
            self.assertNotIn(secret, cached_diff)

        unstaged_res = self.assert_fs_ok(self.run_fs("diff", name, {"cached": False}))
        self.assertIs(unstaged_res.get("truncated"), False)
        unstaged_diff = unstaged_res.get("diff", "")
        self.assertIn("unstaged.txt", unstaged_diff)
        self.assertIn("+unstaged-after", unstaged_diff)
        self.assertNotIn("+staged-after", unstaged_diff)

        with open(os.path.join(slot_dir, "big.txt"), "w", encoding="utf-8") as handle:
            handle.write("\u00e9" * 80000 + "\n")

        big_res = self.assert_fs_ok(self.run_fs("diff", name, {"paths": ["big.txt"]}))
        self.assertIs(big_res.get("truncated"), True)
        big_diff = big_res.get("diff", "")
        self.assertGreater(len(big_diff.encode("utf-8")), 0)
        self.assertLessEqual(len(big_diff.encode("utf-8")), 131072)
        self.assertNotIn("\ufffd", big_diff)

        capped_res = self.assert_fs_ok(
            self.run_fs("diff", name, {"paths": ["unstaged.txt"], "max_bytes": 32})
        )
        self.assertIs(capped_res.get("truncated"), True)
        capped_bytes = capped_res.get("diff", "").encode("utf-8")
        self.assertGreater(len(capped_bytes), 0)
        self.assertLessEqual(len(capped_bytes), 32)

    def test_fs_grep_and_glob_support_contract_fields_fixed_strings_path_and_max_results(self):
        self.build_repo(
            extra_files={
                "top.txt": "call foo(0) at root\n",
                "src/a.txt": "first foo(1)\nsecond foo(2)\n",
                "src/b.py": "third foo(3)\n",
                "src/.env.local": "secret foo(99)\n",
            }
        )
        name = self.acquire_slot()
        slot_dir = self.harness.slot_dir(name)
        os.symlink("/etc/hosts", os.path.join(slot_dir, "hosts_link"))

        self.assert_fs_refused(self.run_fs("grep", name, {"pattern": "foo("}))

        scoped_one = self.assert_fs_ok(
            self.run_fs(
                "grep",
                name,
                {"pattern": "foo(", "fixed_strings": True, "path": "src", "max_results": 1},
            )
        )
        self.assertIs(scoped_one.get("truncated"), True)
        self.assertEqual(len(scoped_one.get("matches", [])), 1)
        self.assertEqual(scoped_one["matches"][0].get("path"), "src/a.txt")
        self.assertIn("foo(1)", scoped_one["matches"][0].get("text", ""))

        scoped_all = self.assert_fs_ok(
            self.run_fs(
                "grep",
                name,
                {"pattern": "foo(", "fixed_strings": True, "path": "src", "max_results": 10},
            )
        )
        self.assertIs(scoped_all.get("truncated"), False)
        self.assertEqual(
            [m.get("path") for m in scoped_all.get("matches", [])],
            ["src/a.txt", "src/a.txt", "src/b.py"],
        )

        file_scoped = self.assert_fs_ok(
            self.run_fs("grep", name, {"pattern": "foo(", "fixed_strings": True, "path": "top.txt"})
        )
        self.assertIs(file_scoped.get("truncated"), False)
        self.assertEqual([m.get("path") for m in file_scoped.get("matches", [])], ["top.txt"])

        alias_res = self.assert_fs_ok(
            self.run_fs(
                "grep",
                name,
                {"pattern": "foo(", "is_literal": True, "path": "src", "max_matches": 2},
            )
        )
        self.assertIs(alias_res.get("truncated"), True)
        self.assertEqual(len(alias_res.get("matches", [])), 2)

        glob_scoped = self.assert_fs_ok(
            self.run_fs(
                "grep",
                name,
                {"pattern": "foo(", "fixed_strings": True, "path": "src", "glob": "*.py"},
            )
        )
        self.assertIs(glob_scoped.get("truncated"), False)
        self.assertEqual([m.get("path") for m in glob_scoped.get("matches", [])], ["src/b.py"])

        for bad_path in ("../etc/passwd", "/etc/passwd", "src/.env.local", ".git", "hosts_link"):
            self.assert_fs_refused(
                self.run_fs("grep", name, {"pattern": "foo(", "fixed_strings": True, "path": bad_path}),
                bad_path,
            )

        glob_capped = self.assert_fs_ok(
            self.run_fs("glob", name, {"pattern": "**/*", "max_results": 2})
        )
        self.assertIs(glob_capped.get("truncated"), True)
        self.assertEqual(len(glob_capped.get("paths", [])), 2)

        glob_default = self.assert_fs_ok(
            self.run_fs("glob", name, {"pattern": "**/*"})
        )
        self.assertIs(glob_default.get("truncated"), False)
        self.assertGreater(len(glob_default.get("paths", [])), 2)

        glob_under_cap = self.assert_fs_ok(
            self.run_fs("glob", name, {"pattern": "src/*", "max_results": 10})
        )
        self.assertIs(glob_under_cap.get("truncated"), False)
        self.assertEqual(glob_under_cap.get("paths"), ["src/a.txt", "src/b.py"])


class SlotFsWriteAndEditOps(SlotFsTestCase):

    def test_missing_or_wrong_lease_token_on_write_and_edit_refuses_without_modifying_file(self):
        self.build_repo(extra_files={"target.txt": "clean-state\n"})
        name = self.acquire_slot()
        tok = self.read_lease_token(name)
        wrong_tok = ("0" if tok[0] != "0" else "1") + tok[1:]
        target_path = os.path.join(self.harness.slot_dir(name), "target.txt")

        for bad_payload in (
            {"path": "target.txt", "content": "tampered\n"},
            {"lease_token": "", "path": "target.txt", "content": "tampered\n"},
            {"lease_token": wrong_tok, "path": "target.txt", "content": "tampered\n"},
        ):
            self.assert_fs_refused(self.run_fs("write", name, bad_payload))
            with open(target_path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "clean-state\n")

        for bad_edit in (
            {"path": "target.txt", "old_string": "clean-state", "new_string": "tampered"},
            {"lease_token": "", "path": "target.txt", "old_string": "clean-state", "new_string": "tampered"},
            {"lease_token": wrong_tok, "path": "target.txt", "old_string": "clean-state", "new_string": "tampered"},
        ):
            self.assert_fs_refused(self.run_fs("edit", name, bad_edit))
            with open(target_path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "clean-state\n")

        ok_write = self.assert_fs_ok(
            self.run_fs("write", name, {"lease_token": tok, "path": "target.txt", "content": "updated\n"})
        )
        self.assertEqual(ok_write.get("bytes"), 8)

    def test_valid_write_creates_parent_dir_and_never_exposes_lease_token_to_container(self):
        self.build_repo()
        name = self.acquire_slot()
        tok = self.read_lease_token(name)
        cap_dir = os.path.join(self.harness.tmp, "docker-cap-write")
        os.makedirs(cap_dir, exist_ok=True)

        res = self.assert_fs_ok(
            self.run_fs(
                "write",
                name,
                {"lease_token": tok, "path": "src/new.txt", "content": "hello\n"},
                capture_dir=cap_dir,
            )
        )
        self.assertEqual(res.get("bytes"), 6)
        self.assertEqual(res.get("sha256"), sha256_hex("hello\n"))

        written = os.path.join(self.harness.slot_dir(name), "src", "new.txt")
        self.assertTrue(os.path.isfile(written))
        with open(written, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "hello\n")

        captured_files = sorted(os.listdir(cap_dir))
        stdin_files = [f for f in captured_files if f.endswith(".stdin")]
        self.assertTrue(stdin_files, "expected at least one container invocation capturing stdin")
        for fname in captured_files:
            with open(os.path.join(cap_dir, fname), encoding="utf-8", errors="replace") as handle:
                body = handle.read()
            self.assertNotIn(tok, body, f"raw lease_token leaked into container {fname}")
            if fname.endswith(".stdin"):
                self.assertNotIn("lease_token", body, f"lease_token key not stripped from container {fname}")

    def test_expected_sha256_cas_enforced_on_write_and_edit(self):
        self.build_repo()
        name = self.acquire_slot()
        tok = self.read_lease_token(name)
        file_path = os.path.join(self.harness.slot_dir(name), "cas.txt")

        v1 = "version-1\n"
        sha1 = sha256_hex(v1)
        self.assert_fs_ok(
            self.run_fs("write", name, {"lease_token": tok, "path": "cas.txt", "content": v1})
        )

        self.assert_fs_refused(
            self.run_fs(
                "write",
                name,
                {
                    "lease_token": tok,
                    "path": "cas.txt",
                    "content": "stale-write\n",
                    "expected_sha256": "f" * 64,
                },
            )
        )
        with open(file_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), v1)

        v2 = "version-2\n"
        sha2 = sha256_hex(v2)
        w_ok = self.assert_fs_ok(
            self.run_fs(
                "write",
                name,
                {
                    "lease_token": tok,
                    "path": "cas.txt",
                    "content": v2,
                    "expected_sha256": sha1,
                },
            )
        )
        self.assertEqual(w_ok.get("sha256"), sha256_hex(v2))

        self.assert_fs_refused(
            self.run_fs(
                "edit",
                name,
                {
                    "lease_token": tok,
                    "path": "cas.txt",
                    "old_string": "version-2",
                    "new_string": "stale-edit",
                    "expected_sha256": sha1,
                },
            )
        )
        with open(file_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), v2)

        v3 = "version-3\n"
        e_ok = self.assert_fs_ok(
            self.run_fs(
                "edit",
                name,
                {
                    "lease_token": tok,
                    "path": "cas.txt",
                    "old_string": "version-2",
                    "new_string": "version-3",
                    "expected_sha256": sha2,
                },
            )
        )
        self.assertEqual(e_ok.get("replacements"), 1)
        self.assertEqual(e_ok.get("sha256"), sha256_hex(v3))
        with open(file_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), v3)

    def test_edit_replaces_exact_unique_match_and_supports_replace_all(self):
        self.build_repo(extra_files={"doc.txt": "alpha\nbeta\ngamma\n"})
        name = self.acquire_slot()
        tok = self.read_lease_token(name)
        doc_path = os.path.join(self.harness.slot_dir(name), "doc.txt")

        one = self.assert_fs_ok(
            self.run_fs(
                "edit",
                name,
                {
                    "lease_token": tok,
                    "path": "doc.txt",
                    "old_string": "beta",
                    "new_string": "BETA",
                },
            )
        )
        self.assertEqual(one.get("replacements"), 1)
        self.assertEqual(one.get("sha256"), sha256_hex("alpha\nBETA\ngamma\n"))

        self.assert_fs_refused(
            self.run_fs(
                "edit",
                name,
                {
                    "lease_token": tok,
                    "path": "doc.txt",
                    "old_string": "missing-token",
                    "new_string": "x",
                },
            )
        )

        dup_initial = "item one\nitem two\n"
        self.assert_fs_ok(
            self.run_fs("write", name, {"lease_token": tok, "path": "dup.txt", "content": dup_initial})
        )
        dup_path = os.path.join(self.harness.slot_dir(name), "dup.txt")

        self.assert_fs_refused(
            self.run_fs(
                "edit",
                name,
                {
                    "lease_token": tok,
                    "path": "dup.txt",
                    "old_string": "item",
                    "new_string": "entry",
                    "replace_all": False,
                },
            )
        )
        with open(dup_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), dup_initial)

        both = self.assert_fs_ok(
            self.run_fs(
                "edit",
                name,
                {
                    "lease_token": tok,
                    "path": "dup.txt",
                    "old_string": "item",
                    "new_string": "entry",
                    "replace_all": True,
                },
            )
        )
        self.assertEqual(both.get("replacements"), 2)
        self.assertEqual(both.get("sha256"), sha256_hex("entry one\nentry two\n"))
        with open(dup_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "entry one\nentry two\n")


class SlotFsSecurityBoundaries(SlotFsTestCase):

    def test_path_traversal_and_absolute_paths_refused_on_read_write_and_edit(self):
        self.build_repo(extra_files={"safe/file.txt": "safe\n"})
        name = self.acquire_slot()
        tok = self.read_lease_token(name)

        self.assert_fs_ok(self.run_fs("read", name, {"path": "safe/file.txt"}))

        for bad_path in (
            "../etc/passwd",
            "safe/../../etc/passwd",
            "/etc/passwd",
            "/workspace/safe/file.txt",
        ):
            self.assert_fs_refused(self.run_fs("read", name, {"path": bad_path}), bad_path)
            self.assert_fs_refused(
                self.run_fs("write", name, {"lease_token": tok, "path": bad_path, "content": "x\n"}),
                bad_path,
            )
            self.assert_fs_refused(
                self.run_fs(
                    "edit",
                    name,
                    {"lease_token": tok, "path": bad_path, "old_string": "root", "new_string": "x"},
                ),
                bad_path,
            )

    def test_symlink_escape_o_nofollow_refused_for_leaf_and_intermediate_dir(self):
        self.build_repo(extra_files={"real.txt": "real-content\n"})
        name = self.acquire_slot()
        tok = self.read_lease_token(name)
        slot_dir = self.harness.slot_dir(name)

        self.assert_fs_ok(self.run_fs("read", name, {"path": "real.txt"}))

        outside_file = os.path.join(self.harness.tmp, "outside_secret.txt")
        with open(outside_file, "w", encoding="utf-8") as handle:
            handle.write("outside-untouched\n")

        outside_dir = os.path.join(self.harness.tmp, "outside_dir")
        os.makedirs(outside_dir, exist_ok=True)
        outside_sub_file = os.path.join(outside_dir, "file.txt")
        with open(outside_sub_file, "w", encoding="utf-8") as handle:
            handle.write("sub-untouched\n")

        os.symlink("/etc/hosts", os.path.join(slot_dir, "hosts_link"))
        os.symlink(outside_file, os.path.join(slot_dir, "evil_link"))
        os.symlink(outside_dir, os.path.join(slot_dir, "sub"))
        os.symlink(".git/config", os.path.join(slot_dir, "git_alias"))

        for sym_path in ("hosts_link", "evil_link", "sub/file.txt", "sub/deep/new.txt", "git_alias"):
            self.assert_fs_refused(self.run_fs("read", name, {"path": sym_path}), sym_path)
            self.assert_fs_refused(
                self.run_fs("write", name, {"lease_token": tok, "path": sym_path, "content": "escaped\n"}),
                sym_path,
            )
            self.assert_fs_refused(
                self.run_fs(
                    "edit",
                    name,
                    {
                        "lease_token": tok,
                        "path": sym_path,
                        "old_string": "untouched",
                        "new_string": "escaped",
                    },
                ),
                sym_path,
            )

        with open(outside_file, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "outside-untouched\n")
        with open(outside_sub_file, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "sub-untouched\n")
        self.assertFalse(os.path.exists(os.path.join(outside_dir, "deep")))

    def test_forbidden_paths_refused_while_env_example_is_allowed_on_read_write_and_edit(self):
        self.build_repo(
            extra_files={".env.example": "API_URL=http://localhost:3000\n"},
            slot_copy_files="config/master.key",
            untracked_files={"config/master.key": "super-secret-master-key\n"},
        )
        name = self.acquire_slot()
        tok = self.read_lease_token(name)
        slot_dir = self.harness.slot_dir(name)

        for rel, content in (
            (".env", "LIVE_SECRET=1\n"),
            (".env.local", "LOCAL_SECRET=1\n"),
            (".devcontainer/agent.env", "AGENT_SECRET=1\n"),
        ):
            full = os.path.join(slot_dir, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as handle:
                handle.write(content)

        ex_read = self.assert_fs_ok(self.run_fs("read", name, {"path": ".env.example"}))
        self.assertIn("API_URL=", ex_read.get("content", ""))
        self.assert_fs_ok(
            self.run_fs(
                "edit",
                name,
                {
                    "lease_token": tok,
                    "path": ".env.example",
                    "old_string": "3000",
                    "new_string": "4000",
                },
            )
        )
        self.assert_fs_ok(
            self.run_fs(
                "write",
                name,
                {"lease_token": tok, "path": ".env.example", "content": "API_URL=http://localhost:5000\n"},
            )
        )

        forbidden_paths = (
            ".git/config",
            ".git/HEAD",
            ".env",
            ".env.local",
            "project.env",
            ".devcontainer/agent.env",
            "config/master.key",
        )
        snapshots = {}
        for rel in forbidden_paths:
            with open(os.path.join(slot_dir, rel), encoding="utf-8") as handle:
                snapshots[rel] = handle.read()

        for rel in forbidden_paths:
            r_res = self.run_fs("read", name, {"path": rel})
            self.assert_fs_refused(r_res, rel)
            self.assertNotIn("super-secret-master-key", r_res.stdout.decode("utf-8", errors="replace"))

            first_token = snapshots[rel].splitlines()[0][:6]
            self.assert_fs_refused(
                self.run_fs("write", name, {"lease_token": tok, "path": rel, "content": "overwritten\n"}),
                rel,
            )
            self.assert_fs_refused(
                self.run_fs(
                    "edit",
                    name,
                    {"lease_token": tok, "path": rel, "old_string": first_token, "new_string": "pwned"},
                ),
                rel,
            )
            with open(os.path.join(slot_dir, rel), encoding="utf-8") as handle:
                self.assertEqual(handle.read(), snapshots[rel], f"{rel} was modified")

    def test_binary_nul_files_and_oversized_content_refused_while_131072_bytes_allowed(self):
        self.build_repo()
        name = self.acquire_slot()
        tok = self.read_lease_token(name)
        slot_dir = self.harness.slot_dir(name)

        exact_cap = "a" * 131072
        w_cap = self.assert_fs_ok(
            self.run_fs("write", name, {"lease_token": tok, "path": "exact.txt", "content": exact_cap})
        )
        self.assertEqual(w_cap.get("bytes"), 131072)
        r_cap = self.assert_fs_ok(self.run_fs("read", name, {"path": "exact.txt"}))
        self.assertEqual(len(r_cap.get("content", "")), 131072)

        over_cap = "a" * 131073
        self.assert_fs_refused(
            self.run_fs("write", name, {"lease_token": tok, "path": "over.txt", "content": over_cap})
        )
        self.assertFalse(os.path.exists(os.path.join(slot_dir, "over.txt")))

        self.assert_fs_refused(
            self.run_fs(
                "edit",
                name,
                {"lease_token": tok, "path": "exact.txt", "old_string": "aaaa", "new_string": "aaaaa"},
            )
        )

        planted_big = os.path.join(slot_dir, "planted_over.txt")
        with open(planted_big, "w", encoding="utf-8") as handle:
            handle.write(over_cap)
        self.assert_fs_refused(self.run_fs("read", name, {"path": "planted_over.txt"}))
        self.assert_fs_refused(
            self.run_fs(
                "edit",
                name,
                {"lease_token": tok, "path": "planted_over.txt", "old_string": "aaaa", "new_string": "b"},
            )
        )

        planted_bin = os.path.join(slot_dir, "planted.bin")
        with open(planted_bin, "wb") as handle:
            handle.write(b"prefix\x00suffix\n")
        self.assert_fs_refused(self.run_fs("read", name, {"path": "planted.bin"}))
        self.assert_fs_refused(
            self.run_fs(
                "edit",
                name,
                {"lease_token": tok, "path": "planted.bin", "old_string": "prefix", "new_string": "x"},
            )
        )
        self.assert_fs_refused(
            self.run_fs(
                "write",
                name,
                {"lease_token": tok, "path": "new.bin", "content": "hello\x00world\n"},
            )
        )
        self.assertFalse(os.path.exists(os.path.join(slot_dir, "new.bin")))
        self.assert_fs_refused(
            self.run_fs(
                "edit",
                name,
                {"lease_token": tok, "path": "exact.txt", "old_string": "aaaa", "new_string": "aa\x00a"},
            )
        )

    def test_host_gate_refuses_unleased_non_volume_and_foreign_project_slots(self):
        self.build_repo(extra_files={"README.md": "hello\n"})
        name = self.acquire_slot("holder-gate")

        self.assert_fs_ok(self.run_fs("read", name, {"path": "README.md"}))

        other = DevContainerHarness()
        self.addCleanup(other.cleanup)
        shutil.rmtree(other.state_dir)
        shutil.rmtree(other.docker_state)
        other.state_dir = self.harness.state_dir
        other.docker_state = self.harness.docker_state
        other.docker_log = self.harness.docker_log
        other.fixture_repo = os.path.join(other.tmp, "other")
        other.build_fixture_repo(
            with_parent_env="GIT_USER_NAME=other-agent\nGIT_USER_EMAIL=other-agent@example.com\n",
            project_env=project_env_text(PROJECT="other"),
        )
        subprocess.run(
            [other.real_git_bin, "-C", other.fixture_repo, "remote", "set-url", "origin", "https://example.invalid/other.git"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assert_fs_refused(self.run_fs("read", name, {"path": "README.md"}, harness=other))

        self.harness.make_bare_slot("dir-only")
        dir_lease = self.harness.lease_path("dir-only")
        os.makedirs(os.path.dirname(dir_lease), exist_ok=True)
        with open(dir_lease, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "holder": "dir-holder",
                    "owner": "-",
                    "project": f"{PROJECT_PREFIX}-dir-only",
                    "since": 9999999999,
                    "key": "/dev/null",
                    "ssh_port": 39100,
                    "repo_root": os.path.realpath(self.harness.fixture_repo),
                },
                handle,
            )
        self.assert_fs_refused(self.run_fs("read", "dir-only", {"path": "README.md"}))

        rel = self.harness.run("release", name, "--for", "holder-gate")
        self.assertEqual(rel.returncode, 0, rel.stderr.decode())
        self.assert_fs_refused(self.run_fs("read", name, {"path": "README.md"}))


class SlotFsMainMode(SlotFsTestCase):
    """Slotless read-only inspection of the main checkout via --main and @main."""

    def test_fs_main_and_at_main_support_read_grep_glob_diff_with_zero_slots(self):
        needle = "MAIN_MODE_NEEDLE_75"
        self.build_repo(
            extra_files={
                "README.md": "main-readme\nsecond-line\n",
                "src/app.txt": f"alpha {needle} omega\n",
                "tracked.txt": "before-main\n",
            }
        )
        with open(os.path.join(self.harness.fixture_repo, "tracked.txt"), "w", encoding="utf-8") as handle:
            handle.write("after-main\n")

        self.assertEqual(os.listdir(os.path.join(self.harness.state_dir, "leases")) if os.path.isdir(os.path.join(self.harness.state_dir, "leases")) else [], [])

        for slot_arg in ("--main", "@main"):
            r_res = self.assert_fs_ok(self.run_fs("read", slot_arg, {"path": "README.md"}), slot_arg)
            self.assertEqual(r_res.get("content"), "main-readme\nsecond-line\n")
            self.assertEqual(r_res.get("sha256"), sha256_hex("main-readme\nsecond-line\n"))

            g_res = self.assert_fs_ok(self.run_fs("grep", slot_arg, {"pattern": needle}), slot_arg)
            self.assertEqual([m.get("path") for m in g_res.get("matches", [])], ["src/app.txt"])

            gl_res = self.assert_fs_ok(self.run_fs("glob", slot_arg, {"pattern": "**/*.txt"}), slot_arg)
            self.assertIn("src/app.txt", gl_res.get("paths", []))
            self.assertIn("tracked.txt", gl_res.get("paths", []))

            d_res = self.assert_fs_ok(self.run_fs("diff", slot_arg, {"paths": []}), slot_arg)
            self.assertIn("tracked.txt", d_res.get("diff", ""))
            self.assertIn("+after-main", d_res.get("diff", ""))

    def test_fs_main_and_at_main_hard_refuse_write_and_edit_with_actionable_error(self):
        self.build_repo(extra_files={"README.md": "original-main\n"})
        slot_name = self.acquire_slot("main-write-guard")
        tok = self.read_lease_token(slot_name)
        target = os.path.join(self.harness.fixture_repo, "README.md")

        for slot_arg in ("--main", "@main"):
            for payload in (
                {"path": "README.md", "content": "overwritten\n"},
                {"lease_token": tok, "path": "README.md", "content": "overwritten\n"},
            ):
                w_res = self.run_fs("write", slot_arg, payload)
                self.assert_fs_refused(w_res, f"write {slot_arg}")
                err_w = (w_res.stdout + w_res.stderr).decode("utf-8", errors="replace").lower()
                self.assertNotIn("invalid slot name", err_w)
                self.assertNotIn("lease_token", err_w)

            for payload in (
                {"path": "README.md", "old_string": "original-main", "new_string": "pwned"},
                {"lease_token": tok, "path": "README.md", "old_string": "original-main", "new_string": "pwned"},
            ):
                e_res = self.run_fs("edit", slot_arg, payload)
                self.assert_fs_refused(e_res, f"edit {slot_arg}")
                err_e = (e_res.stdout + e_res.stderr).decode("utf-8", errors="replace").lower()
                self.assertNotIn("invalid slot name", err_e)
                self.assertNotIn("lease_token", err_e)

        with open(target, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "original-main\n")

    def test_fs_main_requires_engine_in_container_and_strict_canonical_projects_root(self):
        self.build_repo(extra_files={"README.md": "root-check\n"})

        # Unset DEV_CONTAINER_PROJECTS_ROOT (not engine_in_container) must be refused.
        self.assert_fs_refused(
            self.run_fs("read", "--main", {"path": "README.md"}, port_overrides={"DEV_CONTAINER_PROJECTS_ROOT": ""}),
            "unset DEV_CONTAINER_PROJECTS_ROOT",
        )

        # Strict containment: repo_root == DEV_CONTAINER_PROJECTS_ROOT must be refused.
        self.assert_fs_refused(
            self.run_fs(
                "read",
                "--main",
                {"path": "README.md"},
                port_overrides={"DEV_CONTAINER_PROJECTS_ROOT": os.path.realpath(self.harness.fixture_repo)},
            ),
            "repo_root equals DEV_CONTAINER_PROJECTS_ROOT",
        )

        # Repo inside DEV_CONTAINER_HOME ($STATE) must be refused when outside DEV_CONTAINER_PROJECTS_ROOT.
        projects_only = os.path.join(self.harness.tmp, "projects-only")
        os.makedirs(projects_only, exist_ok=True)
        home_repo = os.path.join(self.harness.state_dir, "rogue-repo")
        os.makedirs(home_repo, exist_ok=True)
        git = self.harness.real_git_bin
        subprocess.run([git, "-C", home_repo, "init", "-q"], check=True)
        with open(os.path.join(home_repo, "README.md"), "w", encoding="utf-8") as handle:
            handle.write("in-state-home\n")
        self.assert_fs_refused(
            self.run_fs(
                "read",
                "--main",
                {"path": "README.md"},
                port_overrides={
                    "DEV_CONTAINER_PROJECTS_ROOT": projects_only,
                    "DEV_CONTAINER_CALLER_PWD": home_repo,
                },
            ),
            "repo inside DEV_CONTAINER_HOME outside projects root",
        )

        # Symlink inside projects_only pointing outside DEV_CONTAINER_PROJECTS_ROOT must be refused.
        outside_repo = os.path.join(self.harness.tmp, "outside-repo")
        os.makedirs(outside_repo, exist_ok=True)
        subprocess.run([git, "-C", outside_repo, "init", "-q"], check=True)
        with open(os.path.join(outside_repo, "README.md"), "w", encoding="utf-8") as handle:
            handle.write("outside\n")
        sym_repo = os.path.join(projects_only, "linked-repo")
        os.symlink(outside_repo, sym_repo)
        self.assert_fs_refused(
            self.run_fs(
                "read",
                "--main",
                {"path": "README.md"},
                port_overrides={
                    "DEV_CONTAINER_PROJECTS_ROOT": projects_only,
                    "DEV_CONTAINER_CALLER_PWD": sym_repo,
                },
            ),
            "symlink escaping DEV_CONTAINER_PROJECTS_ROOT",
        )

    def test_fs_main_never_mutates_state_projects_on_unadopted_repo_and_handles_diff_subdir(self):
        self.build_repo()
        unadopted = os.path.join(self.harness.tmp, "unadopted-repo")
        os.makedirs(unadopted, exist_ok=True)
        git = self.harness.real_git_bin
        subprocess.run([git, "-C", unadopted, "init", "-q"], check=True)
        subprocess.run([git, "-C", unadopted, "config", "user.email", "demo@example.com"], check=True)
        subprocess.run([git, "-C", unadopted, "config", "user.name", "demo"], check=True)
        with open(os.path.join(unadopted, "README.md"), "w", encoding="utf-8") as handle:
            handle.write("unadopted-hello\n")
        subprocess.run([git, "-C", unadopted, "add", "README.md"], check=True)
        subprocess.run([git, "-C", unadopted, "commit", "-q", "-m", "init"], check=True)
        with open(os.path.join(unadopted, "README.md"), "w", encoding="utf-8") as handle:
            handle.write("unadopted-dirty\n")

        env_over = {"DEV_CONTAINER_CALLER_PWD": unadopted}
        projects_state_dir = os.path.join(self.harness.state_dir, "projects")
        self.assertFalse(os.path.exists(projects_state_dir))

        r_res = self.assert_fs_ok(self.run_fs("read", "--main", {"path": "README.md"}, port_overrides=env_over))
        self.assertEqual(r_res.get("content"), "unadopted-dirty\n")
        self.assert_fs_ok(self.run_fs("grep", "--main", {"pattern": "unadopted-dirty"}, port_overrides=env_over))
        self.assert_fs_ok(self.run_fs("glob", "--main", {"pattern": "*.md"}, port_overrides=env_over))
        d_res = self.assert_fs_ok(self.run_fs("diff", "--main", {"paths": []}, port_overrides=env_over))
        self.assertIn("+unadopted-dirty", d_res.get("diff", ""))

        self.assertFalse(os.path.exists(os.path.join(unadopted, "project.env")))
        self.assertFalse(os.path.exists(projects_state_dir))
        self.assertFalse(os.path.exists(os.path.join(self.harness.state_dir, "leases")))
        self.assertFalse(os.path.exists(os.path.join(self.harness.state_dir, "activity")))

        # diff with unconfigured subdir must refuse cleanly in JSON without unbound $sid error.
        sub_bad = self.run_fs("diff", "--main", {"subdir": "docs/repo"}, port_overrides=env_over)
        self.assert_fs_refused(sub_bad, "diff --main unknown subdir")
        combined_err = (sub_bad.stdout + sub_bad.stderr).decode("utf-8", errors="replace")
        self.assertNotIn("unbound variable", combined_err.lower())

        # diff with configured SLOT_REPOS_FILE subdir works cleanly without $sid.
        sub_repo = os.path.join(unadopted, "sub", "docs")
        os.makedirs(sub_repo, exist_ok=True)
        subprocess.run([git, "-C", sub_repo, "init", "-q"], check=True)
        subprocess.run([git, "-C", sub_repo, "config", "user.email", "demo@example.com"], check=True)
        subprocess.run([git, "-C", sub_repo, "config", "user.name", "demo"], check=True)
        with open(os.path.join(sub_repo, "guide.md"), "w", encoding="utf-8") as handle:
            handle.write("sub-before\n")
        subprocess.run([git, "-C", sub_repo, "add", "guide.md"], check=True)
        subprocess.run([git, "-C", sub_repo, "commit", "-q", "-m", "sub init"], check=True)
        with open(os.path.join(sub_repo, "guide.md"), "w", encoding="utf-8") as handle:
            handle.write("sub-after\n")
        repos_cfg = os.path.join(unadopted, ".devcontainer", "repos.json")
        os.makedirs(os.path.dirname(repos_cfg), exist_ok=True)
        with open(repos_cfg, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "repos": [{"alias": "subdocs", "path": "sub/docs", "url": "https://example.com/subdocs.git", "mode": "rw", "attach": "default"}]}, handle)
        with open(os.path.join(unadopted, "project.env"), "w", encoding="utf-8") as handle:
            handle.write(
                'PROJECT=unadopted\n'
                'DEFAULT_BRANCH=main\n'
                'SLOT_PORTS=SSH_PORT\n'
                'COMPOSE_FILES=docker-compose.yml\n'
                'SLOT_REPOS_FILE=".devcontainer/repos.json"\n'
            )

        sub_ok = self.assert_fs_ok(self.run_fs("diff", "--main", {"subdir": "subdocs"}, port_overrides=env_over))
        self.assertIn("+sub-after", sub_ok.get("diff", ""))

    def test_fs_main_rejects_invalid_project_env_paths(self):
        self.build_repo(extra_files={"README.md": "hello\n"})
        pe_path = os.path.join(self.harness.fixture_repo, "project.env")
        for bad_line in ("SLOT_REPOS_FILE=../outside.json", "FORGE_AUTH_FILE=../x"):
            with self.subTest(bad_line=bad_line):
                with open(pe_path, "w", encoding="utf-8") as handle:
                    handle.write(
                        "PROJECT=demo\n"
                        "DEFAULT_BRANCH=main\n"
                        "SLOT_PORTS=SSH_PORT\n"
                        "COMPOSE_FILES=docker-compose.yml\n"
                        f"{bad_line}\n"
                    )
                res = self.run_fs("read", "--main", {"path": "README.md"})
                self.assertNotEqual(res.returncode, 0, res.stdout)
                self.assertIn("inside the checkout", res.stderr.decode())

    def test_fs_main_volume_mode_uses_isolated_ro_container_and_stub_fallback(self):
        self.build_repo(extra_files={"README.md": "volume-mode-hello\n"})

        # Test direct perl fallback under DOCKER_STUB_STATE or bind mode (0 docker runs).
        cap_bind = os.path.join(self.harness.tmp, "cap-bind")
        os.makedirs(cap_bind, exist_ok=True)
        res_bind = self.assert_fs_ok(
            self.run_fs(
                "read",
                "--main",
                {"path": "README.md"},
                capture_dir=cap_bind,
                port_overrides={"DEV_CONTAINER_PROJECTS_MODE": "bind"},
            )
        )
        self.assertEqual(res_bind.get("content"), "volume-mode-hello\n")
        self.assertEqual(os.listdir(cap_bind), [])

        # Test volume mode with DOCKER_STUB_STATE unset: must invoke isolated ro helper container.
        vol_bin = os.path.join(self.harness.tmp, "vol-bin")
        os.makedirs(vol_bin, exist_ok=True)
        vol_log = os.path.join(self.harness.tmp, "vol-docker.argv")
        docker_stub = os.path.join(vol_bin, "docker")
        with open(docker_stub, "w", encoding="utf-8") as handle:
            handle.write(
                f"""#!/usr/bin/env bash
set -u
if [[ "${{1:-}}" == "run" ]]; then
  printf '%s\\n' "$@" > "{vol_log}"
  shift
  workdir=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -w|--workdir) workdir="$2"; shift 2 ;;
      -v|-u|--user|-e|--network|--cap-drop|--security-opt) shift 2 ;;
      --rm|-i|-t) shift ;;
      -*) shift ;;
      *) shift; break ;;
    esac
  done
  cd "${{workdir:-.}}"
  exec "$@"
fi
exec "{os.path.join(self.harness.stub_bin, 'docker-base')}" "$@"
"""
            )
        os.chmod(docker_stub, 0o755)

        res_vol = self.assert_fs_ok(
            self.run_fs(
                "read",
                "--main",
                {"path": "README.md"},
                port_overrides={
                    "PATH": vol_bin + os.pathsep + self.harness.stub_bin + os.pathsep + os.environ["PATH"],
                    "DOCKER_STUB_STATE": "",
                    "DEV_CONTAINER_PROJECTS_MODE": "volume",
                    "DEV_CONTAINER_PROJECTS_VOLUME": "test-projects-vol",
                },
            )
        )
        self.assertEqual(res_vol.get("content"), "volume-mode-hello\n")
        self.assertTrue(os.path.isfile(vol_log), "volume mode did not invoke docker run")
        with open(vol_log, encoding="utf-8") as handle:
            argv = [line.rstrip("\n") for line in handle]
        self.assertEqual(argv[0], "run")
        for flag in ("--rm", "-i"):
            self.assertIn(flag, argv)
        joined = "\n".join(argv)
        self.assertIn("--network\nnone", joined)
        self.assertIn("--cap-drop\nALL", joined)
        self.assertIn("--security-opt\nno-new-privileges", joined)
        self.assertIn(f"--user\n{os.getuid()}:{os.getgid()}", joined)
        self.assertIn("-e\nGIT_CONFIG_COUNT=1", joined)
        self.assertIn("-e\nGIT_CONFIG_KEY_0=safe.directory", joined)
        self.assertIn("-e\nGIT_CONFIG_VALUE_0=*", joined)
        self.assertIn(f"-v\ntest-projects-vol:{self.harness.tmp}:ro", joined)
        self.assertIn(f"-w\n{os.path.realpath(self.harness.fixture_repo)}", joined)


class SlotFsSecretExclusions(SlotFsTestCase):
    """Secret-file exclusions across engine-paths.sh and slot-fs.pl."""

    def test_devcontainer_secret_patterns_includes_live_env_file(self):
        proj = os.path.join(self.harness.tmp, "pat-proj")
        os.makedirs(os.path.join(proj, ".devcontainer"), exist_ok=True)
        with open(os.path.join(proj, ".devcontainer", "forge.auth"), "w", encoding="utf-8") as handle:
            handle.write("FORGE_APP_KEY_FILE=config/app-rsa.key\n")
        env = dict(os.environ)
        env["FORGE_AUTH_FILE"] = ".devcontainer/forge.auth"
        env["LIVE_ENV_FILE"] = "config/live-secrets.json"
        res = subprocess.run(
            ["bash", "-c", '. lib/engine-paths.sh; devcontainer_secret_patterns "$1"', "sh", proj],
            cwd=REPO_ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        patterns = res.stdout.decode("utf-8").splitlines()
        for expected in (".env", "*.env", ".env.*", "*.pem", "*.key", ".devcontainer/forge.auth", "config/app-rsa.key", "config/live-secrets.json"):
            self.assertIn(expected, patterns)

    def test_secret_files_blocked_across_read_grep_glob_diff_in_slot_and_main(self):
        needle = "SECRET_NEEDLE_ISSUE_75"
        tracked_secrets = {
            "app.env": f"APP_ENV={needle}_OLD\n",
            "nested/prod.env": f"PROD_ENV={needle}_OLD\n",
            ".env.local": f"DOT_ENV_LOCAL={needle}_OLD\n",
            "cert.pem": f"PEM_DATA={needle}_OLD\n",
            "keys/private.key": f"KEY_DATA={needle}_OLD\n",
            "docker-compose.secrets.yml": f"COMPOSE_SECRET={needle}_OLD\n",
            "deploy/prod.secrets.yml": f"DEPLOY_SECRET={needle}_OLD\n",
            "id_rsa": f"ID_RSA={needle}_OLD\n",
            "ssh/id_ed25519": f"ID_ED={needle}_OLD\n",
            "auth/forge.creds": f"FORGE_APP_KEY_FILE=auth/app-signing-rsa\nTOKEN={needle}_OLD\n",
            "auth/app-signing-rsa": f"RSA_KEY={needle}_OLD\n",
            "config/live.vars": f"LIVE_VAR={needle}_OLD\n",
        }
        allowed_files = {
            ".env.example": f"EXAMPLE_VAR={needle}\n",
            "src/safe.txt": f"SAFE_LINE={needle}_OLD\n",
        }
        self.build_repo(
            extra_files={**tracked_secrets, **allowed_files},
            slot_copy_files="secrets/copied.txt",
            untracked_files={
                ".env": f"ROOT_DOTENV={needle}\n",
                "secrets/copied.txt": f"COPIED_SECRET={needle}\n",
                ".devcontainer/agent.env": f"DC_AGENT={needle}\n",
            },
            project_env_overrides={
                "FORGE_AUTH_FILE": "auth/forge.creds",
                "LIVE_ENV_FILE": "config/live.vars",
            },
        )
        slot_name = self.acquire_slot("secret-check")
        slot_dir = self.harness.slot_dir(slot_name)

        # Ensure untracked secrets exist in both main checkout and slot checkout.
        for target_root in (self.harness.fixture_repo, slot_dir):
            for rel, content in (
                (".env", f"ROOT_DOTENV={needle}\n"),
                (".devcontainer/agent.env", f"DC_AGENT={needle}\n"),
                ("secrets/copied.txt", f"COPIED_SECRET={needle}\n"),
            ):
                full = os.path.join(target_root, rel)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "w", encoding="utf-8") as handle:
                    handle.write(content)
            with open(os.path.join(target_root, "project.env"), "a", encoding="utf-8") as handle:
                handle.write(f"# {needle}\n")
            for rel in (*tracked_secrets.keys(), "src/safe.txt", ".env.example"):
                full = os.path.join(target_root, rel)
                with open(full, "a", encoding="utf-8") as handle:
                    handle.write(f"MODIFIED_{needle}\n")

        all_forbidden = [
            ".env",
            "app.env",
            "nested/prod.env",
            ".env.local",
            "cert.pem",
            "keys/private.key",
            "docker-compose.secrets.yml",
            "deploy/prod.secrets.yml",
            "id_rsa",
            "ssh/id_ed25519",
            "project.env",
            ".devcontainer/agent.env",
            "secrets/copied.txt",
            "auth/forge.creds",
            "auth/app-signing-rsa",
            "config/live.vars",
        ]

        for target_slot in ("--main", slot_name):
            # read: allowed passes, every forbidden path is refused.
            self.assert_fs_ok(self.run_fs("read", target_slot, {"path": ".env.example"}), target_slot)
            self.assert_fs_ok(self.run_fs("read", target_slot, {"path": "src/safe.txt"}), target_slot)
            for rel in all_forbidden:
                self.assert_fs_refused(self.run_fs("read", target_slot, {"path": rel}), f"read {target_slot} {rel}")

            # glob: allowed included, every forbidden path excluded.
            gl_all = self.assert_fs_ok(self.run_fs("glob", target_slot, {"pattern": "**/*"}), target_slot)
            gl_dot = self.assert_fs_ok(self.run_fs("glob", target_slot, {"pattern": ".*"}), target_slot)
            gl_paths = set(gl_all.get("paths", [])) | set(gl_dot.get("paths", []))
            self.assertIn(".env.example", gl_paths)
            self.assertIn("src/safe.txt", gl_paths)
            for rel in all_forbidden:
                self.assertNotIn(rel, gl_paths, f"glob {target_slot} leaked {rel}")

            # grep: allowed matches, every forbidden path excluded and refused when targeted.
            gr = self.assert_fs_ok(self.run_fs("grep", target_slot, {"pattern": needle}), target_slot)
            matched_paths = {m.get("path") for m in gr.get("matches", [])}
            self.assertIn(".env.example", matched_paths)
            self.assertIn("src/safe.txt", matched_paths)
            for rel in all_forbidden:
                self.assertNotIn(rel, matched_paths, f"grep {target_slot} leaked {rel}")
                self.assert_fs_refused(
                    self.run_fs("grep", target_slot, {"pattern": needle, "path": rel}),
                    f"grep path {target_slot} {rel}",
                )

            # diff: allowed diffed, every forbidden path excluded and refused when targeted.
            df = self.assert_fs_ok(self.run_fs("diff", target_slot, {"paths": []}), target_slot)
            diff_text = df.get("diff", "")
            self.assertIn("src/safe.txt", diff_text)
            self.assertIn(".env.example", diff_text)
            for rel in all_forbidden:
                self.assertNotRegex(
                    diff_text,
                    rf"(?m)^diff --git a/{re.escape(rel)} b/{re.escape(rel)}$",
                    f"diff {target_slot} leaked {rel}",
                )
            for rel in tracked_secrets:
                self.assert_fs_refused(
                    self.run_fs("diff", target_slot, {"paths": [rel]}),
                    f"diff path {target_slot} {rel}",
                )


if __name__ == "__main__":
    unittest.main()

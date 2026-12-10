import json
import os
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(__file__))

from harness import (
    DevContainerTestCase,
    PROJECT_PREFIX,
)


class TestResume(DevContainerTestCase):

    ENV = "GIT_USER_NAME=demo-agent\nGIT_USER_EMAIL=demo-agent@example.com\n"

    def setUp(self):
        super().setUp()
        self.harness.build_fixture_repo(with_parent_env=self.ENV)
        self.rescue_dir = os.path.join(self.harness.state_dir, "rescue")

    def _git(self, slot_dir):
        return lambda *args: subprocess.run(
            [
                self.harness.real_git_bin,
                "-C",
                slot_dir,
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.email=fixture@example.com",
                "-c",
                "user.name=fixture",
                *args,
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def _expire_lease(self, name, age_seconds=10000):
        path = self.harness.lease_path(name)
        self.assertTrue(os.path.isfile(path), f"lease file missing: {path}")
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        data["since"] = int(time.time()) - age_seconds
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)

        prefix = f"{PROJECT_PREFIX}-{name}"
        for kind in ("run", "cpu"):
            stamp = os.path.join(self.harness.state_dir, "activity", f"{prefix}.{kind}")
            if os.path.exists(stamp):
                os.remove(stamp)

    def test_resume_on_live_slot_reports_slot_and_changes_nothing(self):
        result = self.harness.run_acquire("live-holder")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        name = self.harness.acquired_slot_name(result)
        slot_dir = self.harness.slot_dir(name)

        res = self.harness.run("resume", name)
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        out = res.stdout.decode()
        self.assertIn(name, out)
        self.assertTrue(os.path.isdir(slot_dir))

    def test_resume_on_live_slot_by_branch_reports_slot(self):
        result = self.harness.run_acquire("live-branch-holder")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        name = self.harness.acquired_slot_name(result)
        slot_dir = self.harness.slot_dir(name)

        git = self._git(slot_dir)
        git("checkout", "-b", "live-feature-branch")

        res = self.harness.run("resume", "live-feature-branch")
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        out = res.stdout.decode()
        self.assertIn(name, out)
        self.assertTrue(os.path.isdir(slot_dir))

    def test_resume_with_archive_restores_commits_edits_and_untracked_files(self):
        result = self.harness.run_acquire("archive-holder")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        name = self.harness.acquired_slot_name(result)
        slot_dir = self.harness.slot_dir(name)

        git = self._git(slot_dir)
        git("checkout", "-b", "feat-resume")
        feature_file = os.path.join(slot_dir, "feature.txt")
        with open(feature_file, "w", encoding="utf-8") as handle:
            handle.write("feature commit data\n")
        git("add", "feature.txt")
        git("commit", "-m", "feature commit")

        tracked_file = os.path.join(slot_dir, ".gitignore")
        with open(tracked_file, "a", encoding="utf-8") as handle:
            handle.write("uncommitted-line\n")

        new_file = os.path.join(slot_dir, "untracked-resume.txt")
        with open(new_file, "w", encoding="utf-8") as handle:
            handle.write("untracked resume data\n")

        self._expire_lease(name)
        clean_res = self.harness.run("clean")
        self.assertEqual(clean_res.returncode, 0, clean_res.stderr.decode())
        self.assertFalse(os.path.exists(slot_dir))

        archive_dir = os.path.join(self.rescue_dir, self.harness.project_key, name)
        self.assertTrue(os.path.isdir(archive_dir))

        resume_res = self.harness.run("resume", "feat-resume")
        self.assertEqual(resume_res.returncode, 0, resume_res.stderr.decode())
        out = resume_res.stdout.decode()

        self.assertIn("slot-", out)

        restored_name = self.harness.acquired_slot_name(resume_res)
        restored_dir = self.harness.slot_dir(restored_name)
        self.assertTrue(os.path.isdir(restored_dir))

        restored_git = self._git(restored_dir)
        current_branch = restored_git("rev-parse", "--abbrev-ref", "HEAD").stdout.decode().strip()
        self.assertEqual(current_branch, "feat-resume")

        restored_feat = os.path.join(restored_dir, "feature.txt")
        self.assertTrue(os.path.isfile(restored_feat))
        with open(restored_feat, "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "feature commit data\n")

        restored_tracked = os.path.join(restored_dir, ".gitignore")
        with open(restored_tracked, "r", encoding="utf-8") as handle:
            self.assertIn("uncommitted-line", handle.read())

        restored_new = os.path.join(restored_dir, "untracked-resume.txt")
        self.assertTrue(os.path.isfile(restored_new))
        with open(restored_new, "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "untracked resume data\n")

        self.assertFalse(os.path.exists(archive_dir), "archive was not removed after restore")

    def test_resume_by_lease_name_with_archive(self):
        result = self.harness.run_acquire("lease-holder")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        name = self.harness.acquired_slot_name(result)
        slot_dir = self.harness.slot_dir(name)

        git = self._git(slot_dir)
        git("checkout", "-b", "lease-branch")
        test_file = os.path.join(slot_dir, "lease.txt")
        with open(test_file, "w", encoding="utf-8") as handle:
            handle.write("lease data\n")
        git("add", "lease.txt")
        git("commit", "-m", "lease commit")

        self._expire_lease(name)
        clean_res = self.harness.run("clean")
        self.assertEqual(clean_res.returncode, 0, clean_res.stderr.decode())

        resume_res = self.harness.run("resume", name)
        self.assertEqual(resume_res.returncode, 0, resume_res.stderr.decode())

        restored_name = self.harness.acquired_slot_name(resume_res)
        restored_dir = self.harness.slot_dir(restored_name)
        restored_git = self._git(restored_dir)
        current_branch = restored_git("rev-parse", "--abbrev-ref", "HEAD").stdout.decode().strip()
        self.assertEqual(current_branch, "lease-branch")

    def test_resume_with_no_archive_allocates_from_remote_branch(self):
        remote_git = lambda *args: subprocess.run(
            [
                self.harness.real_git_bin,
                "-C",
                self.harness.fixture_repo,
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.email=fixture@example.com",
                "-c",
                "user.name=fixture",
                *args,
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        remote_git("branch", "remote-feature")

        res = self.harness.run("resume", "remote-feature")
        self.assertEqual(res.returncode, 0, res.stderr.decode())

        restored_name = self.harness.acquired_slot_name(res)
        restored_dir = self.harness.slot_dir(restored_name)
        restored_git = self._git(restored_dir)
        current_branch = restored_git("rev-parse", "--abbrev-ref", "HEAD").stdout.decode().strip()
        self.assertEqual(current_branch, "remote-feature")

    def test_resume_with_neither_archive_nor_remote_branch_refuses(self):
        res = self.harness.run("resume", "nonexistent-branch")
        self.assertNotEqual(res.returncode, 0)
        err = res.stderr.decode()
        self.assertIn("nonexistent-branch", err)

    def test_run_on_collapsed_slot_refuses_and_prints_resume_command(self):
        result = self.harness.run_acquire("run-holder")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        name = self.harness.acquired_slot_name(result)
        slot_dir = self.harness.slot_dir(name)

        with open(os.path.join(slot_dir, "work.txt"), "w", encoding="utf-8") as handle:
            handle.write("work\n")

        self._expire_lease(name)
        clean_res = self.harness.run("clean")
        self.assertEqual(clean_res.returncode, 0, clean_res.stderr.decode())
        self.assertFalse(os.path.exists(slot_dir))

        run_res = self.harness.run("run", name, "--", "ls")
        self.assertNotEqual(run_res.returncode, 0)
        output = run_res.stderr.decode() + run_res.stdout.decode()
        self.assertIn(f"resume {name}", output)


class TestResumeVolumeMode(DevContainerTestCase):
    """Verify cmd_resume works on vol:* slots without any host directory."""

    ENV = "GIT_USER_NAME=demo-agent\nGIT_USER_EMAIL=demo-agent@example.com\n"

    def setUp(self):
        super().setUp()
        self.harness.build_fixture_repo(with_parent_env=self.ENV)
        self.vol_store = os.path.join(self.harness.tmp, "vol-store")
        os.makedirs(self.vol_store, exist_ok=True)
        self.wrapper_dir = self._install_volume_docker_wrapper()

    def _install_volume_docker_wrapper(self):
        real_stub = os.path.join(self.harness.stub_bin, "docker")
        wdir = os.path.join(self.harness.tmp, "vol-docker-bin")
        os.makedirs(wdir, exist_ok=True)
        wrapper = os.path.join(wdir, "docker")
        with open(wrapper, "w", encoding="utf-8") as handle:
            handle.write(f"""#!/usr/bin/env bash
set -u
vol_store="{self.vol_store}"
real_stub="{real_stub}"
if [[ "${{1:-}}" == "volume" && "${{2:-}}" == "create" ]]; then
  vol="${{@: -1}}"
  mkdir -p "$vol_store/$vol"
  exit 0
fi
if [[ "${{1:-}}" == "volume" && "${{2:-}}" == "inspect" ]]; then
  for a in "${{@:3}}"; do
    [[ "$a" == --* ]] && continue
    if [[ -d "$vol_store/$a" ]]; then
      exit 0
    fi
  done
  exec "$real_stub" "$@"
fi
if [[ "${{1:-}}" == "run" ]]; then
  vol=""
  prev=""
  for a in "$@"; do
    if [[ "$prev" == "-v" && "$a" == *:/workspace* ]]; then
      vol="${{a%%:/workspace*}}"
      break
    fi
    prev="$a"
  done
  if [[ "$*" == *"dev-container-clone"* && -n "$vol" ]]; then
    mkdir -p "$vol_store/$vol"
    if [[ ! -d "$vol_store/$vol/.git" ]]; then
      git clone --quiet "{self.harness.fixture_repo}" "$vol_store/$vol"
    fi
    exit 0
  fi
  if [[ -n "$vol" && -d "$vol_store/$vol" ]]; then
    cmd=()
    skip_next=0
    found_img=0
    for a in "${{@:2}}"; do
      if (( skip_next )); then skip_next=0; continue; fi
      if (( found_img )); then cmd+=("$a"); continue; fi
      case "$a" in
        -v|-w|-u|--user|--network|--name|-e|--env|--cap-drop|--security-opt|--entrypoint) skip_next=1 ;;
        --rm|-i|-t|-it) ;;
        -*) ;;
        *) found_img=1 ;;
      esac
    done
    cd "$vol_store/$vol" || exit 1
    exec "${{cmd[@]}}"
  fi
fi
if [[ "${{1:-}}" == "compose" && "$*" == *" exec "* ]]; then
  case "$*" in
    *authorized_keys*|*dev-container-provision*|*"ps -eo"*|*"command -v"*|*drift-check*|*"find /tmp"*)
      exec "$real_stub" "$@"
      ;;
  esac
  proj="${{COMPOSE_PROJECT_NAME:-}}"
  prev=""
  for a in "$@"; do
    [[ "$prev" == "-p" ]] && proj="$a"
    prev="$a"
  done
  vol="${{proj}}-workspace"
  if [[ -d "$vol_store/$vol" ]]; then
    cmd=()
    seen_exec=0
    skip_next=0
    seen_svc=0
    for a in "${{@:2}}"; do
      if (( skip_next )); then skip_next=0; continue; fi
      if (( ! seen_exec )); then
        [[ "$a" == "exec" ]] && seen_exec=1
        continue
      fi
      if (( seen_svc )); then cmd+=("$a"); continue; fi
      case "$a" in
        -u|--user|-w|--workdir|-e|--env) skip_next=1 ;;
        -T|-i|-t|-it) ;;
        -*) ;;
        *) seen_svc=1 ;;
      esac
    done
    cd "$vol_store/$vol" || exit 1
    exec "${{cmd[@]}}"
  fi
fi
exec "$real_stub" "$@"
""")
        os.chmod(wrapper, 0o755)
        return wdir

    def _run_vol(self, *args):
        env = self.harness._env(None)
        env["DEV_CONTAINER_PROJECTS_MODE"] = "volume"
        env["PATH"] = self.wrapper_dir + os.pathsep + env["PATH"]
        return subprocess.run(
            ["bash", self.harness.script, *args],
            cwd=self.harness.tmp,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120,
        )

    def _git(self, repo_dir):
        return lambda *args: subprocess.run(
            [
                self.harness.real_git_bin, "-C", repo_dir,
                "-c", "commit.gpgsign=false",
                "-c", "user.email=fixture@example.com",
                "-c", "user.name=fixture",
                *args,
            ],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def test_resume_live_slot_on_vol_without_host_dir(self):
        acq = self._run_vol("acquire", "--for", "vol-live-holder")
        self.assertEqual(acq.returncode, 0, acq.stderr.decode())
        name = self.harness.acquired_slot_name(acq)

        res = self._run_vol("resume", name)
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        self.assertIn(name, res.stdout.decode())

    def test_resume_live_branch_on_vol_without_host_dir(self):
        acq = self._run_vol("acquire", "--for", "vol-branch-holder")
        self.assertEqual(acq.returncode, 0, acq.stderr.decode())
        name = self.harness.acquired_slot_name(acq)
        vol_dir = os.path.join(self.vol_store, self.harness.volume_name(name))
        self._git(vol_dir)("checkout", "-q", "-b", "live-vol-branch")

        res = self._run_vol("resume", "live-vol-branch")
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        self.assertIn(name, res.stdout.decode())

    def _expire_lease(self, name, age_seconds=10000):
        path = self.harness.lease_path(name)
        self.assertTrue(os.path.isfile(path), f"lease file missing: {path}")
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        data["since"] = int(time.time()) - age_seconds
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        prefix = self.harness.slot_project_of(name)
        for kind in ("run", "cpu"):
            stamp = os.path.join(self.harness.state_dir, "activity", f"{prefix}.{kind}")
            if os.path.exists(stamp):
                os.remove(stamp)

    def test_resume_archive_restores_main_and_sub_repos_via_slot_helper_run(self):
        acq = self._run_vol("acquire", "--for", "vol-arch-holder")
        self.assertEqual(acq.returncode, 0, acq.stderr.decode())
        old_name = self.harness.acquired_slot_name(acq)
        old_vol_dir = os.path.join(self.vol_store, self.harness.volume_name(old_name))
        g_main = self._git(old_vol_dir)
        g_main("checkout", "-q", "-b", "vol-archived-branch")
        with open(os.path.join(old_vol_dir, "restored.txt"), "w", encoding="utf-8") as handle:
            handle.write("main-commit\n")
        g_main("add", "restored.txt")
        g_main("commit", "-q", "-m", "main archived commit")

        self._expire_lease(old_name)
        clean_res = self._run_vol("clean")
        self.assertEqual(clean_res.returncode, 0, clean_res.stderr.decode())

        # Locate the created rescue directory and add a repos/docs sub-repo archive
        rescue_base = os.path.join(self.harness.state_dir, "rescue")
        rescue_root = None
        for root_dir, dirs, files in os.walk(rescue_base):
            if "meta.json" in files:
                rescue_root = root_dir
                break
        self.assertIsNotNone(rescue_root, f"no archive meta.json created under {rescue_base}")
        sub_archive = os.path.join(rescue_root, "repos", "docs")
        os.makedirs(sub_archive, exist_ok=True)

        sub_src = os.path.join(self.harness.tmp, "tmp-docs-repo")
        os.makedirs(sub_src, exist_ok=True)
        g_sub = self._git(sub_src)
        g_sub("init", "-q", "-b", "main")
        with open(os.path.join(sub_src, "doc.md"), "w", encoding="utf-8") as handle:
            handle.write("# doc\n")
        g_sub("add", "doc.md")
        g_sub("commit", "-q", "-m", "init docs")
        g_sub("checkout", "-q", "-b", "docs-feature")
        with open(os.path.join(sub_src, "extra.md"), "w", encoding="utf-8") as handle:
            handle.write("extra\n")
        g_sub("add", "extra.md")
        g_sub("commit", "-q", "-m", "docs feature")
        g_sub("bundle", "create", os.path.join(sub_archive, "commits.bundle"), "docs-feature")

        meta_path = os.path.join(rescue_root, "meta.json")
        with open(meta_path, encoding="utf-8") as handle:
            meta = json.load(handle)
        meta["repos"] = [{
            "alias": "docs",
            "path": "docs",
            "url": sub_src,
            "mode": "rw",
            "branches": ["docs-feature"],
            "files": ["commits.bundle"],
        }]
        with open(meta_path, "w", encoding="utf-8") as handle:
            json.dump(meta, handle)

        res = self._run_vol("resume", "vol-archived-branch")
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        name = self.harness.acquired_slot_name(res)
        vol_dir = os.path.join(self.vol_store, self.harness.volume_name(name))
        self.assertTrue(os.path.isfile(os.path.join(vol_dir, "restored.txt")), "main repo archive not restored into volume")
        sub_branch = self._git(os.path.join(vol_dir, "docs"))("rev-parse", "--abbrev-ref", "HEAD").stdout.decode().strip()
        self.assertEqual(sub_branch, "docs-feature")

    def test_resume_unarchived_remote_branch_on_vol_without_host_dir(self):
        self._git(self.harness.fixture_repo)("branch", "vol-remote-feature")

        res = self._run_vol("resume", "vol-remote-feature")
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        name = self.harness.acquired_slot_name(res)
        vol_dir = os.path.join(self.vol_store, self.harness.volume_name(name))
        cur = self._git(vol_dir)("rev-parse", "--abbrev-ref", "HEAD").stdout.decode().strip()
        self.assertEqual(cur, "vol-remote-feature")


if __name__ == "__main__":
    unittest.main()

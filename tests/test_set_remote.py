import json
import os
import subprocess
import unittest

from harness import DevContainerTestCase

MAIN_ENV = (
    "GIT_USER_NAME=demo-agent\n"
    "GIT_USER_EMAIL=demo-agent@example.com\n"
)


class TestSetRemote(DevContainerTestCase):
    """Contract for `dev-container set-remote <url>`."""

    def _origin_url(self):
        return subprocess.run(
            [self.harness.real_git_bin, "-C", self.harness.fixture_repo, "remote", "get-url", "origin"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ).stdout.decode().strip()

    def test_set_remote_refuses_when_live_lease_exists(self):
        self.harness.build_fixture_repo(with_parent_env=MAIN_ENV)
        acq = self.harness.run("acquire", "--for", "sr-holder", "--as", "Agent [sr1]")
        self.assertEqual(acq.returncode, 0, acq.stderr.decode())
        before = self._origin_url()

        res = self.harness.run("set-remote", "https://github.com/example-org/new-repo.git")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._origin_url(), before)

    def test_set_remote_refuses_when_parked_slot_exists(self):
        self.harness.build_fixture_repo(with_parent_env=MAIN_ENV)
        acq = self.harness.run("acquire", "--for", "sr-park", "--as", "Agent [sr2]")
        self.assertEqual(acq.returncode, 0, acq.stderr.decode())
        name = self.harness.acquired_slot_name(acq)
        sid = self.harness.slot_project_of(name)

        # Simulate parked slot state
        lease_path = self.harness.lease_path(name)
        if os.path.exists(lease_path):
            os.remove(lease_path)
        parked_path = self.harness.parked_path(name)
        os.makedirs(os.path.dirname(parked_path), exist_ok=True)
        with open(parked_path, "w", encoding="utf-8") as handle:
            json.dump({"holder": "sr-park", "project": sid, "since": self.harness.now_epoch(), "reason": "dirty"}, handle)

        before = self._origin_url()
        res = self.harness.run("set-remote", "https://github.com/example-org/new-repo.git")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._origin_url(), before)

    def test_set_remote_removes_unleased_slot_volumes_before_updating_origin_and_normalizes_ssh(self):
        self.harness.build_fixture_repo(with_parent_env=MAIN_ENV)
        acq = self.harness.run("acquire", "--for", "sr-vol", "--as", "Agent [sr3]")
        self.assertEqual(acq.returncode, 0, acq.stderr.decode())
        name = self.harness.acquired_slot_name(acq)
        sid = self.harness.slot_project_of(name)

        # Remove lease while leaving unleased slot volume behind
        os.remove(self.harness.lease_path(name))
        vol_dir = os.path.join(self.harness.docker_state, "volumes", f"{sid}-workspace")
        self.assertTrue(os.path.isdir(vol_dir), vol_dir)

        res = self.harness.run("set-remote", "git@" + "github.com:example-org/promoted-app")
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        self.assertEqual(self._origin_url(), "https://github.com/example-org/promoted-app.git")
        self.assertFalse(os.path.exists(vol_dir), f"unleased slot volume was not removed: {vol_dir}")

        # Also works when origin did not exist yet
        subprocess.run(
            [self.harness.real_git_bin, "-C", self.harness.fixture_repo, "remote", "remove", "origin"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        res2 = self.harness.run("set-remote", "git@" + "github.com:example-org/fresh-app.git")
        self.assertEqual(res2.returncode, 0, res2.stderr.decode())
        self.assertEqual(self._origin_url(), "https://github.com/example-org/fresh-app.git")


if __name__ == "__main__":
    unittest.main()

"""Offline harness checks. No daemon, real mounts or network required."""
from contextlib import contextmanager
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch

harness = runpy.run_path(str(Path(__file__).with_name("integration.py")))


class HarnessTests(unittest.TestCase):
    def test_initial_mount(self):
        initial = harness["initial"]
        self.assertTrue(initial(b"1 1 0:2 / / rw - rootfs rootfs rw"))
        for row in (b"3 1 0:2 / / rw - rootfs rootfs rw",
                    b"1 1 0:2 / / rw - ext4 /dev/test rw",
                    b"1 1 0:2 / /other rw - rootfs rootfs rw", b""):
            self.assertFalse(initial(row))

    def test_updater_refuses_unrelated_home(self):
        with self.assertRaises(ValueError):
            harness["stop_test_updater"](Path("/unrelated/home"))

    def exercise(self, stale=False, leak=False):
        checks = harness["daemon_checks"]
        calls = []
        mounts = []
        connections = []

        def mount(args, check):
            self.assertTrue(check)
            mounts.append(args[0])
            if args[0] == "/bin/mount":
                self.assertEqual(args[1], "--bind")
                self.value = args[2].name
            else:
                self.assertEqual(args[0], "/bin/umount")

        @contextmanager
        def connected(path):
            connections.append(path)

            def request(ident, method, params):
                self.assertEqual(method, "command/exec")
                policy = params["sandboxPolicy"]
                self.assertFalse(policy["networkAccess"])
                self.assertEqual(policy["type"], "workspaceWrite")
                command = params["command"]
                calls.append(command[0])
                if command[0] == "/bin/cat":
                    output = "original" if stale else self.value
                elif command[0] == "/bin/pwd":
                    output = params["cwd"]
                else:
                    target = Path(command[-1])
                    self.assertEqual(policy["writableRoots"], [params["cwd"]])
                    if leak or target.parent == Path(params["cwd"]):
                        target.touch()
                        output = "allowed"
                    else:
                        output = "denied"
                return dict(exitCode=0, stdout=output)
            yield request

        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            checks.__globals__, connected=connected
        ), patch("subprocess.run", side_effect=mount):
            try:
                checks("fixture", Path(tmp))
            finally:
                self.assertEqual(mounts, ["/bin/mount", "/bin/umount"] * 2)
        self.assertEqual(len(connections), 3)
        self.assertEqual(calls.count("/bin/cat"), 4)
        self.assertEqual(calls.count("/usr/bin/python3"), 2)
        self.assertEqual(calls[-1], "/bin/pwd")

    def test_success_and_reconnect(self):
        self.exercise()

    def test_stale_mount_is_detected(self):
        with self.assertRaisesRegex(RuntimeError, "Stale view"):
            self.exercise(stale=True)

    def test_sibling_write_is_detected(self):
        with self.assertRaisesRegex(RuntimeError, "expected denied"):
            self.exercise(leak=True)


if __name__ == "__main__":
    unittest.main()

"""Slice B CLI tests for bin/chameleon.

Usage-error and --help behaviour must work without the Slice A core
(lazy imports); demo/bench/serve tests skip until the core lands.
"""

import importlib.util
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO_ROOT, "bin", "chameleon")

CORE_AVAILABLE = (
    importlib.util.find_spec("chameleon.forms") is not None
    and importlib.util.find_spec("chameleon.session") is not None
    and importlib.util.find_spec("chameleon.net") is not None
)


def run_cli(*args, timeout=60):
    return subprocess.run(
        [sys.executable, BIN, *args],
        capture_output=True, text=True, timeout=timeout, cwd=REPO_ROOT)


class TestCliUsage(unittest.TestCase):
    def test_bin_is_executable_with_shebang(self):
        with open(BIN, encoding="utf-8") as fh:
            self.assertTrue(fh.readline().startswith("#!"))
        self.assertTrue(os.access(BIN, os.X_OK))

    def test_help_exit_0(self):
        proc = run_cli("--help")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("demo", proc.stdout)
        self.assertIn("serve", proc.stdout)

    def test_no_args_exit_2(self):
        self.assertEqual(run_cli().returncode, 2)

    def test_unknown_command_exit_2(self):
        self.assertEqual(run_cli("bogus").returncode, 2)

    def test_bad_port_exit_2(self):
        self.assertEqual(run_cli("serve", "--port", "xyz").returncode, 2)
        self.assertEqual(run_cli("serve", "--port", "99999").returncode, 2)
        self.assertEqual(run_cli("serve", "--bogus", "1").returncode, 2)

    def test_bad_seed_exit_2(self):
        self.assertEqual(run_cli("bench", "--seed", "xyz").returncode, 2)
        self.assertEqual(run_cli("demo", "--seed", "xyz").returncode, 2)


@unittest.skipUnless(CORE_AVAILABLE, "chameleon core (Slice A) not present yet")
class TestCliWithCore(unittest.TestCase):
    def test_demo_exit_0_prints_morph_log_and_totals(self):
        proc = run_cli("demo")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("morph log", proc.stdout)
        self.assertIn("wire bytes", proc.stdout)

    def test_bench_exit_0_writes_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "results.json")
            proc = run_cli("bench", "--seed", "42", "--out", out)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(os.path.exists(out))
            self.assertIn("fixed-binary", proc.stdout)
            self.assertIn("chameleon", proc.stdout)

    def test_serve_starts_and_stops_on_sigint(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        proc = subprocess.Popen(
            [sys.executable, BIN, "serve", "--port", str(port)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            cwd=REPO_ROOT)
        try:
            deadline = time.time() + 15
            listening = False
            while time.time() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    with socket.create_connection(("127.0.0.1", port),
                                                  timeout=1):
                        listening = True
                        break
                except OSError:
                    time.sleep(0.1)
            self.assertTrue(listening, "server did not start listening")
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=15)
            self.assertEqual(proc.returncode, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()

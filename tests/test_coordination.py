"""Local CLI integration tests. Only synthetic sleeping processes."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

WORK = """
import os, subprocess, sys, time
from pathlib import Path
if sys.argv[1] == 'flood':
    print('x\\n' * 200000, flush=True)
if sys.argv[1] == 'tree':
    kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)'])
    Path('kid').write_text(str(kid.pid))
Path('began').write_text(str(time.monotonic_ns()))
time.sleep(float(sys.argv[2]))
Path('ended').write_text(str(time.monotonic_ns()))
sys.exit(int(sys.argv[3]))
"""


@unittest.skipUnless(os.name == "nt", "Windows pilot")
class Coordination(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ("one", "two", "three"):
            repo = self.root / name
            (repo / ".git").mkdir(parents=True)
            (repo / "sleep.py").write_text(WORK, newline="\n")
            cmd = f'"{Path(sys.executable).as_posix()}" sleep.py'
            (repo / "ladder.toml").write_text(
                f"""[tasks.nap]
about = "harmless fixture"
run = '{cmd}'
[tasks.steps]
about = "3 steps"
run = ['{cmd} light 1.2 0', '{cmd} light 1.2 0', '{cmd} light 1.2 0']
[gates]
run = ['{cmd} light 0 0']
""", newline="\n")

    def launch(self, repo, *args, heavy=True, **options):
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
                   LADDER_HEAVY=str(int(heavy)), LADDER_WAIT="4")
        env.update(options)
        proc = subprocess.Popen([sys.executable, "-m", "ladder", *args], cwd=self.root / repo,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP, env=env)
        def stop():
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=10)
        self.addCleanup(stop)
        return proc

    def done(self, proc, code=0):
        output, _ = proc.communicate(timeout=12)
        self.assertEqual(proc.returncode, code, output)
        return output

    def number(self, name):
        path = self.root / name
        for _ in range(200):
            if path.exists() and (value := path.read_text()):
                return int(value)
            time.sleep(.02)
        self.fail(f"missing {path}")

    def test_two_repos_and_light_bypass(self):
        a = self.launch("one", "nap", "light", "1.5", "0")
        self.number("one/began")
        b = self.launch("two", "gates")
        self.done(self.launch("three", "nap", "light", "0", "7", heavy=False), 7)
        self.done(a)
        self.assertIn("waiting", self.done(b))
        self.assertLess(self.number("three/ended"), self.number("one/ended"))
        self.assertGreaterEqual(self.number("two/began"), self.number("one/ended"))

    def test_usernames_share_one_slot(self):
        a = self.launch("one", "nap", "light", "1.5", "0", LOGNAME="first", USERNAME="first")
        self.number("one/began")
        b = self.launch("two", "gates", LOGNAME="second", USERNAME="second")
        self.done(a)
        self.assertIn("waiting", self.done(b))
        self.assertGreaterEqual(self.number("two/began"), self.number("one/ended"))

    def test_bounded_wait_and_dry_run(self):
        a = self.launch("one", "nap", "light", "1.5", "0")
        self.number("one/began")
        self.done(self.launch("two", "gates", "--dry-run", LADDER_WAIT=".1"))
        self.done(self.launch("two", "list", LADDER_WAIT=".1"))
        self.assertIn("busy", self.done(self.launch("two", "gates", LADDER_WAIT=".1"), 75))
        self.assertFalse((self.root / "two/began").exists())
        self.done(a)

    def test_timeout_and_crash(self):
        import _winapi
        for crash, limit in ((False, "LADDER_TIMEOUT"), (False, "LADDER_JOB_TIMEOUT"), (True, "LADDER_TIMEOUT")):
            with self.subTest(crash=crash, limit=limit):
                proc = self.launch("one", "nap", "tree", "8", "0", **{limit: "1"})
                pid = self.number("one/kid")
                handle = _winapi.OpenProcess(0x100000, False, pid)
                try:
                    if crash:
                        proc.kill()
                        proc.wait(timeout=3)
                    else:
                        self.assertIn("timeout", self.done(proc, 124))
                    self.assertEqual(_winapi.WaitForSingleObject(handle, 1500), 0)
                finally:
                    _winapi.CloseHandle(handle)
                (self.root / "one/kid").unlink()
                self.done(self.launch("two", "gates"))

    def test_bad_wait_fails_closed(self):
        for value in ("-1", "inf", "oops", "nan"):
            self.done(self.launch("one", "gates", LADDER_WAIT=value), 1)
        self.assertFalse((self.root / "one/began").exists())

    def test_job_timeout_default(self):
        from ladder.coordination import job_timeout
        with patch.dict(os.environ):
            os.environ.pop("LADDER_JOB_TIMEOUT", None)
            self.assertEqual(job_timeout(), 600)

    def test_bad_job_timeout_fails_closed(self):
        for value in ("0", "-1", "inf", "nan", "oops", "", "1e300"):
            with self.subTest(value=value):
                output = self.done(self.launch("one", "gates", LADDER_JOB_TIMEOUT=value), 1)
                self.assertIn("cannot coordinate", output)
        self.assertFalse((self.root / "one/began").exists())

    def test_job_timeout_ignored_without_a_heavy_job(self):
        self.done(self.launch("one", "gates", "--dry-run", LADDER_JOB_TIMEOUT="oops"))
        self.done(self.launch("one", "list", LADDER_JOB_TIMEOUT="oops"))
        self.done(self.launch("one", "gates", heavy=False, LADDER_JOB_TIMEOUT="oops"))
        self.done(self.launch("two", "nap", "light", "1", "0", heavy=False, LADDER_JOB_TIMEOUT=".1"))

    def test_job_timeout_spans_steps(self):
        toml = self.root / "two/ladder.toml"
        text = toml.read_text()
        steps = text.split("[tasks.steps]")[1].split("run = ")[1].split("\n")[0]
        toml.write_text(text.split("[gates]")[0] + f"[gates]\nrun = {steps}\n", newline="\n")
        for repo, job in (("one", "steps"), ("two", "gates")):
            with self.subTest(job=job):
                output = self.done(self.launch(repo, job, LADDER_TIMEOUT="5", LADDER_JOB_TIMEOUT="2"), 124)
                self.assertIn("job timeout after 2s", output)
                self.assertEqual(output.count("$ "), 2, output)

    def test_job_timeout_with_unread_output(self):
        proc = self.launch("one", "nap", "flood", "0", "0", LADDER_AGENT="0", LADDER_JOB_TIMEOUT="1")
        self.assertEqual(proc.wait(timeout=6), 124)

    def test_cancelling_waiter_keeps_owner_alive(self):
        owner = self.launch("one", "nap", "light", "1.5", "0")
        self.number("one/began")
        waiter = self.launch("two", "gates")
        self.assertIn("waiting", waiter.stdout.readline())
        waiter.terminate()
        waiter.wait(timeout=2)
        self.assertIsNone(owner.poll())
        self.done(owner)
        self.assertFalse((self.root / "two/began").exists())
        self.done(self.launch("three", "gates"))

    def test_exit_and_unrelated_process(self):
        other = self.launch("one", "nap", "light", "1", "0", heavy=False)
        self.number("one/began")
        self.assertIn("exit 7", self.done(self.launch("two", "nap", "light", "0", "7"), 7))
        self.done(other)
        self.assertLess(self.number("two/ended"), self.number("one/ended"))

    def test_wait_does_not_spend_timeouts(self):
        first = self.launch("one", "nap", "light", "2", "0")
        self.number("one/began")
        second = self.launch("two", "gates", LADDER_TIMEOUT="1", LADDER_JOB_TIMEOUT="1")
        self.done(first)
        self.assertIn("acquired after", self.done(second))

    def test_pipe_held_after_launcher_exit(self):
        import _winapi
        for limit in ("LADDER_TIMEOUT", "LADDER_JOB_TIMEOUT"):
            with self.subTest(limit=limit):
                proc = self.launch("one", "nap", "tree", "0", "0", **{limit: "1"})
                handle = _winapi.OpenProcess(0x100000, False, self.number("one/kid"))
                try:
                    output, _ = proc.communicate(timeout=4)
                    self.assertEqual(proc.returncode, 124, output)
                    self.assertIn("timeout", output)
                    self.assertEqual(_winapi.WaitForSingleObject(handle, 1500), 0)
                finally:
                    _winapi.CloseHandle(handle)
                (self.root / "one/kid").unlink()
                self.done(self.launch("two", "gates"))

    def test_invalid_opt_in(self):
        self.done(self.launch("one", "gates", LADDER_HEAVY="yes"), 1)
        self.assertFalse((self.root / "one/began").exists())

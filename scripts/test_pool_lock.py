#!/usr/bin/env python3
"""Recovery of a pool-transition lock left by an earlier boot (scripts/pool_lock.py)."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pool_lock

LIB = Path(__file__).resolve().parents[1] / "providers" / "common" / "pool.lib.sh"


class RecoverTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.lock = Path(self._tmp.name) / "pool-transition.lock"

    def hold(self, **files: str) -> None:
        self.lock.mkdir()
        for name, text in files.items():
            if name == "boot" and text:
                (self.lock / name).symlink_to(text)
            else:
                (self.lock / name).write_text(text + "\n", encoding="utf-8")

    def leftovers(self) -> list[str]:
        kept = {"pool-transition.lock", "pool-transition.lock.recovery"}
        return sorted(set(os.listdir(self._tmp.name)) - kept)

    def test_removes_a_lock_of_an_earlier_boot_once(self) -> None:
        self.hold(pid="4242", boot="boot-a")
        self.assertEqual(pool_lock.recover_earlier_boot(self.lock, "boot-b"), "4242")
        self.assertFalse(self.lock.exists())
        self.assertEqual(self.leftovers(), [])
        self.assertIsNone(pool_lock.recover_earlier_boot(self.lock, "boot-b"))

    def test_removes_an_earlier_boots_lock_whose_pid_now_belongs_to_a_live_process(self) -> None:
        self.hold(pid=str(os.getpid()), boot="boot-a")
        self.assertEqual(pool_lock.recover_earlier_boot(self.lock, "boot-b"), str(os.getpid()))
        self.assertFalse(self.lock.exists())

    def test_removes_a_lock_whose_holder_crashed_before_writing_its_pid(self) -> None:
        self.hold(boot="boot-a")
        self.assertEqual(pool_lock.recover_earlier_boot(self.lock, "boot-b"), "unknown")
        self.assertFalse(self.lock.exists())

    def test_keeps_every_lock_not_proven_to_be_of_an_earlier_boot(self) -> None:
        cases = {
            "this boot, dead owner": ({"pid": "99999999", "boot": "boot-b"}, "boot-b"),
            "no boot recorded": ({"pid": "99999999"}, "boot-b"),
            "empty boot record": ({"pid": "99999999", "boot": ""}, "boot-b"),
            "this boot unreadable": ({"pid": "99999999", "boot": "boot-a"}, ""),
            "a file no version writes": ({"pid": "99999999", "boot": "boot-a", "other": "x"}, "boot-b"),
        }
        for name, (files, current) in cases.items():
            with self.subTest(name):
                self.hold(**files)
                self.assertIsNone(pool_lock.recover_earlier_boot(self.lock, current))
                self.assertEqual(sorted(os.listdir(self.lock)), sorted(files))
                for file in files:
                    (self.lock / file).unlink()
                self.lock.rmdir()

    def test_puts_back_a_lock_that_was_replaced_just_before_the_removal(self) -> None:
        """`pool repair-lock` can remove the stale lock, and a new owner take it, in between."""
        self.hold(pid="4242", boot="boot-a")
        rename = os.rename

        def replaced_first(source: Path, target: Path) -> None:
            if source == self.lock:
                (self.lock / "boot").unlink()
                (self.lock / "boot").symlink_to("boot-b")
            rename(source, target)

        with mock.patch.object(pool_lock.os, "rename", replaced_first):
            self.assertIsNone(pool_lock.recover_earlier_boot(self.lock, "boot-b"))
        self.assertEqual((self.lock / "pid").read_text(encoding="utf-8").strip(), "4242")
        self.assertEqual(self.leftovers(), [])

    def test_never_follows_a_symlink_or_touches_a_plain_file(self) -> None:
        target = Path(self._tmp.name) / "target"
        target.mkdir()
        (target / "boot").symlink_to("boot-a")
        self.lock.symlink_to(target)
        self.assertIsNone(pool_lock.recover_earlier_boot(self.lock, "boot-b"))
        self.assertEqual(os.readlink(target / "boot"), "boot-a")
        self.lock.unlink()
        self.lock.write_text("x", encoding="utf-8")
        self.assertIsNone(pool_lock.recover_earlier_boot(self.lock, "boot-b"))
        self.assertTrue(self.lock.exists())


class SharedFormatTests(unittest.TestCase):
    def test_a_lock_the_shell_takes_now_is_of_this_boot(self) -> None:
        """The shell writes the id and Python compares it: they must read the same one."""
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "lock"
            subprocess.run(["bash", "-c", f"source {LIB}; tartci_pool_lock_acquire"], check=True,
                           env={**os.environ, "TARTCI_POOL_TRANSITION_LOCK": str(lock)})
            current = pool_lock.boot_session()
            self.assertEqual(os.readlink(lock / "boot"), current)
            self.assertIsNone(pool_lock.recover_earlier_boot(lock, current))
            self.assertEqual(pool_lock.recover_earlier_boot(lock, "a-later-boot").isdigit(), True)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Tests for `tartci owners reload`: the dispatcher re-reading owners.toml in place (SIGHUP),
the forwarder supervisor adopting the new targets, and the CLI that signals only a verified
dispatcher. Fake processes, clocks and GitHub; no network, no real signal."""
from __future__ import annotations

import argparse
import io
import json
import os
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import owners_dispatch as od  # noqa: E402
import owners_push as op  # noqa: E402
from test_owners_dispatch import FORK_OFF, fork_route, job_json, repo_json, run_json, scan_routes  # noqa: E402
from test_owners_push import PushDispatcherHarness, PushHarness, event  # noqa: E402

od.log_line = lambda message: None  # type: ignore[assignment]


# ------------------------------------------------------------------- config diff


class ConfigChangesTests(unittest.TestCase):
    def test_names_each_changed_key_and_ignores_list_order_and_case(self) -> None:
        old = od.parse_config({"owners": ["Org1", "org2"], "max_jobs": 4, "linux_vm_cores": 4})
        new = od.parse_config({"owners": ["org2", "org1"], "max_jobs": 6, "linux_vm_cores": 6,
                               "exclude_repos": ["org1/x"]})
        self.assertEqual(od.config_changes(old, new), ["exclude_repos", "max_jobs", "linux_vm_cores"])
        self.assertEqual(od.config_changes(old, old), [])

    def test_configured_follows_owners_repos_and_exclusions(self) -> None:
        cfg = od.parse_config({"owners": ["Org1"], "repos": ["me/solo"], "exclude_repos": ["org1/skip"]})
        self.assertTrue(od.configured(cfg, "org1/a"))
        self.assertTrue(od.configured(cfg, "Me/Solo"))
        self.assertFalse(od.configured(cfg, "org1/skip"))
        self.assertFalse(od.configured(cfg, "me/other"))


# ------------------------------------------------------------------- supervisor


class ShareWeightTests(unittest.TestCase):
    def test_children_count_at_the_share_they_were_started_with(self) -> None:
        cfg = od.parse_config({"owners": ["o"], "max_jobs": 8})
        sched = od.Scheduler(cfg, "/tmp/unused", "/opt/tartci", spawn=lambda *a: None, admission=lambda: True,
                             base_env={})
        lane = od.LANES["linux-a64"]
        for n, share in enumerate((4, 4, 8, 0)):  # 0: an adopted child of an older record
            sched.children[f"c{n}"] = od.Child(f"c{n}", lane, "o/r", n, None, "", "", 0.0, share_slots=share)
        self.assertAlmostEqual(sched.load(), 2 + 2 + 1 + 1)
        self.assertTrue(sched.has_room())
        sched.children["c4"] = od.Child("c4", lane, "o/r", 4, None, "", "", 0.0, share_slots=4)
        self.assertAlmostEqual(sched.load(), 8)
        self.assertFalse(sched.has_room())  # the whole budget is held by five children
        sched.reconfigure(od.parse_config({"owners": ["o"], "max_jobs": 4}))
        self.assertAlmostEqual(sched.load(), 1 + 1 + 0.5 + 1 + 1)  # lowered: none starts until 3 or less
        self.assertFalse(sched.has_room())


class SupervisorReconfigureTests(PushHarness):
    def test_a_kept_forwarder_keeps_running_a_removed_one_stops_a_new_one_starts(self) -> None:
        sup = self.supervisor()
        sup.poll()  # starts org1 and me/solo
        kept = self.proc_of(sup, "org-org1")
        solo = self.proc_of(sup, "repo-me__solo")
        removed = sup.reconfigure(od.parse_config({"owners": ["org1", "org2"]}))
        self.assertEqual(removed, ["repo-me__solo"])
        self.assertIs(self.proc_of(sup, "org-org1"), kept)
        self.assertIsNone(kept.code)  # never signalled
        self.assertIn((solo.pgid, signal.SIGTERM), self.kills)
        self.assertNotIn("repo-me__solo", sup.forwarders)
        self.assertEqual(self.deliver(sup, "repo-me__solo", "ping", {"zen": "z"}), 404)  # its path is closed
        sup.poll()
        started = [argv for argv, _, _, _ in self.spawned if "org2" in argv]
        self.assertEqual(len(started), 1)
        self.assertEqual(sup.cfg.owners, ["org1", "org2"])

    def test_a_new_owner_whose_type_is_unread_waits_for_it(self) -> None:
        sup = self.supervisor()
        sup.poll()
        sup.reconfigure(od.parse_config({"owners": ["org1", "org2"], "repos": ["me/solo"]}), unverified=["org2"])
        self.assertEqual(sup.forwarders["org-org2"].state, "checking")
        spawned = len(self.spawned)
        sup.poll()  # no type reader in this harness: refused, never assumed to be an organization
        self.assertEqual(len(self.spawned), spawned)
        self.assertEqual(sup.forwarders["org-org2"].state, "refused")

    def test_a_removed_target_with_children_retires_until_they_finish(self) -> None:
        sup = self.supervisor()
        sup.poll()
        org = self.proc_of(sup, "org-org1")
        removed = sup.reconfigure(od.parse_config({"repos": ["me/solo"]}), keep=["org1/a"])
        self.assertEqual(removed, [])
        self.assertTrue(sup.forwarders["org-org1"].retiring)
        self.assertIsNone(org.code)  # still running: its events guard org1/a's child
        self.assertEqual(sup.retire(["org1/a"]), [])
        self.assertEqual(sup.retire([]), ["org-org1"])
        self.assertIn((org.pgid, signal.SIGTERM), self.kills)
        self.assertNotIn("org-org1", sup.forwarders)

    def test_a_retiring_target_put_back_in_the_config_stops_retiring(self) -> None:
        sup = self.supervisor()
        sup.poll()
        sup.reconfigure(od.parse_config({"repos": ["me/solo"]}), keep=["org1/a"])
        sup.reconfigure(od.parse_config({"owners": ["org1"], "repos": ["me/solo"]}))
        self.assertFalse(sup.forwarders["org-org1"].retiring)
        self.assertEqual(sup.retire([]), [])

    def test_a_changed_rotation_period_replans_up_forwarders(self) -> None:
        sup = self.supervisor(rotate_seconds=3600)
        self.up(sup, "org-org1", 11)
        first = sup.forwarders["org-org1"].rotate_at
        sup.reconfigure(od.parse_config({"owners": ["org1"], "repos": ["me/solo"], "rotate_seconds": 600}))
        self.assertLess(sup.forwarders["org-org1"].rotate_at, first)


# ------------------------------------------------------------------- dispatcher


class DispatcherReloadTests(PushDispatcherHarness):
    def reloading(self, routes: Dict[str, Any], **cfg: Any) -> Tuple[od.Dispatcher, Any, Any]:
        disp, push, gh = self.dispatcher(routes, **cfg)
        self.next_cfg: Dict[str, Any] = dict({"owners": ["org1"]}, **cfg)
        self.checked: List[List[str]] = []
        disp.config_path = "/cfg/owners.toml"
        disp.load = lambda path: od.parse_config(self.next_cfg)

        def check(owners: Any) -> Dict[str, str]:
            self.checked.append(list(owners))
            return {}
        disp.check_owners = check
        return disp, push, gh

    def caught_up(self, disp: od.Dispatcher, push: Any) -> None:
        disp.tick()  # startup listing
        push.pending.established.append(self.ORG)
        self.ticks(disp, 1)  # catch-up scan: starts children for what is queued

    def reload(self, disp: od.Dispatcher, **cfg: Any) -> Dict[str, Any]:
        self.next_cfg = dict({"owners": ["org1"]}, **cfg)
        disp.request_reload()
        self.ticks(disp, 1)
        assert disp.last_reload is not None
        return disp.last_reload

    def snapshot_config(self) -> Dict[str, Any]:
        with open(os.path.join(self.root, "state", "dispatcher.json"), encoding="utf-8") as handle:
            return json.load(handle)["config"]

    def test_raising_max_jobs_signals_nothing_and_fills_as_older_shares_free(self) -> None:
        linux = ["self-hosted", "linux-a64"]
        jobs = [job_json(n, linux) for n in (1, 2, 3)]
        disp, push, _ = self.reloading(self.two_repos(jobs), max_jobs=1)
        self.caught_up(disp, push)
        self.assertEqual(len(disp.sched.children), 1)
        result = self.reload(disp, max_jobs=2)
        self.assertEqual((result["outcome"], result["changed"]), ("applied", ["max_jobs"]))
        self.assertEqual((disp.cfg.max_jobs, disp.sched.cfg.max_jobs), (2, 2))
        self.assertEqual(self.sent, [])
        # The running child holds the whole lease budget (it was started at 1 slot): a child at the
        # new half share would over-commit it, so none starts until the old one ends.
        self.assertEqual(len(disp.sched.children), 1)
        first = next(iter(disp.sched.children.values()))
        first.proc.code = 0
        self.ticks(disp, 2)
        self.assertEqual(len(disp.sched.children), 2)
        self.assertEqual({c.share_slots for c in disp.sched.children.values()}, {2})
        config = self.snapshot_config()
        self.assertEqual((config["reload_signal"], config["generation"]), ("HUP", 1))
        self.assertEqual(config["last_reload"]["outcome"], "applied")

    def test_only_the_next_tick_reads_the_config(self) -> None:
        disp, push, _ = self.reloading(self.two_repos([]))
        disp.tick()
        disp.request_reload()  # what the SIGHUP handler does: nothing else
        self.assertIsNone(disp.last_reload)
        self.ticks(disp, 1)
        self.assertEqual(disp.last_reload["outcome"], "unchanged")

    def test_an_invalid_config_is_rejected_and_the_running_one_kept(self) -> None:
        disp, push, _ = self.reloading(self.two_repos([]))
        disp.tick()

        def broken(path: str) -> od.Config:
            raise od.ConfigError("max_jobs must be an integer between 1 and 16")
        disp.load = broken
        running = disp.cfg
        disp.request_reload()
        self.ticks(disp, 1)
        self.assertEqual(disp.last_reload["outcome"], "rejected")
        self.assertIn("max_jobs", disp.last_reload["error"])
        self.assertIs(disp.cfg, running)
        self.assertFalse(hasattr(push, "reconfigured"))
        self.assertEqual(self.snapshot_config()["last_reload"]["outcome"], "rejected")

    def test_a_restart_only_key_rejects_the_whole_reload(self) -> None:
        disp, push, _ = self.reloading(self.two_repos([]))
        disp.tick()
        result = self.reload(disp, forwarder_port=40000, max_jobs=8)
        self.assertEqual(result["outcome"], "rejected")
        self.assertIn("forwarder_port", result["error"])
        self.assertEqual(disp.cfg.max_jobs, 4)  # nothing of it applied

    def test_a_personal_account_among_new_owners_rejects_the_reload(self) -> None:
        disp, push, _ = self.reloading(self.two_repos([]))
        disp.tick()

        def personal(owners: Any) -> Dict[str, str]:
            raise od.ConfigError("owners: someone is a personal account")
        disp.check_owners = personal
        result = self.reload(disp, owners=["org1", "someone"])
        self.assertEqual(result["outcome"], "rejected")
        self.assertEqual(disp.cfg.owners, ["org1"])

    def test_excluding_a_repository_stops_its_waiting_children_and_keeps_its_jobs(self) -> None:
        linux = ["self-hosted", "linux-a64"]
        disp, push, gh = self.reloading(self.two_repos([], [job_json(1, linux), job_json(2, linux)]))
        self.caught_up(disp, push)
        busy, waiting = sorted(disp.sched.children.values(), key=lambda child: child.name)
        self.write_state(busy, "job-running")
        result = self.reload(disp, exclude_repos=["org1/b"])
        self.assertEqual(result["changed"], ["exclude_repos"])
        self.assertEqual(self.sent, [(waiting.proc.pid, signal.SIGTERM)])  # the busy one keeps its job
        self.assertNotIn("org1/b", disp.directory.current.served)
        spawned = len(self.spawned)
        push.pending.events.append(event("org1/b"))
        self.ticks(disp, 3)
        self.assertEqual(len(self.spawned), spawned)  # no new child for it
        self.assertIn("org1/b", disp._unserved_with_children())  # still under the fork-head guard

    def test_adding_an_owner_lists_it_at_once_and_serves_its_repositories(self) -> None:
        routes = self.two_repos([])
        routes.update(scan_routes("org2/c", [run_json(3, "org2/c")],
                                  {3: [job_json(9, ["self-hosted", "linux-a64"])]}))
        routes["users/org2"] = {"type": "Organization"}
        routes["orgs/org2/repos?type=private"] = [repo_json("org2/c")]
        routes[fork_route("org2/c")] = FORK_OFF
        disp, push, gh = self.reloading(routes)
        self.caught_up(disp, push)
        result = self.reload(disp, owners=["org1", "org2"])
        self.assertEqual(result["changed"], ["owners"])
        self.assertEqual(self.checked, [["org2"]])
        self.assertEqual(push.reconfigured[1], {})
        self.assertIn("org2/c", disp.directory.current.served)
        self.assertTrue(any(path.startswith("orgs/org2/repos?type=private") for path in gh.calls))
        self.assertEqual([child.repo for child in disp.sched.children.values()], ["org2/c"])

    def test_removing_an_owner_keeps_its_forwarder_while_its_assigned_child_runs(self) -> None:
        routes = self.two_repos([], [job_json(1, ["self-hosted", "linux-a64"])])
        routes["users/org2"] = {"type": "Organization"}
        routes["orgs/org2/repos?type=private"] = []
        disp, push, gh = self.reloading(routes)
        self.caught_up(disp, push)
        (busy,) = disp.sched.children.values()
        self.write_state(busy, "job-running")
        self.reload(disp, owners=["org2"])
        self.assertEqual(self.sent, [])  # its job goes on
        self.assertIn("org-org1", push.retiring)  # its events still reach the fork-head guard
        calls = len(gh.calls)
        push.pending.events.append(event("org1/b", "in_progress"))
        self.ticks(disp, 1)
        self.assertIn(self.RUNS_B, gh.calls[calls:])  # guarded, not served
        self.assertNotIn("org1/b", disp.directory.current.served)
        busy.proc.code = 0
        self.ticks(disp, 2)
        self.assertEqual(push.retiring, {})  # stopped once its last child ended
        self.assertEqual([t.key for t in push.targets], ["org-org2"])

    def test_a_failed_apply_is_reported_and_the_read_time_kept(self) -> None:
        disp, push, _ = self.reloading(self.two_repos([]))
        disp.tick()
        read_at = disp.config_loaded_at
        self.now += 50
        push.reconfigure = mock.Mock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]
        result = self.reload(disp, max_jobs=5)
        self.assertEqual((result["outcome"], result["error"]), ("failed", "RuntimeError: boom"))
        self.assertEqual(disp.config_loaded_at, read_at)

    def test_a_reload_that_failed_after_the_swap_is_applied_again(self) -> None:
        disp, push, _ = self.reloading(self.two_repos([]))
        self.caught_up(disp, push)
        with mock.patch.object(disp, "_stop_unconfigured", side_effect=RuntimeError("boom")):
            first = self.reload(disp, max_jobs=5)
        self.assertEqual(first["outcome"], "failed")
        self.assertEqual(disp.cfg.max_jobs, 5)  # swapped before the failure...
        again = self.reload(disp, max_jobs=5)
        # ...so the same file is not "no change": it is applied again, whole
        self.assertEqual((again["outcome"], again["changed"]), ("applied", ["max_jobs"]))
        self.assertEqual(self.reload(disp, max_jobs=5)["outcome"], "unchanged")

    def test_reverting_the_file_after_a_failed_reload_restores_the_old_config(self) -> None:
        disp, push, _ = self.reloading(self.two_repos([]))
        self.caught_up(disp, push)
        before = disp.cfg.max_jobs
        with mock.patch.object(disp, "_stop_unconfigured", side_effect=RuntimeError("boom")):
            self.assertEqual(self.reload(disp, max_jobs=before + 3)["outcome"], "failed")
        reverted = self.reload(disp)  # the file is back to what was applied whole
        self.assertEqual((reverted["outcome"], reverted["changed"]), ("applied", ["max_jobs"]))
        self.assertEqual((disp.cfg.max_jobs, disp.sched.cfg.max_jobs), (before, before))

    def test_a_repository_moved_to_another_target_does_not_keep_the_old_forwarder(self) -> None:
        disp, push, _ = self.reloading(self.two_repos([], [job_json(1, ["self-hosted", "linux-a64"])]))
        self.caught_up(disp, push)
        (busy,) = disp.sched.children.values()
        self.write_state(busy, "job-running")
        self.next_cfg = {"repos": ["org1/b"]}  # the organization goes; its repository stays, by name
        disp.request_reload()
        self.ticks(disp, 1)
        self.assertEqual(disp.last_reload["outcome"], "applied")  # type: ignore[index]
        self.assertEqual(push.retiring, {})  # org1/b is covered by its own forwarder now
        self.assertEqual([t.key for t in push.targets], [t.key for t in op.targets_for(disp.cfg)])
        self.assertEqual(self.sent, [])  # its job goes on

    def test_a_successful_full_listing_clears_the_relist(self) -> None:
        disp, push, gh = self.reloading(self.two_repos([]))
        self.caught_up(disp, push)
        listed = self.listed(gh, 0)
        self.reload(disp, max_jobs=5)
        self.assertFalse(disp._relist_all)
        self.assertEqual(self.listed(gh, 0), listed + 1)
        self.ticks(disp, 5)
        self.assertEqual(self.listed(gh, 0), listed + 1)  # once, not on every tick

    def test_a_failed_listing_keeps_the_full_relist_pending(self) -> None:
        disp, push, gh = self.reloading(self.two_repos([]))
        self.caught_up(disp, push)
        disp.scan_cycle = mock.Mock(side_effect=od.GhError("no answer"))  # type: ignore[method-assign]
        self.reload(disp, max_jobs=5)
        self.assertTrue(disp._relist_all)


# ------------------------------------------------------------------- CLI


class ReloadCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        os.makedirs(os.path.join(self.root, "state"))
        self.pid = os.getpid()  # alive; never really signalled (kill is injected)
        self.kills: List[Tuple[int, int]] = []
        self.now = 0.0
        self.answer: Optional[Dict[str, Any]] = {"outcome": "applied", "changed": ["max_jobs"]}
        patches = [mock.patch.object(od, "load_config", lambda path: od.parse_config({"owners": ["org1"]})),
                   mock.patch.object(od, "same_process", lambda pid, started: started == "T0")]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def snapshot(self, config: Optional[Dict[str, Any]] = None, **extra: Any) -> None:
        snap: Dict[str, Any] = {"pid": self.pid, "pid_started": "T0", "running": True, "commit": "abc123"}
        if config is not None:
            snap["config"] = config
        snap.update(extra)
        with open(os.path.join(self.root, "state", "dispatcher.json"), "w", encoding="utf-8") as handle:
            json.dump(snap, handle)

    def lock(self, holder: int) -> None:
        with open(os.path.join(self.root, "state", od.RUN_LOCK_FILE), "w", encoding="utf-8") as handle:
            handle.write(f"{holder}\n")

    def ready(self) -> None:
        self.snapshot({"path": "/cfg/owners.toml", "reload_signal": "HUP", "generation": 2})
        self.lock(self.pid)

    def kill(self, pid: int, sig: int) -> None:
        self.kills.append((pid, sig))
        if self.answer is not None:
            self.snapshot({"path": "/cfg/owners.toml", "reload_signal": "HUP", "generation": 3,
                           "last_reload": dict(self.answer, generation=3, at=1.0)})

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def run_reload(self) -> Tuple[int, str]:
        args = argparse.Namespace(root=self.root, config="/cfg/owners.toml", timeout=5.0)
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            code = od.cmd_reload(args, sleep=self.sleep, clock=lambda: self.now, kill=self.kill)
        return code, out.getvalue()

    def test_applied(self) -> None:
        self.ready()
        code, out = self.run_reload()
        self.assertEqual((code, self.kills), (0, [(self.pid, signal.SIGHUP)]))
        self.assertIn("applied (max_jobs changed)", out)

    def test_a_half_applied_reload_exits_4(self) -> None:
        self.ready()
        self.answer = {"outcome": "failed", "error": "RuntimeError: boom"}
        code, out = self.run_reload()
        self.assertEqual(code, od.RELOAD_FAILED_EXIT)
        self.assertIn("FAILED", out)

    def test_an_unknown_start_time_is_never_signalled(self) -> None:
        self.snapshot({"reload_signal": "HUP", "generation": 0}, pid_started="")
        self.lock(self.pid)
        code, out = self.run_reload()
        self.assertEqual((code, self.kills), (1, []))
        self.assertIn("start time", out)

    def test_the_generation_is_read_just_before_the_signal(self) -> None:
        self.ready()
        real_load = od.load_config

        def load_then_another_reload_lands(path: str) -> od.Config:
            # another `reload` finishes while this one validates: generation 2 -> 3
            self.snapshot({"path": "/cfg/owners.toml", "reload_signal": "HUP", "generation": 3,
                           "last_reload": {"outcome": "rejected", "error": "theirs", "generation": 3}})
            return real_load(path)
        sent: List[int] = []

        def kill(pid: int, sig: int) -> None:
            sent.append(sig)
            self.snapshot({"path": "/cfg/owners.toml", "reload_signal": "HUP", "generation": 4,
                           "last_reload": {"outcome": "applied", "changed": ["max_jobs"], "generation": 4}})
        self.kill = kill  # type: ignore[method-assign]
        with mock.patch.object(od, "load_config", load_then_another_reload_lands):
            code, out = self.run_reload()
        self.assertEqual((code, sent), (0, [signal.SIGHUP]))
        self.assertIn("applied", out)

    def test_an_answer_from_a_reload_already_in_flight_is_not_taken(self) -> None:
        self.ready()
        self.now = 100.0
        answers = [  # the in-flight reload (started before the signal) lands first, then this one
            {"generation": 3, "last_reload": {"outcome": "rejected", "error": "theirs", "generation": 3, "at": 99.0}},
            {"generation": 4, "last_reload": {"outcome": "applied", "changed": ["max_jobs"], "generation": 4,
                                              "at": 100.5}},
        ]
        self.answer = None

        def sleep(seconds: float) -> None:
            self.now += seconds
            if answers:
                self.snapshot(dict({"path": "/cfg/owners.toml", "reload_signal": "HUP"}, **answers.pop(0)))
        self.sleep = sleep  # type: ignore[method-assign]
        code, out = self.run_reload()
        self.assertEqual(code, 0)
        self.assertIn("applied (max_jobs changed)", out)
        self.assertNotIn("theirs", out)

    def test_a_dispatcher_replaced_while_checking_is_not_signalled(self) -> None:
        self.ready()
        real_load = od.load_config

        def load_then_replaced(path: str) -> od.Config:
            self.snapshot({"path": "/cfg/owners.toml", "reload_signal": "HUP", "generation": 0}, pid=self.pid + 1)
            return real_load(path)
        with mock.patch.object(od, "load_config", load_then_replaced):
            code, out = self.run_reload()
        self.assertEqual((code, self.kills), (1, []))
        self.assertIn("changed", out)

    def test_rejected_by_the_dispatcher_exits_2(self) -> None:
        self.ready()
        self.answer = {"outcome": "rejected", "error": "forwarder_port cannot change while the dispatcher runs"}
        code, out = self.run_reload()
        self.assertEqual(code, 2)
        self.assertIn("REJECTED: forwarder_port", out)

    def test_no_answer_exits_3(self) -> None:
        self.ready()
        self.answer = None
        code, out = self.run_reload()
        self.assertEqual(code, od.RELOAD_UNSUPPORTED_EXIT)
        self.assertIn("no answer", out)

    def test_nothing_running_exits_1(self) -> None:
        code, out = self.run_reload()
        self.assertEqual((code, self.kills), (1, []))
        self.snapshot({"reload_signal": "HUP"}, running=False)
        self.assertEqual(self.run_reload()[0], 1)

    def test_an_older_dispatcher_is_never_signalled(self) -> None:
        self.snapshot(None)  # a snapshot without `config`: SIGHUP would kill that process
        self.lock(self.pid)
        code, out = self.run_reload()
        self.assertEqual((code, self.kills), (od.RELOAD_UNSUPPORTED_EXIT, []))
        self.assertIn("predates", out)

    def test_an_invalid_config_is_never_signalled(self) -> None:
        self.ready()
        with mock.patch.object(od, "load_config", side_effect=od.ConfigError("unknown key(s): max_job")):
            code, out = self.run_reload()
        self.assertEqual((code, self.kills), (2, []))
        self.assertIn("max_job", out)

    def test_a_pid_that_is_not_the_lock_holder_or_started_elsewhen_is_never_signalled(self) -> None:
        self.ready()
        self.lock(self.pid + 1)
        self.assertEqual((self.run_reload()[0], self.kills), (1, []))
        self.lock(self.pid)
        self.snapshot({"reload_signal": "HUP"}, pid_started="T9")
        self.assertEqual((self.run_reload()[0], self.kills), (1, []))

    def test_the_cli_routes_reload(self) -> None:
        with mock.patch.object(od, "cmd_reload", return_value=0) as called:
            self.assertEqual(od.main(["--root", self.root, "reload", "--timeout", "7"]), 0)
        self.assertEqual(called.call_args[0][0].timeout, 7.0)


if __name__ == "__main__":
    unittest.main()

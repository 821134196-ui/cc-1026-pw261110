"""Behavioural tests for the drill engine.

Run with:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import unittest

from sim import scenarios
from sim.engine import Engine


def run(name: str, mode: str) -> dict:
    return Engine(scenarios.builtin(name), mode).run()


def incident(report: dict, inc_id: str) -> dict:
    return next(i for i in report["incidents"] if i["id"] == inc_id)


def decision_at(report: dict, instance: str, cls: str, status: str | None = None) -> dict | None:
    """The decision that actually acted; deferred records are skipped unless
    explicitly requested."""
    for d in report["decisions"]:
        if d["instance"] == instance and d["cls"] == cls:
            if status is not None:
                if d["status"] == status:
                    return d
            elif d["status"] != "deferred":
                return d
    return None


class PauseTests(unittest.TestCase):
    def test_naive_ignores_pause(self) -> None:
        r = run("night-shift", "naive")
        # A-disk is detected inside the 120-360s pause; naive acts anyway.
        inc = incident(r, "A-disk")
        self.assertFalse(inc["deferred"])
        self.assertIsNotNone(inc["decided_at"])
        self.assertLess(inc["decided_at"], 360.0)

    def test_guard_defers_then_acts_after_pause(self) -> None:
        r = run("night-shift", "guard")
        inc = incident(r, "A-disk")
        self.assertTrue(inc["deferred"])
        d = decision_at(r, "payment-api-3", "disk_full")
        self.assertIsNotNone(d)
        self.assertGreaterEqual(d["t"], 360.0)
        # The pause itself cost the recovery window.
        self.assertGreater(inc["pause_delay_s"], 0.0)
        self.assertAlmostEqual(inc["pause_delay_s"], d["t"] - 315.0, places=1)


class PreserveTests(unittest.TestCase):
    def test_guard_keeps_evidence_across_restart(self) -> None:
        r = run("night-shift", "guard")
        inc = incident(r, "A-boot")
        self.assertEqual(inc["action"], "preserve>restart")
        self.assertEqual(inc["evidence"]["kept_rows"], 2000)
        self.assertEqual(inc["evidence"]["lost_rows"], 0)
        self.assertGreaterEqual(len(r["copies"]), 1)
        self.assertTrue(all(c["durable"] for c in r["copies"]
                            if c["instance"] == "payment-api-1"))

    def test_naive_wipes_evidence_on_restart(self) -> None:
        r = run("night-shift", "naive")
        inc = incident(r, "A-boot")
        self.assertEqual(inc["evidence"]["kept_rows"], 0)
        self.assertGreater(inc["evidence"]["lost_rows"], 0)

    def test_failed_preserve_blocks_restart(self) -> None:
        r = run("night-shift", "guard")
        inc = incident(r, "A-disk")
        self.assertEqual(inc["action"], "preserve>escalate")
        self.assertFalse(any(a["action"] == "restart"
                             and a["instance"] == "payment-api-3"
                             for a in r["attempts"]))
        failed = [a for a in r["attempts"]
                  if a["action"] == "preserve" and a["instance"] == "payment-api-3"]
        self.assertTrue(failed and not failed[0]["ok"])
        # The original logs were never rebooted away.
        self.assertEqual(inc["evidence"]["kept_rows"], 700)

    def test_local_copy_is_not_accepted_before_a_wiping_restart(self) -> None:
        r = run("night-shift", "guard")
        inc = incident(r, "A-gw")
        # api-gw-1 has only same-volume space; the copy would not survive the
        # reboot, so the guard must not restart and must not claim it kept it.
        self.assertEqual(inc["status"], "escalated")
        self.assertFalse(any(a["action"] == "restart"
                             and a["instance"] == "api-gw-1"
                             for a in r["attempts"]))
        cop = [c for c in r["copies"] if c["instance"] == "api-gw-1"]
        self.assertTrue(cop)
        self.assertFalse(cop[0]["durable"])

    def test_local_copy_is_lost_on_reboot(self) -> None:
        r = run("spread", "guard")
        inc = incident(r, "B-a2")
        local = [c for c in r["copies"] if c["instance"] == "search-a2"]
        self.assertTrue(local)
        self.assertFalse(local[0]["durable"])
        # search-a2 was rebooted, so the same-volume copy must be gone, but
        # the fault class does not wipe local files, so rows still readable.
        self.assertEqual(inc["evidence"]["kept_rows"], 1000)


class ContainmentTests(unittest.TestCase):
    def test_guard_contains_only_within_fault_domain(self) -> None:
        r = run("night-shift", "guard")
        attempts = [a for a in r["attempts"] if a["action"] == "contain"]
        self.assertTrue(attempts)
        for a in attempts:
            self.assertEqual(a["fault_domain"], a["incident_domain"])
        self.assertEqual(r["totals"]["out_of_domain_actions"], 0)

    def test_guard_never_reboots_maintenance_job(self) -> None:
        r = run("night-shift", "guard")
        self.assertFalse(any(a["action"] == "restart"
                             and a["instance"] == "ledger-archive-1"
                             for a in r["attempts"]))
        self.assertTrue(r["instances"]["ledger-archive-1"]["maintenance"])

    def test_naive_reboots_maintenance_job_collaterally(self) -> None:
        r = run("night-shift", "naive")
        cross = [a for a in r["attempts"]
                 if a["action"] == "restart" and a["collateral"]]
        self.assertTrue(any(a["instance"] == "ledger-archive-1" for a in cross))
        self.assertGreater(r["totals"]["collateral_rows_lost"], 0)
        self.assertGreater(r["totals"]["out_of_domain_actions"], 0)


class RecurrenceTests(unittest.TestCase):
    def test_guard_stops_restarting_on_recurrence(self) -> None:
        r = run("spread", "guard")
        inc = incident(r, "B-b1")
        self.assertEqual(inc["status"], "escalated")
        self.assertEqual(inc["recurrence_of"], "B-a1")
        self.assertFalse(any(a["action"] == "restart"
                             and a["instance"] == "search-b1"
                             for a in r["attempts"]))

    def test_recurrence_escalation_costs_recovery_time(self) -> None:
        guard = run("spread", "guard")
        naive = run("spread", "naive")
        g = incident(guard, "B-b1")
        n = incident(naive, "B-b1")
        self.assertIsNotNone(g["recovery_s"])
        self.assertIsNotNone(n["recovery_s"])
        self.assertGreater(g["recovery_s"], n["recovery_s"],
                           "escalating instead of rebooting should cost time")
        self.assertGreater(g["evidence"]["kept_rows"], n["evidence"]["kept_rows"])


class ImmediateRestartTests(unittest.TestCase):
    def test_guard_restarts_when_nothing_is_lost(self) -> None:
        r = run("night-shift", "guard")
        inc = incident(r, "A-cache")
        self.assertEqual(inc["action"], "restart")
        self.assertEqual(inc["status"], "executed")
        self.assertFalse(any(c["instance"] == "cache-1" for c in r["copies"]))

    def test_guard_registers_informational_fault_without_action(self) -> None:
        r = run("night-shift", "guard")
        inc = incident(r, "A-cert")
        self.assertEqual(inc["action"], "escalate")
        self.assertFalse(any(a["instance"] == "payment-api-1"
                             and a["action"] in ("restart", "contain")
                             and a["t"] >= 900 for a in r["attempts"]))


class InvariantTests(unittest.TestCase):
    def test_totals_are_consistent(self) -> None:
        for name in scenarios.available():
            for mode in ("guard", "naive"):
                with self.subTest(scenario=name, mode=mode):
                    r = run(name, mode)
                    t = r["totals"]
                    self.assertEqual(
                        t["evidence_rows_kept"] + t["evidence_rows_lost"],
                        t["evidence_rows_initial"])

    def test_guard_never_touches_outside_domain(self) -> None:
        for name in scenarios.available():
            with self.subTest(scenario=name):
                r = run(name, "guard")
                self.assertEqual(r["totals"]["out_of_domain_actions"], 0)

    def test_deterministic(self) -> None:
        for name in scenarios.available():
            for mode in ("guard", "naive"):
                with self.subTest(scenario=name, mode=mode):
                    self.assertEqual(run(name, mode), run(name, mode))

    def test_pause_delay_never_negative(self) -> None:
        for name in scenarios.available():
            for mode in ("guard", "naive"):
                r = run(name, mode)
                for inc in r["incidents"]:
                    self.assertGreaterEqual(inc["pause_delay_s"], 0.0)


class ScenarioValidationTests(unittest.TestCase):
    def test_unknown_playbook_rejected(self) -> None:
        sc = scenarios.builtin("night-shift")
        sc["rules"]["boot_fail"]["playbook"] = "yolo"
        with self.assertRaises(ValueError):
            scenarios.validate(sc)

    def test_unknown_instance_rejected(self) -> None:
        sc = scenarios.builtin("night-shift")
        sc["incidents"][0]["instance"] = "ghost"
        with self.assertRaises(ValueError):
            scenarios.validate(sc)

    def test_detector_threshold_is_enforced(self) -> None:
        # A hand-edited pre_signal that does not cross the threshold must not
        # fire, otherwise the scenario files would be decorative.
        sc = scenarios.builtin("night-shift")
        inc = next(i for i in sc["incidents"] if i["id"] == "A-disk")
        inc["pre_signal"]["disk_used_pct"] = 90.0
        r = Engine(sc, "guard").run()
        out = incident(r, "A-disk")
        self.assertEqual(out["action"], "none")
        self.assertIsNone(out["detected_at"])
        self.assertTrue(any(e["kind"] == "detect_miss" for e in r["events"]))

    def test_copy_ttl_expiry_is_reported(self) -> None:
        sc = scenarios.builtin("night-shift")
        sc["policy"]["preserve_ttl_s"] = 10.0
        r = Engine(sc, "guard").run()
        self.assertGreater(r["totals"]["expired_copies"], 0)
        # Expired copies no longer count as retrievable evidence.
        self.assertGreater(r["totals"]["evidence_rows_lost"], 0)


if __name__ == "__main__":
    unittest.main()

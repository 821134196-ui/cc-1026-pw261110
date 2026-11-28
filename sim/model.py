"""Data types for the local incident-remediation drill.

A drill is a fleet of instances grouped into fault domains, a set of fault
classes (each with a metric detector and a physical behaviour), a timeline of
incidents, and a policy that decides what to do.  All decision logic lives in
``sim.policies`` and all execution in ``sim.engine``; this module only holds
the shapes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class FaultClass:
    """What an operator knows about a class of fault before acting.

    ``restart_clears`` / ``restart_wipes`` describe the physical world, not the
    policy: the guard is never allowed to read them to justify a decision.
    """

    name: str
    label: str
    metric: str                 # metric read by the detector
    op: str                     # ">=" or "<="
    threshold: float
    base_value: int = 5         # severity at detection, 0..10
    family: str = ""            # classes in one family count as "the same error"
    restart_clears: bool = False
    restart_wipes: bool = True
    preserve_ok: bool = True
    impacts: bool = True        # does the fault take service availability down?
    fault_state: str = "degraded"   # state the instance enters while faulty
    note: str = ""


@dataclass
class Instance:
    name: str
    dc: str
    service: str
    kind: str = "workload"      # workload | ingest | edge | cache | jobs
    criticality: int = 1        # 1..6, multiplies availability impact

    vol_gb: float = 40.0
    disk_used_pct: float = 40.0
    separate_fs: bool = False   # dedicated evidence volume?
    evidence_share: bool = False  # fleet cold-store mount available?

    metrics: dict[str, float] = field(default_factory=dict)
    files: dict[str, int] = field(default_factory=dict)
    initial_rows: int = 0

    maintenance: bool = False
    maintenance_job: str = ""

    # Runtime state.
    state: str = "healthy"      # healthy | degraded | down | frozen | contained
    serving: bool = True
    frozen: bool = False
    contained: bool = False
    impacting: bool = False     # is this fault currently charging availability?
    restart_attempts: int = 0

    # Timing, seconds of the shift.
    downtime_s: float = 0.0     # not serving at all
    degraded_s: float = 0.0     # serving, degraded
    impact_s: float = 0.0       # downtime * crit + degraded * crit / 2
    recovered_at: float | None = None

    def rows(self) -> int:
        return sum(self.files.values())

    def free_gb(self) -> float:
        return max(0.0, (100.0 - min(100.0, self.disk_used_pct)) / 100.0 * self.vol_gb)

    @property
    def fault_domain(self) -> str:
        """One service inside one datacenter; actions must stay inside it."""
        return f"{self.dc}/{self.service}"

    def can_preserve_offsite(self) -> bool:
        return self.separate_fs or self.evidence_share


@dataclass
class Step:
    """One concrete operation the engine will execute."""

    action: str            # restart | preserve | contain | escalate | note
    target: str = ""       # instance name
    why: str = ""
    duration_s: float = 0.0


@dataclass
class Decision:
    t: float
    instance: str
    fault_domain: str
    cls: str
    value: int
    steps: list[Step] = field(default_factory=list)
    status: str = "executed"    # executed | deferred | escalated | ignored
    pause_delay_s: float = 0.0
    recurrence_of: str = ""
    note: str = ""

    @property
    def action(self) -> str:
        return ">".join(s.action for s in self.steps) or "none"


@dataclass
class Attempt:
    t: float
    action: str
    instance: str
    fault_domain: str
    incident: str
    incident_domain: str
    ok: bool
    detail: str
    duration_s: float = 0.0
    collateral: bool = False   # outside the incident's fault domain
    rows_lost: int = 0
    rows_kept: int = 0


@dataclass
class PreservedCopy:
    instance: str
    fault_domain: str
    incident: str
    t: float
    files: dict[str, int]
    target: str          # "cold" | "local"
    durable: bool        # survives a reboot of the source
    complete: bool
    expires_at: float
    expired: bool = False

    def rows(self) -> int:
        return sum(self.files.values()) if self.complete else 0


@dataclass
class Event:
    t: float
    kind: str
    text: str
    instance: str = ""
    fault_domain: str = ""
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Policy:
    name: str
    mode: str               # "naive" | "guard"
    respects_pause: bool
    preserve_margin_gb: float = 0.3
    preserve_ttl_s: float = 1800.0
    preserve_takes_s: float = 20.0
    restart_takes_s: float = 45.0
    contain_takes_s: float = 5.0
    rejoin_takes_s: float = 120.0
    max_auto_restarts: int = 3
    manual_takes_s: float = 420.0

    @classmethod
    def from_scenario(cls, scenario: dict[str, Any], mode: str) -> "Policy":
        p = scenario.get("policy", {})
        return cls(
            name=p.get("name", mode),
            mode=mode,
            respects_pause=(mode == "guard"),
            preserve_margin_gb=float(p.get("preserve_margin_gb", 0.3)),
            preserve_ttl_s=float(p.get("preserve_ttl_s", 1800.0)),
            preserve_takes_s=float(p.get("preserve_takes_s", 20.0)),
            restart_takes_s=float(p.get("restart_takes_s", 45.0)),
            contain_takes_s=float(p.get("contain_takes_s", 5.0)),
            rejoin_takes_s=float(p.get("rejoin_takes_s", 120.0)),
            max_auto_restarts=int(p.get("max_auto_restarts", 3)),
            manual_takes_s=float(p.get("manual_takes_s", 420.0)),
        )


def build_instance(spec: dict[str, Any]) -> Instance:
    files = {str(k): int(v) for k, v in spec.get("files", {}).items()}
    maintenance = bool(spec.get("maintenance", False))
    inst = Instance(
        name=spec["name"],
        dc=spec["dc"],
        service=spec["service"],
        kind=spec.get("kind", "workload"),
        criticality=int(spec.get("criticality", 1)),
        vol_gb=float(spec.get("vol_gb", 40.0)),
        disk_used_pct=float(spec.get("disk_used_pct", 40.0)),
        separate_fs=bool(spec.get("separate_fs", False)),
        evidence_share=bool(spec.get("evidence_share", False)),
        metrics={k: float(v) for k, v in spec.get("metrics", {}).items()},
        files=files,
        initial_rows=sum(files.values()),
        maintenance=maintenance,
        maintenance_job=str(spec.get("maintenance_job", "")),
        state="frozen" if maintenance else "healthy",
        serving=not maintenance,
        frozen=maintenance,
    )
    return inst

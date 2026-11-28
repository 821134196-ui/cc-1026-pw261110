"""Deterministic playbook engine for the incident-remediation drill.

One run = one simulated on-call shift.  The engine moves a virtual clock
through fault starts, detections, pause boundaries and manual hand-offs,
applies a policy, and records what each decision actually preserved and what
it cost in recovery time.

Policies
--------
``naive``  The common auto-remediator: reboot the whole service as soon as a
           detector fires, ignore operator pauses, never preserve.

``guard``  The flow under rehearsal: follow the per-class *playbook* from the
           scenario (register / contain / preserve-then-restart /
           preserve-then-escalate), pause on request, validate that a copy
           really landed, fence only peers inside the incident's own fault
           domain, and stop restarting when a fault has already shown up on
           another instance of the same service.

The guard only reads observable state and the scenario's runbook rules.  The
physical flags ``restart_clears`` / ``restart_wipes`` are used by the
simulator to compute post-conditions; the guard's choices come from the
playbook, the way an on-call engineer uses a runbook.
"""

from __future__ import annotations

import heapq
from dataclasses import asdict, dataclass, field
from typing import Any

from .model import (
    Attempt,
    Decision,
    Event,
    FaultClass,
    Instance,
    Policy,
    PreservedCopy,
    Step,
    build_instance,
)


@dataclass
class Incident:
    id: str
    at: float
    cls_name: str
    instance_name: str
    value: int
    detect_after: float
    pre_signal: dict[str, float]
    rows_at_start: int = 0
    started: bool = False
    detected: bool = False
    detected_at: float | None = None
    decided_at: float | None = None
    decided: bool = False
    deferred: bool = False
    mitigated_at: float | None = None
    outcome: str = ""
    fenced: list[str] = field(default_factory=list)


class Engine:
    def __init__(self, scenario: dict[str, Any], mode: str) -> None:
        if mode not in ("naive", "guard"):
            raise ValueError("mode must be 'naive' or 'guard'")
        self.scenario = scenario
        self.policy = Policy.from_scenario(scenario, mode)
        self.classes: dict[str, FaultClass] = {
            name: FaultClass(name=name, **spec)
            for name, spec in scenario["classes"].items()
        }
        self.instances: dict[str, Instance] = {
            spec["name"]: build_instance(spec) for spec in scenario["instances"]
        }
        self.rules: dict[str, dict[str, Any]] = scenario.get("rules", {})
        self.duration = float(scenario.get("duration_s", 1800))
        self.pauses = [
            (float(p["start"]), float(p["end"]), p.get("by", "on-call"))
            for p in scenario.get("pauses", [])
        ]

        self.now = 0.0
        self.paused = False
        self._queue: list[tuple[float, int, int, str, Any]] = []
        self._seq = 0
        self.incidents: dict[str, Incident] = {}
        self.decisions: list[Decision] = []
        self.attempts: list[Attempt] = []
        self.copies: list[PreservedCopy] = []
        self.events: list[Event] = []

        for spec in scenario["incidents"]:
            self.incidents[spec["id"]] = Incident(
                id=spec["id"],
                at=float(spec["at"]),
                cls_name=spec["cls"],
                instance_name=spec["instance"],
                value=int(spec.get("value") or 0),
                detect_after=float(spec.get("detect_after", 10.0)),
                pre_signal={k: float(v) for k, v in spec.get("pre_signal", {}).items()},
            )

    # ------------------------------------------------------------------ run
    def run(self) -> dict[str, Any]:
        for inc in self.incidents.values():
            self._schedule(inc.at, 2, "fault", inc.id)
            self._schedule(inc.at + inc.detect_after, 4, "detect", inc.id)
        for start, end, by in self.pauses:
            self._schedule(start, 1, "pause_start", by)
            self._schedule(end, 0, "pause_end", by)

        while self._queue:
            t, _, _, kind, payload = heapq.heappop(self._queue)
            if t > self.duration:
                break
            self._advance_to(t)
            getattr(self, f"_on_{kind}")(payload)
        self._advance_to(self.duration)
        return self._report()

    def _schedule(self, t: float, prio: int, kind: str, payload: Any) -> None:
        self._seq += 1
        heapq.heappush(self._queue, (t, prio, self._seq, kind, payload))

    def _advance_to(self, t: float) -> None:
        t = min(max(t, self.now), self.duration)
        dt = t - self.now
        if dt <= 0:
            self.now = t
            return
        for inst in self.instances.values():
            if not inst.impacting:
                continue
            unavailable = (not inst.serving) or inst.state in ("down", "frozen", "contained")
            if unavailable:
                inst.downtime_s += dt
                inst.impact_s += dt * inst.criticality
            else:
                inst.degraded_s += dt
                inst.impact_s += dt * inst.criticality * 0.5
        self.now = t

    # ------------------------------------------------------------------ events
    def _on_pause_start(self, by: str) -> None:
        self.paused = True
        self._log("pause", f"值班 {by} 请求暂停自动操作", data={"by": by})

    def _on_pause_end(self, by: str) -> None:
        self.paused = False
        self._log("pause", f"暂停结束（{by}），恢复自动操作")
        for inc in self.incidents.values():
            if inc.detected and not inc.decided:
                self._decide(inc)

    def _on_fault(self, inc_id: str) -> None:
        inc = self.incidents[inc_id]
        cls = self.classes[inc.cls_name]
        inst = self.instances[inc.instance_name]
        inc.started = True
        inc.rows_at_start = inst.rows()
        if not inc.value:
            inc.value = min(10, cls.base_value + (inst.criticality - 1) // 2)
        self._apply(inst, inc.pre_signal)
        if cls.impacts and not inst.maintenance:
            inst.impacting = True
            inst.state = cls.fault_state
            if cls.fault_state == "down":
                inst.serving = False
        self._log(
            "fault",
            f"{inst.name}：{cls.label}（判据 {inc.value}/10，"
            f"{'影响服务' if cls.impacts else '暂无服务影响'}）",
            instance=inst.name, fault_domain=inst.fault_domain,
            data={"incident": inc.id, "cls": cls.name, "value": inc.value},
        )

    def _on_detect(self, inc_id: str) -> None:
        inc = self.incidents[inc_id]
        inst = self.instances[inc.instance_name]
        cls = self.classes[inc.cls_name]
        if not inc.started or inc.decided:
            return
        observed = inst.metrics.get(cls.metric)
        if observed is None or not self._fires(cls, observed):
            # The metric did not actually cross the detector's threshold, so
            # nothing fires.  (Scenario effects that set the metric always
            # cross it; this guards hand-edited scenarios.)
            self._log("detect_miss",
                      f"{inst.name} 的 {cls.metric}={observed} 未达到 "
                      f"{cls.label} 的判据（{cls.op} {cls.threshold}），不触发",
                      instance=inst.name, fault_domain=inst.fault_domain,
                      cls=cls.name)
            return
        inc.detected = True
        inc.detected_at = self.now
        self._log(
            "detect",
            f"检测到 {inst.name} {cls.label}（{cls.metric}={observed}"
            f" {cls.op} {cls.threshold}），判据 {inc.value}/10",
            instance=inst.name, fault_domain=inst.fault_domain, cls=cls.name,
        )
        if self.policy.respects_pause and self.paused:
            inc.deferred = True
            self.decisions.append(Decision(
                t=self.now, instance=inst.name,
                fault_domain=inst.fault_domain, cls=cls.name,
                value=inc.value,
                steps=[Step("defer", inst.name, "值班暂停自动操作")],
                status="deferred", note="暂停期间只记录，不执行",
            ))
            self._log("defer", f"{inst.name}：暂停中，暂不处置，等待值守决定",
                      instance=inst.name, fault_domain=inst.fault_domain,
                      cls=cls.name)
            return
        self._decide(inc)

    def _on_manual_done(self, inc_id: str) -> None:
        inc = self.incidents[inc_id]
        inst = self.instances[inc.instance_name]
        cls = self.classes[inc.cls_name]
        if not cls.impacts:
            inc.outcome = "registered"
            self._log("manual", f"人工已登记 {inst.name}：{cls.label}，未影响服务",
                      instance=inst.name, fault_domain=inst.fault_domain, cls=cls.name)
            return
        inst.impacting = False
        inst.state = "healthy"
        inst.serving = True
        inst.contained = False
        inst.frozen = False
        inst.maintenance = False
        inst.recovered_at = self.now
        if cls.name == "disk_full":
            inst.disk_used_pct = 65.0
            inst.metrics["disk_used_pct"] = 65.0
        inc.mitigated_at = self.now
        inc.outcome = "manual_fixed"
        self._log("manual", f"人工处置完成：{inst.name} 恢复，根因已处理（现场保留）",
                  instance=inst.name, fault_domain=inst.fault_domain, cls=cls.name)

    def _on_drain(self, inc_id: str) -> None:
        """A fenced instance is drained: traffic fails over to the same
        service in another datacenter.  It stays fenced until humans fix the
        underlying fault, but it no longer charges availability after this."""
        inc = self.incidents[inc_id]
        inst = self.instances[inc.instance_name]
        if not inst.contained:
            return
        for name in inc.fenced:
            member = self.instances[name]
            member.state = "drained"
            member.impacting = False
        if inc.mitigated_at is None:
            inc.mitigated_at = self.now
        self._log("drain", f"{', '.join(inc.fenced)}：流量已切到同服务其他机房，"
                           f"实例保持隔离", instance=inst.name,
                  fault_domain=inst.fault_domain,
                  cls=self.classes[inc.cls_name].name)

    # ------------------------------------------------------------------ decide
    def _decide(self, inc: Incident) -> None:
        if inc.decided:
            return
        inc.decided = True
        inc.decided_at = self.now
        if self.policy.mode == "naive":
            self._naive(inc)
        else:
            self._guard(inc)

    @staticmethod
    def _fires(cls: FaultClass, observed: float) -> bool:
        if cls.op == ">=":
            return observed >= cls.threshold
        if cls.op == "<=":
            return observed <= cls.threshold
        raise ValueError(f"bad detector op {cls.op!r} for {cls.name}")

    def _recurrence(self, inc: Incident) -> str:
        """An earlier incident of the same class *family* on another instance
        of this service.  Used by the guard as a systemic-fault signal."""
        inst = self.instances[inc.instance_name]
        family = self.classes[inc.cls_name].family or inc.cls_name
        for other in self.incidents.values():
            if other.id == inc.id or not other.started or other.at >= inc.at:
                continue
            oi = self.instances[other.instance_name]
            ofamily = self.classes[other.cls_name].family or other.cls_name
            same_class = self.classes[other.cls_name].name == \
                self.classes[inc.cls_name].name
            same_family = family and ofamily == family
            if (same_class or same_family) and oi.service == inst.service \
                    and oi.name != inst.name:
                return other.id
        return ""

    # ------------------------------------------------------------------ naive
    def _service_members(self, service: str) -> list[Instance]:
        return [i for i in self.instances.values() if i.service == service]

    def _naive(self, inc: Incident) -> None:
        inst = self.instances[inc.instance_name]
        cls = self.classes[inc.cls_name]
        if not cls.impacts:
            self._record(inc, [Step("escalate", inst.name, "登记人工处理")],
                         status="escalated", note="无服务影响，只登记")
            inc.outcome = "registered"
            self._schedule(self.now + self.policy.manual_takes_s, 5,
                           "manual_done", inc.id)
            return
        steps = [Step("restart", inst.name, "规则触发，立即重启整个服务",
                      self.policy.restart_takes_s)]
        self._record(inc, steps, status="executed",
                     note="重启整个服务族，不保全现场")
        for member in self._service_members(inst.service):
            self._restart(inc, member, collateral=(member.name != inst.name))
        if not cls.restart_clears:
            # The reboot did not clear the cause; a human still has to fix it.
            self._schedule(self.now + self.policy.manual_takes_s, 5,
                           "manual_done", inc.id)

    # ------------------------------------------------------------------ guard
    def _playbook(self, cls: FaultClass) -> str:
        return self.rules.get(cls.name, {}).get("playbook", "register")

    def _guard(self, inc: Incident) -> None:
        inst = self.instances[inc.instance_name]
        cls = self.classes[inc.cls_name]
        playbook = self._playbook(cls)
        steps: list[Step] = []

        # 0) Informational only: register, touch nothing.
        if playbook == "register":
            self._record(inc, [Step("escalate", inst.name, "登记人工处理，不重启")],
                         status="escalated", note="无服务影响，不占用恢复窗口")
            inc.outcome = "registered"
            self._schedule(self.now + self.policy.manual_takes_s, 5,
                           "manual_done", inc.id)
            return

        # 1) Restart is both effective and non-destructive: do it now.
        if playbook == "restart_now":
            if inst.restart_attempts >= self.policy.max_auto_restarts:
                self._record(inc, [Step("escalate", inst.name,
                                        f"自动重启已达 {inst.restart_attempts} 次上限")],
                             status="escalated", note="重启预算耗尽，交人工")
                inc.outcome = "escalated_budget"
                self._schedule(self.now + self.policy.manual_takes_s, 5,
                               "manual_done", inc.id)
                return
            steps.append(Step("restart", inst.name,
                              "重启可自愈且不销毁现场，无需保全",
                              self.policy.restart_takes_s))
            self._record(inc, steps, status="executed",
                         note="该类故障重启无损失，优先恢复可用性")
            self._restart(inc, inst, collateral=False)
            return

        # 1) Containment is the mitigation (network partition): fence the
        #    incident instance and degraded peers in its OWN fault domain.
        if playbook == "contain_then_escalate":
            peers = self._contain(inc)
            steps.append(Step("contain", inst.name, "隔离故障实例，阻止跨域扩散",
                              self.policy.contain_takes_s))
            if peers:
                steps.append(Step("contain", ",".join(peers),
                                  "同故障域内降级实例一并隔离",
                                  self.policy.contain_takes_s))
            steps.append(Step("escalate", inst.name, "分区分流后交人工收尾"))
            self._record(inc, steps, status="executed",
                         note="故障域内隔离，不重启，现场保留")
            inc.outcome = "contained"
            return

        # 2) Same class already seen on another instance of this service:
        #    treat as systemic, preserve, hand to humans, do not keep rebooting.
        rec = self._recurrence(inc) if self.rules.get(cls.name, {}).get(
            "escalate_on_recurrence", True) else ""
        if rec:
            if cls.preserve_ok:
                copy = self._preserve(inc)
                steps.append(Step("preserve", inst.name,
                                  "复发前固定现场" + ("" if copy else "（失败）"),
                                  self.policy.preserve_takes_s))
            steps.append(Step("escalate", inst.name,
                              "疑似镜像/配置级问题，停止单机重启，交人工"))
            self._record(inc, steps, status="escalated",
                         note=f"同类故障已在 {rec} 出现过（同服务、另一实例）",
                         recurrence_of=rec)
            inc.outcome = "escalated_recurrence"
            self._schedule(self.now + self.policy.manual_takes_s, 5,
                           "manual_done", inc.id)
            return

        # 3) Preserve first when the runbook says a reboot destroys the scene.
        copy: PreservedCopy | None = None
        rule = self.rules.get(cls.name, {})
        if playbook in ("preserve_then_restart", "preserve_then_escalate"):
            if cls.preserve_ok:
                copy = self._preserve(inc)
                steps.append(Step("preserve", inst.name,
                                  "先固定现场" + ("" if copy else "（失败）"),
                                  self.policy.preserve_takes_s))
            if copy is None and rule.get("require_copy_before_restart", True):
                steps.append(Step("escalate", inst.name, "保全失败，放弃自动重启"))
                self._record(inc, steps, status="escalated",
                             note="没有可验证的副本，重启会销毁唯一现场")
                inc.outcome = "escalated_no_copy"
                self._schedule(self.now + self.policy.manual_takes_s, 5,
                               "manual_done", inc.id)
                return
            if copy is not None and not copy.durable \
                    and rule.get("copy_must_survive_restart", False):
                steps.append(Step("escalate", inst.name,
                                  "副本只落在同盘，扛不住重启，不能算已保全"))
                self._record(inc, steps, status="escalated",
                             note="同盘副本会随重启一起消失，视为未保全")
                inc.outcome = "escalated_local_copy"
                self._schedule(self.now + self.policy.manual_takes_s, 5,
                               "manual_done", inc.id)
                return

        if playbook == "preserve_then_restart" and cls.restart_clears:
            steps.append(Step("restart", inst.name, "重启可清除根因",
                              self.policy.restart_takes_s))
            self._record(inc, steps, status="executed")
            self._restart(inc, inst, collateral=False)
            return

        # 4) Restart will not help: keep what we can and escalate.
        steps.append(Step("escalate", inst.name,
                          "重启不清除根因且会销毁现场，交人工"))
        self._record(inc, steps, status="escalated", note="不执行无效重启")
        inc.outcome = "escalated_manual"
        self._schedule(self.now + self.policy.manual_takes_s, 5,
                       "manual_done", inc.id)

    # ------------------------------------------------------------------ actions
    def _restart(self, inc: Incident, inst: Instance, collateral: bool) -> None:
        cls = self.classes[inc.cls_name]
        target = self.instances[inc.instance_name]
        was_serving = inst.serving
        before = inst.rows()

        if inst.maintenance:
            inst.maintenance = False
            inst.frozen = False
            inst.state = "healthy"
            inst.serving = True
            inst.impacting = False
            inst.files = {}
            inst.restart_attempts += 1
            self.attempts.append(Attempt(
                t=self.now, action="restart", instance=inst.name,
                fault_domain=inst.fault_domain, incident=inc.id,
                incident_domain=target.fault_domain, ok=True,
                detail="maintenance job aborted by reboot", collateral=True,
                duration_s=self.policy.restart_takes_s, rows_lost=before))
            self._log("collateral",
                      f"{inst.name} 正在维护（{inst.maintenance_job}），被按服务族重启，"
                      f"作业中断，未落盘数据丢失 {before} 行",
                      instance=inst.name, fault_domain=inst.fault_domain)
            return

        if cls.restart_wipes:
            inst.files = {}
            # A same-volume copy dies with the volume; only copies on an
            # independent store survive a reboot.
            dead = [c for c in self.copies
                    if c.instance == inst.name and not c.durable and not c.expired]
            for c in dead:
                c.complete = False
            if dead:
                self._log("preserve_fail",
                          f"{inst.name}：重启连带毁掉 {len(dead)} 份同盘副本",
                          instance=inst.name, fault_domain=inst.fault_domain,
                          cls=cls.name)
        inst.restart_attempts += 1

        if cls.restart_clears:
            inst.state = "healthy"
            inst.serving = True
            inst.impacting = False
            inst.recovered_at = self.now + self.policy.restart_takes_s
            inc.mitigated_at = inst.recovered_at
            if not collateral:
                inc.outcome = "restarted_fixed"
        else:
            inst.state = cls.fault_state
            inst.serving = cls.fault_state != "down"
            inst.impacting = True
            inc.outcome = "restarted_not_fixed"

        if was_serving:
            inst.downtime_s += self.policy.restart_takes_s
            inst.impact_s += self.policy.restart_takes_s * inst.criticality

        self.attempts.append(Attempt(
            t=self.now, action="restart", instance=inst.name,
            fault_domain=inst.fault_domain, incident=inc.id,
            incident_domain=target.fault_domain, ok=True,
            detail="rebooted" + (" (local evidence wiped)" if cls.restart_wipes else ""),
            duration_s=self.policy.restart_takes_s, collateral=collateral,
            rows_lost=before if cls.restart_wipes else 0,
            rows_kept=0 if cls.restart_wipes else before))
        self._log("restart",
                  f"{inst.name}：重启{'完成并恢复' if cls.restart_clears else '完成但根因未除'}"
                  + (f"，本地 {before} 行证据被清空" if cls.restart_wipes else ""),
                  instance=inst.name, fault_domain=inst.fault_domain,
                  cls=cls.name,
                  data={"collateral": collateral,
                        "rows_lost": before if cls.restart_wipes else 0})

    def _preserve(self, inc: Incident) -> PreservedCopy | None:
        inst = self.instances[inc.instance_name]
        rows = inst.rows()
        if rows == 0:
            self._log("preserve_fail", f"{inst.name}：已无本地证据可保全",
                      instance=inst.name, fault_domain=inst.fault_domain,
                      cls=self.classes[inc.cls_name].name)
            return None
        size_gb = rows / 1000.0
        margin = self.policy.preserve_margin_gb
        if inst.can_preserve_offsite():
            target, complete, durable = "cold", True, True
            detail = "copy on independent evidence store"
        elif inst.free_gb() >= size_gb + margin:
            target, complete, durable = "local", True, False
            detail = "copy on same volume (not reboot-safe)"
        else:
            # Same volume, no room: the copy itself fills the disk.
            free_before = inst.free_gb()
            inst.disk_used_pct = 100.0
            inst.metrics["disk_used_pct"] = 100.0
            self.attempts.append(Attempt(
                t=self.now, action="preserve", instance=inst.name,
                fault_domain=inst.fault_domain, incident=inc.id,
                incident_domain=inst.fault_domain, ok=False,
                detail=f"target volume full (free {free_before:.2f}GB, "
                       f"need {size_gb + margin:.2f}GB)",
                duration_s=self.policy.preserve_takes_s))
            self._log("preserve_fail",
                      f"{inst.name}：保全失败，目标盘写满（需 "
                      f"{size_gb + margin:.2f}GB，剩 {free_before:.2f}GB），"
                      f"本地证据仍在但未形成副本",
                      instance=inst.name, fault_domain=inst.fault_domain,
                      cls=self.classes[inc.cls_name].name,
                      data={"rows": rows, "size_gb": round(size_gb, 3)})
            inc.outcome = "preserve_failed"
            return None

        copy = PreservedCopy(
            instance=inst.name, fault_domain=inst.fault_domain, incident=inc.id,
            t=self.now, files=dict(inst.files), target=target, durable=durable,
            complete=complete, expires_at=self.now + self.policy.preserve_ttl_s,
        )
        self.copies.append(copy)
        self.attempts.append(Attempt(
            t=self.now, action="preserve", instance=inst.name,
            fault_domain=inst.fault_domain, incident=inc.id,
            incident_domain=inst.fault_domain, ok=True, detail=detail,
            duration_s=self.policy.preserve_takes_s, rows_kept=copy.rows()))
        self._log("preserve",
                  f"{inst.name}：保全 {copy.rows()} 行到"
                  f"{'独立证据盘' if durable else '本机同盘'}"
                  f"（{'可跨重启' if durable else '重启即失效'}）",
                  instance=inst.name, fault_domain=inst.fault_domain,
                  cls=self.classes[inc.cls_name].name,
                  data={"rows": copy.rows(), "durable": durable})
        return copy

    def _contain(self, inc: Incident) -> list[str]:
        inst = self.instances[inc.instance_name]
        domain = inst.fault_domain
        peers: list[str] = []
        for other in self.instances.values():
            if other.fault_domain != domain or other.maintenance:
                continue
            if other.name != inst.name and other.state != "degraded":
                continue
            if other.contained:
                continue
            other.contained = True
            other.serving = False
            other.state = "contained"
            other.impacting = True
            if other.name != inst.name:
                peers.append(other.name)
            self.attempts.append(Attempt(
                t=self.now, action="contain", instance=other.name,
                fault_domain=domain, incident=inc.id,
                incident_domain=domain, ok=True,
                detail="fenced inside fault domain",
                duration_s=self.policy.contain_takes_s))
            self._log("contain",
                      f"{other.name}：隔离于 {domain}，不跨域影响",
                      instance=other.name, fault_domain=domain,
                      cls=self.classes[inc.cls_name].name)
        inc.outcome = "contained"
        inc.fenced = list(dict.fromkeys([inst.name, *peers]))
        # Drain: the fenced instances stop charging availability once traffic
        # has failed over to the same service in another datacenter.
        self._schedule(self.now + self.policy.rejoin_takes_s, 5, "drain", inc.id)
        return peers

    # ------------------------------------------------------------------ record
    def _record(self, inc: Incident, steps: list[Step], status: str,
                note: str = "", recurrence_of: str = "") -> None:
        inst = self.instances[inc.instance_name]
        delay = 0.0
        if inc.detected_at is not None:
            delay = max(0.0, self.now - inc.detected_at)
        d = Decision(
            t=self.now, instance=inst.name, fault_domain=inst.fault_domain,
            cls=inc.cls_name, value=inc.value, steps=steps, status=status,
            pause_delay_s=delay, note=note, recurrence_of=recurrence_of,
        )
        self.decisions.append(d)
        self._log("decision",
                  f"{inst.name}：{inc.cls_name} -> {d.action}"
                  + (f"（{note}）" if note else ""),
                  instance=inst.name, fault_domain=inst.fault_domain,
                  cls=inc.cls_name,
                  data={"status": status,
                        "steps": [asdict(s) for s in steps],
                        "pause_delay_s": delay})

    def _apply(self, inst: Instance, values: dict[str, float]) -> None:
        for k, v in values.items():
            inst.metrics[k] = v
            if k == "disk_used_pct":
                inst.disk_used_pct = v

    def _log(self, kind: str, text: str, instance: str = "",
             fault_domain: str = "", cls: str = "", **data: Any) -> None:
        self.events.append(Event(t=self.now, kind=kind, text=text,
                                 instance=instance, fault_domain=fault_domain,
                                 data={"cls": cls, **data}))

    # ------------------------------------------------------------------ report
    def _retrievable(self, inst: Instance) -> int:
        """Original evidence rows still readable now.

        Copies hold the same data as the local files they came from, so take
        the largest complete copy instead of summing duplicates.
        """
        copies = [c.rows() for c in self.copies
                  if c.instance == inst.name and c.complete and not c.expired]
        best = max(copies) if copies else 0
        return min(inst.initial_rows, inst.rows() + best)

    def _incident_decision(self, inc: Incident) -> Decision | None:
        return next((d for d in self.decisions
                     if d.instance == inc.instance_name
                     and d.cls == inc.cls_name
                     and d.t >= inc.at
                     and d.status != "deferred"), None)

    def _report(self) -> dict[str, Any]:
        for c in self.copies:
            if self.now >= c.expires_at:
                c.expired = True

        incidents_out: list[dict[str, Any]] = []
        for inc in sorted(self.incidents.values(), key=lambda i: i.at):
            inst = self.instances[inc.instance_name]
            det = self._incident_decision(inc)
            deferred = next((d for d in self.decisions
                             if d.instance == inst.name and d.cls == inc.cls_name
                             and d.status == "deferred"), None)
            kept = self._retrievable(inst)
            pause_delay = 0.0
            if deferred is not None and det is not None:
                pause_delay = max(0.0, det.t - deferred.t)
            collateral = [asdict(a) for a in self.attempts
                          if a.incident == inc.id and a.collateral]
            incidents_out.append({
                "id": inc.id,
                "instance": inst.name,
                "fault_domain": inst.fault_domain,
                "service": inst.service,
                "cls": inc.cls_name,
                "label": self.classes[inc.cls_name].label,
                "value": inc.value,
                "at": inc.at,
                "detected_at": inc.detected_at,
                "decided_at": inc.decided_at,
                "deferred": inc.deferred,
                "pause_delay_s": pause_delay,
                "action": det.action if det else "none",
                "status": det.status if det else "none",
                "note": det.note if det else "",
                "recurrence_of": det.recurrence_of if det else "",
                "recovery_s": (max(0.0, inc.mitigated_at - inc.at)
                               if inc.mitigated_at is not None else None),
                "evidence": {
                    "rows_at_start": inc.rows_at_start,
                    "kept_rows": min(inc.rows_at_start, kept),
                    "lost_rows": max(0, inc.rows_at_start - kept),
                    "durable_copies": sum(
                        1 for c in self.copies
                        if c.incident == inc.id and c.durable and c.complete),
                },
                "collateral": collateral,
                "outcome": inc.outcome,
            })

        total_initial = sum(i.initial_rows for i in self.instances.values())
        total_kept = sum(self._retrievable(i) for i in self.instances.values())
        domains: dict[str, dict[str, Any]] = {}
        for inst in self.instances.values():
            d = domains.setdefault(inst.fault_domain, {
                "instances": [], "downtime_s": 0.0, "impact_s": 0.0,
                "rows_initial": 0, "rows_kept": 0,
            })
            d["instances"].append(inst.name)
            d["downtime_s"] += inst.downtime_s
            d["impact_s"] += inst.impact_s
            d["rows_initial"] += inst.initial_rows
            d["rows_kept"] += self._retrievable(inst)
        for d in domains.values():
            d["downtime_s"] = round(d["downtime_s"], 1)
            d["impact_s"] = round(d["impact_s"], 1)

        out_of_domain = [asdict(a) for a in self.attempts
                         if a.fault_domain != a.incident_domain]
        recoveries = [i["recovery_s"] for i in incidents_out
                      if i["recovery_s"] is not None]
        return {
            "scenario": self.scenario.get("name", ""),
            "description": self.scenario.get("description", ""),
            "mode": self.policy.mode,
            "policy": self.policy.name,
            "duration_s": self.duration,
            "incidents": incidents_out,
            "totals": {
                "evidence_rows_initial": total_initial,
                "evidence_rows_kept": total_kept,
                "evidence_rows_lost": max(0, total_initial - total_kept),
                "collateral_rows_lost": sum(
                    a.rows_lost for a in self.attempts if a.collateral),
                "restarts_ok": sum(1 for a in self.attempts
                                   if a.action == "restart" and a.ok),
                "restart_attempts": len([a for a in self.attempts
                                         if a.action == "restart"]),
                "preserves_ok": sum(1 for a in self.attempts
                                    if a.action == "preserve" and a.ok),
                "preserves_failed": sum(1 for a in self.attempts
                                        if a.action == "preserve" and not a.ok),
                "contains": sum(1 for a in self.attempts
                                if a.action == "contain" and a.ok),
                "durable_copies": sum(1 for c in self.copies if c.durable),
                "expired_copies": sum(1 for c in self.copies if c.expired),
                "escalations": sum(1 for d in self.decisions
                                   if d.status == "escalated"),
                "deferred": sum(1 for d in self.decisions
                                if d.status == "deferred"),
                "out_of_domain_actions": len(out_of_domain),
                "recovery_avg_s": (round(sum(recoveries) / len(recoveries), 1)
                                   if recoveries else None),
                "recovery_max_s": max(recoveries) if recoveries else None,
                "total_impact": round(
                    sum(i.impact_s for i in self.instances.values()), 1),
                "total_downtime": round(
                    sum(i.downtime_s for i in self.instances.values()), 1),
            },
            "domains": domains,
            "instances": {
                name: {
                    "fault_domain": i.fault_domain,
                    "state": i.state,
                    "serving": i.serving,
                    "maintenance": i.maintenance,
                    "contained": i.contained,
                    "downtime_s": round(i.downtime_s, 1),
                    "impact_s": round(i.impact_s, 1),
                    "rows_initial": i.initial_rows,
                    "rows_left": i.rows(),
                    "rows_retrievable": self._retrievable(i),
                    "restart_attempts": i.restart_attempts,
                }
                for name, i in self.instances.items()
            },
            "decisions": [asdict(d) for d in self.decisions],
            "attempts": [asdict(a) for a in self.attempts],
            "copies": [asdict(c) for c in self.copies],
            "events": [asdict(e) for e in self.events],
        }


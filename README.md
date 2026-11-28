# 自动修复演练台（本地模拟）

自动修复会重启出故障的实例，但重启也会清掉排查所需的现场。这个演练台把一个
值班班次缩小成几百行可复现的代码：给定同样的故障、暂停窗口和维护计划，比较
**“先重启”** 与 **“按故障类型决定先隔离 / 先保全 / 立刻重启”** 两种策略，实际
保住了多少证据、牺牲了多少恢复时间、有没有波及故障域外的实例。

纯标准库，无需安装依赖。

```bash
python3 -m sim night-shift            # 值守策略（guard，默认）
python3 -m sim night-shift --mode naive   # 立即重启基线
python3 -m sim night-shift --compare  # 两种策略逐项对比
python3 -m sim night-shift --json     # 完整报告（机器可读）
python3 -m sim list                   # 列出场景
python3 -m unittest discover -s tests -v
```

## 一次演练里有什么

- **实例与故障域**。故障域 = 一个机房里的一个服务（`dc/service`）。隔离、重启、
  保全只能作用在故障自己的域内；跨域动作会被单独计数。
- **故障类型**（`scenarios/*.json` 的 `classes`）。每类有探测器指标、判据强度、
  以及“重启能否清除原因 / 重启会不会清掉现场”这两个物理事实。
- **playbook**（`rules`）。guard 只看这个：`register`（只登记）、`restart_now`
  （重启无损失，立刻重启）、`preserve_then_restart`（先保全再重启）、
  `preserve_then_escalate`（保全失败或重启无效时交人工）、
  `contain_then_escalate`（隔离止血）。
- **暂停窗口**（`pauses`）。guard 在窗口内只记录不执行，并把暂停造成的恢复延迟
  单独计量；naive 完全不看暂停。
- **维护冻结**（实例的 `maintenance`）。值班期间这个实例正跑计划作业；naive 按
  服务族重启会连带打断它，guard 不会。
- **复发判定**。同一类（或同一 `family`）故障出现在同服务的另一个实例上，guard
  视为系统性问题，停止逐台重启、保全后升级人工。

## 两个内置场景

| 场景 | 考察点 |
| --- | --- |
| `night-shift` | 夜班暂停自动操作；磁盘写满导致保全落盘失败；另一实例随后报同类错误；只有同盘空间、副本扛不住重启；跨机房分区；证书到期；以及一个“重启无损失、应当立刻重启”的对照故障 |
| `spread` | 启动失败先在 dc-a 出现并重启恢复，随后 dc-b 的另一个实例在暂停窗口内复现；值守需判断是单机还是镜像问题 |

## 报告怎么读

`--compare` 的逐故障行是核心，例如 `night-shift`：

```
A-boot    payment-api-1  naive=restart          保住 0 行 恢复 55s  |  guard=preserve>restart 保住 2,000 行 恢复 55s
A-disk    payment-api-3  naive=restart          保住 0 行 恢复 435s |  guard=preserve>escalate 保住 700 行 恢复 480s
A-recur   payment-api-2  naive=restart          保住 0 行 恢复 55s  |  guard=preserve>escalate 保住 1,500 行 恢复 430s
```

典型的一组取舍：

- `A-boot`：guard 先保全再重启，恢复时间与 naive 相同，但多保住了 2,000 行，
  因为副本落在独立证据盘上，重启不带它走。
- `A-disk`：同一盘上已没有空间，保全写满后失败。guard 因此**放弃自动重启**并
  升级人工，宁可多花约 45s（暂停延迟）与人工处置时间，也不拿唯一现场去换一次
  清不掉根因的重启。
- `A-recur`：同服务另一实例报同类错误。guard 判定为系统性问题，保存现场后转人
  工，不再逐台重启；naive 会再清一遍。
- `A-partition`：只有隔离能止血。guard 在故障域内隔离并把流量切到同服务另一机
  房，恢复 128s；naive 重启整个服务族，恢复 428s，还打断了维护中的作业。
- `A-gw`：只有同盘空间可用，副本扛不住重启。guard 不把它算作“已保住”，因此
  也不重启，保住 500 行。
- `A-cache`：重启能自愈且不销毁现场，guard 立刻重启，两种策略恢复时间一致——
  说明“先保全”不是无条件正确的，关键看这一类故障重启会不会毁现场。

- **保住行 / 丢失行**：班次结束时仍可读取的原始证据行数（含独立盘上的完整副本）。
- **恢复耗时**：故障开始到恢复服务的时间；隔离类按“流量切换到同服务另一机房”
  计时，不含实例保持隔离等待人工的尾段。
- **暂停延迟**：检测到故障到真正开始处置之间被暂停拖住的时间。
- **跨域动作 / 跨域波及丢失行**：落到故障域之外的操作次数，以及这些操作毁掉的
  证据量。guard 应为 0。
- **可用性影响分**：停机秒数 × 关键度，降级按一半计。

## 目录

```
sim/model.py       数据结构（实例、故障类型、决策、动作、副本）
sim/engine.py      虚拟时钟、事件队列、两种策略、计量与报告
sim/scenarios.py   场景发现与校验（JSON 为唯一事实来源）
sim/report.py      文本 / JSON / 对比渲染
sim/__main__.py    命令行
scenarios/*.json   演练剧本，可直接编辑或新增
tests/test_drill.py
```

## 加一个新场景

复制一份 `scenarios/spread.json`，改 `instances`、`classes`、`rules` 和
`incidents` 即可；`python3 -m sim <新文件名> --compare` 就能看两种策略的差别。
校验会拒绝未知实例、未知故障类型、未知 playbook。

## 边界

这是决策流程的模拟，不是基础设施仿真器：没有真实进程、网络或磁盘 I/O，时间
是虚拟的、推进是确定性的。用时序和“重启会不会清现场”这类事实来检验策略，而
不是用来估算真实故障的精确恢复时间。

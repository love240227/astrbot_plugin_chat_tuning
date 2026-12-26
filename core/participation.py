"""参与时机：判定通过之后，回答「现在能不能说」。

## 为什么单独一层

判断模型回答的是「这句话值不值得接」，它答不了「现在接会不会撞上别人」。
PITCH 基准（arXiv 2610.25896）实测：给完整历史选插入轮次的准确率 57.8%，
但逐条实时判断只有 **19.0%**，且 46.4% 的插话落在所有参与者都还不能接受的
窗口之前；模型的理由 93% 只谈「相关」，几乎不谈「该等」。

所以「等」不能交给模型，必须是本地的一层调度：
**判定说可以，不等于现在就说。**

## 三个动作

    now   立刻说（被接话 / 被问 / 上一条已经隔够久）
    gap   等气口（群里正在对刷，安静 `gap_seconds` 后才说）
    drop  放弃（等满 `gap_wait_max` 仍没有气口）

`drop` 不是失败：群里一直有人说话时，插进去就是抢话。

## 为什么用「上一条别人消息距今多久」当气口

QQ 群里没有语音停顿，能观察到的气口只有消息间隔：一条消息打完到下一条
通常 1~4 秒；2.5 秒内没有新消息，基本可以认为这句话说完了。
6 秒是硬上限——再久就不是等气口，是等话题散掉。

## 反应延迟为什么取区间中点

真人看到消息不会 0 秒开口，所以要有 `reaction_delay_ms`。这里**故意不随机**：
随机数会让行为不可复现，离线回放和单测都没法对拍。要更自然就把区间调大。
"""

from __future__ import annotations

from dataclasses import dataclass

# 三个动作。字符串而不是 Enum：要进日志、要能直接比。
NOW = "now"
GAP = "gap"
DROP = "drop"

# 反应延迟的合理上限。配成 10 秒只会让她永远慢半拍，不叫拟人。
REACTION_MAX_MS = 5000.0

# 默认值只写这一处。`main.py` 的代码兜底与 `_conf_schema.json` 都从这里对齐，
# `tests/selftest.py` 断言两边一致（工作区教训：同一个默认值写三处必漂移）。
PART_DEFAULTS = {
    "enable": True,
    "gap_seconds": 2.5,
    "gap_wait_max": 6.0,
    "reaction_delay_ms": "400-1200",
    "quiet_hours": "01:00-08:00",
    "daily_cap": 12,
    "lurk_after_ignored": 3,
    "lurk_minutes": 30,
    # 600 秒（T-CT-02）。改这个值等于改「被叫闭嘴后多久不说话」。
    "mute_minutes": 10,
    "mute_words": "闭嘴,别说了",
    # 安静静默：距上一条**别人**的消息超过这么多分钟，就不主动接，
    # 只等 @ / 引用（它们走框架唤醒路径，不经过粗筛）。0 = 关闭。
    "idle_minutes": 5,
    "gap_hint": (
        "（群里刚安静下来，你等了一下才接这句。接着刚才那个话头说，不用从头解释。）"
    ),
}


@dataclass(frozen=True)
class TimingPlan:
    """时机层的输出。`wait_ms` 是预计还要等多久（含反应延迟），只用于日志。"""

    action: str
    wait_ms: float
    reason: str
    exempt: str = ""


def parse_range_ms(spec, default: tuple[float, float] = (400.0, 1200.0)) -> tuple[float, float]:
    """把 `"400-1200"` 解析成毫秒区间。解析不出来就用默认，永远返回 lo <= hi。"""
    lo, hi = default
    raw = str(spec or "").strip()
    if raw:
        parts = raw.replace("~", "-").split("-")
        if len(parts) == 2:
            try:
                lo = float(parts[0].strip())
                hi = float(parts[1].strip())
            except ValueError:
                lo, hi = default
        elif len(parts) == 1:
            try:
                lo = hi = float(parts[0].strip())
            except ValueError:
                lo, hi = default
    lo = max(0.0, min(REACTION_MAX_MS, lo))
    hi = max(0.0, min(REACTION_MAX_MS, hi))
    return (lo, hi) if lo <= hi else (hi, lo)


def reaction_delay_ms(spec) -> float:
    """反应延迟取区间中点。见模块 docstring：不随机是为了可复现。"""
    lo, hi = parse_range_ms(spec)
    return (lo + hi) / 2.0


def plan_timing(
    *,
    must: bool,
    prev_other_age: float | None,
    gap_seconds: float = 2.5,
    gap_wait_max: float = 6.0,
    reaction_ms: float = 800.0,
) -> TimingPlan:
    """决定现在说、等气口、还是放弃。

    参数 `prev_other_age` 是「当前这条之前，上一条别人的消息距今多少秒」；
    `None` 表示这是群里第一句话（没有更早的消息可比）。
    """
    reaction_ms = max(0.0, min(REACTION_MAX_MS, float(reaction_ms)))
    gap_seconds = max(0.3, float(gap_seconds))
    # 上限就是上限：**不要**抬到 `gap_seconds`。用户配 gap_wait_max=0.2 的意思
    # 是「最多只等 0.2 秒，等不到就放弃」，抬上去等于把配置吃掉。
    gap_wait_max = max(0.0, float(gap_wait_max))

    if must:
        return TimingPlan(NOW, reaction_ms, "被接话/被问到，直接说", "must")

    if prev_other_age is None:
        return TimingPlan(NOW, reaction_ms, "群里刚有人开口，没有在刷屏")

    age = max(0.0, float(prev_other_age))
    if age >= gap_seconds:
        return TimingPlan(NOW, reaction_ms, f"上一条已隔 {age:.1f}s，有气口")

    # 还没到气口 → 等。
    #
    # 以前这里分「正对刷（间隔 < burst_interval）」与「差一点」两支，但两支
    # 算出的等待完全一样 —— 等待只看「距上一条别人消息多久」，与间隔本身
    # 无关，那个配置项从来没起过作用。2026-11-30 审计后删掉（P1-11）。
    wait = min(gap_wait_max, gap_seconds - age)
    return TimingPlan(GAP, wait * 1000.0 + reaction_ms, f"上一条隔 {age:.1f}s，等气口")


def format_plan(plan: TimingPlan) -> str:
    """一行日志：`gap 等气口（约 1800ms）`。"""
    return f"{plan.action} {plan.reason}（约 {plan.wait_ms:.0f}ms）"

"""在场状态：正常 / 闭嘴 / 免打扰。

## 为什么要状态机，而不是继续抬阈值

现有做法是「被无视 → 把开口阈值抬高」。问题是阈值抬得再高，它还是**每条消息
都在算「要不要接」**，只是更难通过——表现出来依然是「一个一直在觊觎插话机会的
机器人」。真人不是这样的：被无视几次会**干脆不看了**，过一阵心情回来了再说。
这也是 group_chat_plus 等成熟插件都有「沉默状态机 / 对话疲劳」的原因。

所以这里把「不开口」做成显式状态，而不是一个更难达到的分数：

    normal    正常参与
    muted     闭嘴：有人明确让它别说，持续 N 分钟
    sleeping  免打扰：本地时间落在 quiet_hours 内，只拦主动

三个状态都**只约束主动开口**。被 @ / 被回复是框架的唤醒路径，不经过这里——
用户明确叫它时必须回，这是最高指令。**例外是闭嘴**：`mute_at_penetrate=false`
时静默期内 @ 也不回（T-CT-02），配 true 才允许 @ 提前解除。

## 优先级

muted > sleeping > normal。
「@ 着它说闭嘴」应该闭嘴而不是回答（qq-group-chat-gate 的实测教训），
所以 muted 排最前。

## 2026-12-18 治理：旧「潜水」与「每日配额」已移除

旧的 `lurking` 状态、潜水到期（`lurk_until`）与当日主动计数整条移除
（`LURKING`、`note_lurk`/`clear_lurk`/`lurk_left`/`consume_expired_lurk`、
`count_reply`/`daily_count` 已删除）。`Presence` 只保留闭嘴（`muted`）与
免打扰（`quiet_hours`）两种拦截。为兼容旧配置与旧调用方：
- 构造关键字 `lurk_minutes` 接受并忽略；
- `state`/`state_reason` 的 `ignored_streak`/`lurk_after` 等旧关键字接受并忽略；
- 旧快照的 `lurk`/`daily` 段恢复时直接忽略（只读 `muted`）。
"""

from __future__ import annotations

import math
import time

NORMAL = "normal"
MUTED = "muted"
SLEEPING = "sleeping"


def _parse_hm(text: str) -> int | None:
    """`"07:30"` → 分钟数。解析不出来返回 None（宁可不静音，也别整天不说话）。"""
    body = str(text or "").strip()
    if not body or ":" not in body:
        return None
    left, right = body.split(":", 1)
    try:
        hour, minute = int(left), int(right)
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def in_quiet_hours(spec: str, wall: float | None = None) -> bool:
    """`"01:00-08:00"` 是否命中（支持跨夜，如 `"23:00-07:00"`）。

    空串、格式错、起止相同 → 一律 False。**误静音比不静音更难查**：
    用户会发现「它白天怎么不说话」，而日志里只有一句「免打扰」。
    """
    raw = str(spec or "").strip()
    if not raw or "-" not in raw:
        return False
    left, right = raw.split("-", 1)
    start, end = _parse_hm(left), _parse_hm(right)
    if start is None or end is None or start == end:
        return False
    stamp = time.localtime(time.time() if wall is None else float(wall))
    now_min = stamp.tm_hour * 60 + stamp.tm_min
    if start < end:
        return start <= now_min < end
    # 跨夜：23:00-07:00 = [23:00, 24:00) ∪ [00:00, 07:00)
    return now_min >= start or now_min < end


class Presence:
    """按会话维护在场状态。时间戳一律用 monotonic（存活期），免打扰用墙钟。"""

    def __init__(self, *, lurk_minutes: float = 30.0, mute_minutes: float = 10.0) -> None:
        # `lurk_minutes` 已废弃（不再有潜水态）：旧配置继续传入时接受并忽略。
        self.mute_seconds = max(0.0, float(mute_minutes) * 60.0)
        # 只存闭嘴到期时刻（monotonic）；每日计数/潜水已移除。
        self._muted_until: dict[str, float] = {}

    # ── 闭嘴 ────────────────────────────────────────────────────────────────

    def note_mute(self, umo: str, now: float) -> None:
        self._muted_until[umo] = now + self.mute_seconds

    def clear_mute(self, umo: str) -> None:
        self._muted_until.pop(umo, None)

    def muted_left(self, umo: str, now: float) -> float:
        return max(0.0, self._muted_until.get(umo, 0.0) - now)

    def mute_started_at(self, umo: str, now: float) -> float | None:
        """本次闭嘴的开始时刻（monotonic）；不在静默期返回 None。

        用途：发送前区分「闭嘴指令到达时已经在 LLM 里的在途回复」与「闭嘴后才到的
        消息」。前者要压掉（v0.3.7），后者本来就不该走到发送。到达时间晚于这个
        时刻的回复一律放行，避免误伤静默期内执行的显式指令。
        """
        until = self._muted_until.get(umo)
        if not until or until <= now:
            return None
        return until - self.mute_seconds

    # ── 状态 ────────────────────────────────────────────────────────────────

    def state(
        self,
        umo: str,
        now: float,
        wall: float,
        *,
        quiet_hours: str = "",
        **legacy,
    ) -> str:
        """当前状态：muted > sleeping > normal。

        `ignored_streak`/`lurk_after` 等旧关键字由 `**legacy` 接住后忽略。
        """
        if self.muted_left(umo, now) > 0:
            return MUTED
        if in_quiet_hours(quiet_hours, wall):
            return SLEEPING
        return NORMAL

    def state_reason(
        self,
        umo: str,
        now: float,
        wall: float,
        *,
        quiet_hours: str = "",
        **legacy,
    ) -> str:
        """给日志用的一句话。状态正常时返回空串。旧关键字接受并忽略。"""
        state = self.state(umo, now, wall, quiet_hours=quiet_hours)
        if state == MUTED:
            return f"闭嘴中（还剩 {self.muted_left(umo, now):.0f}s）"
        if state == SLEEPING:
            return f"免打扰时段（{quiet_hours}）"
        return ""

    # ── 落盘 ────────────────────────────────────────────────────────────────
    #
    # 状态不落盘的后果比看起来严重：面板改一次配置 = 插件重建一次
    # ⇒ 闭嘴期清零 ⇒ 刚被叫闭嘴、改个参数就又开始说话。

    def prune(self, now: float) -> int:
        """清理已过期的静默记录，返回移除的会话数。"""
        now_val = float(now)
        expired = [
            umo for umo, ts in self._muted_until.items() if not ts or ts <= now_val
        ]
        for umo in expired:
            self._muted_until.pop(umo, None)
        return len(expired)

    def snapshot(self, clock, now: float | None = None) -> dict:
        if now is not None:
            self.prune(now)
        return {
            "muted": {
                umo: clock.wall(ts) for umo, ts in self._muted_until.items() if ts
            },
        }

    def restore(self, data: dict, clock, now: float) -> None:
        """只恢复未过期的 muted；旧快照的 `lurk`/`daily` 段直接忽略。

        坏值兜底：非有限值（NaN/Inf）跳过；未来时刻 clamp 到
        `now + mute_seconds`（合法闭嘴最多持续一个 mute 周期），不接受超长
        截止时间把会话永久静音。
        """
        if not isinstance(data, dict):
            return
        muted = data.get("muted")
        if not isinstance(muted, dict):
            return
        limit = float(now) + self.mute_seconds
        for umo, wall in muted.items():
            try:
                until = clock.mono(float(wall), now)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(until):
                continue
            until = min(until, limit)
            if until > now:
                self._muted_until[str(umo)] = until

    def clear(self, umo: str | None = None) -> None:
        if umo is None:
            self._muted_until.clear()
        else:
            self._muted_until.pop(umo, None)

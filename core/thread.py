"""话题续接窗口：她刚在一个话题里说过话时，允许绕过 4 分钟冷却继续聊。

## 为什么需要它

频率闸门里的 `cooldown`（默认 240 秒）是为了防刷屏：她说完一句后，4 分钟内
不再主动开口。这条规则在「她插一句就完」时是对的，但在**连续对话**里会把
正常接话一起杀掉：对方明明在接她上一句，判官也给了 `must`，却因为冷却被拦，
表现就是「聊到一半突然不说话了」。

2026-12-12 的日志里，Laya 判官时代有 284 次「冷却中」拦截，其中不少带
`must=是`；这正是要补的洞。

## 它只做什么

**不判断话题内容，只发一张有期限的「续接许可证」。** 是否在接她的话，仍由
判官的五维 `continuity` 与 `must` 决定（判官本来就在看最近 10 条消息）。
本模块只回答三件事：

1. 她最近是否在这个会话里说过话；
2. 那个话题是否还在窗口内（默认 180 秒，从她最后一次开口算）；
3. 本话题她是否还没说到回合上限（默认 3 句）。

三个条件同时成立，且判官给出 `must` 或 `continuity >= 7`，才允许：
- 跳过 `cooldown`；
- 用更短的 `min_interval`（默认 12 秒）而不是全局的 40 秒。

## 为什么要有回合上限

判官可能连续判「在接她的话」，两个人可以无限对刷。`max_bot_turns` 是硬刹车：
到上限就关窗，后续消息回到普通冷却。**关窗 = 潜水**：她不再追着这个话题说，
但被 @ / 被引用仍走框架唤醒路径，不受影响。

## 为什么话题结束不额外加潜水时长

关窗后 `cooldown` 从她最后一次开口重新计时（`ReplyGate.note_reply` 已经
按实际出手时刻记账），4 分钟内不会再主动开新话题。再加一层潜水会让她
「聊完一个话题就半小时不理人」，存在感反而更低。

## 纯逻辑

本模块不 import AstrBot，时间全部由调用方传 `monotonic`；快照用墙钟，
由 `persist.Clock` 换算。这样可以在自检里用假时钟完整回放。
"""

from __future__ import annotations

from dataclasses import dataclass

THREAD_DEFAULTS = {
    "enable": True,
    "ttl_seconds": 180.0,
    "min_interval": 12.0,
    "max_bot_turns": 3,
    "continuity_score": 7,
}


@dataclass
class _Thread:
    """一个会话当前的话题窗口。只存续接需要的字段，不存聊天原文。"""

    started_at: float
    last_bot_at: float
    bot_turns: int = 0
    last_reason: str = ""


class ThreadTracker:
    """按会话维护「她刚说过话」的话题窗口。

    时间参数都是秒。所有方法都不抛异常：传进来的 umo/now 再离谱，最多是
    这次不续接，不能把消息链路带崩。
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = THREAD_DEFAULTS["ttl_seconds"],
        min_interval: float = THREAD_DEFAULTS["min_interval"],
        max_bot_turns: int = THREAD_DEFAULTS["max_bot_turns"],
        continuity_score: int = THREAD_DEFAULTS["continuity_score"],
    ) -> None:
        self.ttl_seconds = max(1.0, float(ttl_seconds))
        self.min_interval = max(0.0, float(min_interval))
        self.max_bot_turns = max(1, int(max_bot_turns))
        self.continuity_score = max(1, min(10, int(continuity_score)))
        self._states: dict[str, _Thread] = {}

    # ── 记账 ────────────────────────────────────────────────────────────────

    def note_bot(
        self,
        umo: str,
        now: float,
        text: str = "",
        *,
        reason: str = "",
    ) -> bool:
        """她开口了：开窗或续窗，回合数 +1。返回是否真的记上了。"""
        key = str(umo or "")
        if not key:
            return False
        state = self._states.get(key)
        # 过期的窗口、或已经用满回合的窗口，再来一句就当成新话题：
        # 后者通常是被 @ / 被引用叫醒的（显式对话），不该继续吃旧账。
        if (
            state is None
            or now - state.last_bot_at > self.ttl_seconds
            or state.bot_turns >= self.max_bot_turns
        ):
            state = _Thread(started_at=now, last_bot_at=now)
            self._states[key] = state
        state.last_bot_at = now
        state.bot_turns += 1
        state.last_reason = str(reason or "")[:80]
        return True

    # ── 查询 ────────────────────────────────────────────────────────────────

    def has_state(self, umo: str) -> bool:
        return str(umo or "") in self._states

    def active(self, umo: str, now: float) -> bool:
        """窗口是否还开着、且还有回合额度。"""
        state = self._states.get(str(umo or ""))
        if state is None:
            return False
        if now - state.last_bot_at > self.ttl_seconds:
            return False
        return state.bot_turns < self.max_bot_turns

    def can_continue(
        self,
        umo: str,
        now: float,
        *,
        continuity: int | float = 5,
        must: bool = False,
    ) -> tuple[bool, str]:
        """这条消息能不能按「话题续接」放行。返回 `(是否放行, 原因)`。

        `must` 优先：判官明确说「对方在接她的话 / 在叫她」，不用再看分数。
        否则要求 `continuity >= continuity_score`。分数由判官给，缺省中性 5。
        """
        state = self._states.get(str(umo or ""))
        if state is None:
            return False, "她还没在这个话题里说过话"
        age = max(0.0, float(now) - state.last_bot_at)
        if age > self.ttl_seconds:
            return False, f"话题窗口已结束（最后一句在 {age:.0f}s 前）"
        if state.bot_turns >= self.max_bot_turns:
            return False, f"本话题已回 {state.bot_turns} 句，到回合上限"
        if must:
            return True, "对方在接她的话（must）"
        try:
            score = int(float(continuity))
        except (TypeError, ValueError):
            score = 5
        if score >= self.continuity_score:
            return True, f"承接分 {score} >= {self.continuity_score}"
        return False, f"承接分不足（{score} < {self.continuity_score}）"

    def summary(self, umo: str, now: float) -> str:
        """给判官看的一句话。没有窗口时返回空串（不要给中性提示添噪声）。"""
        state = self._states.get(str(umo or ""))
        if state is None:
            return ""
        age = max(0.0, float(now) - state.last_bot_at)
        if age > self.ttl_seconds:
            return (
                "她刚才在这个话题里说过话，但现在话题已经结束"
                f"（最后一句在 {age:.0f} 秒前）。除非最后一条明确在接她的话，"
                "否则 continuity 给 1~3，must=false。"
            )
        if state.bot_turns >= self.max_bot_turns:
            return (
                f"她在这个话题里已经回了 {state.bot_turns} 句，到回合上限了；"
                "接下来该收住，不要继续追这个话题。"
            )
        left = max(0.0, self.ttl_seconds - age)
        return (
            f"她最近在这个话题里说过 {state.bot_turns} 句，本地续接窗口还开着"
            f"（还剩 {left:.0f} 秒，最多还能再接 "
            f"{self.max_bot_turns - state.bot_turns} 次）。"
            "最后一条如果在接她的话，continuity 给 8~10；如果已经转到别的事，"
            "continuity 给 1~3、must=false。"
        )

    def close(self, umo: str, reason: str = "") -> str:
        """关窗（话题结束/转移/被无视）。返回原因，方便调用方写日志。"""
        key = str(umo or "")
        self._states.pop(key, None)
        return str(reason or "")

    def clear(self, umo: str | None = None) -> None:
        if umo is None:
            self._states.clear()
        else:
            self._states.pop(str(umo or ""), None)

    # ── 落盘 ────────────────────────────────────────────────────────────────

    def prune(self, now: float) -> int:
        """清理已过 TTL 的陈旧话题窗口，返回移除的会话数。"""
        now_val = float(now)
        expired = [
            umo
            for umo, state in self._states.items()
            if (now_val - state.last_bot_at) > self.ttl_seconds
        ]
        for umo in expired:
            self._states.pop(umo, None)
        return len(expired)

    def snapshot(self, clock, now: float | None = None) -> dict:
        """转墙钟存盘；只存续接必需的字段。"""
        if now is not None:
            self.prune(now)
        out: dict[str, dict] = {}
        for umo, state in self._states.items():
            out[umo] = {
                "started_at": clock.wall(state.started_at),
                "last_bot_at": clock.wall(state.last_bot_at),
                "bot_turns": int(state.bot_turns),
                "last_reason": state.last_reason,
            }
        return out

    def restore(self, data: dict, clock, now: float) -> None:
        """从墙钟快照恢复。过期窗口直接丢，不留下「半个话题」。"""
        for umo, item in (data or {}).items():
            if not isinstance(item, dict):
                continue
            try:
                last_bot_at = clock.mono(float(item.get("last_bot_at") or 0), now)
            except (TypeError, ValueError):
                continue
            if last_bot_at > now:
                last_bot_at = now
            if now - last_bot_at > self.ttl_seconds:
                continue
            try:
                bot_turns = max(0, int(item.get("bot_turns") or 0))
            except (TypeError, ValueError):
                bot_turns = 0
            if bot_turns <= 0:
                continue
            try:
                started_at = clock.mono(float(item.get("started_at") or 0), now)
            except (TypeError, ValueError):
                started_at = last_bot_at
            if started_at > last_bot_at:
                started_at = last_bot_at
            self._states[str(umo)] = _Thread(
                started_at=started_at,
                last_bot_at=last_bot_at,
                bot_turns=min(bot_turns, self.max_bot_turns),
                last_reason=str(item.get("last_reason") or "")[:80],
            )

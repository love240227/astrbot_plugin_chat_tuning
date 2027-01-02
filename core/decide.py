"""群聊主动参与的判定逻辑（纯逻辑：不依赖 asyncio、不依赖 AstrBot）。

## 为什么需要它

框架内置的主动回复只有一条路：`possibility_reply` —— **每次按固定概率掷骰子**
（`group_chat_context.py:127-130` 里就是 `random.random() < possibility`）。
概率方案有三个根本问题：

1. **与内容无关。** 群里聊什么它都一样有 6% 的机会插嘴。
2. **不随热度变化。** 群里正刷屏和冷清到没人说话，概率完全相同。
3. **不可解释。** 它回/不回，日志里查不出原因。

所以这里改成「先算，再决定」，并且每一步都能在日志里看到数值。

## 四层结构（便宜的在前，贵的在后）

    ⓪ 粗筛（零成本，纯本地计数）→ 不合格直接丢，不花一次 API 调用
    ① 密度 → 决定这一次的**阈值**（热闹时更克制，冷清时更主动）
    ② 判断模型 → 只输出五个维度的分数，正文一个字都不写
    ③ 阈值比较 → 过了才让主 Agent 生成

第 ② 层之所以只让它打分、不让它写回复：一旦让小模型直接写正文，
人格、工具、群聊上下文全都不在了 —— 回出来的是「一个客服」，不是群里那个人。
这也是市面上几个成熟插件（Heartflow / 业镜 / AngelHeart）共同的做法。

## 两个「保守优先」的约定

- 判断模型超时、报错、输出解析不出来 → **一律不回**（宁可少说，不可乱说）。
- 频率闸门（`ReplyGate`）：只保留最小间隔/冷却与原子预占；发送前预占、
  确认发出后提交，失败/过期回落不记账。

> 2026-12-18 治理：旧「被无视 → 降频/潜水」与「精力」整条移除
> （`Energy`、`observe_message`/`penalty`/`ignored_streak`/`reset_ignored` 已删除）；
> `ReplyGate` 只保留 `min_interval`/`cooldown` 与内存预占。

## 为什么时间衰减要用三个尺度

单一窗口（比如「最近 5 分钟几条消息」）在 QQ 群里很不准：
- 只看 5 分钟 → 一个刚被拉起来的群，前 4 分钟都是空的，会误判成「冷清」而过度活跃；
- 只看 6 小时 → 午休时段的正常闲聊被算成「一直很热」，永远不敢说话。

所以用 5 分钟 / 30 分钟 / 6 小时三个半衰期叠加，各自占 0.4 / 0.3 / 0.3 权重，
再按饱和函数压到 0~1。这是从 `vw_intent_router` 的多尺度衰减搬过来的思路，
但去掉了它对「虚拟世界」插件的依赖。
"""

from __future__ import annotations

import json
import math
import random
import re
from dataclasses import dataclass

# 判断模型的五个维度。顺序固定，日志按这个顺序打。
SCORE_KEYS = ("relevance", "willingness", "social", "timing", "continuity")

# 缺省权重（Heartflow 的默认配比）。用户可在 WebUI 改，和为 1 时不归一化。
DEFAULT_WEIGHTS = {
    "relevance": 0.25,
    "willingness": 0.20,
    "social": 0.20,
    "timing": 0.15,
    "continuity": 0.20,
}

# 三尺度半衰期（秒）与权重。
DEFAULT_SCALES = ((300.0, 0.4), (1800.0, 0.3), (21600.0, 0.3))

# 群里直接叫她的名字（没有 @ 也算）。默认留空，由用户在 active_reply.aliases 里填；
# 空 = 不启用「不 @ 只叫名字」识别，避免把别人的名字当成自己。
DEFAULT_ADDRESS_ALIASES: tuple[str, ...] = ()

# 直接点名：别名后面跟这些词，才更像「在叫她」，而不是「在聊她」。
# 只收短词，长句靠 `in core_after[:6]` 兜；「好可爱 / 真棒」这类夸奖除外。
ADDRESS_SUFFIX_CUES = (
    "你",
    "您",
    # 祈使/招呼：2026-12-15 真机错过「小助手出来玩」「小助手回去睡觉」
    # （被当成聊她，进判官又被 adds=false 拦下）。这些是呼来喝去的叫法，
    # 没 @ 也是在叫人；不能只认「在吗/帮我/看看」这类问句。
    "出来",
    "回去",
    "起床",
    "醒醒",
    "起来",
    "上线",
    "上号",
    "干活",
    "营业",
    "说话",
    "吱声",
    "吱一声",
    "回话",
    "快来",
    "快去",
    "赶紧",
    "快点",
    "在吗",
    "在么",
    "在嘛",
    "在不在",
    "在干嘛",
    "在干啥",
    "帮我",
    "帮忙",
    "给我",
    "你说",
    "你觉得",
    "你看",
    "看看",
    "看下",
    "看一下",
    "来",
    "过来",
    "别",
    "怎么",
    "为什么",
    "啥",
    "吗",
    "呢",
    "解释",
    "推荐",
    "知道",
    "是不是",
    "能不能",
    "会不会",
    "要不要",
    "有没有",
    "觉得",
)

# 别名前面跟这些词，等于「去问她」：问下小助手 / 叫小助手 / 找小助手。
ADDRESS_PREFIX_CUES = (
    "问",
    "问下",
    "问问",
    "叫",
    "叫下",
    "找",
    "找下",
    "让",
    "跟",
    "对",
    "喊",
    "请",
    "求",
)

# 可选：写成「被叫外号也算在叫她」的别名（必须在 aliases 里也出现）。默认空。
ADDRESS_TEASE_ALIASES: tuple[str, ...] = ()

# 「小助手你好可爱」是在夸她，不是叫她；别把夸奖当成点名。
_COMPLIMENT_RE = re.compile(
    r"^你(?:好|真|太|很|超)(?:可爱|厉害|棒|萌|漂亮|帅|强|聪明|温柔)"
)

# 判官熔断：连续 3 次超时/失败 → 60 秒内不再调用判断模型（v0.3.5，T-CT-01）。
# 熔断期按「不回」处理；被 @ / 被回复走的是框架唤醒路径，根本不进判官。
JUDGE_BREAKER_FAILURES = 3
JUDGE_BREAKER_SECONDS = 60.0


def percentile(values, q: float) -> float:
    """最近值的中位数/分位数（nearest-rank）。空列表返回 0。

    只给 `/调优状态` 显示判官耗时用：样本少时不要插值，宁可显示真实样本值。
    """
    rows = sorted(float(v) for v in (values or []) if v is not None)
    if not rows:
        return 0.0
    q = max(0.0, min(100.0, float(q)))
    rank = int(math.ceil(q / 100.0 * len(rows))) - 1
    return rows[max(0, min(len(rows) - 1, rank))]


class JudgeBreaker:
    """判官熔断（纯逻辑，时间由调用方传入，方便假时钟自检）。

    - 连续 `failures` 次超时/失败 → 打开 `open_seconds` 秒；
    - 打开期间 `allow()` 为 False，调用方直接按「不回」处理，不再发请求；
    - 到期后放一次探测：成功清零，失败立刻重新打开（因为失败计数没有清零）。
    """

    def __init__(
        self,
        failures: int = JUDGE_BREAKER_FAILURES,
        open_seconds: float = JUDGE_BREAKER_SECONDS,
    ) -> None:
        self.failures = max(1, int(failures))
        self.open_seconds = max(0.0, float(open_seconds))
        self._fail_streak = 0
        self._open_until = -1e9

    def allow(self, now: float) -> bool:
        return float(now) >= self._open_until

    def record_success(self) -> None:
        self._fail_streak = 0
        self._open_until = -1e9

    def record_failure(self, now: float) -> None:
        self._fail_streak += 1
        if self._fail_streak >= self.failures:
            self._open_until = float(now) + self.open_seconds

    def fail_streak(self) -> int:
        return self._fail_streak

    def remaining(self, now: float) -> float:
        return max(0.0, self._open_until - float(now))

    def state(self, now: float) -> str:
        """给状态命令看的一句话。"""
        left = self.remaining(now)
        if left > 0:
            return f"熔断中（还剩 {left:.0f}s）"
        if self._fail_streak >= self.failures:
            return "半开（下次调用是探测）"
        if self._fail_streak:
            return f"正常（连续失败 {self._fail_streak}/{self.failures} 次）"
        return "正常"


def clamp_score(value: float, low: float = 1.0, high: float = 10.0) -> float:
    """把分数夹到 1~10。模型偶尔会给 0、11、100，直接用它会让权重失衡。"""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return low
    if math.isnan(num) or math.isinf(num):
        return low
    return max(low, min(high, num))


def normalize_weights(weights: dict) -> dict:
    """权重归一到和为 1。全为 0 或缺失时退回等权（不能除零）。"""
    raw = {}
    for key in SCORE_KEYS:
        try:
            raw[key] = max(0.0, float(weights.get(key, 0.0)))
        except (TypeError, ValueError):
            raw[key] = 0.0
    total = sum(raw.values())
    if total <= 0:
        return {key: 1.0 / len(SCORE_KEYS) for key in SCORE_KEYS}
    return {key: value / total for key, value in raw.items()}


def weighted_score(scores: dict, weights: dict | None = None) -> float:
    """五维加权分，压到 0~1。阈值也是 0~1 口径，两者能直接比。"""
    weights = normalize_weights(weights or DEFAULT_WEIGHTS)
    acc = 0.0
    for key in SCORE_KEYS:
        acc += weights[key] * clamp_score(scores.get(key, 5.0))
    return acc / 10.0


_FENCE_RE = re.compile(r"```(?:json)?", re.I)


def _json_object(text: str | None) -> dict | None:
    """从模型输出里抠出第一个 JSON 对象。

    以前只做 `find("{")` + `rfind("}")`：模型在 JSON 后面多写一句解释、
    或者正文里带一对花括号，就会把两段拼在一起，`json.loads` 直接失败。
    判断模型偶尔这么干，一条失败就是「本轮不回」——失败代价太高，所以
    这里先试整段，再试 `raw_decode` 从第一个 `{` 开始只读一个对象。
    仍然拿不到就返回 None，由调用方按 fail-closed 处理。
    """
    if not text:
        return None
    raw = _FENCE_RE.sub("", str(text)).strip()
    start = raw.find("{")
    if start < 0:
        return None
    end = raw.rfind("}")
    if end > start:
        try:
            data = json.loads(raw[start : end + 1])
            if isinstance(data, dict):
                return data
        except (ValueError, TypeError):
            pass
    # 整段解析失败：从第一个 { 起只解一个对象，忽略后面的解释文字。
    try:
        data, _ = json.JSONDecoder().raw_decode(raw[start:])
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def parse_scores(text: str | None) -> dict | None:
    """从模型输出里抠出五维分数。解析不出来返回 None（调用方据此「不回」）。

    要容忍的脏输出：markdown 围栏、前后废话、「分数」写成字符串、只给三个维度。
    只有拿不到 ≥3 个有效维度时才算失败 —— 这时候多半是模型没照格式来，
    硬凑一个分数等于让掷骰子回来。

    返回值里额外带一个 `_must`（bool）：模型认为「必须现在接」。
    它不参与加权 —— 时机层用它走豁免通道，见 `core/participation.py`。
    """
    data = _json_object(text)
    if data is None:
        return None

    out: dict[str, float] = {}
    for key in SCORE_KEYS:
        if key not in data:
            continue
        value = data[key]
        if isinstance(value, str):
            # 「8」「8分」「8/10」都收下第一个数字
            match = re.search(r"-?\d+(?:\.\d+)?", value)
            if not match:
                continue
            value = match.group(0)
        out[key] = clamp_score(value)

    if len(out) < 3:
        return None
    for key in SCORE_KEYS:
        out.setdefault(key, 5.0)

    # `must`：模型判定「现在必须接」。容忍 "true"/"1"/"是" 这类写法；
    # 缺省 False —— 旧提示词不带这个字段，行为与以前一致。
    raw_must = data.get("must")
    if isinstance(raw_must, str):
        out["_must"] = raw_must.strip().lower() in ("true", "1", "yes", "是", "必须")
    else:
        out["_must"] = bool(raw_must)
    return out


def extract_reason(text: str | None, limit: int = 60) -> str:
    """把模型给的一句话理由抠出来，只用于日志。取不到就返回空串。"""
    data = _json_object(text)
    if data is None:
        return ""
    reason = str(data.get("reason") or "").strip()
    return reason[:limit]


class ActivityTracker:
    """按会话记消息时间戳，算出「这个群现在有多热闹」（0~1）。

    只存时间戳，不存内容 —— 内容是别的地方管的，这里不该有第二份真相。
    """

    def __init__(
        self,
        scales: tuple[tuple[float, float], ...] = DEFAULT_SCALES,
        saturation: float = 10.0,
    ) -> None:
        self.scales = tuple(scales) or DEFAULT_SCALES
        self.saturation = max(1.0, float(saturation))
        self._stamps: dict[str, list[float]] = {}

    def touch(self, umo: str, now: float) -> None:
        self._stamps.setdefault(umo, []).append(float(now))
        # AUD-011（CT-07）：touch 时顺手裁掉本会话的过期戳，别只增不删。
        self._prune(umo, now)

    def _prune(self, umo: str, now: float) -> list[float]:
        longest = max(half_life for half_life, _ in self.scales)
        cutoff = now - longest * 2.0
        stamps = self._stamps.get(umo, [])
        if stamps and stamps[0] < cutoff:
            stamps = [t for t in stamps if t >= cutoff]
            if stamps:
                self._stamps[umo] = stamps
            else:
                self._stamps.pop(umo, None)
        return stamps

    def prune(self, now: float) -> None:
        """裁掉所有会话里过期的时间戳，并删掉空会话键（AUD-011 / CT-07）。

        与 `_prune` 同一口径：超过最长半衰期 2 倍的时间戳不再影响热度。
        快照前与入口清理时调用，避免会话键随时间只增不删。
        """
        longest = max(half_life for half_life, _ in self.scales)
        cutoff = now - longest * 2.0
        for umo in list(self._stamps):
            kept = [t for t in self._stamps.get(umo, []) if t >= cutoff]
            if kept:
                self._stamps[umo] = kept
            else:
                self._stamps.pop(umo, None)

    def raw_density(self, umo: str, now: float) -> float:
        """三尺度加权计数。值越大越热闹，没有上限。"""
        stamps = self._prune(umo, now)
        total = 0.0
        for stamp in stamps:
            age = max(0.0, now - stamp)
            for half_life, weight in self.scales:
                total += weight * (0.5 ** (age / half_life))
        return total

    def density(self, umo: str, now: float) -> float:
        """饱和到 0~1。`saturation` 条「满权重」消息时约到 0.63。"""
        return 1.0 - math.exp(-self.raw_density(umo, now) / self.saturation)

    def clear(self, umo: str | None = None) -> None:
        if umo is None:
            self._stamps.clear()
        else:
            self._stamps.pop(umo, None)

    # ── 落盘 ────────────────────────────────────────────────────────────────
    #
    # 热度是「这个群现在多热闹」，跨一次热重载保留是有意义的：框架每次保存
    # 插件配置都会 reload，而重载后热度归零 ⇒ 动态阈值立刻退回最低档
    # ⇒ 刚调完参数的那一轮最容易抢话。时间戳转墙钟存（见 core/persist.py）。

    def snapshot(self, clock, now: float | None = None) -> dict:
        """导出热度时间戳（墙钟）。给了 `now` 就先 prune 过期戳与空会话。"""
        if now is not None:
            self.prune(now)
        return {
            umo: [clock.wall(ts) for ts in stamps]
            for umo, stamps in self._stamps.items()
            if stamps
        }

    def restore(self, data: dict, clock, now: float) -> None:
        for umo, stamps in (data or {}).items():
            if not isinstance(stamps, list):
                continue
            rows: list[float] = []
            for wall in stamps:
                try:
                    ts = clock.mono(float(wall), now)
                except (TypeError, ValueError):
                    continue
                # 落在未来的一律丢（时钟被改过）
                if ts <= now:
                    rows.append(ts)
            if rows:
                rows.sort()
                self._stamps[str(umo)] = rows


@dataclass
class _GateState:
    # 已确认/保守估计的最近开口时刻（monotonic）。
    last_reply: float = -1e9
    # 仅内存：`{"token": ..., "at": monotonic}`（可选 `ttl` 覆盖本次过期秒数）。
    # 不落盘 —— 它是「这一轮正在生成」的瞬时状态，重载后旧轮不再受本实例提交。
    reserved: dict | None = None


class ReplyGate:
    """频率闸门：最小间隔 / 冷却 + 原子预占。

    这一层**不花任何 token**，纯本地判断，所以放在最前面 ——
    它的作用是让绝大多数消息根本不进入模型调用。

    两个时间闸门的语义（v0.3.5 明确，`burst` 已删除）：
    - `min_interval`：距上次开口的**最小**间隔；
    - `cooldown`：更宽的兜底，通常大于 `min_interval`。两者都从**实际出手时刻**
      起算，取更严格的那个；用户把 `cooldown` 配得比 `min_interval` 小时，
      `min_interval` 仍然生效。

    记账时序（2026-12-18 治理）：`last_reply` 只在确认回复已发出（`commit`）或
    旧路径显式 `note_reply` 时推进。发送前用 `reserve(umo, now, token)` 原子
    预占，同一会话同一时刻只允许一个待发回复；预占只在内存，`reserve_ttl` 秒
    仍未提交就自动过期（按失败回落处理，不写 `last_reply`）。旧 token 的延迟
    提交/释放不会污染新状态。

    v0.3.5 的「被无视 → 降频」（`ack_seconds`/`ignore_limit`/`threshold_step`/
    `threshold_max`/`penalty`/`pending_ack`/`ignored_streak`/`observe_message`/
    `reset_ignored`）已于 2026-12-18 整条移除；旧构造关键字仍接受但忽略。
    """

    def __init__(
        self,
        min_interval: float = 20.0,
        cooldown: float = 120.0,
        reserve_ttl: float = 120.0,
        **legacy,
    ) -> None:
        self.min_interval = max(0.0, float(min_interval))
        self.cooldown = max(0.0, float(cooldown))
        self.reserve_ttl = max(0.0, float(reserve_ttl))
        # 旧关键字（ack_seconds / ignore_limit / threshold_step / threshold_max 等）
        # 由 `**legacy` 接住后忽略：升级时旧配置/旧调用方不报错。
        self._states: dict[str, _GateState] = {}

    def _state(self, umo: str) -> _GateState:
        state = self._states.get(umo)
        if state is None:
            state = _GateState()
            self._states[umo] = state
        return state

    def _expire(self, umo: str, now: float) -> None:
        """预占超时未提交 → 视为失败回落，静默清除（不写 `last_reply`）。"""
        state = self._states.get(umo)
        if state is None or state.reserved is None:
            return
        ttl = state.reserved.get("ttl")
        if ttl is None:
            ttl = self.reserve_ttl
        if now - state.reserved.get("at", now) > ttl:
            state.reserved = None

    # ── 放行判定 ────────────────────────────────────────────────────────────

    def block_reason(
        self,
        umo: str,
        now: float,
        *,
        ignore_cooldown: bool = False,
        min_interval: float | None = None,
        token=None,
    ) -> str:
        """不放行的原因；空串表示放行。返回具体原因是为了日志能查。

        `ignore_cooldown=True` 只跳过更宽的冷却，**不跳过 `min_interval`**：
        被点名时（v0.4.0）不该等 4 分钟冷却，但也不能在一句话还没说完时
        连发两条。

        `min_interval` 是本次的覆盖值（v0.4.1 话题续接用）：普通主动接话不传，
        按构造时的全局值；话题内续接传 `thread.min_interval`，比全局的 40 秒短，
        但仍要留出打字与反应时间。

        `token` 只用于判断「这次调用是不是预占者本人」：预占未过期时，只有
        持同一 token 的调用放行；其他调用一律返回「已有待发回复」。不传 token
        时按「无预占」路径检查 `last_reply`。
        """
        self._expire(umo, now)
        state = self._states.get(umo)
        if state is not None and state.reserved is not None:
            if token == state.reserved.get("token"):
                return ""
            return "已有待发回复（等待发送确认）"
        # 只读：不创建 `_states` 条目；从未写过的会话按默认 last_reply=-1e9 算。
        last_reply = state.last_reply if state is not None else -1e9
        limit = self.min_interval if min_interval is None else max(0.0, float(min_interval))
        if now - last_reply < limit:
            return f"距上次开口不足 {limit:.0f}s"
        # 冷却：比 min_interval 更宽的兜底。两者都从**实际出手时刻**起算。
        if ignore_cooldown:
            return ""
        left = self.cooldown - (now - last_reply)
        if self.cooldown > 0 and left > 0:
            return f"冷却中（还剩 {left:.0f}s）"
        return ""

    def reserve(
        self,
        umo: str,
        now: float,
        token,
        *,
        ignore_cooldown: bool = False,
        min_interval: float | None = None,
        ttl: float | None = None,
    ) -> tuple[bool, str]:
        """发送前原子预占：通过返回 `(True, "")`，被拦返回 `(False, 原因)`。

        - 已有任何预占（无论 token 是否相同）→ 拒绝，不重复占位；
        - 否则按 `block_reason(..., token=None)` 检查 `min_interval`/`cooldown`；
        - 通过只写预占 `{token, at}`，**不推进 `last_reply`**；
        - `ttl` 可覆盖本次预占的过期秒数（缺省用 `reserve_ttl`）；过期由
          `_expire` 按失败回落清除，不写 `last_reply`。
        """
        self._expire(umo, now)
        state = self._states.get(umo)
        if state is not None and state.reserved is not None:
            return False, "已有待发回复（等待发送确认）"
        reason = self.block_reason(
            umo,
            now,
            ignore_cooldown=ignore_cooldown,
            min_interval=min_interval,
            token=None,
        )
        if reason:
            return False, reason
        record: dict = {"token": token, "at": float(now)}
        if ttl is not None:
            record["ttl"] = max(0.0, float(ttl))
        # 只在通过、真正要写预占时才创建该会话的状态条目。
        state = self._state(umo)
        state.reserved = record
        return True, ""

    def commit(self, umo: str, now: float, token=None) -> bool:
        """确认回复已发出后提交 `last_reply=now`。

        - 有预占且 `token is None`（@/普通回复路径，不走本会话的预占）：把
          `last_reply` 推进到 `max(last_reply, now)`，**保留 reserved 不 pop**，
          返回 True —— 别人的主动候选还在等自己按 token 提交，不能被这条路径
          顺手清掉预占，同时这次 @ 回复的记账也不能丢（B1 对 token=None 的例外）。
        - 有预占且 `token` 非 None：仅 token 匹配才 pop 并写 `last_reply=now`，
          否则返回 False（旧 token 不污染新状态）；
        - 无预占：`token is None` 兼容 @/普通回复路径，直接写 `last_reply` 并返回
          True（此时才创建状态条目）；带了 token 说明预占已过期/不存在（例如被
          回落清除），返回 False，不写回、也不创建状态条目。
        """
        self._expire(umo, now)
        state = self._states.get(umo)
        if state is not None and state.reserved is not None:
            if token is None:
                state.last_reply = max(state.last_reply, float(now))
                return True
            if state.reserved.get("token") != token:
                return False
            state.reserved = None
            state.last_reply = float(now)
            return True
        if token is not None:
            return False
        # 无预占、token=None：写 last_reply 时才创建状态条目。
        state = self._state(umo)
        state.last_reply = float(now)
        return True

    def release(self, umo: str, token=None) -> bool:
        """未发出/失败时释放预占；不写 `last_reply`。没有匹配的预占返回 False。

        - `token is None`：**强制释放**当前预占（不校验 token）——给清理/测试/兜底
          用；main 的发送失败路径始终传自己的 token，避免误放别人的新预占。
        - `token` 非 None：仅匹配才 pop，不匹配返回 False 且原预占保留。
        - TTL 过期不在这里判断（签名无 `now`）：由 `block_reason`/`reserve`/`commit`
          的 `_expire` 惰性清理；`release` 只按 token 匹配后 pop。
        """
        state = self._states.get(umo)
        if state is None or state.reserved is None:
            return False
        if token is not None and state.reserved.get("token") != token:
            return False
        state.reserved = None
        return True

    def note_reply(self, umo: str, now: float) -> None:
        """直接写 `last_reply`（兼容旧调用/不需要预占的路径）。"""
        state = self._state(umo)
        state.last_reply = float(now)

    def cooldown_left(self, umo: str, now: float) -> float:
        state = self._states.get(umo)
        if state is None:
            return 0.0
        return max(0.0, self.cooldown - (now - state.last_reply))

    def clear(self, umo: str | None = None) -> None:
        if umo is None:
            self._states.clear()
        else:
            self._states.pop(umo, None)

    def prune(self, now: float) -> int:
        """清理过期预占及已过冷却窗口的陈旧条目，返回移除的会话数。"""
        now_val = float(now)
        keep_window = max(self.cooldown, self.min_interval, 0.0)
        if keep_window <= 0.0:
            keep_window = 3600.0
        removed = 0
        for umo in list(self._states.keys()):
            self._expire(umo, now_val)
            st = self._states.get(umo)
            if st is None or st.reserved is not None:
                continue
            if st.last_reply <= -1e9 or (now_val - st.last_reply) > keep_window:
                self._states.pop(umo, None)
                removed += 1
        return removed

    # ── 落盘 ────────────────────────────────────────────────────────────────
    #
    # 频率闸门只落 `last_reply`（转墙钟）：面板改一次配置就 reload 一次，
    # 不保留它的话刚说完话的重载会立刻又能抢一句。
    # 预占 `reserved` 只在内存；旧快照里的 `pending_ack` / `ignored_streak` /
    # `penalty` / `penalty_at` 直接忽略。

    def snapshot(self, clock, now: float | None = None) -> dict:
        if now is not None:
            self.prune(now)
        out: dict[str, dict] = {}
        for umo, st in self._states.items():
            # 只读探测/被拦的 reserve 都不建条目；但释放或过期后会留下
            # 「从未写过 last_reply 且已无预占」的默认条目，这种空壳不落盘。
            if st.last_reply <= -1e9 and st.reserved is None:
                continue
            out[umo] = {"last_reply": clock.wall(st.last_reply)}
        return out

    def restore(self, data: dict, clock, now: float) -> None:
        if not isinstance(data, dict):
            return
        for umo, item in data.items():
            if not isinstance(item, dict):
                continue
            raw = item.get("last_reply")
            if raw is None:
                last_reply = -1e9
            else:
                try:
                    last_reply = clock.mono(float(raw), now)
                except (TypeError, ValueError):
                    continue
            if not math.isfinite(last_reply):
                continue
            # 落在未来的一律 clamp 到「现在」（时钟被改过）
            self._states[str(umo)] = _GateState(last_reply=min(last_reply, now))


DEFAULT_THRESHOLD_LOW = 0.56
DEFAULT_THRESHOLD_HIGH = 0.61


def dynamic_threshold(
    base: float,
    density: float,
    *,
    enable: bool,
    low: float = DEFAULT_THRESHOLD_LOW,
    high: float = DEFAULT_THRESHOLD_HIGH,
) -> float:
    """按群热度调阈值：冷清时更主动（阈值低），热闹时更克制（阈值高）。

    `base` 是用户在界面上填的「基准阈值」；开启动态后它被
    `low`/`high` 之间的插值替代，`density=0` 取 `low`，`density=1` 取 `high`。
    """
    if not enable:
        return max(0.0, min(1.0, float(base)))
    low = max(0.0, min(1.0, float(low)))
    high = max(low, min(1.0, float(high)))
    ratio = max(0.0, min(1.0, float(density)))
    return low + (high - low) * ratio


def format_scores(scores: dict, weights: dict | None = None) -> str:
    """把分数压成一行日志：`rel=8 will=7 soc=6 tim=5 cont=4 → 0.61`。"""
    weights = normalize_weights(weights or DEFAULT_WEIGHTS)
    parts = [
        f"{key[:4]}={clamp_score(scores.get(key, 5.0)):.0f}"
        for key in SCORE_KEYS
    ]
    return f"{' '.join(parts)} → {weighted_score(scores, weights):.2f}"


def normalize_aliases(raw) -> tuple[str, ...]:
    """把配置里的别名整理成去重、长名在前的元组。

    支持逗号/顿号/换行分隔的字符串，也支持列表（WebUI 以后换成列表类型
    不用改代码）。全空返回 DEFAULT_ADDRESS_ALIASES（默认空，即不启用直接点名）。
    """
    if isinstance(raw, str):
        items = re.split(r"[,，、\n;；]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        items = []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        name = str(item or "").strip()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    if not out:
        return DEFAULT_ADDRESS_ALIASES
    return tuple(sorted(out, key=len, reverse=True))


def direct_address(text: str | None, aliases=None) -> tuple[bool, str, str]:
    """这条消息是不是**直接**在叫她（没有 @ 也算）。

    返回 `(是否点名, 命中的别名, 一句话理由)`。纯逻辑，不读事件、不调模型，
    方便自检与 `/调优试判` 复用。

    为什么不能只做「文本里出现别名」：群里聊她（「小助手好可爱」「刚才谁
    说小助手是蓝色的」）远多于叫她。只按出现就回，会把所有关于她的话题都
    变成插嘴。所以要求别名附近有称呼/请求/疑问信号；「蓝色小帮手」例外，
    人格卡里写明了这是雷点，被叫外号要回一句。
    """
    body = str(text or "").strip()
    if not body:
        return False, "", ""
    names = normalize_aliases(aliases)
    # 去掉空白后的整句，用来判「整句只有名字」。
    whole = re.sub(r"[\s\u3000，,。.！!？?~～…、:：;；]+", "", body)
    for alias in names:
        for match in re.finditer(re.escape(alias), body):
            start, end = match.start(), match.end()
            before = body[max(0, start - 6) : start]
            after = body[end : end + 16]
            core_after = after.lstrip(" \t\u3000，,。.！!？?~～…、:：;；")

            if whole == alias:
                return True, alias, f"整句叫「{alias}」"
            if alias in ADDRESS_TEASE_ALIASES:
                return True, alias, f"被叫外号「{alias}」"
            if any(before.endswith(cue) for cue in ADDRESS_PREFIX_CUES):
                return True, alias, f"「{before[-3:]}{alias}」是在找她"

            # 夸奖不是点名：小助手你好可爱 / 小助手真棒。
            if _COMPLIMENT_RE.match(core_after):
                continue

            if any(core_after.startswith(cue) for cue in ADDRESS_SUFFIX_CUES):
                return True, alias, f"「{alias}{core_after[:4]}」是在叫她"
            if "你" in core_after[:6]:
                return True, alias, f"「{alias}…你…」是在叫她"
            if ("？" in after or "?" in after) and "你" in after:
                return True, alias, f"「{alias}…？」是在问她"
            # 「小助手这个怎么弄」：疑问词不在开头，但在很短的距离内。
            if any(
                cue in core_after[:6]
                for cue in ("怎么", "为什么", "啥", "吗", "呢", "是不是")
            ):
                return True, alias, f"「{alias}…{core_after[:4]}」是在问她"
    return False, "", ""


def humanize_delay_ms(
    text: str | None,
    *,
    chars_per_sec: float = 16.0,
    min_ms: float = 350.0,
    max_ms: float = 2500.0,
    jitter: float = 0.2,
    rng=None,
) -> float:
    """按「人打字需要多久」算发送前延迟（毫秒）。

    真人不会在模型吐完字的同一毫秒把消息发出去。延迟与字数相关、有上下限，
    并在区间内抖动，避免每条都精确到同一个值。**不是**为了拖慢链路：默认
    16 字/秒、最多 2.5 秒，对 10~30 字的群聊回复只是几百毫秒到两秒。

    `rng` 可注入（自检用 `random.Random(0)`），默认用模块 random。
    """
    body = "".join(str(text or "").split())
    if not body:
        return 0.0
    speed = max(1.0, float(chars_per_sec))
    base = len(body) / speed * 1000.0
    base = max(max(0.0, float(min_ms)), min(max(0.0, float(max_ms)), base))
    if base <= 0:
        return 0.0
    rand = rng or random
    factor = 1.0 + float(jitter) * (rand.random() * 2.0 - 1.0)
    return max(0.0, base * max(0.0, factor))


def split_long_reply(
    text: str | None,
    *,
    threshold: int = 45,
    max_parts: int = 3,
) -> list[str]:
    """把一段过长的纯文本按标点拆成 2~`max_parts` 段，像真人补一句。

    只做「同一句话不要一条长条」这一件事：
    - 带 URL 的不拆（拆断链接比长消息更糟）；
    - 没有标点的不拆（硬切词更像机器人）；
    - 拆出来的段数不超过 `max_parts`，剩下的并进最后一段。

    返回列表；不需要拆时返回 `[text]`（调用方无需特判）。
    """
    body = str(text or "")
    if not body.strip():
        return [body]
    try:
        limit = max(10, int(threshold))
    except (TypeError, ValueError):
        limit = 45
    try:
        parts_limit = max(2, int(max_parts))
    except (TypeError, ValueError):
        parts_limit = 3
    if len(body) <= limit or re.search(r"https?://|www\.", body, re.I):
        return [body]

    # 先按句末标点切；再按逗号/顿号切，但保持标点在被切句的末尾。
    pieces = [p for p in re.split(r"(?<=[。！？!?…\n])", body) if p]
    if len(pieces) <= 1:
        pieces = [p for p in re.split(r"(?<=[，,、;；])", body) if p]
    if len(pieces) <= 1:
        return [body]

    # 贪心合并，尽量让每段接近 threshold 但不超过太多。
    merged: list[str] = []
    current = ""
    for piece in pieces:
        if current and len(current) + len(piece) > limit:
            merged.append(current)
            current = piece
        else:
            current += piece
    if current:
        merged.append(current)
    if len(merged) <= 1:
        return [body]
    if len(merged) > parts_limit:
        merged = merged[: parts_limit - 1] + ["".join(merged[parts_limit - 1 :])]
    return [part for part in merged if part.strip()]


def format_recent(records, limit_chars: int = 200, mark_last: bool = False) -> str:
    """把最近几条消息拼成判断模型的输入。每条一行，单条截断。

    `records` 每项是 `(昵称, 文本)` 或 `(昵称, 文本, 指向标记)`。
    标记里 `at` / `quote` 为真时加前缀 —— 判断模型据此知道「这条是冲她来的」，
    而不是只能靠 relevance 硬猜。2026-11-30 群聊实测：她接着自己话题时不回，
    因为判断器看不出「有人在接她的话」。

    标记里 `hm`（HH:MM）有值时加时间前缀：模型要能分清「刚发的」和「半小时前的」，
    否则会把凉了的梗当新话题接（qqbridge 实测）。

    `mark_last=True` 时给最后一条加 `← 刚到的`，告诉模型「这轮要回的是它」。
    兼容两元组是给单测与旧调用方留的；缺标记时行为与以前完全一致。
    """
    rows = [row for row in (records or []) if row]
    lines: list[str] = []
    for idx, row in enumerate(rows):
        nickname = row[0]
        text = row[1] if len(row) > 1 else ""
        flags = row[2] if len(row) > 2 and isinstance(row[2], dict) else {}
        body = " ".join(str(text or "").split())
        if not body:
            continue
        if len(body) > limit_chars:
            body = body[:limit_chars] + "…"
        hm = str(flags.get("hm") or "").strip()
        stamp = f"[{hm}] " if hm else ""
        prefix = ""
        at_names = flags.get("at_names") or []
        quote_name = str(flags.get("quote_name") or "").strip()
        quote_text = " ".join(str(flags.get("quote_text") or "").split())
        if flags.get("at"):
            prefix = "⚠️@你 "
        elif flags.get("quote"):
            prefix = "→引用你 "
        elif flags.get("addr"):
            prefix = "🗣️叫你 "
        elif at_names:
            # @ 别人：告诉判断模型「这条是冲别人去的」，别当成对全群发问。
            joined = "、".join(str(name) for name in at_names[:2] if name)
            prefix = f"@{joined} "
        elif quote_name:
            # 引用别人：把被引用的原文带一点，判断模型才看得出来在接谁的话。
            if len(quote_text) > 24:
                quote_text = quote_text[:24] + "…"
            prefix = f"→引用{quote_name}" + (f"「{quote_text}」" if quote_text else "") + " "
        tail = " ← 刚到的" if mark_last and idx == len(rows) - 1 else ""
        lines.append(f"{stamp}{prefix}[{nickname}]: {body}{tail}")
    return "\n".join(lines)

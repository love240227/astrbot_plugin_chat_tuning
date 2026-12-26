"""消息防抖的纯逻辑（不依赖 asyncio、不依赖 AstrBot，方便离线自检）。

## 为什么需要它

群友说话是一串一串的：

    甲：@bot 在吗
    甲：刚发的那个视频
    甲：帮我下一下

不合并的话，框架对第一条就开口，然后对第二、三条再各回一次 —— 三条回复、
每一条都只看半句话。真人不会这样。

## 合并策略

- **开一个窗口**：某条「唤醒消息」（@bot / 被回复 / 唤醒词）进来后开始计时；
- **窗口内继续来的消息**并入同一个缓冲，窗口**顺延**（因为人还在说）；
- **顺延有上限**（`max_wait`）：有人连发二十条时不能永远等下去；
- **窗口到点才放行**，把缓冲里的文本按顺序拼起来当成一句话交给模型。

## 为什么只合并「唤醒之后」的消息

没被 @ 的消息本来就不该让机器人开口。它唯一的用处是「补上下文」——
比如 @bot 之后紧接着的那两句。所以只有同一个人的缓冲已经打开时才收它们。

## 为什么要记 `count`

合并后要告诉模型「这是连着发的 N 条」，否则它会把三句话读成一整段长句，
回复也跟着变得又长又正式 —— 那正是「像群友」的反面。

## 合并要带说话人（v0.5.x 起按发送者分桶）

v0.5.x（2026-12-18 第一批）起窗口键是 `(umo, sender_id)`：只合并同一个人的连发，
别人不并入也不续期；多个发送者同时 @ 各自一个桶、各自放行。

缓冲里仍存 `(昵称, 文本)`，多条时渲染成「昵称：内容」；单条保持原样。
去重也按 `(昵称, 文本)`：同一个人重复投递同一句要丢，**不同人说同一句是复读，
必须都留着**（原来的纯文本去重会把第二个人的话吃掉）。
旧快照里多人合并在同一窗口的先例（2026-12-01 18:56 贝利亚与傻呱damn 相隔 1.5 秒
被并成一条）由 restore 按旧格式迁移为一个桶；旧多人文本与 `describe_merge`
的多人分支保留只作兼容，新窗口不再产生多人合并。

## 动态时间窗（v0.3.4，默认开）

固定 2.5 秒对两类话都不合适：

- **短句**（「在吗」「那个视频」）多半还没说完，2.5 秒就把窗口放行，
  后面半句只能各自回一次 —— 这正是防抖要解决的问题；
- **整句**（带「。」「！」「？」或已经很长）大概率说完了，还等 2.5 秒
  纯属迟钝。

所以按缓冲里**最后一条**的形状缩放窗口：

| 形状 | 有效窗口 |
|---|---|
| ≥ `long_chars` 字，或以 `。！？!?` 结尾 | `window × long_factor`（最低 `min_window`） |
| ≤ `short_chars` 字，或以 `，、,~～…` 结尾 | `window × short_factor` |
| 其它 | `window` |

`opened + max_wait` 的硬上限不变：动态窗只改「对方停手了」这一侧的判定。

## 合并元数据

`_Buf` 里 `items` 旁边并列一份 `meta`（每项 `{sender_id, message_id, ts, at}`），
由 `open/add` 同步追加。`ts` 是单调钟（引用锚点/排序用），`at` 是该条消息的
本地 naive ISO 秒（墙钟，取 `message_obj.timestamp`，缺/坏由调用方回退到达时刻）。
`last_message_id()` 取最后一个非空 id；快照带上 `meta`，旧快照没有就补空 dict，
缺 `at` 时为空串（恢复不编造时刻）。

`take_bucket` 额外返回 `batch_items`：与最终进入合并文本的保留项一一对应
（`_kept_items` 与 `merge_items` 同源），含
`sender_name/sender_id/message_id/text/at/source="debounce"`，只用于事件上的
`_chat_tuning_batch_v2` 契约（仅内存，不落盘、不进快照）。

## 窗口的生命周期

- **holder 被取消**（reload / 任务取消）时窗口不能留在表里：`main._debounce`
  用 `try/finally` 保证「还是我持有的窗口」一定被 drop，否则下一条唤醒消息
  会把它当成活窗口合并进去，而旧 holder 已经不会再 `take`。
- **到达看门狗**：新唤醒消息进来时，如果窗口已开超过 `max_wait + 2s`，
  说明 holder 已经不在了（活 holder 的窗口不会开这么久），直接丢弃重开。
- **桶数上限** `max_sessions`：活跃桶总数超过上限（同会话多发送者也各算一个桶）时，
  淘汰 `opened` 最早的那个桶；log debug 只记数量，不输出会话/发送者 id。
- **令牌**：每个桶有全局单调自增的 `token`（从 1 开始），`open()` 与 `restore()`
  都分配新 token。`take_bucket`/`drop`/`claim` 带 token 时必须匹配，旧 holder 的
  延迟结算绝不污染同人后来新开的桶；被取走/淘汰的桶不在活跃表里，下一条消息开新桶。
- **升级** `boost()`：同人后到的 `@`/点名/引用把桶标成 `boosted=True`，
  `should_flush` 立即为真、`remaining` 为 0；`opened` 不变（日志可看真实等待）。
- **恢复**：holder 一律清空（旧事件对象已随旧实例销毁），boosted=False，token 重新分配。
  旧快照 `{umo: {...}}` 按第一条非空 `meta.sender_id` 迁移为 `(umo, sender_id)` 一个桶。

## 入站去重

`SeenMessages` 按 `(umo, message_id)` 记一个有界 TTL 表，OneBot 重推同一事件时由
main 在入站处判重并忽略；空 `message_id` 不记录（调用方退回 event_id）。
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# 单个窗口最多保留多少条。正常连发远小于这个数；留上限是为了兜住
# 「holder 丢失、窗口永远没人取」的异常路径（2026-11-30 审计 P0-1）：
# 那种情况下缓冲会随消息无限增长，越积越吃内存。
_MAX_TEXTS = 50


@dataclass
class _Buf:
    # (昵称, 文本)。昵称可能为空：热重载恢复的旧快照、或取不到发送者时。
    items: list[tuple[str, str]] = field(default_factory=list)
    # 与 `items` 一一对应的元数据：{sender_id, message_id, ts(monotonic)}。
    # 只用于「引用锚点」与排查；不参与合并文本的生成。
    meta: list[dict] = field(default_factory=list)
    opened: float = 0.0
    last: float = 0.0
    # 谁先开的窗口（事件 id）。放行时只有它能继续走 LLM，
    # 别的都已经 `should_call_llm(True)` 压掉了。
    holder: str = ""
    # 桶属于哪个发送者（与键 `(umo, sender_id)` 的第二项一致）。
    sender_id: str = ""
    # 全局单调自增的桶令牌（从 1 开始）。take/drop/claim 用它核对归属，
    # 旧 holder 的延迟结算不会碰到后来新开的同人桶。
    token: int = 0
    # 同人后到的 @/点名/引用把窗口升级成立即放行（见 `boost()`）。
    boosted: bool = False
    # 媒体插队等「立刻到点」的临时标记（见 `force_flush()`）。只改 last，
    # 不倒拨 opened；不落盘（恢复时 False），让 opened_at / waited_ms 保持真实。
    forced: bool = False

    @property
    def count(self) -> int:
        return len(self.items)


def _has_text(text) -> bool:
    """文本是否有非空白内容（纯空白不产生条目）。"""
    return text is not None and bool(str(text).strip())


def _append_item(
    buf: _Buf,
    name: str,
    text: str,
    now: float,
    sender_id: str,
    message_id: str,
    at: str = "",
) -> None:
    """往缓冲里追加一条文本 + 一条元数据，并同步裁剪到 `_MAX_TEXTS`。

    `items` 与 `meta` 必须保持一一对应：引用锚点取的是最后一条的 message_id，
    少一条就指错人。裁剪也一起裁。`at` 是该条的本地 naive ISO 秒（可空串）。
    """
    buf.items.append((name, text))
    buf.meta.append(
        {
            "sender_id": str(sender_id or ""),
            "message_id": str(message_id or ""),
            "ts": now,
            "at": "" if at is None else str(at),
        }
    )
    excess = len(buf.items) - _MAX_TEXTS
    if excess > 0:
        del buf.items[:excess]
        del buf.meta[:excess]


def _last_message_id(buf: _Buf) -> str:
    """桶里最后一条非空 message_id；没有返回空串。"""
    for item in reversed(buf.meta):
        if isinstance(item, dict):
            mid = str(item.get("message_id") or "")
            if mid:
                return mid
    return ""


class Debouncer:
    """按 `(umo, sender_id)` 维护「正在攒的那一串消息」。

    `now` 一律由调用方传入（`time.monotonic()`），这样自检里能精确控制时间，
    不用 sleep 到真的过 2.5 秒。
    """

    def __init__(
        self,
        window: float = 2.5,
        max_wait: float = 8.0,
        dynamic: bool = True,
        short_chars: int = 6,
        long_chars: int = 24,
        short_factor: float = 1.3,
        long_factor: float = 0.35,
        min_window: float = 0.6,
        max_sessions: int = 200,
    ) -> None:
        self.window = max(0.0, float(window))
        self.max_wait = max(self.window, float(max_wait))
        # 动态时间窗：短句/逗号结尾多等一会儿，长句/句号结尾少等一会儿。
        # `window <= 0` 时退化成固定 0（防抖本身被关掉），不启用下限。
        self.dynamic = bool(dynamic)
        self.short_chars = max(0, int(short_chars))
        self.long_chars = max(self.short_chars + 1, int(long_chars))
        self.short_factor = max(0.0, float(short_factor))
        self.long_factor = max(0.0, float(long_factor))
        self.min_window = max(0.0, float(min_window))
        # 同时打开的会话数上限。正常远小于这个数；留上限是为了兜住
        # 「holder 丢失、窗口永远没人取」时 `_bufs` 键无限增长的异常路径。
        self.max_sessions = max(1, int(max_sessions))
        # 活跃桶：键是 (umo, sender_id)，sender_id 统一 str(sender_id or "")。
        self._bufs: dict[tuple[str, str], _Buf] = {}
        # 桶令牌的全局计数器。只增不减（clear/restore 也不回退），
        # 保证旧 token 永远不会和之后新开的桶撞上。
        self._token_seq = 0

    # ── 内部：键 / 查找 / 令牌 / 淘汰 ─────────────────────────────────────────

    @staticmethod
    def _norm_sender(sender_id) -> str:
        return str(sender_id or "")

    def _key(self, umo: str, sender_id) -> tuple[str, str]:
        return (umo, self._norm_sender(sender_id))

    def _at(self, umo: str, sender_id) -> _Buf | None:
        """按精确键取桶（sender_id 不做 None 特判；None 等同空串）。"""
        return self._bufs.get(self._key(umo, sender_id))

    def _resolve_key(self, umo: str, sender_id=None) -> tuple[str, str] | None:
        """查询用：省略 sender_id 时只在「该 umo 恰好一个活跃桶」才返回其键。"""
        if sender_id is not None:
            key = self._key(umo, sender_id)
            return key if key in self._bufs else None
        found: tuple[str, str] | None = None
        for key in self._bufs:
            if key[0] != umo:
                continue
            if found is not None:
                return None  # 多个发送者的桶并存 → 不猜
            found = key
        return found

    def _resolve(self, umo: str, sender_id=None) -> _Buf | None:
        """查询用：省略 sender_id 时只在「该 umo 恰好一个活跃桶」才指向它。"""
        key = self._resolve_key(umo, sender_id)
        return self._bufs.get(key) if key is not None else None

    def _new_token(self) -> int:
        self._token_seq += 1
        return self._token_seq

    def _evict_oldest(self) -> bool:
        """淘汰 opened 最早的一个桶。日志只打数量，不输出会话/发送者 id。"""
        if not self._bufs:
            return False
        oldest_key = min(self._bufs, key=lambda key: self._bufs[key].opened)
        self._bufs.pop(oldest_key, None)
        logger.debug(
            "[debounce] 活跃桶数超过上限 %d，丢弃最早打开的桶", self.max_sessions
        )
        return True

    # ── 状态查询 ────────────────────────────────────────────────────────────

    def is_open(self, umo: str, sender_id=None) -> bool:
        return self._resolve(umo, sender_id) is not None

    def count(self, umo: str, sender_id=None) -> int:
        buf = self._resolve(umo, sender_id)
        return buf.count if buf else 0

    def holder(self, umo: str, sender_id=None) -> str:
        buf = self._resolve(umo, sender_id)
        return buf.holder if buf else ""

    def token_at(self, umo: str, sender_id=None) -> int:
        """当前桶的令牌；没有（或有多个且没给 sender_id）返回 0。"""
        buf = self._resolve(umo, sender_id)
        return buf.token if buf else 0

    def opened_at(self, umo: str, sender_id=None) -> float:
        """窗口是什么时候开的（monotonic）。没窗口返回 0.0。

        只读访问器，给「到达看门狗」判断 holder 是不是已经不在了：
        活 holder 的窗口不会开到超过 `max_wait + 2`。
        """
        buf = self._resolve(umo, sender_id)
        return buf.opened if buf else 0.0

    def last_message_id(self, umo: str, sender_id=None) -> str:
        """窗口里最后一条**有 id** 的消息 id。没有就返回空串。

        引用锚点要用它，而不是 `event.message_obj.message_id`（那是开窗的第一条）：
        合并后回复的是整串话，指向最后一条才和正文对得上。
        从后往前找非空 id：最后一条恰好没有 id 时，退到前一条也比指回第一条强。
        """
        buf = self._resolve(umo, sender_id)
        return _last_message_id(buf) if buf else ""

    def effective_window(self, umo: str, sender_id=None) -> float:
        """当前窗口的**有效**等待时长（秒）。没窗口返回 0.0。

        给日志与「调优状态」指令展示用；真正的判定在 `should_flush`。
        """
        buf = self._resolve(umo, sender_id)
        return self._effective_window(buf) if buf else 0.0

    def _effective_window(self, buf: _Buf) -> float:
        """按缓冲最后一条的形状算出这一窗该等多久。

        优先级：长句/句末标点 → 短句/逗号结尾 → 固定 `window`。
        `min_window` 只托住「缩短」那一侧；放大的短句仍受 `max_wait` 截断。
        """
        if not self.dynamic or self.window <= 0:
            return self.window
        text = ""
        for _, item_text in reversed(buf.items):
            text = str(item_text or "").strip()
            if text:
                break
        if not text:
            return self.window
        if len(text) >= self.long_chars or text.endswith(("。", "！", "？", "!", "?")):
            return max(self.min_window, self.window * self.long_factor)
        if len(text) <= self.short_chars or text.endswith(("，", "、", ",", "~", "～", "…")):
            return self.window * self.short_factor
        return self.window

    def should_flush(self, umo: str, sender_id, now: float) -> bool:
        """同人桶是否到点。`boosted` 或 `forced` 的桶立即为真，不再看时间。

        `last + 有效窗` 是「对方停手了」，`opened + max_wait` 是「不能再等了」。
        两者取较早的那个 —— 一直发的人也要被截断。
        有效窗按最后一条的形状动态缩放（见 `_effective_window`）。
        """
        buf = self._at(umo, sender_id)
        if buf is None:
            return False
        if buf.boosted or buf.forced:
            return True
        return now >= min(
            buf.last + self._effective_window(buf), buf.opened + self.max_wait
        )

    def remaining(self, umo: str, sender_id, now: float) -> float:
        """同人桶还要等多久（秒）。没有桶或已升级/强制放行 → 0.0。"""
        buf = self._at(umo, sender_id)
        if buf is None:
            return 0.0
        if buf.boosted or buf.forced:
            return 0.0
        return max(
            0.0,
            min(buf.last + self._effective_window(buf), buf.opened + self.max_wait)
            - now,
        )

    def texts(self, umo: str, sender_id=None) -> tuple[str, ...]:
        """桶里已经攒下的文本（不含昵称），按到达顺序。

        给「判官预筛」看**合并后的批次**：判官是一次一条地判断，但真要接的
        是这一整批话；只要批里有字就不该被预筛拦掉。
        """
        buf = self._resolve(umo, sender_id)
        return tuple(text for _, text in buf.items) if buf else ()

    # ── 变更 ────────────────────────────────────────────────────────────────

    def open(
        self,
        umo: str,
        text: str,
        event_id: str,
        now: float,
        name: str = "",
        *,
        sender_id: str = "",
        message_id: str = "",
        at: str = "",
        boosted: bool = False,
    ) -> int:
        """开一个桶并返回其 token（同键已有活跃桶则视为 add，返回原 token）。"""
        key = self._key(umo, sender_id)
        existing = self._bufs.get(key)
        if existing is not None:
            self.add(
                umo,
                text,
                now,
                name,
                sender_id=sender_id,
                message_id=message_id,
                at=at,
                boosted=boosted,
            )
            return existing.token
        # 活跃桶总数上限（多发送者也算桶）：淘汰 opened 最早的一个桶。
        # 只在新开桶时触发；`add` 路径不受影响。
        while len(self._bufs) >= self.max_sessions:
            if not self._evict_oldest():
                break
        buf = _Buf(
            opened=now,
            last=now,
            holder=event_id,
            sender_id=self._norm_sender(sender_id),
            token=self._new_token(),
            boosted=bool(boosted),
        )
        if _has_text(text):
            _append_item(buf, name, text, now, sender_id, message_id, at)
        self._bufs[key] = buf
        return buf.token

    def add(
        self,
        umo: str,
        text: str,
        now: float,
        name: str = "",
        *,
        sender_id: str = "",
        message_id: str = "",
        at: str = "",
        boosted: bool = False,
    ) -> bool:
        """往同 (umo, sender_id) 的活跃桶里补一条；没有这个桶返回 False。

        `boosted=True` 把桶升级为立即放行（同人后到的 @/点名/引用）。
        """
        buf = self._bufs.get(self._key(umo, sender_id))
        if buf is None:
            return False
        if _has_text(text):
            _append_item(buf, name, text, now, sender_id, message_id, at)
        buf.last = now
        if boosted:
            buf.boosted = True
        return True

    def boost(self, umo: str, sender_id) -> bool:
        """把同人桶升级为「立即结算」。不改 opened（日志能看到真实等待）。"""
        buf = self._at(umo, sender_id)
        if buf is None:
            return False
        buf.boosted = True
        return True

    def claim(self, umo: str, sender_id, event_id: str, token=None) -> bool:
        """给「无主桶」指定新的 holder。

        只有 `holder` 为空（热重载恢复出来的窗口，旧事件对象已随上一个实例销毁）
        才能被接手；已有主返回 False，避免抢走别人正在等的窗口。
        token 不为 None 时还必须与当前桶的令牌匹配（旧 token 不能接手新桶）。
        """
        buf = self._at(umo, sender_id)
        if buf is None or buf.holder:
            return False
        if token is not None and buf.token != token:
            return False
        buf.holder = event_id
        return True

    def take_bucket(self, umo: str, sender_id=None, token=None) -> dict | None:
        """取走同人桶，返回结算所需的全部字段；桶不在或 token 不匹配返回 None。

        `sender_id=None` 时仅在「该 umo 恰好一个活跃桶」才取（与查询同口径，
        不把 None 归一成空串而误弹 sender_id="" 的桶）；显式传入（含 ""）
        则按精确键取。
        旧 token 绝不弹掉新桶：桶被取走后就不在活跃表里，下一条消息会开新桶、
        拿新 token。`waited_ms` 用模块的 `time.monotonic()` 与桶的 `opened`
        计算（两者同为 monotonic 时间基）。`speakers` 优先按 meta 中不同
        非空 sender_id 计数，meta 全空时才回退 `merge_items` 的统计。
        """
        if sender_id is None:
            key = self._resolve_key(umo, None)
        else:
            key = self._key(umo, sender_id)
        if key is None:
            return None
        buf = self._bufs.get(key)
        if buf is None:
            return None
        if token is not None and buf.token != token:
            return None
        self._bufs.pop(key, None)
        kept = _kept_items(buf.items, buf.meta)
        text, count, speakers = _render_kept(kept)
        meta_senders = {
            str(row.get("sender_id") or "").strip()
            for row in buf.meta
            if isinstance(row, dict)
            and str(row.get("sender_id") or "").strip()
        }
        if meta_senders:
            speakers = len(meta_senders)
        # 与合并文本同源的发布用条目：只含最终保留项，空白/紧邻重复不入。
        batch_items = [
            {
                "message_id": str(row.get("message_id") or ""),
                "sender_id": str(row.get("sender_id") or ""),
                "sender_name": name,
                "text": text,
                "at": "" if row.get("at") is None else str(row.get("at") or ""),
                "source": "debounce",
            }
            for _, name, text, row in kept
        ]
        return {
            "text": text,
            "count": count,
            "speakers": speakers,
            "last_message_id": _last_message_id(buf),
            "token": buf.token,
            "items": list(buf.items),
            "batch_items": batch_items,
            "waited_ms": max(
                0.0, (time.monotonic() - float(buf.opened)) * 1000.0
            ),
        }

    def take(self, umo: str, sender_id=None, *, token=None) -> tuple[str, int, int]:
        """take_bucket 的兼容包装，返回 (合并后的文本, 条数, 说话人数)。

        直接委托 take_bucket：sender_id 省略时只在「该会话恰好一个活跃桶」才取；
        桶不存在 / 有多个桶没指定发送者 / token 不匹配 → ("", 0, 0)。
        """
        res = self.take_bucket(umo, sender_id, token=token)
        if res is None:
            return "", 0, 0
        return res["text"], res["count"], res["speakers"]

    def drop(self, umo: str, sender_id=None, *, token=None) -> bool:
        """丢掉桶（插件卸载、会话清空、mute、holder 取消时用）。

        `sender_id=None` 丢该会话所有桶（mute 等）；否则只丢该发送者的桶。
        `token` 不为 None 时还须匹配，否则不删。返回是否真的删掉了至少一个桶。
        """
        if sender_id is None:
            keys = [
                key
                for key, buf in self._bufs.items()
                if key[0] == umo and (token is None or buf.token == token)
            ]
        else:
            key = self._key(umo, sender_id)
            buf = self._bufs.get(key)
            if buf is None or (token is not None and buf.token != token):
                return False
            keys = [key]
        removed = False
        for key in keys:
            if self._bufs.pop(key, None) is not None:
                removed = True
        return removed

    def force_flush(self, umo: str, sender_id, now: float) -> None:
        """把同人桶推成「立刻到点」。

        用在「带媒体的消息插进来了」：那条合并不了、必须原样放行，
        但如果前面已经攒了两句话，不能让它排在后面才发 ——
        顺序会乱（先回后两段、再回附件）。只动这个发送者自己的桶：
        推进 `last` 并置 `forced`，**不倒拨 opened**（opened_at / waited_ms 保持真实）。
        """
        buf = self._at(umo, sender_id)
        if buf is None:
            return
        buf.last = now
        buf.forced = True

    def open_sessions(self) -> int:
        """当前有几个会话正在攒消息（distinct umo；给状态指令用）。"""
        return len({key[0] for key in self._bufs})

    def open_buckets(self) -> int:
        """当前活跃桶总数（同会话多发送者各算一个桶）。"""
        return len(self._bufs)

    def clear(self) -> None:
        # 令牌计数器不回退：清空后新开的桶 token 仍然递增，旧 token 不会复活。
        self._bufs.clear()

    # ── 落盘（热重载/重启前保住「正在攒的那一串」）──────────────────────────
    #
    # 为什么这件事重要：面板改一个配置项 ⇒ 框架 reload ⇒ 本插件 terminate
    # 再重新 initialize。`terminate` 里原来的 `self.deb.clear()` 会把
    # **窗口内还没放行的消息直接丢掉**，用户看到的是「刚改完配置，那几条没回」。
    #
    # `clock` 负责 monotonic ↔ 墙钟的换算（见 `core/persist.py` 的说明）：
    # monotonic 零点随进程变，直接存会变成「未来」或「很久以前」。

    def snapshot(self, clock) -> dict:
        """导出所有活跃桶。时间一律转成墙钟；格式 2（按 (umo, sender_id) 分桶）。"""
        buckets: list[dict] = []
        for (umo, sender_id), buf in self._bufs.items():
            # `meta` 与 `items` 按位置对齐：元数据缺失的位置补空 dict，
            # 这样 restore 端不需要猜长度。
            meta: list[dict] = []
            for index in range(len(buf.items)):
                raw = (
                    buf.meta[index]
                    if index < len(buf.meta) and isinstance(buf.meta[index], dict)
                    else {}
                )
                try:
                    ts = clock.wall(float(raw.get("ts") or buf.last))
                except (TypeError, ValueError):
                    ts = clock.wall(buf.last)
                meta.append(
                    {
                        "sender_id": str(raw.get("sender_id") or ""),
                        "message_id": str(raw.get("message_id") or ""),
                        "ts": ts,
                        "at": (
                            ""
                            if raw.get("at") is None
                            else str(raw.get("at") or "")
                        ),
                    }
                )
            buckets.append(
                {
                    "umo": umo,
                    "sender_id": sender_id,
                    # [[昵称, 文本], ...]；旧快照的 texts 格式由 restore 兼容。
                    "items": [[name, text] for name, text in buf.items],
                    "meta": meta,
                    "opened": clock.wall(buf.opened),
                    "last": clock.wall(buf.last),
                    # holder 不落盘：旧事件对象不能跨实例恢复。
                    # token 也不落盘（restore 重新分配）；boosted / forced 恢复时一律 False。
                }
            )
        return {"format": 2, "buckets": buckets}

    def restore(
        self, data: dict, clock, now: float, ttl: float, dropped: list[str]
    ) -> None:
        """灌回桶，兼容 format=2 与旧 `{umo: {...}}` 快照。

        - 过期（`now - last > ttl`）→ 记进 dropped，不恢复；时间 clamp 不落未来；
        - 截尾到 `_MAX_TEXTS`；holder 一律清空，boosted / forced 一律 False，
          token 用当前计数器重新分配（旧 token 作废）；
        - format=2 里重复的 `(umo, sender_id)`：保留先出现的桶，重复条目跳过
          并写一条不含 id 的 dropped 说明（不静默覆盖）；
        - 旧格式按第一条非空 `meta.sender_id` 迁到一个 `(umo, sender_id)` 桶，
          旧多人窗口的文本原样保留；
        - 坏条目跳过，不抛异常。
        """
        if not isinstance(data, dict):
            return
        raw_buckets = data.get("buckets")
        if data.get("format") == 2 and isinstance(raw_buckets, list):
            seen_keys: set[tuple[str, str]] = set()
            for raw in raw_buckets:
                if not isinstance(raw, dict):
                    continue
                umo = raw.get("umo")
                if not isinstance(umo, str) or not umo:
                    continue
                sender_id = self._norm_sender(raw.get("sender_id"))
                key = (umo, sender_id)
                if key in seen_keys:
                    # 说明不含 umo / sender_id（可能含群号/QQ 号）。
                    dropped.append("重复的窗口键：保留先出现的桶，跳过重复")
                    continue
                items, meta = _restore_items_and_meta(raw)
                if not items:
                    continue
                if self._restore_entry(
                    umo,
                    sender_id,
                    items,
                    meta,
                    raw,
                    clock,
                    now,
                    ttl,
                    dropped,
                ):
                    seen_keys.add(key)
            return
        # 旧格式（或 format/buckets 是垃圾值）：{umo: {...}}，一个旧窗口迁成一个桶。
        # 旧多人窗口按第一条非空 meta.sender_id 认发送者，文本按原样保留。
        for umo, raw in data.items():
            if not isinstance(umo, str) or not umo:
                continue
            if umo in ("format", "buckets"):
                continue
            if not isinstance(raw, dict):
                continue
            items, meta = _restore_items_and_meta(raw)
            if not items:
                continue
            sender_id = ""
            for row in meta:
                if isinstance(row, dict):
                    raw_sid = row.get("sender_id")
                    sid = "" if raw_sid is None else str(raw_sid)
                    if sid.strip():
                        sender_id = sid
                        break
            self._restore_entry(
                umo, sender_id, items, meta, raw, clock, now, ttl, dropped
            )

    def _restore_entry(
        self,
        umo: str,
        sender_id: str,
        items: list[tuple[str, str]],
        meta: list[dict],
        raw: dict,
        clock,
        now: float,
        ttl: float,
        dropped: list[str],
    ) -> bool:
        """把一个快照条目还原为活跃桶（holder 清空、token 重新分配）。

        返回是否真的恢复了一个桶（坏条目/过期返回 False）。
        """
        try:
            opened = clock.mono(float(raw.get("opened") or 0), now)
            last = clock.mono(float(raw.get("last") or 0), now)
        except (TypeError, ValueError):
            return False
        if not (math.isfinite(opened) and math.isfinite(last)):
            return False
        # 用 `last` 判过期：`last` 是「对方最后一次说话」，它才是窗口的真实锚点。
        # 十分钟前的三条消息现在补回给模型，它会把那当成「正在说的话」。
        if now - last > ttl:
            dropped.append(
                f"{umo}：窗口内 {len(items)} 条消息已过期"
                f"（{now - last:.0f}s > {ttl:.0f}s），丢弃"
            )
            return False
        # 时间戳不能落在未来（时钟被改过 / 存盘时用了别的时间基）
        opened = min(opened, now)
        last = min(last, now)
        # ⚠️ **不恢复 holder**：旧事件对象已经随上一个实例销毁，恢复它会让
        # 新实例以为「有人在等这个窗口」，之后所有唤醒消息都走「合并进窗口」
        # 分支、被 `should_call_llm(True)` 永久吞掉（2026-11-30 审计 P0-1）。
        # 恢复出来的桶是无主的，下一条唤醒消息通过 `claim()` 接手。
        # boosted / forced 也按新桶处理（恢复桶一律 False），token 重新分配使旧 token 作废。
        if len(items) > _MAX_TEXTS:
            items = items[-_MAX_TEXTS:]
            meta = meta[-_MAX_TEXTS:]
        for row in meta:
            if not isinstance(row, dict):
                continue
            try:
                row["ts"] = min(
                    clock.mono(float(row.get("ts") or last), now), now
                )
            except (TypeError, ValueError):
                row["ts"] = min(last, now)
        self._bufs[(umo, sender_id)] = _Buf(
            items=items,
            meta=meta,
            opened=opened,
            last=last,
            holder="",
            sender_id=sender_id,
            token=self._new_token(),
            boosted=False,
            forced=False,
        )
        # 恢复期间也守住活跃桶总数上限（快照被手工放大/旧文件超限时）。
        while len(self._bufs) > self.max_sessions:
            if not self._evict_oldest():
                break
        return True


def _restore_items_indexed(item: dict) -> tuple[list[tuple[str, str]], list[int]]:
    """把快照里的一条窗口还原成 (昵称, 文本)，并返回每条在原始序列里的下标。

    兼容三种历史格式：`items: [[name, text]]`（新）、`items: [{"name","text"}]`、
    `texts: ["文本"]`（2026-12-01 之前的旧快照，没有昵称）。
    坏数据（items 不是列表/元组）按空处理，不让字符串被逐字符拆成消息。
    纯空白条目跳过；返回的下标供 meta 按**原始位置**同步过滤。
    """
    raw = item.get("items")
    if raw is None:
        texts = item.get("texts")
        raw = [["", str(x)] for x in texts] if isinstance(texts, (list, tuple)) else []
    if not isinstance(raw, (list, tuple)):
        raw = []
    out: list[tuple[str, str]] = []
    indices: list[int] = []
    for index, pair in enumerate(raw or []):
        if isinstance(pair, dict):
            name, text = str(pair.get("name") or ""), str(pair.get("text") or "")
        elif isinstance(pair, (list, tuple)) and len(pair) >= 2:
            name, text = str(pair[0] or ""), str(pair[1] or "")
        elif isinstance(pair, str):
            name, text = "", pair
        else:
            continue
        if _has_text(text):
            out.append((name, text))
            indices.append(index)
    return out, indices


def _restore_items(item: dict) -> list[tuple[str, str]]:
    """把快照里的一条窗口还原成 (昵称, 文本)（只返回条目，不含下标）。"""
    return _restore_items_indexed(item)[0]


def _restore_meta(item: dict, count: int) -> list[dict]:
    """把快照里的 `meta` 还原成与 `items` 等长的列表。

    旧快照（没有 `meta` 字段）一律补空 dict —— 引用锚点退化成「取不到 id」，
    比读错一条别人的消息好。`ts` 在这里原样保留（存的是墙钟），
    由 `restore()` 统一换算回当前进程的 monotonic。
    """
    raw = item.get("meta")
    rows: list[dict] = []
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, dict):
                rows.append(
                    {
                        "sender_id": str(entry.get("sender_id") or ""),
                        "message_id": str(entry.get("message_id") or ""),
                        "ts": entry.get("ts"),
                        "at": (
                            ""
                            if entry.get("at") is None
                            else str(entry.get("at") or "")
                        ),
                    }
                )
            else:
                rows.append({})
    rows = rows[:count]
    rows.extend({} for _ in range(count - len(rows)))
    return rows


def _restore_items_and_meta(item: dict) -> tuple[list[tuple[str, str]], list[dict]]:
    """还原 items，并按**原始下标**同步过滤 meta（空白条目的 meta 一起丢）。

    不能先把 items 过滤到 N 条、再从 meta 头部截 N 条：`m1 文本 / m2 纯空白 /
    m3 文本` 会把 m2 的 meta 配给 m3，引用锚点就指向了被丢弃的空白消息。
    meta 缺失的位置由 `_restore_meta` 补空 dict；没有被保留条目使用的尾部
    meta 不再读取。
    """
    items, indices = _restore_items_indexed(item)
    if not items:
        return [], []
    full_meta = _restore_meta(item, indices[-1] + 1)
    meta = [full_meta[index] if index < len(full_meta) else {} for index in indices]
    return items, meta


def _kept_items(
    items: list[tuple[str, str]], meta: list[dict] | None = None
) -> list[tuple[int, str, str, dict]]:
    """按合并展示口径挑出保留项：`[(原始下标, 昵称, 文本, meta)]`。

    `merge_items`（展示文本/旧计数）与 `take_bucket`（`batch_items`）共用这一份，
    保证 `_chat_tuning_batch_v2.items` 与最终合并文本的保留项同源：

    - 昵称/文本按空白归一（与旧 `merge_items` 一致）；
    - 空白文本不产项；
    - 紧邻的「同昵称 + 同文本」只留第一条（不同人说同一句仍保留）。

    下标是原始 `items` 的下标；meta 缺失/不是 list 时按空 dict 处理，这样空白
    条目/去重条目被丢弃后 meta 不会错位。
    """
    out: list[tuple[int, str, str, dict]] = []
    rows = meta if isinstance(meta, (list, tuple)) else []
    for index, pair in enumerate(items or []):
        if isinstance(pair, (list, tuple)) and len(pair) >= 2:
            raw_name, raw_text = pair[0], pair[1]
        elif isinstance(pair, str):
            raw_name, raw_text = "", pair
        else:
            continue
        name = " ".join(str(raw_name or "").split())
        text = " ".join(str(raw_text or "").split())
        if not text:
            continue
        if out and out[-1][1] == name and out[-1][2] == text:
            continue
        row = (
            rows[index]
            if index < len(rows) and isinstance(rows[index], dict)
            else {}
        )
        out.append((index, name, text, row))
    return out


def _render_kept(kept: list[tuple[int, str, str, dict]]) -> tuple[str, int, int]:
    """把 `_kept_items` 的保留项拼成 (文本, 条数, 说话人数)。"""
    if not kept:
        return "", 0, 0
    speakers = len({name for _, name, _, _ in kept if name})
    if len(kept) == 1:
        return kept[0][2], 1, max(speakers, 1)
    lines = [
        f"{name}：{text}" if name else text
        for _, name, text, _ in kept
    ]
    return "\n".join(lines), len(kept), max(speakers, 1)


def merge_items(items: list[tuple[str, str]]) -> tuple[str, int, int]:
    """把 (昵称, 文本) 拼成一段。返回 (文本, 条数, 说话人数)。

    **换行分隔**，不拼成一整行：模型看到「三行」还是「一长句」直接决定它回得短还是长。
    多条时每行带「昵称：」前缀；单条保持原样（普通 @ 消息不该突然多出个前缀）。

    去重只去「同一人、同一句、紧挨着」的重复投递。不同人说同一句话必须都留着：
    2026-12-01 两个人复制同一段夸夸，旧的纯文本去重会把第二个人的话吃掉。
    """
    return _render_kept(_kept_items(items))


def merge_texts(texts: list[str]) -> str:
    """旧接口：只有文本、没有昵称（保留给测试与旧调用方）。"""
    return merge_items([("", str(t or "")) for t in texts])[0]


def describe_merge(count: int, speakers: int = 1) -> str:
    """给模型的提示：这是合并过的。`count <= 1` 返回空串（没合并就别说）。

    `speakers > 1` 时换成「几个人的话」，并明确要求回答时把几个人都带上 ——
    否则模型经常只答最后一句，前一个人等于被无视。
    """
    count = int(count or 0)
    if count <= 1:
        return ""
    if int(speakers or 1) > 1:
        return (
            f"（以上是刚才群里 {int(speakers)} 个人连着说的 {count} 条消息，"
            "按「昵称：内容」排开。请当成一次发言来回应：不要逐条回，回答时把几个人都带上。）"
        )
    return f"（以上是对方连着发的 {count} 条消息，请当成一次发言来回应，不要逐条回。）"


def now_monotonic() -> float:
    return time.monotonic()


class SeenMessages:
    """入站消息去重表（纯内存、有界）。

    OneBot 重连/重推时同一个 `message_id` 可能再次到达；按 `(umo, message_id)`
    记下最近见过的 id，TTL 内再来一次就判重。超过 `max_entries` 淘汰最旧的一条，
    过期项在每次 `duplicate()` 时惰性清理。空 `message_id` 不记录（调用方应退回
    event_id 再去重）。
    """

    def __init__(self, ttl: float = 300.0, max_entries: int = 2000) -> None:
        self.ttl = max(0.0, float(ttl))
        self.max_entries = max(1, int(max_entries))
        # dict 保持插入顺序（Python 3.7+）：最旧条目在头部，淘汰靠它；
        # 时间戳是调用方传进来的 monotonic。
        self._seen: dict[tuple[str, str], float] = {}

    def duplicate(self, umo: str, message_id: str, now: float) -> bool:
        """已见且未过期 → True；否则记录这一次并返回 False。"""
        mid = "" if message_id is None else str(message_id)
        if not mid.strip():
            return False
        key = (str(umo or ""), mid)
        self._prune(now)
        if key in self._seen:
            return True
        self._seen[key] = now
        while len(self._seen) > self.max_entries:
            oldest = next(iter(self._seen))
            self._seen.pop(oldest, None)
        return False

    def _prune(self, now: float) -> None:
        """惰性清掉过期项（`now - ts > ttl`）。"""
        expired = [key for key, ts in self._seen.items() if now - ts > self.ttl]
        for key in expired:
            self._seen.pop(key, None)

    def clear(self) -> None:
        self._seen.clear()

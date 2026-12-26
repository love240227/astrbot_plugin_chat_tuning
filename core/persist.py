"""状态落盘：把「此刻的群气氛」在热重载/重启前后接上。

## 为什么需要它

框架有个行为必须知道：**在面板上改任何一个插件配置项 = 本插件被 terminate
再重新 initialize**。

    astrbot/core/dashboard/services/config_service.py:1116
        save_plugin_configs() 末尾 → await plugin_manager.reload(plugin_name)
    astrbot/core/star/star_manager.py:1018
        reload() → _terminate_plugin() → _unbind_plugin() → load()
    astrbot/core/star/star_manager.py:1230-1241
        load() 里**重新构造实例**

也就是说：改一个「防抖窗口 2.5 秒 → 3.0 秒」，插件就被销毁重建一次。
在此之前所有内存状态全部归零，后果按用户可感知程度排：

1. **防抖窗口里正在攒的消息直接丢**（最严重）。表现是「刚改完配置，
   刚才那三条消息没回」—— 而那三条本来就是用户 @ 了机器人的。
2. **频率闸门清零**。`ReplyGate` 的 `last_reply` 归零 ⇒ 刚说完话的重载会
   立刻又能抢一句（配置改得勤就等于冷却永不生效）。预占只在内存、不落盘。
3. **热度与最近消息清零**。`ActivityTracker` 与 `_recent` 归零 ⇒
   判断模型的 `continuity` 那一维看不到「她刚才说过什么」，
   于是恒判「没人理她」，正常话题被压死（这条在 `_remember_bot`
   的 docstring 里已经记过一次实测）。

> 2026-12-18 治理：`Energy`、`ignored_streak`/`penalty`、`presence.lurk`/`daily`
> 已整条移除；旧 `runtime.json` 里残留的这些段读取时忽略，新快照不再写入。

## 为什么不能直接存 `time.monotonic()`

**monotonic 的零点随进程启动而变，跨进程毫无意义。** 存下来的 `12345.6`
在新进程里可能是「未来」也可能是「很久以前」，而且两次开机之间完全不可比。

所以这里统一存**墙钟**（`time.time()`），载入时换算回当前进程的 monotonic：

    saved_mono_in_new_process = now_mono - (now_wall - saved_wall)

即「保持真实经过的时间」。这样：
- 停机 3 分钟 ⇒ 防抖缓冲若未超过 `BUFFER_TTL` 仍可恢复，冷却按真实经过时间计算；
- 停机 10 小时 ⇒ 防抖缓冲因为过期被丢掉。

## 为什么要设过期时间

不是所有状态都值得无限期保留：
- **防抖缓冲**超过 `BUFFER_TTL` 就丢 —— 十分钟前的三条消息现在补回给模型，
  只会让它答非所问。丢了要打 WARNING（不能静默）。
- **热度时间戳**超过最长半衰期的 2 倍就没意义（`ActivityTracker._prune`
  本来就这么裁）。
- **`_recent`** 保留 `RECENT_TTL` 内的，条数上限沿用 `_push_recent` 的逻辑。

## 写盘策略

和 `memory_growth` 的 `core/store.py` 同样的原子写：`mkstemp` → `json.dump`
→ `os.replace`。读失败一律返回空 dict，**绝不抛** —— 状态文件坏掉最多是
「这次重载丢状态」，不该让插件起不来。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# 状态文件版本。结构变了就 +1，老文件直接丢弃（宁可丢状态也不要读错）。
STATE_VERSION = 1

# 防抖缓冲最多跨多久还有意义。超过就丢（并打 WARNING）。
BUFFER_TTL = 300.0

# `_recent` 的保留窗口。判断模型的上下文只关心「刚才聊了什么」。
RECENT_TTL = 1800.0

# 活跃时间戳最多保留多久（`ActivityTracker` 最长半衰期的 2 倍，见其 `_prune`）。
ACTIVITY_TTL = 3600.0


class Clock:
    """monotonic ↔ 墙钟的换算器。

    `offset` 在进程生命周期内是常量（`time.time()` 与 `time.monotonic()`
    同时前进），所以只在构造时算一次。
    """

    def __init__(self) -> None:
        self.offset = time.time() - time.monotonic()

    def wall(self, mono: float) -> float:
        """monotonic → 墙钟（用于存盘）。"""
        return float(mono) + self.offset

    def mono(self, wall: float, now_mono: float) -> float:
        """墙钟 → 当前进程的 monotonic（用于载入）。

        `now_mono` 必须是调用方当前的 `time.monotonic()`：
        用「现在」倒推，保证保存到现在真实经过的时长被完整保留。
        """
        return now_mono - (time.time() - float(wall))


def atomic_write_json(path: Path, payload: dict) -> None:
    """原子写 JSON。

    `os.replace` 在同一分区上是原子的 ⇒ 读的一方永远看到完整文件，
    不会读到写了一半的 JSON（那会让下次启动静默丢全部状态）。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=".tmp-", suffix=".json"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        # 失败时清掉临时文件，别在目录里留垃圾
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _quarantine(path: Path, reason: str) -> None:
    """把坏状态文件改名备份，并打一条 warning（不抛）。

    为什么改名而不是删：状态文件里有「被无视次数 / 闭嘴到期时间」这类
    下次还能接上的信息，用户/维护者可能想看一眼坏在哪。改名后下一次写盘
    会生成新文件，插件照常加载（T-CT-07）。
    """
    path = Path(path)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    backup = path.with_name(f"{path.name}.bad-{stamp}")
    try:
        os.replace(path, backup)
        logger.warning(
            "[chat_tuning] 状态文件损坏（%s），已备份到 %s，按默认状态继续",
            reason,
            backup.name,
        )
    except OSError as exc:
        logger.warning(
            "[chat_tuning] 状态文件损坏（%s），备份失败（%s），按默认状态继续",
            reason,
            exc,
        )


def read_json(path: Path) -> dict:
    """读 JSON，任何错误都返回空 dict（**绝不抛**）。

    状态文件是「尽力而为」的东西：读不出来就当没有，插件照常起。
    静默的边界在这里 —— 调用方会拿到空 dict，而空 dict 会走「首次启动」路径，
    不会让任何已有逻辑变成「读到一半」的中间态。

    v0.3.5（T-CT-07）：坏文件先改名备份再回退默认，并打一条 warning。
    以前 `int(data.get("version"))` 在 try 外，version 写成 `"abc"` 会让
    插件加载直接失败。
    """
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("[chat_tuning] 状态文件读取失败（%s），按默认状态继续", exc)
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        _quarantine(path, f"JSON 解析失败：{exc}")
        return {}
    if not isinstance(data, dict):
        _quarantine(path, "顶层不是 JSON 对象")
        return {}
    try:
        version = int(data.get("version") or 0)
    except (TypeError, ValueError) as exc:
        _quarantine(path, f"version 不是整数：{exc}")
        return {}
    if version != STATE_VERSION:
        logger.warning(
            "[chat_tuning] 状态文件版本不匹配（文件 %s / 期望 %s），按默认状态继续",
            version,
            STATE_VERSION,
        )
        return {}
    return data


def build_snapshot(
    clock: Clock,
    *,
    now: float,
    deb,
    activity,
    energy=None,
    gate,
    recent: dict,
    last_judge: dict,
    presence=None,
    last_other: dict | None = None,
    thread=None,
) -> dict:
    """把各组件的内存状态收成一份可序列化的 dict。

    每个组件自己负责 `snapshot()` —— 它知道自己内部结构，
    放这里做会变成「外部代码改组件私有字段」，加一个字段就要改两处。

    `presence` / `last_other` 是后加的（时机层），用关键字参数传、可省略，
    这样旧调用方与旧状态文件都不受影响。

    `energy` 参数只为兼容旧调用方保留（可选并忽略）：精力已于 2026-12-18 移除，
    快照不再写 `"energy"` 键，也不会调用 `energy.snapshot`。
    """
    payload = {
        "version": STATE_VERSION,
        "saved_wall": clock.wall(now),
        "buffers": deb.snapshot(clock),
        "activity": activity.snapshot(clock),
        "gate": gate.snapshot(clock),
        # `_recent` 与 `_last_judge` 结构简单，直接在这里转。
        # `_recent` 每条是 (ts, 昵称, 文本, 指向标记)；标记是后加的，
        # 旧调用方/旧状态文件可能只有前三项，这里按长度兼容。
        "recent": {
            umo: [
                [
                    clock.wall(row[0]),
                    row[1],
                    row[2],
                    dict(row[3]) if len(row) > 3 and isinstance(row[3], dict) else {},
                ]
                for row in bucket
            ]
            for umo, bucket in recent.items()
            if bucket
        },
        "last_judge": {
            umo: clock.wall(ts) for umo, ts in last_judge.items() if ts
        },
    }
    if presence is not None:
        payload["presence"] = presence.snapshot(clock)
    if last_other:
        payload["last_other"] = {
            umo: clock.wall(ts) for umo, ts in last_other.items() if ts
        }
    if thread is not None:
        payload["thread"] = thread.snapshot(clock)
    return payload


def restore_snapshot(
    clock: Clock,
    data: dict,
    *,
    now: float,
    deb,
    activity,
    energy=None,
    gate,
    buffer_ttl: float = BUFFER_TTL,
    recent_ttl: float = RECENT_TTL,
    presence=None,
    thread=None,
) -> dict:
    """把快照灌回各组件，返回
    `{"recent": {...}, "last_judge": {...}, "last_other": {...}, "dropped": [...]}`。

    `dropped` 是「有内容但过期/超限被丢掉」的说明，调用方必须打日志 ——
    静默丢弃正是这个缺陷最难查的地方。

    `energy` 参数只为兼容旧调用方保留（可选并忽略）：`data["energy"]` 不再读取，
    旧快照里残留的 `energy` 段不会报错、也不会调用 `energy.restore`。
    """
    dropped: list[str] = []
    if not data:
        return {
            "recent": {},
            "last_judge": {},
            "last_other": {},
            "dropped": dropped,
        }

    deb.restore(data.get("buffers") or {}, clock, now, buffer_ttl, dropped)
    activity.restore(data.get("activity") or {}, clock, now)
    gate.restore(data.get("gate") or {}, clock, now)
    if presence is not None:
        presence.restore(data.get("presence") or {}, clock, now)
    if thread is not None:
        thread.restore(data.get("thread") or {}, clock, now)

    recent: dict[str, list[tuple[float, str, str, dict]]] = {}
    for umo, bucket in (data.get("recent") or {}).items():
        if not isinstance(bucket, list):
            continue
        rows: list[tuple[float, str, str, dict]] = []
        for item in bucket:
            if not (isinstance(item, list) and len(item) >= 3):
                continue
            wall, nick, text = item[0], item[1], item[2]
            # 第 4 项是后加的指向标记（@/引用）；旧快照没有，给空 dict。
            flags = item[3] if len(item) >= 4 and isinstance(item[3], dict) else {}
            try:
                ts = clock.mono(float(wall), now)
            except (TypeError, ValueError):
                continue
            if now - ts > recent_ttl:
                continue
            rows.append((ts, str(nick), str(text), dict(flags)))
        if rows:
            recent[str(umo)] = rows

    last_judge: dict[str, float] = {}
    for umo, wall in (data.get("last_judge") or {}).items():
        try:
            ts = clock.mono(float(wall), now)
        except (TypeError, ValueError):
            continue
        # 节流时间戳只要没落在未来就留着（它的作用是「刚问过就别再问」）
        if ts <= now:
            last_judge[str(umo)] = ts

    last_other: dict[str, float] = {}
    for umo, wall in (data.get("last_other") or {}).items():
        try:
            ts = clock.mono(float(wall), now)
        except (TypeError, ValueError):
            continue
        # 落在未来的当作刚发生（时钟被改过），不要直接丢 —— 丢了她会以为
        # 群里刚有人说话，反而更愿意抢话。
        last_other[str(umo)] = min(ts, now)

    return {
        "recent": recent,
        "last_judge": last_judge,
        "last_other": last_other,
        "dropped": dropped,
    }

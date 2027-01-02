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

import copy
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

# 状态文件版本。结构变了就 +1；合法旧版本走 `MIGRATIONS` 纯函数迁移链
# （见 `migrate_state`），不再直接丢弃。当前为 1，没有真实历史迁移。
STATE_VERSION = 1

# 防抖缓冲最多跨多久还有意义。超过就丢（并打 WARNING）。
BUFFER_TTL = 300.0

# `_recent` 的保留窗口。判断模型的上下文只关心「刚才聊了什么」。
RECENT_TTL = 1800.0

# 单条最近消息原文最多保留多少字（超出的截断并以 `…` 结尾，总长不超过它）。
RECENT_TEXT_MAX = 500

# `_last_judge`（判断节流时间戳）的保留窗口。
JUDGE_TTL = 3600.0

# 活跃时间戳最多保留多久（`ActivityTracker` 最长半衰期的 2 倍，见其 `_prune`）。
ACTIVITY_TTL = 3600.0


class Clock:
    """monotonic ↔ 墙钟的换算器。

    每次换算实时采样 `(time.time(), time.monotonic())`，避免休眠唤醒或
    NTP 校时后冻结的 `offset` 产生墙钟漂移。
    """

    @property
    def offset(self) -> float:
        return time.time() - time.monotonic()

    def wall(self, mono: float) -> float:
        """monotonic → 墙钟（用于存盘）。"""
        return time.time() - (time.monotonic() - float(mono))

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


def _quarantine(path: Path, reason: str) -> bool:
    """把坏状态文件改名备份，并打一条 warning（不抛）。返回是否隔离成功。

    为什么改名而不是删：状态文件里有「被无视次数 / 闭嘴到期时间」这类
    下次还能接上的信息，用户/维护者可能想看一眼坏在哪。改名后下一次写盘
    会生成新文件，插件照常加载（T-CT-07）。

    隔离失败时返回 False：调用方必须把它当成"原文件仍在原地、不能覆盖"，
    阻断本次运行的写盘（AUD-005）。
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
        return True
    except OSError as exc:
        logger.warning(
            "[chat_tuning] 状态文件损坏（%s），备份失败（%s），按默认状态继续",
            reason,
            exc,
        )
        return False


def clip_recent_text(text: object, limit: int = RECENT_TEXT_MAX) -> str:
    """把一条最近消息原文截到 `limit` 字（超出加 `…`，总长不超过 `limit`）。

    写入 `_recent` 与生成快照共用这一份口径（AUD-011 / CT-07）：
    原文只在「刚才聊了什么」这个用途上有意义，长文既占内存也占判断模型上下文。
    """
    body = str(text if text is not None else "")
    limit = max(1, int(limit))
    if len(body) <= limit:
        return body
    return body[: limit - 1] + "…"


class StateMigrationError(Exception):
    """旧版本状态迁移失败（调用方保留原文件、不加载也不写盘）。"""


# 纯函数迁移链扩展点：`MIGRATIONS[v]` 吃 v 版本状态 dict，返回 v+1 版本 dict。
# 当前 `STATE_VERSION=1`，没有真实历史迁移；结构升级时在这里登记 `MIGRATIONS[1]`。
MIGRATIONS: dict[int, Callable[[dict], dict]] = {}


def migrate_state(data: dict, from_version: int) -> dict:
    """把 `from_version` 的合法旧状态纯函数迁移到 `STATE_VERSION`。

    约定：每一步 `MIGRATIONS[v]` 是纯函数（不读写文件、不原地改入参），
    吃 v 版本、返回 v+1 版本。缺失/抛错/返回非 dict → `StateMigrationError`，
    由 `read_json_ex` 变成「保留原文件 + 阻断写盘」，绝不覆盖旧文件。
    """
    if not isinstance(data, dict):
        raise StateMigrationError("待迁移状态不是 dict")
    out = copy.deepcopy(data)
    version = int(from_version)
    while version < STATE_VERSION:
        step = MIGRATIONS.get(version)
        if step is None:
            raise StateMigrationError(f"缺少 v{version} → v{version + 1} 的迁移")
        try:
            migrated = step(out)
        except Exception as exc:  # noqa: BLE001 - 迁移失败统一转成可处理的状态
            raise StateMigrationError(
                f"v{version} → v{version + 1} 迁移失败：{exc}"
            ) from exc
        if not isinstance(migrated, dict):
            raise StateMigrationError(
                f"v{version} → v{version + 1} 迁移没有返回 dict"
            )
        out = migrated
        version += 1
    out = dict(out)
    out["version"] = STATE_VERSION
    return out


def read_json_ex(path: Path) -> tuple[dict, str]:
    """读状态文件，返回 `(data, status)`；任何错误都不抛。

    status 取值：
    - `"ok"`：版本等于 `STATE_VERSION`，`data` 为文件内容。
    - `"missing"`：文件不存在，`data == {}`。
    - `"unreadable"`：读取失败（OSError），`data == {}`，不改名、不加载；
      本实例必须阻断后续写盘（原文件可能只是暂时读不出来，不能覆盖）。
    - `"newer"`：`version > STATE_VERSION`。**不加载、不隔离、不改名**，
      保留原文件（降级版不能覆盖新版状态）；本实例必须阻断后续写盘。
    - `"corrupt"`：JSON 解析失败 / 顶层非 dict / version 缺失、非整数或非正。
      或文件不是有效 UTF-8。先改名 `*.bad-<ts>` 隔离再返回 `{}`。
    - `"corrupt_unquarantined"`：内容损坏但隔离（改名备份）失败。原文件
      仍在原地、内容未知，本实例必须阻断后续写盘，不能覆盖它。
    - `"migrated"`：合法的旧版本（正整数 < STATE_VERSION）经 `migrate_state`
      迁移成功，`data` 是迁到当前版本后的结果（可正常使用并写回）。
    - `"migrate_failed"`：旧版本迁移失败。不加载、不改名、保留原文件；
      本实例必须阻断后续写盘，不能覆写旧文件。

    任何情况下都不抛异常：状态文件是「尽力而为」的东西。
    """
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, "missing"
    except UnicodeDecodeError as exc:
        if not _quarantine(path, f"不是有效的 UTF-8：{exc}"):
            return {}, "corrupt_unquarantined"
        return {}, "corrupt"
    except OSError as exc:
        logger.warning(
            "[chat_tuning] 状态文件读取失败（%s），不加载并保留原文件，"
            "本次运行不写盘",
            exc,
        )
        return {}, "unreadable"
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        if not _quarantine(path, f"JSON 解析失败：{exc}"):
            return {}, "corrupt_unquarantined"
        return {}, "corrupt"
    if not isinstance(data, dict):
        if not _quarantine(path, "顶层不是 JSON 对象"):
            return {}, "corrupt_unquarantined"
        return {}, "corrupt"
    version = data.get("version")
    # bool 是 int 的子类，`True` 不能当成版本 1。
    if isinstance(version, bool) or not isinstance(version, int):
        if not _quarantine(path, f"version 不是整数：{version!r}"):
            return {}, "corrupt_unquarantined"
        return {}, "corrupt"
    if version <= 0:
        if not _quarantine(path, f"version 非正：{version!r}"):
            return {}, "corrupt_unquarantined"
        return {}, "corrupt"
    if version > STATE_VERSION:
        logger.warning(
            "[chat_tuning] 状态文件版本较新（文件 %s / 当前 %s），不加载并保留原文件，"
            "本次运行不写盘（避免覆盖新版状态）",
            version,
            STATE_VERSION,
        )
        return {}, "newer"
    if version < STATE_VERSION:
        try:
            migrated = migrate_state(data, version)
        except StateMigrationError as exc:
            logger.warning(
                "[chat_tuning] 状态文件迁移失败（v%s → v%s：%s），保留原文件、"
                "不加载，本次运行不写盘",
                version,
                STATE_VERSION,
                exc,
            )
            return {}, "migrate_failed"
        return migrated, "migrated"
    return data, "ok"


def read_json(path: Path) -> dict:
    """读 JSON，任何错误都返回空 dict（**绝不抛**）。

    状态文件是「尽力而为」的东西：读不出来就当没有，插件照常起。
    静默的边界在这里 —— 调用方会拿到空 dict，而空 dict 会走「首次启动」路径，
    不会让任何已有逻辑变成「读到一半」的中间态。

    v0.3.5（T-CT-07）：坏文件先改名备份再回退默认，并打一条 warning。
    兼容入口：等价于 `read_json_ex(path)[0]`；需要知道「新版/迁移失败」以阻断
    写盘的调用方用 `read_json_ex`。
    """
    return read_json_ex(path)[0]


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
    # AUD-011（CT-07）：快照与内存同一保留口径 —— 超 `RECENT_TTL` 的最近消息不写，
    # 单条原文截到 `RECENT_TEXT_MAX`；空会话不写。`_last_other` 同样只留
    # `RECENT_TTL` 内，`_last_judge` 只留 `JUDGE_TTL` 内。
    recent_out: dict[str, list[list]] = {}
    for umo, bucket in (recent or {}).items():
        if not bucket:
            continue
        rows: list[list] = []
        for row in bucket:
            if not row or len(row) < 3:
                continue
            try:
                ts = float(row[0])
            except (TypeError, ValueError):
                continue
            if now - ts > RECENT_TTL:
                continue
            # `_recent` 每条是 (ts, 昵称, 文本, 指向标记)；标记是后加的，
            # 旧调用方/旧状态文件可能只有前三项，这里按长度兼容。
            flags = (
                dict(row[3]) if len(row) > 3 and isinstance(row[3], dict) else {}
            )
            rows.append(
                [clock.wall(ts), row[1], clip_recent_text(row[2]), flags]
            )
        if rows:
            recent_out[str(umo)] = rows

    last_judge_out: dict[str, float] = {}
    for umo, ts in (last_judge or {}).items():
        if not ts:
            continue
        try:
            ts_val = float(ts)
        except (TypeError, ValueError):
            continue
        if now - ts_val > JUDGE_TTL:
            continue
        last_judge_out[str(umo)] = clock.wall(ts_val)

    last_other_out: dict[str, float] = {}
    for umo, ts in (last_other or {}).items():
        if not ts:
            continue
        try:
            ts_val = float(ts)
        except (TypeError, ValueError):
            continue
        if now - ts_val > RECENT_TTL:
            continue
        last_other_out[str(umo)] = clock.wall(ts_val)

    payload = {
        "version": STATE_VERSION,
        "saved_wall": clock.wall(now),
        "buffers": deb.snapshot(clock),
        # 给 `now` 让 ActivityTracker 顺手 prune 过期戳/空会话。
        "activity": activity.snapshot(clock, now=now),
        "gate": gate.snapshot(clock, now=now),
        # `_recent` 与 `_last_judge` 结构简单，直接在这里转（见上方裁剪口径）。
        "recent": recent_out,
        "last_judge": last_judge_out,
    }
    if presence is not None:
        payload["presence"] = presence.snapshot(clock, now=now)
    if last_other_out:
        payload["last_other"] = last_other_out
    if thread is not None:
        payload["thread"] = thread.snapshot(clock, now=now)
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

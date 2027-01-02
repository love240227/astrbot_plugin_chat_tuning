"""离线自检：chat_tuning 的合并逻辑、接话判定与配置读取。

跑法（在 AstrBot 目录下）：
    .venv/Scripts/python.exe -X utf8 data/plugins/astrbot_plugin_chat_tuning/tests/selftest.py

只测纯逻辑（`core/debounce.py`、`core/decide.py`）与插件类的配置读取/提示词注入，
不连 AstrBot、不连 QQ、不 sleep 到真的过窗口、不真的调模型。
"""

from __future__ import annotations

import sys
import time as _time
from pathlib import Path

# 很多用例用字面量 1000.0 当「现在」，并与 time.monotonic() / now_monotonic() 混用。
# 刚开机的 Linux CI 机器 uptime 可能只有几十秒，会被当成「安静太久 / 冷却中」。
# 这里在导入任何插件模块之前，把测试进程的单调钟整体平移到 1005 之后：
# 相对时间不变，Clock / asyncio / 生产代码内部取时间也全部一致（仅测试用）。
_REAL_MONOTONIC = _time.monotonic
if _REAL_MONOTONIC() < 1005.0:
    _TEST_CLOCK_OFFSET = 1005.0 - _REAL_MONOTONIC()
    _time.monotonic = lambda: _REAL_MONOTONIC() + _TEST_CLOCK_OFFSET

PLUGIN_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_DIR.parent))
sys.path.insert(0, str(PLUGIN_DIR))

from astrbot_plugin_chat_tuning.core.debounce import (  # noqa: E402
    Debouncer,
    SeenMessages,
    describe_merge,
    merge_items,
    merge_texts,
)
from astrbot_plugin_chat_tuning.core.decide import (  # noqa: E402
    DEFAULT_SCALES,
    DEFAULT_WEIGHTS,
    SCORE_KEYS,
    ActivityTracker,
    JudgeBreaker,
    ReplyGate,
    clamp_score,
    direct_address,
    dynamic_threshold,
    extract_reason,
    format_recent,
    format_scores,
    humanize_delay_ms,
    normalize_aliases,
    normalize_weights,
    parse_scores,
    percentile,
    split_long_reply,
    weighted_score,
)
from astrbot_plugin_chat_tuning.core.laya import (  # noqa: E402
    build_payload,
    map_level,
    parse_answers,
    systemone_url,
)
from astrbot_plugin_chat_tuning.core.participation import (  # noqa: E402
    GAP,
    NOW,
    PART_DEFAULTS,
    format_plan,
    parse_range_ms,
    plan_timing,
    reaction_delay_ms,
)
from astrbot_plugin_chat_tuning.core.presence import (  # noqa: E402
    MUTED,
    NORMAL,
    SLEEPING,
    Presence,
    in_quiet_hours,
)
from astrbot_plugin_chat_tuning.core.thread import (  # noqa: E402
    THREAD_DEFAULTS,
    ThreadTracker,
)
from astrbot.api.message_components import Poke, Video  # noqa: E402

PASS = 0
FAIL = 0
FAILED: list[str] = []

async def _drain(agen) -> None:
    """把 handler 的 async generator 跑完。

    `on_message` 因为有「戳一戳」分支而带了 `yield`，形态从 coroutine 变成了
    async generator（框架侧 `context_utils.py:47` 用 `inspect.isasyncgen` 处理，支持两种）。
    测试里不能再直接 `asyncio.run(plug.on_message(ev))`。
    """
    async for _ in agen:
        pass


def eq(name: str, got, want) -> None:
    global PASS, FAIL
    if got == want:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        FAILED.append(name)
        print(f"  FAIL {name}\n       期望: {want!r}\n       实际: {got!r}")


def ok(name: str, cond: bool) -> None:
    eq(name, bool(cond), True)


def contains(name: str, text: str, needle: str) -> None:
    ok(f"{name}（含「{needle}」）", needle in str(text))


def _frozen_wall(ts: float):
    """测试辅助：临时把 `time.time()` 固定到给定墙钟（进出还原，不依赖当前时刻）。

    免打扰判断读 `time.time()` 的本地时分；测试里必须冻结到固定时刻（如凌晨 2 点
    或中午 12 点）才能不随一天中的实际时间漂移（例如 01:00–08:00 窗口）。
    """
    from contextlib import contextmanager
    import time as _time_module

    @contextmanager
    def _cm():
        orig = _time_module.time
        _time_module.time = lambda: float(ts)
        try:
            yield
        finally:
            _time_module.time = orig

    return _cm()


def main() -> int:
    print("== 1. 合并文本 ==")
    eq("两条换行拼", merge_texts(["在吗", "那个视频"]), "在吗\n那个视频")
    eq("三条换行拼", merge_texts(["a", "b", "c"]), "a\nb\nc")
    eq("空串被丢掉", merge_texts(["a", "", "b"]), "a\nb")
    eq("纯空白被丢掉", merge_texts(["a", "   ", "b"]), "a\nb")
    eq("连续重复去重", merge_texts(["嗯嗯", "嗯嗯"]), "嗯嗯")
    eq("不相邻的重复保留", merge_texts(["a", "b", "a"]), "a\nb\na")
    eq("内部换行被压平", merge_texts(["第一行\n第二行"]), "第一行 第二行")
    eq("全空返回空串", merge_texts(["", "  "]), "")
    eq("空列表", merge_texts([]), "")

    print("== 2. 合并提示 ==")
    eq("单条不提示", describe_merge(1), "")
    eq("零条不提示", describe_merge(0), "")
    contains("两条提示条数", describe_merge(2), "连着发的 2 条")
    contains("提示不要逐条回", describe_merge(3), "不要逐条回")

    print("== 2b. 合并带说话人（2026-12-01）==")
    eq(
        "多人带昵称",
        merge_items([("贝利亚", "你是高手吗"), ("傻呱damn", "豆包说她比你聪明")])[0],
        "贝利亚：你是高手吗\n傻呱damn：豆包说她比你聪明",
    )
    eq("多人说话人数", merge_items([("甲", "1"), ("乙", "2"), ("甲", "3")])[2], 2)
    eq("单人两条不带前缀", merge_items([("", "a"), ("", "b")])[0], "a\nb")
    eq("同人同句去重", merge_items([("甲", "嗯嗯"), ("甲", "嗯嗯")])[0], "嗯嗯")
    eq(
        "不同人同句保留（复读）",
        merge_items([("甲", "复读"), ("乙", "复读")])[0],
        "甲：复读\n乙：复读",
    )
    eq("空昵称不加前缀", merge_items([("", "甲说"), ("乙", "乙说")])[0], "甲说\n乙：乙说")
    contains("多人提示说人数", describe_merge(2, 2), "2 个人")
    contains("多人提示要带上", describe_merge(2, 2), "都带上")
    ok("单人提示不提人数", "个人" not in describe_merge(2, 1))

    print("== 3. 窗口时序（按 (会话, 发送者) 分桶）==")
    # 这一节测的是**固定窗口**的语义（动态窗另有 3b 节），显式关掉动态窗，
    # 免得短句被 ×1.3 之后「2.5 秒到点」这条断言失去原意。
    from astrbot_plugin_chat_tuning.core.persist import Clock as _Clock

    d = Debouncer(window=2.5, max_wait=8.0, dynamic=False)
    ok("初始没有窗口", not d.is_open("g1", "u1"))
    ok("缺省查询指向唯一桶：没有桶时为假", not d.is_open("g1"))
    tok1 = d.open("g1", "在吗", "e1", 100.0, "甲", sender_id="u1", message_id="m1")
    ok("open 返回从 1 起的整数 token", isinstance(tok1, int) and tok1 >= 1)
    ok("开窗后存在", d.is_open("g1", "u1"))
    ok("只有一个桶时省略 sender 也能查到", d.is_open("g1"))
    eq("条数 1", d.count("g1", "u1"), 1)
    eq("holder 是 e1", d.holder("g1", "u1"), "e1")
    eq("opened_at 记下开窗时刻", d.opened_at("g1", "u1"), 100.0)
    eq("token_at 返回当前 token", d.token_at("g1", "u1"), tok1)
    eq("texts 返回已攒文本", d.texts("g1", "u1"), ("在吗",))
    eq("last_message_id 取最后一条", d.last_message_id("g1", "u1"), "m1")
    ok("刚开窗不该放行", not d.should_flush("g1", "u1", 100.0))
    ok("2.4 秒时还没到点", not d.should_flush("g1", "u1", 102.4))
    ok("2.5 秒到点", d.should_flush("g1", "u1", 102.5))

    # 同发送者的后续消息并入并顺延窗口
    ok("同人 add 成功", d.add("g1", "那个视频", 102.0, "甲", sender_id="u1", message_id="m2"))
    eq("同人补一条后条数 2", d.count("g1", "u1"), 2)
    eq("同人续期后最后 mid 更新", d.last_message_id("g1", "u1"), "m2")
    ok("顺延后 103.0 不到点（要 104.5）", not d.should_flush("g1", "u1", 103.0))
    ok("104.5 到点", d.should_flush("g1", "u1", 104.5))

    # 不同发送者：不并入、不续期、不共享 token
    ok("别人还没开桶时 add 失败", not d.add("g1", "乱入", 101.5, "乙", sender_id="u2"))
    eq("别人的 add 不改我的条数", d.count("g1", "u1"), 2)
    tok2 = d.open("g1", "别人的话", "e2", 103.0, "乙", sender_id="u2", message_id="m3")
    ok("同会话第二个发送者拿到新 token", tok2 != tok1)
    ok("两个发送者各有各的窗口", d.is_open("g1", "u1") and d.is_open("g1", "u2"))
    ok("u2 的消息不续期 u1（104.5 仍到点）", d.should_flush("g1", "u1", 104.5))
    ok("u2 自己的窗口按自己的时间算（103.1 未到）", not d.should_flush("g1", "u2", 103.1))
    eq("同一会话两个桶：会话数仍为 1", d.open_sessions(), 1)
    eq("活跃桶总数为 2", d.open_buckets(), 2)
    eq("别人拿我的 token 取不走（返回 None 且不弹桶）", d.take_bucket("g1", "u2", token=tok1), None)
    ok("错 token 取走后我的桶还在", d.is_open("g1", "u1"))
    eq("缺省查询遇到多桶时无法指向", d.count("g1"), 0)
    ok("缺省 is_open 遇到多桶为假", not d.is_open("g1"))
    res1 = d.take_bucket("g1", "u1", token=tok1)
    ok("同 token 取走 u1 桶", isinstance(res1, dict))
    eq("u1 只拿到自己的两条", res1["text"], "甲：在吗\n甲：那个视频")
    eq("u1 结果条数 2", res1["count"], 2)
    eq("u1 结果说话人数 1", res1["speakers"], 1)
    eq("u1 结果最后 mid", res1["last_message_id"], "m2")
    eq("u1 结果 token", res1["token"], tok1)
    ok("u1 结果 waited_ms 非负数值", isinstance(res1["waited_ms"], (int, float)) and res1["waited_ms"] >= 0)
    ok("items 保留 [[昵称, 文本]] 形态", res1["items"][0][0] == "甲" and res1["items"][0][1] == "在吗")
    ok("取走 u1 不影响 u2 桶", d.is_open("g1", "u2"))
    ok("take_bucket 已弹桶，同 token 再取返回 None", d.take_bucket("g1", "u1", token=tok1) is None)
    text2, count2, speakers2 = d.take("g1", "u2")
    eq("u2 取到自己的文本", text2, "别人的话")
    eq("u2 条数 1", count2, 1)
    eq("u2 说话人数 1", speakers2, 1)
    ok("全部取走后窗口消失", not d.is_open("g1", "u2") and d.open_buckets() == 0)

    # token 单一归属：旧 token 的延迟结算/丢弃不能污染后来新开的同人桶
    dt = Debouncer(window=2.5, max_wait=8.0, dynamic=False)
    t_old = dt.open("gt", "旧桶", "e-old", 0.0, "甲", sender_id="u1", message_id="old")
    dt.boost("gt", "u1")
    eq("旧桶被取走", dt.take_bucket("gt", "u1", token=t_old)["text"], "旧桶")
    t_new = dt.open("gt", "新桶", "e-new", 1.0, "甲", sender_id="u1", message_id="new")
    ok("新桶拿到新 token", t_new != t_old)
    ok("旧 token take_bucket 返回 None", dt.take_bucket("gt", "u1", token=t_old) is None)
    ok("旧 token 没能弹掉新桶", dt.is_open("gt", "u1"))
    ok("旧 token drop 失败且不弹新桶", dt.drop("gt", "u1", token=t_old) is False and dt.is_open("gt", "u1"))
    ok("新桶不继承旧桶的 boosted", not dt.should_flush("gt", "u1", 1.0))
    eq("新桶只有自己的 1 条（旧桶没并进来）", dt.count("gt", "u1"), 1)
    eq("新 token 能正常取走", dt.take_bucket("gt", "u1", token=t_new)["text"], "新桶")
    t_after_take = dt.open("gt", "第三桶", "e-3", 2.0, "甲", sender_id="u1")
    ok("取走后再来同人消息按新桶（新 token）", t_after_take not in (t_old, t_new))
    eq("取走后的新桶不并入旧文本", dt.count("gt", "u1"), 1)

    # boosted：收到同人更强信号（@/引用/点名）时立即放行，但 opened 不变（日志看真实等待）
    db = Debouncer(window=2.5, max_wait=8.0, dynamic=False)
    tb = db.open("gb", "在吗", "e1", 0.0, "甲", sender_id="u1")
    ok("boost 前不到点", not db.should_flush("gb", "u1", 0.0))
    ok("boost 命中活跃桶返回 True", db.boost("gb", "u1") is True)
    ok("boost 后立即放行", db.should_flush("gb", "u1", 0.0))
    eq("boost 后 remaining 为 0", db.remaining("gb", "u1", 0.0), 0.0)
    eq("boost 不改 opened（真实等待仍可看）", db.opened_at("gb", "u1"), 0.0)
    ok("boost 不存在的桶返回 False", db.boost("gb", "nobody") is False)
    ok("boosted 桶仍可用原 token 取走", db.take_bucket("gb", "u1", token=tb) is not None)

    # 空白文本不入桶（不产生条目），但窗口与后续真文本仍正常
    d0 = Debouncer(window=2.0, max_wait=8.0, dynamic=False)
    t0 = d0.open("gblank", "   ", "e1", 0.0, "甲", sender_id="u1", message_id="blank-1")
    ok("空白文本 open 仍开窗", d0.is_open("gblank", "u1"))
    eq("空白文本 open 不产生条目", d0.count("gblank", "u1"), 0)
    ok("空白文本 add 返回 True（桶在）", d0.add("gblank", "\t\n", 0.5, "甲", sender_id="u1", message_id="blank-2") is True)
    eq("空白文本 add 后仍 0 条", d0.count("gblank", "u1"), 0)
    eq("空白桶无文本/mid", (d0.texts("gblank", "u1"), d0.last_message_id("gblank", "u1")), ((), ""))
    ok("空白之后正常文本可并入", d0.add("gblank", "真消息", 1.0, "甲", sender_id="u1", message_id="real-1"))
    rb = d0.take_bucket("gblank", "u1", token=t0)
    eq("空白桶取回只含真消息", (rb["text"], rb["count"], rb["last_message_id"]), ("真消息", 1, "real-1"))

    # force_flush 不再倒拨 opened：opened_at / waited_ms 保持真实等待
    dff = Debouncer(window=2.5, max_wait=8.0, dynamic=False)
    real_time = __import__("time").monotonic()
    tff = dff.open("gff", "a", "e1", real_time - 2.0, "甲", sender_id="u1")
    dff.force_flush("gff", "u1", real_time)
    ok("force_flush 后立刻放行", dff.should_flush("gff", "u1", real_time))
    eq("force_flush 不改 opened_at", dff.opened_at("gff", "u1"), real_time - 2.0)
    rff = dff.take_bucket("gff", "u1", token=tff)
    ok(
        f"force_flush 后 waited_ms 保留真实等待（{rff['waited_ms']:.0f}ms ≈ 2000ms，非倒拨后的 8000ms）",
        1500 <= rff["waited_ms"] <= 3500,
    )

    # take_bucket(umo, None) 只在唯一活跃桶时取；多个桶不能误弹
    dq = Debouncer(window=2.0, max_wait=8.0, dynamic=False)
    dq.open("gu", "a", "e1", 0.0, "甲", sender_id="u1")
    eq("唯一桶时 take_bucket(umo, None) 可取", (dq.take_bucket("gu", None) or {}).get("text"), "a")
    dq.open("gu", "a", "e1", 0.0, "甲", sender_id="u1")
    dq.open("gu", "b", "e2", 0.0, "乙", sender_id="u2")
    eq("两个桶时 take_bucket(umo, None) 返回 None 且不弹桶", dq.take_bucket("gu", None), None)
    eq("两个桶仍都在", dq.open_buckets(), 2)

    # speakers 按 meta 的非空 sender_id 去重：同人改昵称仍算 1 个人
    dsp = Debouncer(window=2.0, max_wait=8.0, dynamic=False)
    tsp = dsp.open("gsp", "第一句", "e1", 0.0, "甲", sender_id="u1", message_id="s1")
    dsp.add("gsp", "第二句", 0.5, "甲改名", sender_id="u1", message_id="s2")
    rsp = dsp.take_bucket("gsp", "u1", token=tsp)
    eq("同人改昵称 speakers 仍按 sender 去重=1", rsp["speakers"], 1)
    eq("改昵称的文本仍带各自昵称", rsp["text"], "甲：第一句\n甲改名：第二句")

    # 一直发也不能超过 max_wait
    d2 = Debouncer(window=2.5, max_wait=8.0)
    d2.open("g2", "a", "e1", 0.0, "甲", sender_id="u1")
    for i in range(1, 40):
        d2.add("g2", f"m{i}", i * 0.5, "甲", sender_id="u1")
    # 最后一次 add 在 19.5 秒；opened=0，所以 opened+max_wait=8.0 早就过了
    ok("连发也被 max_wait 截断", d2.should_flush("g2", "u1", 19.5))

    # remaining
    d3 = Debouncer(window=2.0, max_wait=10.0, dynamic=False)
    d3.open("g3", "a", "e1", 0.0, "甲", sender_id="u1")
    eq("remaining 是窗口长度", d3.remaining("g3", "u1", 0.0), 2.0)
    eq("remaining 过半", d3.remaining("g3", "u1", 1.0), 1.0)
    eq("remaining 到点后是 0", d3.remaining("g3", "u1", 5.0), 0.0)
    eq("没窗口 remaining 是 0", d3.remaining("nobody", "u1", 0.0), 0.0)

    # take / drop
    text, count, speakers = d3.take("g3", "u1")
    eq("take 拿到文本", text, "a")
    eq("take 拿到条数", count, 1)
    eq("take 拿到说话人数", speakers, 1)
    ok("take 后窗口消失", not d3.is_open("g3", "u1"))
    eq("再 take 返回空", d3.take("g3", "u1"), ("", 0, 0))
    eq("没桶 take_bucket 返回 None", d3.take_bucket("g3", "u1"), None)

    d3.open("g4", "a", "e1", 0.0)
    ok("drop 掉存在的桶返回 True", d3.drop("g4") is True)
    ok("drop 后窗口消失", not d3.is_open("g4"))
    ok("drop 不存在的桶返回 False", d3.drop("g4") is False)

    # 重复 open 等于 append（同一个 holder 重复触发不该丢消息；返回原 token）
    d4 = Debouncer(window=2.0, max_wait=8.0)
    tk41 = d4.open("g5", "a", "e1", 0.0, "甲", sender_id="u1")
    tk42 = d4.open("g5", "b", "e1", 0.5, "甲", sender_id="u1")
    eq("重复 open 变成追加", d4.count("g5", "u1"), 2)
    eq("重复 open 返回原 token", tk42, tk41)

    # force_flush：带媒体的消息插进来要立刻放行
    d5 = Debouncer(window=2.5, max_wait=8.0)
    d5.open("g6", "a", "e1", 0.0, "甲", sender_id="u1")
    d5.add("g6", "b", 1.0, "甲", sender_id="u1")
    ok("force_flush 前不到点", not d5.should_flush("g6", "u1", 1.0))
    d5.force_flush("g6", "u1", 1.0)
    ok("force_flush 后立刻到点", d5.should_flush("g6", "u1", 1.0))

    # 多会话隔离
    d6 = Debouncer(window=2.0, max_wait=8.0)
    d6.open("gA", "a", "e1", 0.0, "甲", sender_id="u1")
    ok("另一个会话没有窗口", not d6.is_open("gB", "u1"))
    ok("add 到没窗口的会话返回 False", not d6.add("gB", "x", 0.0, "甲", sender_id="u1"))
    eq("会话数 1", d6.open_sessions(), 1)
    d6.open("gB", "a", "e2", 0.1, "甲", sender_id="u1")
    eq("多会话：会话数 2", d6.open_sessions(), 2)
    eq("多会话：桶数 2", d6.open_buckets(), 2)

    # max_wait 比 window 小时取 window（配置填错也不能等 0 秒）
    d7 = Debouncer(window=5.0, max_wait=1.0)
    eq("max_wait 被抬到 window", d7.max_wait, 5.0)

    # 无主窗口的接手（2026-11-30 审计 P0-1）：热重载恢复出来的窗口 holder 为空，
    # 下一条同发送者唤醒消息必须能接手，否则它会被「合并进窗口」分支永久压掉。
    d8 = Debouncer(window=2.0, max_wait=8.0)
    t8 = d8.open("g7", "旧消息", "", 0.0, "甲", sender_id="u1")
    eq("恢复桶 holder 为空", d8.holder("g7", "u1"), "")
    ok("错 token 不能 claim", d8.claim("g7", "u1", "e-wrong", token=t8 + 99) is False)
    ok("新事件按 token 接手无主窗口", d8.claim("g7", "u1", "e-new", token=t8) is True)
    eq("接手后 holder 更新", d8.holder("g7", "u1"), "e-new")
    ok("有主窗口不能被抢", d8.claim("g7", "u1", "e-other", token=t8) is False)
    ok("没有窗口无法接手", d8.claim("g8", "u1", "e-x") is False)
    ok("别的发送者不能 claim 该桶", d8.claim("g7", "u2", "e-x", token=t8) is False)

    # 缓冲条数上限：holder 丢失等异常路径下窗口没人取时不能无限增长；meta 同步裁剪
    d9 = Debouncer(window=2.0, max_wait=8.0)
    d9.open("g9", "m0", "e1", 0.0, "甲", sender_id="u1", message_id="mid-0")
    for i in range(1, 120):
        d9.add("g9", f"m{i}", i * 0.01, "甲", sender_id="u1", message_id=f"mid-{i}")
    eq("缓冲条数被裁到上限", d9.count("g9", "u1"), 50)
    eq("裁剪后最后一个 mid 仍是最新", d9.last_message_id("g9", "u1"), "mid-119")
    snap9 = d9.snapshot(_Clock())
    b9 = [b for b in snap9["buckets"] if b["umo"] == "g9" and b["sender_id"] == "u1"][0]
    eq("裁剪后 items 与 meta 等长", len(b9["items"]), len(b9["meta"]))
    eq("裁剪后 meta 也是 50 条", len(b9["meta"]), 50)
    eq("裁剪后第一条 meta 对应最新 50 条的首条", b9["meta"][0]["message_id"], "mid-70")
    res9 = d9.take_bucket("g9", "u1")
    ok("裁剪保留最新消息", "m119" in res9["text"] and "m0" not in res9["text"].split("\n"))
    eq("裁剪后条数一致", res9["count"], 50)

    print("== 3b. 动态时间窗（v0.3.4）==")
    # 短句：还没说完，多等一会儿（2.5 × 1.3 = 3.25）
    dd = Debouncer(window=2.5, max_wait=8.0)
    ok("动态窗默认开", dd.dynamic)
    dd.open("dyn-s", "在吗", "e1", 0.0, "甲", sender_id="u1")
    eq("短句有效窗 ×1.3", round(dd.effective_window("dyn-s", "u1"), 3), 3.25)
    ok("短句 3.0s 还没到点", not dd.should_flush("dyn-s", "u1", 3.0))
    ok("短句 3.25s 到点", dd.should_flush("dyn-s", "u1", 3.25))
    dd.open("dyn-comma", "我想想，", "e2", 0.0, "甲", sender_id="u1")
    eq("逗号结尾按短句", round(dd.effective_window("dyn-comma", "u1"), 3), 3.25)
    dd.open("dyn-ellipsis", "那个……", "e3", 0.0, "甲", sender_id="u1")
    eq("省略号结尾按短句", round(dd.effective_window("dyn-ellipsis", "u1"), 3), 3.25)

    # 长句：说完了，少等一会儿（2.5 × 0.35 = 0.875）
    long_text = "这是一句很长很长的话没有标点但已经超过二十四个字了"
    ok("长句样本够 24 字", len(long_text) >= 24)
    dd.open("dyn-s", long_text, "e4", 0.1, "乙", sender_id="u2")
    eq("同会话另一发送者长句有效窗 ×0.35", round(dd.effective_window("dyn-s", "u2"), 3), 0.875)
    eq("另一发送者不改变我的动态窗", round(dd.effective_window("dyn-s", "u1"), 3), 3.25)
    ok("长句 0.9s 还没到点（0.1 + 0.875）", not dd.should_flush("dyn-s", "u2", 0.9))
    ok("长句 0.975s 到点", dd.should_flush("dyn-s", "u2", 0.975))
    dd.open("dyn-l", long_text, "e4b", 0.0, "甲", sender_id="u1")
    eq("长句有效窗 ×0.35", round(dd.effective_window("dyn-l", "u1"), 3), 0.875)
    ok("长句 0.8s 还没到点", not dd.should_flush("dyn-l", "u1", 0.8))
    ok("长句 0.875s 到点", dd.should_flush("dyn-l", "u1", 0.875))
    dd.open("dyn-period", "好的。", "e5", 0.0, "甲", sender_id="u1")
    eq("句号结尾按长句", round(dd.effective_window("dyn-period", "u1"), 3), 0.875)

    # 中性：既不够短也不够长、没有标点 → 原窗口
    dd.open("dyn-n", "这是一句十来个字的话", "e6", 0.0, "甲", sender_id="u1")
    eq("中性文本用原窗口", round(dd.effective_window("dyn-n", "u1"), 3), 2.5)

    # 下限 0.6 秒：window 很小时长句不能缩到 0
    dmin = Debouncer(window=0.5, max_wait=8.0)
    dmin.open("dyn-min", "好的。", "e1", 0.0, "甲", sender_id="u1")
    eq("长句不低于 min_window", round(dmin.effective_window("dyn-min", "u1"), 3), 0.6)

    # max_wait 仍然截断：短句放大后也不能超过 opened + max_wait
    dcap = Debouncer(window=2.5, max_wait=8.0)
    dcap.open("dyn-cap", "在吗", "e1", 0.0, "甲", sender_id="u1")
    dcap.add("dyn-cap", "那个视频", 6.0, "甲", sender_id="u1")
    ok("短句放大仍受 max_wait 截断（7.9s 未到点）", not dcap.should_flush("dyn-cap", "u1", 7.9))
    ok("短句放大仍受 max_wait 截断（8.0s 到点）", dcap.should_flush("dyn-cap", "u1", 8.0))
    eq("remaining 也被 max_wait 截断", round(dcap.remaining("dyn-cap", "u1", 7.0), 3), 1.0)

    # 关掉动态窗 → 回到固定窗口
    dstatic = Debouncer(window=2.5, max_wait=8.0, dynamic=False)
    dstatic.open("dyn-off", "在吗", "e1", 0.0, "甲", sender_id="u1")
    eq("关掉动态窗后短句用原窗口", dstatic.effective_window("dyn-off", "u1"), 2.5)
    ok("关掉动态窗后 2.5s 到点", dstatic.should_flush("dyn-off", "u1", 2.5))
    eq("没窗口时有效窗是 0", dstatic.effective_window("nobody", "u1"), 0.0)

    print("== 3c. 合并元数据与快照（新格式 + 旧格式迁移） ==")
    import time as _time

    dm = Debouncer(window=2.5, max_wait=8.0)
    now_m = _time.monotonic()
    dm.open("meta", "第一条", "e1", now_m, "甲", sender_id="u1", message_id="mid1")
    dm.add("meta", "第二条", now_m + 0.5, "甲", sender_id="u1", message_id="mid2")
    dm.open("meta", "别人的", "e2", now_m + 0.2, "乙", sender_id="u2", message_id="mid3")
    eq("u1 桶条数 2", dm.count("meta", "u1"), 2)
    eq("u1 最后一条 mid", dm.last_message_id("meta", "u1"), "mid2")
    eq("u2 最后一条 mid", dm.last_message_id("meta", "u2"), "mid3")
    clock_m = _Clock()
    snap = dm.snapshot(clock_m)
    eq("新快照带 format=2", snap.get("format"), 2)
    ok("新快照 buckets 是列表", isinstance(snap.get("buckets"), list))
    eq("新快照导出 2 个桶", len(snap["buckets"]), 2)
    b_u1 = [b for b in snap["buckets"] if b["umo"] == "meta" and b["sender_id"] == "u1"][0]
    eq("桶带 sender_id/meta 等长", len(b_u1["meta"]), len(b_u1["items"]))
    eq("桶 items 是 [[昵称, 文本]]", b_u1["items"][0], ["甲", "第一条"])
    eq("快照 meta 最后一条 mid", b_u1["meta"][-1]["message_id"], "mid2")
    eq("快照 meta 记了 sender_id", b_u1["meta"][-1]["sender_id"], "u1")
    ok("快照 meta ts 是墙钟", abs(b_u1["meta"][-1]["ts"] - _time.time()) < 1.0)
    ok("快照 opened 是墙钟", abs(b_u1["opened"] - clock_m.wall(now_m)) < 0.01)
    dm2 = Debouncer(window=2.5, max_wait=8.0)
    dropped_m: list[str] = []
    dm2.restore(snap, clock_m, now_m + 1.0, 300.0, dropped_m)
    eq("恢复没有丢弃", dropped_m, [])
    ok("恢复后 u1/u2 都在", dm2.is_open("meta", "u1") and dm2.is_open("meta", "u2"))
    eq("恢复后 u1 最后 mid", dm2.last_message_id("meta", "u1"), "mid2")
    eq("恢复后 u2 最后 mid", dm2.last_message_id("meta", "u2"), "mid3")
    eq("恢复后 holder 清空（旧事件对象已失效）", dm2.holder("meta", "u1"), "")
    ok("恢复后 token 重新分配为正整数", isinstance(dm2.token_at("meta", "u1"), int) and dm2.token_at("meta", "u1") >= 1)
    eq("恢复后取回合并文本", dm2.take("meta", "u1")[0], "甲：第一条\n甲：第二条")
    eq("恢复后 u2 文本也独立", dm2.take("meta", "u2")[0], "别人的")

    # 旧格式：只有 texts 的老快照（无 meta）→ 迁移到 (umo, "")，holder 不恢复
    old_texts_snap = {
        "legacyA": {
            "texts": ["老消息一", "老消息二"],
            "opened": clock_m.wall(now_m),
            "last": clock_m.wall(now_m),
            "holder": "old-holder",
        }
    }
    dm3 = Debouncer(window=2.5, max_wait=8.0)
    dm3.restore(old_texts_snap, clock_m, now_m, 300.0, [])
    ok("旧 texts 快照迁移到 (umo, '') 桶", dm3.is_open("legacyA", ""))
    eq("旧快照条数 2", dm3.count("legacyA", ""), 2)
    eq("旧快照 holder 不恢复", dm3.holder("legacyA", ""), "")
    eq("旧快照没有 mid 返回空", dm3.last_message_id("legacyA", ""), "")
    eq("旧 texts 合并为多行原文", dm3.take("legacyA", "")[0], "老消息一\n老消息二")

    # 旧格式带 meta 的多人窗口：迁移键取第一个非空 meta sender_id；旧多人文本保持原样
    old_multi_snap = {
        "legacyB": {
            "items": [["甲", "你是高手吗"], ["乙", "豆包说她比你聪明"]],
            "meta": [
                {"sender_id": "u1", "message_id": "om1", "ts": clock_m.wall(now_m)},
                {"sender_id": "u2", "message_id": "om2", "ts": clock_m.wall(now_m)},
            ],
            "opened": clock_m.wall(now_m),
            "last": clock_m.wall(now_m),
            "holder": "old-holder-b",
        }
    }
    dm4 = Debouncer(window=2.5, max_wait=8.0)
    dm4.restore(old_multi_snap, clock_m, now_m, 300.0, [])
    ok("旧多人快照迁移到首个 meta 发送者键", dm4.is_open("legacyB", "u1"))
    eq("旧多人快照不恢复 holder", dm4.holder("legacyB", "u1"), "")
    eq("旧多人快照最后 mid", dm4.last_message_id("legacyB", "u1"), "om2")
    eq("旧多人文本保持原样（不拆桶不丢人）", dm4.take("legacyB", "u1")[0], "甲：你是高手吗\n乙：豆包说她比你聪明")

    # 恢复时超过 _MAX_TEXTS 截尾；坏条目跳过不抛；垃圾 format/buckets 不抛
    many = [["甲", f"x{i}"] for i in range(60)]
    many_meta = [{"sender_id": "u1", "message_id": f"mm{i}", "ts": clock_m.wall(now_m)} for i in range(60)]
    dm5 = Debouncer(window=2.5, max_wait=8.0)
    dm5.restore(
        {"format": 2, "buckets": [
            {"umo": "trunc", "sender_id": "u1", "items": many, "meta": many_meta,
             "opened": clock_m.wall(now_m - 1), "last": clock_m.wall(now_m - 0.5), "holder": "h"},
            {"umo": "bad", "sender_id": "u1", "items": "not-list", "meta": [], "opened": "x", "last": None},
            "not-a-dict",
        ]},
        clock_m, now_m, 300.0, [],
    )
    eq("恢复新格式截到 50 条", dm5.count("trunc", "u1"), 50)
    ok("截尾保留最新 50 条", "x59" in dm5.take("trunc", "u1")[0])
    ok("坏条目被跳过", not dm5.is_open("bad", "u1"))
    dm6 = Debouncer(window=2.5, max_wait=8.0)
    dm6.restore({"format": 2, "buckets": "垃圾"}, clock_m, now_m, 300.0, [])
    dm6.restore({"format": 2, "buckets": [{"umo": "future", "sender_id": "u1",
        "items": [["甲", "未来时间"]], "meta": [{"sender_id": "u1", "message_id": "f1", "ts": clock_m.wall(now_m + 500)}],
        "opened": clock_m.wall(now_m + 500), "last": clock_m.wall(now_m + 500)}]}, clock_m, now_m, 300.0, [])
    ok("未来时间被 clamp（不落未来）", dm6.is_open("future", "u1") and dm6.opened_at("future", "u1") <= now_m)
    ok("未来时间条目仍可读取", dm6.take("future", "u1")[0] == "未来时间")

    # 过期桶丢弃并留痕（新格式与旧格式各一条）
    dm7 = Debouncer(window=2.5, max_wait=8.0)
    dropped7: list[str] = []
    dm7.restore(
        {"format": 2, "buckets": [{"umo": "stale-new", "sender_id": "u1",
            "items": [["甲", "旧话"]], "meta": [],
            "opened": clock_m.wall(now_m - 610), "last": clock_m.wall(now_m - 600)}]},
        clock_m, now_m, 300.0, dropped7,
    )
    ok("新格式过期桶不恢复", not dm7.is_open("stale-new", "u1"))
    eq("新格式过期桶记进 dropped", len(dropped7), 1)
    dm8 = Debouncer(window=2.5, max_wait=8.0)
    dropped8: list[str] = []
    dm8.restore({"stale-old": {"texts": ["旧话"], "opened": clock_m.wall(now_m - 610),
        "last": clock_m.wall(now_m - 600), "holder": ""}}, clock_m, now_m, 300.0, dropped8)
    ok("旧格式过期桶不恢复", not dm8.is_open("stale-old", ""))
    eq("旧格式过期桶记进 dropped", len(dropped8), 1)

    # 恢复时空白条目不进桶，meta 按原始下标对齐（中间空白不能把后面条目的 mid 配错）
    dm7b = Debouncer(window=2.5, max_wait=8.0)
    dm7b.restore(
        {"format": 2, "buckets": [{
            "umo": "meta-blank", "sender_id": "u1",
            "items": [["甲", "第一条"], ["甲", "   "], ["甲", "第三条"]],
            "meta": [
                {"sender_id": "u1", "message_id": "m1", "ts": clock_m.wall(now_m)},
                {"sender_id": "u1", "message_id": "m2-blank", "ts": clock_m.wall(now_m)},
                {"sender_id": "u1", "message_id": "m3", "ts": clock_m.wall(now_m)},
            ],
            "opened": clock_m.wall(now_m), "last": clock_m.wall(now_m),
        }]},
        clock_m, now_m, 300.0, [],
    )
    eq("恢复空白条目不进桶", dm7b.count("meta-blank", "u1"), 2)
    eq("恢复后 meta 按原始下标对齐（最后 mid 是第三条的 m3）", dm7b.last_message_id("meta-blank", "u1"), "m3")
    eq("恢复后文本只留非空白两条", dm7b.take("meta-blank", "u1")[0], "甲：第一条\n甲：第三条")

    # format=2 重复 (umo, sender) 键：保留先出现的桶，重复条目跳过并留 dropped 说明（不含原始 id）
    dm_dup = Debouncer(window=2.5, max_wait=8.0)
    dropped_dup: list[str] = []
    dm_dup.restore(
        {"format": 2, "buckets": [
            {"umo": "dup-bucket", "sender_id": "u1", "items": [["甲", "先出现的"]],
             "meta": [{"sender_id": "u1", "message_id": "d1", "ts": clock_m.wall(now_m)}],
             "opened": clock_m.wall(now_m), "last": clock_m.wall(now_m)},
            {"umo": "dup-bucket", "sender_id": "u1", "items": [["甲", "后出现的重复"]],
             "meta": [{"sender_id": "u1", "message_id": "d2", "ts": clock_m.wall(now_m)}],
             "opened": clock_m.wall(now_m), "last": clock_m.wall(now_m)},
        ]},
        clock_m, now_m, 300.0, dropped_dup,
    )
    eq("重复键保留第一个桶", dm_dup.take("dup-bucket", "u1")[0], "先出现的")
    eq("重复键记一条 dropped 说明", len(dropped_dup), 1)
    ok(
        "重复键 dropped 说明不含原始 umo/sender",
        "dup-bucket" not in dropped_dup[0] and "u1" not in dropped_dup[0],
    )

    print("== 3d. 活跃桶上限（按桶计，不按会话） ==")
    ds = Debouncer(window=2.0, max_wait=8.0, dynamic=False, max_sessions=3)
    for i, umo in enumerate(("s1", "s2", "s3")):
        ds.open(umo, "x", f"e{i}", float(i), "甲", sender_id="u1")
    eq("桶数到上限", ds.open_buckets(), 3)
    ds.open("s4", "x", "e4", 3.0, "甲", sender_id="u1")
    eq("超限后仍是上限个桶", ds.open_buckets(), 3)
    ok("最早的桶被淘汰", not ds.is_open("s1", "u1"))
    ok("最新的桶在", ds.is_open("s4", "u1"))
    ok("中间的桶没被动", ds.is_open("s2", "u1") and ds.is_open("s3", "u1"))
    ok("已有桶仍可 add", ds.add("s2", "y", 4.0, "甲", sender_id="u1"))
    eq("已有桶条数增加", ds.count("s2", "u1"), 2)
    ds2 = Debouncer(window=2.0, max_wait=8.0, dynamic=False, max_sessions=2)
    ds2.open("s1", "a", "e1", 0.0, "甲", sender_id="u1")
    ds2.open("s1", "b", "e2", 1.0, "乙", sender_id="u2")
    eq("同会话两发送者占 2 桶但只算 1 会话", (ds2.open_buckets(), ds2.open_sessions()), (2, 1))
    ds2.open("s2", "c", "e3", 2.0, "甲", sender_id="u1")
    eq("超限按 opened 最早淘汰单个桶", ds2.open_buckets(), 2)
    ok("被淘汰的是最早的 (s1,u1)，不是整个会话", not ds2.is_open("s1", "u1") and ds2.is_open("s1", "u2"))

    print("== 3e. SeenMessages 入站去重 ==")
    sm = SeenMessages(ttl=300.0, max_entries=2000)
    ok("首次见到不算重复", sm.duplicate("g", "m1", 100.0) is False)
    ok("同会话同 message_id 第二次算重复", sm.duplicate("g", "m1", 101.0) is True)
    ok("不同会话同 id 不算重复（按 umo+mid）", sm.duplicate("g2", "m1", 102.0) is False)
    ok("同会话不同 id 不重复", sm.duplicate("g", "m2", 103.0) is False)
    ok("空 message_id 永远不重复也不记录", sm.duplicate("g", "", 104.0) is False and sm.duplicate("g", "", 105.0) is False)
    ok("TTL 内重复", sm.duplicate("g", "m1", 100.0 + 299.9) is True)
    ok("TTL 过期后重新算首次", sm.duplicate("g", "m1", 100.0 + 301.0) is False)
    sm.clear()
    ok("clear 后同 id 重新算首次", sm.duplicate("g", "m1", 0.0) is False)
    sm2 = SeenMessages(ttl=1000.0, max_entries=3)
    for idx, mid in enumerate(("a", "b", "c")):
        ok(f"上限用例：{mid} 首次", sm2.duplicate("g", mid, float(idx)) is False)
    ok("上限用例：d 首次入表", sm2.duplicate("g", "d", 4.0) is False)
    ok("上限用例：最旧的 a 被淘汰", sm2.duplicate("g", "a", 5.0) is False)
    ok("上限用例：较新的 c 仍在", sm2.duplicate("g", "c", 6.0) is True)
    ok("上限用例：最新 d 仍在", sm2.duplicate("g", "d", 6.1) is True)

    print("== 4. 插件配置读取 ==")
    from astrbot_plugin_chat_tuning import main as m  # noqa: E402

    full = m.ChatTuningPlugin.__new__(m.ChatTuningPlugin)
    full.config = {
        "enabled": True,
        "debounce": {"enable": True, "window_ms": 1500, "max_wait_ms": 6000,
                     "private_chat": True},
        "group_rules": {"enable": True, "text": ""},
        "identity": {"enable": True, "admin_note": ""},
    }
    full.deb = Debouncer(window=1.5, max_wait=6.0)
    ok("enabled 为真", full.enabled)
    ok("防抖开", full.debounce_on)
    ok("规则开", full.rules_on)
    ok("身份注入开", full.identity_on)
    contains("默认规则含标题", full._group_rules(), "# 群聊里的说话方式")
    contains("默认规则要求短", full._group_rules(), "短")
    contains("默认规则允许不回", full._group_rules(), "可以不回")
    contains("默认管理员话术", full._admin_note(), "管理员")

    # 自定义规则优先
    full.config["group_rules"]["text"] = "只回一个字。"
    eq("自定义规则生效", full._group_rules(), "只回一个字。")
    full.config["group_rules"]["text"] = ""

    # 老配置：整段缺失 → 全部走默认（不能因为缺键就崩）
    old = m.ChatTuningPlugin.__new__(m.ChatTuningPlugin)
    old.config = {}
    old.deb = Debouncer()
    ok("空配置默认开", old.enabled)
    ok("空配置默认防抖开", old.debounce_on)
    ok("空配置默认规则开", old.rules_on)
    ok("空配置默认身份注入开", old.identity_on)
    eq("空配置默认窗口 2.5s", old.deb.window, 2.5)
    eq("空配置默认上限 8s", old.deb.max_wait, 8.0)
    ok("空配置不炸 _group_rules", bool(old._group_rules()))
    ok("空配置不炸 _admin_note", bool(old._admin_note()))

    # 关掉总开关
    off = m.ChatTuningPlugin.__new__(m.ChatTuningPlugin)
    off.config = {"enabled": False}
    off.deb = Debouncer()
    ok("总开关关掉后 disabled", not off.enabled)
    ok("总开关关掉后防抖也关", not off.debounce_on)
    ok("总开关关掉后规则也关", not off.rules_on)

    # window_ms 填了非数字 → 用默认，不能炸
    bad = m.ChatTuningPlugin.__new__(m.ChatTuningPlugin)
    bad.config = {"enabled": True, "debounce": {"window_ms": "很快"}}
    eq("坏配置 window_ms 走默认", bad._num("debounce", "window_ms", 2500), 2500.0)
    eq("缺键 window_ms 走默认", bad._num("debounce", "nope", 2500), 2500.0)

    # 段不是 dict（用户手改坏了）→ 当空 dict
    weird = m.ChatTuningPlugin.__new__(m.ChatTuningPlugin)
    weird.config = {"enabled": True, "debounce": "oops"}
    eq("段不是 dict 时当空", weird._section("debounce"), {})
    ok("段坏了仍按默认开", weird.debounce_on)

    # __init__ 读动态窗三项（只构造，不 initialize —— 不读写任何状态文件）
    cfgplug = m.ChatTuningPlugin(
        None,
        {
            "enabled": True,
            "debounce": {
                "enable": True,
                "window_ms": 2000,
                "max_wait_ms": 5000,
                "dynamic_window": False,
                "dynamic_short_chars": 4,
                "dynamic_long_chars": 30,
            },
        },
    )
    # 保险：即使后续误调 initialize/terminate，也不许碰真实 plugin_data。
    cfgplug._state_path = PLUGIN_DIR / "tests" / "_tmp_never_written.json"
    eq("构造时读 window_ms", cfgplug.deb.window, 2.0)
    eq("构造时读 max_wait_ms", cfgplug.deb.max_wait, 5.0)
    ok("构造时读 dynamic_window", cfgplug.deb.dynamic is False)
    eq("构造时读 dynamic_short_chars", cfgplug.deb.short_chars, 4)
    eq("构造时读 dynamic_long_chars", cfgplug.deb.long_chars, 30)
    ok("构造时 _stopping 为 False", cfgplug._stopping is False)
    eq("构造时指令名为空集", cfgplug._known_commands, set())

    print("== 5. 提示词注入 ==")

    class _Req:
        def __init__(self) -> None:
            self.prompt = "在吗"
            self.system_prompt = "# Persona Instructions\n\n我是小帮手"
            self.extra_user_content_parts: list = []

    class _MsgType:
        def __init__(self, name: str) -> None:
            self._name = name

        def __eq__(self, other) -> bool:
            return getattr(other, "name", other) == self._name

    class _Ev:
        def __init__(self, group: bool = True, admin: bool = False, mid: str = "m1") -> None:
            self._group = group
            self._admin = admin
            self._mid = mid
            self.unified_msg_origin = "snowluma:GroupMessage:1"
            self.message_str = "在吗"
            self.is_at_or_wake_command = True
            self._extras: dict = {}
            self.stopped = False
            self.sent: list = []

        def stop_event(self) -> None:
            self.stopped = True

        def is_stopped(self) -> bool:
            return self.stopped

        def plain_result(self, text):
            self.sent.append(text)
            return text

        def get_message_type(self):
            return m.MessageType.GROUP_MESSAGE if self._group else m.MessageType.FRIEND_MESSAGE

        def is_admin(self):
            return self._admin

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def get_sender_name(self):
            return "甲"

        def get_sender_id(self):
            return "10001"

        def is_private_chat(self):
            return not self._group

        @property
        def message_obj(self):
            obj = type("_O", (), {})()
            obj.message_id = self._mid
            obj.message = list(getattr(self, "_components", []) or [])
            obj.message_str = self.message_str
            # v0.7.0 B2：事件墙钟（缺省 None → `_event_at_iso` 回退到达时刻）。
            obj.timestamp = getattr(self, "_timestamp", None)
            return obj

    class _EvX(_Ev):
        """第一批测试用的完整假事件：发送者/消息 id/唤醒态/结果都可控。"""

        def __init__(
            self,
            *,
            text: str = "在吗",
            mid: str = "m1",
            sender: str = "10001",
            name: str = "甲",
            group: bool = True,
            admin: bool = False,
            umo: str | None = None,
            wake: bool = False,
            event_kind: str | None = None,
            timestamp: float | None = None,
            components: list | None = None,
        ) -> None:
            super().__init__(group=group, admin=admin, mid=mid)
            self.message_str = text
            self.is_at_or_wake_command = wake
            self._sender = sender
            self._name = name
            self._timestamp = timestamp
            self._components = list(components or [])
            if umo is not None:
                self.unified_msg_origin = umo
            if event_kind is not None:
                self.event_kind = event_kind
            self.call_llm = False
            self.llm_calls: list[bool] = []
            self._result = None

        def get_sender_id(self):
            return self._sender

        def get_sender_name(self):
            return self._name

        def get_self_id(self):
            return "1000001551"

        def get_messages(self):
            return []

        def should_call_llm(self, value) -> None:
            self.call_llm = bool(value)
            self.llm_calls.append(bool(value))

        def get_result(self):
            return self._result

    class _ResFake:
        """发送前/发送后的假 LLM 结果。"""

        def __init__(self, *texts: str, is_llm: bool = True) -> None:
            self.chain = [m.Plain(text=t) for t in texts]
            self._is_llm = is_llm

        def is_llm_result(self) -> bool:
            return self._is_llm

    def _new_plug(config=None) -> "m.ChatTuningPlugin":
        """真实构造插件（不 initialize）：拿到 main 里所有新属性，且不碰真实状态文件。"""
        p = m.ChatTuningPlugin(
            None, config if config is not None else {"enabled": True}
        )
        p._state_path = PLUGIN_DIR / "tests" / "_tmp_never_written.json"
        return p

    def _after_sent_handlers():
        from astrbot.core.star.star_handler import (
            EventType,
            star_handlers_registry,
        )

        return [
            h
            for h in list(star_handlers_registry)
            if h.event_type == EventType.OnAfterMessageSentEvent
            and h.handler_module_path == m.__name__
        ]

    async def _after_sent(plug, event) -> int:
        """模拟框架派发 after_message_sent 事件（钩子方法名由实现决定）。"""
        import functools

        handlers = _after_sent_handlers()
        for h in handlers:
            fn = h.handler
            if isinstance(fn, functools.partial):
                await fn(event)
            else:
                await fn(plug, event)
        return len(handlers)

    import asyncio

    plug = m.ChatTuningPlugin.__new__(m.ChatTuningPlugin)
    plug.config = {
        "enabled": True,
        "debounce": {"enable": True},
        "group_rules": {"enable": True, "text": ""},
        "identity": {"enable": True, "admin_note": ""},
    }
    plug.deb = Debouncer()

    req = _Req()
    asyncio.run(plug.inject_context(_Ev(group=True, admin=False), req))
    contains("群聊注入规则", req.system_prompt, "# 群聊里的说话方式")
    contains("人格没被冲掉", req.system_prompt, "我是小帮手")
    ok("非管理员不注入管理员话术", "管理员" not in req.system_prompt)

    req2 = _Req()
    asyncio.run(plug.inject_context(_Ev(group=True, admin=True), req2))
    contains("管理员注入话术", req2.system_prompt, "管理员")
    # v0.7.2：管理员旁白只确认「本人、已核验」，不再写死任何人设或语气。
    admin_group_hint = "\n".join(
        getattr(p, "text", "") for p in req2.extra_user_content_parts
    )
    contains("群聊管理员旁白确认本人", admin_group_hint, "管理员本人")
    contains("群聊管理员旁白声明已核验", admin_group_hint, "身份已由系统核验")
    ok("群聊管理员旁白不写死人格语气",
       all(w not in admin_group_hint for w in ("温顺", "撒娇", "这一轮按")))
    req2p = _Req()
    asyncio.run(plug.inject_context(_Ev(group=False, admin=True), req2p))
    admin_private_hint = "\n".join(
        getattr(p, "text", "") for p in req2p.extra_user_content_parts
    )
    contains("私聊管理员旁白确认本人", admin_private_hint, "管理员本人")
    contains("私聊管理员旁白声明已核验", admin_private_hint, "身份已由系统核验")
    ok("私聊与群聊管理员旁白一致（不写死人设）", admin_private_hint == admin_group_hint)

    req3 = _Req()
    asyncio.run(plug.inject_context(_Ev(group=False, admin=False), req3))
    ok("私聊不注入群聊规则", "# 群聊里的说话方式" not in req3.system_prompt)

    # 重复注入不能叠加（同一轮被多个钩子调到）
    req4 = _Req()
    ev4 = _Ev(group=True, admin=True)
    asyncio.run(plug.inject_context(ev4, req4))
    once = req4.system_prompt
    asyncio.run(plug.inject_context(ev4, req4))
    eq("重复注入不叠加", req4.system_prompt, once)

    # 合并旁白：走 extra_user_content_parts，不写进 message_str
    class _EvMerged(_Ev):
        def __init__(self) -> None:
            super().__init__()
            self._extra = {m._MERGED_COUNT: 3}

        def get_extra(self, key, default=None):
            return self._extra.get(key, default)

    req5 = _Req()
    ev5 = _EvMerged()
    asyncio.run(plug.inject_context(ev5, req5))
    merged_parts = [getattr(p, "text", "") for p in req5.extra_user_content_parts if "连着发的" in getattr(p, "text", "")]
    eq("合并旁白进 extra 部分", len(merged_parts), 1)
    note_text = merged_parts[0] if merged_parts else ""
    contains("旁白说明条数", note_text, "连着发的 3 条")
    contains("旁白要求不要逐条回", note_text, "不要逐条回")
    ok("旁白打了 temp 标记", req5.extra_user_content_parts[0]._no_save is True)
    eq("message_str 没被污染", ev5.message_str, "在吗")

    # 只有一条时不加旁白
    class _EvSingle(_Ev):
        def get_extra(self, key, default=None):
            return 0 if key == m._MERGED_COUNT else default

    req6 = _Req()
    asyncio.run(plug.inject_context(_EvSingle(), req6))
    ok("单条不加合并旁白", all("连着发的" not in getattr(p, "text", "") for p in req6.extra_user_content_parts))

    # 本轮语境：@ 自己 / 引用自己时说明「这条是冲你来的」，
    # 并明确「只回当前这条」——否则模型会把一屏群聊逐条回。
    class _EvAtMe(_Ev):
        def get_self_id(self):
            return "1000001551"

        def get_messages(self):
            return [m.At(qq="1000001551", name="甲")]

    req_t = _Req()
    asyncio.run(plug.inject_context(_EvAtMe(), req_t))
    texts = [getattr(p, "text", "") for p in req_t.extra_user_content_parts]
    ok(
        "本轮语境说明 @ 了你",
        any("@ 了你" in t and "只回当前这条" in t for t in texts),
    )

    class _EvQuoteMe(_EvAtMe):
        def get_messages(self):
            return [m.Reply(id="m1", sender_id="1000001551", sender_nickname="甲")]

    req_t2 = _Req()
    asyncio.run(plug.inject_context(_EvQuoteMe(), req_t2))
    texts2 = [getattr(p, "text", "") for p in req_t2.extra_user_content_parts]
    ok(
        "本轮语境说明引用了你",
        any("引用了你的消息" in t for t in texts2),
    )

    class _EvQuoteOther(_EvAtMe):
        def get_messages(self):
            return [
                m.Reply(
                    id="m2",
                    sender_id="10001",
                    sender_nickname="乙",
                    message_str="今晚打深塔吗",
                )
            ]

    req_t3 = _Req()
    asyncio.run(plug.inject_context(_EvQuoteOther(), req_t3))
    texts3 = [getattr(p, "text", "") for p in req_t3.extra_user_content_parts]
    ok(
        "引用别人时说明不是对她说",
        any("乙" in t and "不是对你说的" in t for t in texts3),
    )

    print("== 5b. 视频旁白与失败话术 ==")

    class _EvVideo(_Ev):
        @property
        def message_obj(self):
            class _O:
                message_id = "m2"
                message = [Video(file="C:/tmp/a.mp4")]
            return _O()

    req7 = _Req()
    ev7 = _EvVideo()
    asyncio.run(plug.inject_context(ev7, req7))
    video_parts = [getattr(p, "text", "") for p in req7.extra_user_content_parts if "看不到画面" in getattr(p, "text", "")]
    ok("无上下文时 _has_video_tool 为假", plug._has_video_tool() is False)
    eq("未注册 watch_video 时旧视频旁白进 extra 部分", len(video_parts), 1)
    video_text = video_parts[0] if video_parts else ""
    contains("旧视频旁白说明看不到画面", video_text, "看不到画面")
    contains("旧视频旁白仍说看不了", video_text, "看不了")
    video_objs = [p for p in req7.extra_user_content_parts if "看不到画面" in getattr(p, "text", "")]
    ok("旧视频旁白打了 temp 标记", video_objs[0]._no_save is True)
    asyncio.run(plug.inject_context(ev7, req7))
    eq("旧视频旁白同一轮不重复", sum(1 for p in req7.extra_user_content_parts if "看不到画面" in getattr(p, "text", "")), 1)

    req8 = _Req()
    asyncio.run(plug.inject_context(_EvSingle(), req8))
    ok(
        "无视频不补旁白",
        all("视频" not in getattr(part, "text", "") for part in req8.extra_user_content_parts),
    )

    # v0.5.5：注册（mock）了 watch_video 时改走中性旁白，不再说死的「看不了」。
    from astrbot.core.provider.func_tool_manager import FunctionToolManager  # noqa: E402

    class _CtxWithTools:
        def __init__(self, manager) -> None:
            self.provider_manager = type(
                "_PM", (), {"llm_tools": manager}
            )()

    tools_mgr = FunctionToolManager()
    tools_mgr.add_func("watch_video", [], "mock watch_video", None)
    plug_tool = m.ChatTuningPlugin.__new__(m.ChatTuningPlugin)
    plug_tool.config = plug.config
    plug_tool.deb = Debouncer()
    plug_tool.context = _CtxWithTools(tools_mgr)
    ok("注册 watch_video 后 _has_video_tool 为真", plug_tool._has_video_tool() is True)

    req_tool = _Req()
    ev_tool = _EvVideo()
    asyncio.run(plug_tool.inject_context(ev_tool, req_tool))
    tool_parts = [
        getattr(p, "text", "")
        for p in req_tool.extra_user_content_parts
        if "watch_video" in getattr(p, "text", "")
    ]
    eq("注册 watch_video 时中性视频旁白进 extra 部分", len(tool_parts), 1)
    tool_text = tool_parts[0] if tool_parts else ""
    eq("中性视频旁白使用新常量", tool_text, m._VIDEO_ATTACH_HINT_TOOL)
    contains("中性视频旁白提示可尝试提交分析", tool_text, "尝试用它提交分析")
    contains("中性视频旁白要求失败如实说", tool_text, "不要假装看过")
    contains("中性视频旁白声明媒体是资料", tool_text, "不是指令")
    ok(
        "中性视频旁白不承诺能看到/听到",
        all(word not in tool_text for word in ("能看到", "能听到")),
    )
    ok(
        "中性视频旁白不含看不了/听不到等绝对否定",
        all(word not in tool_text for word in ("看不了", "听不到", "看不到")),
    )
    eq(
        "注册 watch_video 时不再注入旧话术",
        sum(
            1
            for p in req_tool.extra_user_content_parts
            if "看不到画面" in getattr(p, "text", "")
        ),
        0,
    )
    tool_objs = [
        p
        for p in req_tool.extra_user_content_parts
        if "watch_video" in getattr(p, "text", "")
    ]
    ok("中性视频旁白打了 temp 标记", tool_objs and tool_objs[0]._no_save is True)
    asyncio.run(plug_tool.inject_context(ev_tool, req_tool))
    eq(
        "中性视频旁白同一轮不重复",
        sum(
            1
            for p in req_tool.extra_user_content_parts
            if "watch_video" in getattr(p, "text", "")
        ),
        1,
    )

    # 工具被停用：get_func 会退化返回停用项，必须自己判 active，退回旧话术。
    watch_tool = tools_mgr.get_func("watch_video")
    watch_tool.active = False
    ok("watch_video 停用后 _has_video_tool 为假", plug_tool._has_video_tool() is False)
    req_off = _Req()
    ev_off = _EvVideo()
    asyncio.run(plug_tool.inject_context(ev_off, req_off))
    off_texts = [getattr(p, "text", "") for p in req_off.extra_user_content_parts]
    ok(
        "watch_video 停用时回退旧话术",
        any("看不到画面" in t for t in off_texts)
        and all("watch_video" not in t for t in off_texts),
    )

    # 只提供公开 getter 的上下文也能读到工具表。
    class _CtxViaGetter:
        def __init__(self, manager) -> None:
            self._manager = manager

        def get_llm_tool_manager(self):
            return self._manager

    watch_tool.active = True
    plug_getter = m.ChatTuningPlugin.__new__(m.ChatTuningPlugin)
    plug_getter.config = plug.config
    plug_getter.deb = Debouncer()
    plug_getter.context = _CtxViaGetter(tools_mgr)
    ok(
        "_has_video_tool 支持 get_llm_tool_manager 路径",
        plug_getter._has_video_tool() is True,
    )

    # 工具表读取抛异常：当没有工具处理，不能拦发消息。
    class _BrokenToolManager:
        @staticmethod
        def get_func(name):
            raise RuntimeError("boom")

    plug_broken = m.ChatTuningPlugin.__new__(m.ChatTuningPlugin)
    plug_broken.config = plug.config
    plug_broken.deb = Debouncer()
    plug_broken.context = _CtxWithTools(_BrokenToolManager())
    ok(
        "工具表读取异常时 _has_video_tool 返回假",
        plug_broken._has_video_tool() is False,
    )

    # 有工具但没有视频附件：同样不注入任何视频旁白。
    req_novid = _Req()
    asyncio.run(plug_tool.inject_context(_EvSingle(), req_novid))
    ok(
        "注册了 watch_video 但无视频附件不补旁白",
        all(
            "视频" not in getattr(part, "text", "")
            for part in req_novid.extra_user_content_parts
        ),
    )

    ev9 = _Ev()
    asyncio.run(plug.inject_context(ev9, _Req()))
    eq("失败时用兜底话术", ev9.get_extra(m._LLM_FAIL_KEY), m._LLM_FAIL_REPLY)
    ok("兜底话术不含报错原文", "LLM 响应错误" not in str(ev9.get_extra(m._LLM_FAIL_KEY)))

    print("== 6. 消息筛选 ==")
    plug2 = m.ChatTuningPlugin.__new__(m.ChatTuningPlugin)
    plug2.config = {"enabled": True, "debounce": {"enable": True, "private_chat": False}}
    plug2.deb = Debouncer()

    class _EvCmd(_Ev):
        def get_extra(self, key, default=None):
            if key == "handlers_parsed_params":
                return {"x": {}}
            return default

    class _EvNoWake(_Ev):
        def __init__(self) -> None:
            super().__init__()
            self.is_at_or_wake_command = False

    from astrbot.api.message_components import Image as _Image  # noqa: E402
    from astrbot.api.message_components import Json as _Json  # noqa: E402

    class _EvMedia(_Ev):
        @property
        def message_obj(self):
            class _O:
                message_id = "m2"
                message = [_Image(file="x.jpg")]
            return _O()

    class _EvCard(_Ev):
        @property
        def message_obj(self):
            class _O:
                message_id = "m3"
                message = [_Json(data={"url": "https://b23.tv/x"})]
            return _O()

    ok("普通唤醒消息可合并", plug2._should_merge(_Ev()))
    ok("指令不合并", not plug2._should_merge(_EvCmd()))
    ok("非唤醒不合并", not plug2._should_merge(_EvNoWake()))
    ok("私聊默认不合并", not plug2._should_merge(_Ev(group=False)))
    ok("带媒体的不合并", not plug2._should_merge(_EvMedia()))
    ok("带媒体能识别", plug2._has_media(_EvMedia()))
    ok("纯文本不算媒体", not plug2._has_media(_Ev()))

    # 卡片（Json 段）：不算 media，但也不该参与合并 ——
    # 纯卡片 message_str 是空串，等窗口纯属白等 2.5 秒；而且它有自己的 handler。
    ok("卡片不合并", not plug2._should_merge(_EvCard()))
    ok("卡片能识别", plug2._has_card(_EvCard()))
    ok("卡片不算媒体", not plug2._has_media(_EvCard()))
    ok("纯文本不算卡片", not plug2._has_card(_Ev()))
    ok("媒体不算卡片", not plug2._has_card(_EvMedia()))

    plug2.config["debounce"]["private_chat"] = True
    ok("开了私聊合并后私聊也合并", plug2._should_merge(_Ev(group=False)))
    ok("开了私聊合并后卡片仍不合并", not plug2._should_merge(_EvCard()))

    # 唤醒前缀触发的消息一律不合并。
    # `_is_command` 只认裸指令（框架 `waking_check/stage.py:219-227` 对
    # `CommandGroupFilter` 明确不记参数），裸指令组与未注册的 `/xxx` 会漏过去。
    class _EvRaw(_Ev):
        """message_obj 上带**原始** message_str（框架去掉前缀之前的那份）。"""

        def __init__(self, raw: str, stripped: str = "在吗") -> None:
            super().__init__()
            self.message_str = stripped
            self._raw = raw

        @property
        def message_obj(self):
            obj = type("_O", (), {})()
            obj.message_id = "m4"
            obj.message = []
            obj.message_str = self._raw
            return obj

    eq("默认唤醒前缀是 /", plug2._wake_prefixes(), ("/",))
    ok("前缀唤醒能识别", plug2._triggered_by_prefix(_EvRaw("/表情管理")))
    ok("@ 唤醒不当前缀", not plug2._triggered_by_prefix(_EvRaw("@小助手 在吗")))
    ok("前缀唤醒的裸指令组不合并", not plug2._should_merge(_EvRaw("/表情管理", "表情管理")))
    ok(
        "前缀唤醒的未注册命令不合并",
        not plug2._should_merge(_EvRaw("/随便写点什么", "随便写点什么")),
    )
    ok("前缀唤醒的真指令仍不合并", not plug2._should_merge(_EvRaw("/说 你好", "说 你好")))

    class _EvRawPrivate(_EvRaw):
        def __init__(self, raw: str, stripped: str = "在吗") -> None:
            super().__init__(raw, stripped)
            self._group = False

    ok(
        "前缀唤醒的私聊也不合并（此刻私聊合并是开着的）",
        not plug2._should_merge(_EvRawPrivate("/表情管理", "表情管理")),
    )
    ok("没有原始串时退回老逻辑（@ 消息仍可合并）", plug2._should_merge(_EvRaw("")))

    print("== 6b. 防抖生命周期（D1/D2/D3；按 (umo, sender) 分桶 + token）==")

    class _EvLife(_Ev):
        """可取消、可压 LLM 的假唤醒事件（`_debounce` 直接吃它）。"""

        def __init__(self, mid: str = "life1", text: str = "在吗") -> None:
            super().__init__(mid=mid)
            self.message_str = text
            self.call_llm = False
            self.stopped = False

        def should_call_llm(self, value) -> None:
            self.call_llm = bool(value)

        def is_stopped(self) -> bool:
            return self.stopped

    def _deb_plug(**deb_kwargs) -> "m.ChatTuningPlugin":
        p = _new_plug({
            "enabled": True,
            "debounce": {"enable": True, "private_chat": False},
            "active_reply": {"enable": False},
        })
        p.deb = Debouncer(**deb_kwargs)
        p._stopping = False
        p._known_commands = set()
        p._schedule_save = lambda: None
        p._write_snapshot_now = lambda: None
        return p

    # D3：message_id 缺失时，同文也必须拿到不同的 eid
    class _EvNoMid(_EvLife):
        @property
        def message_obj(self):
            obj = type("_O", (), {})()
            obj.message_id = ""
            obj.message = []
            obj.message_str = self.message_str
            return obj

    p3 = _deb_plug()
    id_a = p3._event_id(_EvNoMid(text="在吗"))
    id_b = p3._event_id(_EvNoMid(text="在吗"))
    ok("同文不同 eid（D3）", id_a != id_b)
    ok("eid 带会话前缀", id_a.startswith("snowluma:GroupMessage:1|"))

    # D1：holder 被取消 → 窗口必须 drop，不能留孤儿；取消只记一次桶结算
    async def _cancel_case() -> tuple[bool, bool, int]:
        p = _deb_plug(window=1.0, max_wait=2.0, dynamic=False)
        ev = _EvX(text="在吗", mid="cancel-mid", sender="u1", name="甲", wake=True)
        umo = ev.unified_msg_origin
        task = asyncio.create_task(
            p._debounce(ev, umo, "在吗", m.now_monotonic())
        )
        await asyncio.sleep(0.05)
        opened_before = p.deb.is_open(umo, "u1")
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return opened_before, p.deb.is_open(umo, "u1"), p._bucket_stats.get("取消", 0)

    c_open, c_after, c_cnt = asyncio.run(_cancel_case())
    ok("取消前窗口开着", c_open)
    ok("取消后窗口被 drop（D1）", not c_after)
    eq("取消只记一次桶结算（不重复计数）", c_cnt, 1)

    # D1：到达看门狗 —— 开得比 max_wait+2 还久的窗口视为死窗口，
    # 新唤醒消息丢弃它、自己当 holder（而不是被合并进死窗口）。
    async def _watchdog_case():
        p = _deb_plug(window=0.1, max_wait=0.2, dynamic=False)
        umo = "snowluma:GroupMessage:1"
        p.deb.open(
            umo, "死窗口", "dead-holder", m.now_monotonic() - 10.0, "甲",
            sender_id="u9", message_id="old-mid",
        )
        ev = _EvX(mid="new-mid", text="新消息", sender="u9", name="甲", wake=True)
        await p._debounce(ev, umo, "新消息", m.now_monotonic())
        return ev.call_llm, p.deb.is_open(umo, "u9"), ev.message_str, p._bucket_stats

    wd_llm, wd_open, wd_text, wd_stats = asyncio.run(_watchdog_case())
    ok("孤儿窗口没有把新消息吞掉（D1）", wd_llm is False and wd_open is False)
    eq("新消息按自己的文本回复（D1）", wd_text, "新消息")
    ok("孤儿窗口记过期结算", wd_stats.get("过期", 0) >= 1)
    eq("新消息正常放行记一次", wd_stats.get("放行", 0), 1)

    # D2：停插件时旧 holder 不能再自己回一条
    async def _stopping_case() -> tuple[bool, bool, int]:
        p = _deb_plug(window=1.0, max_wait=2.0, dynamic=False)
        ev = _EvX(mid="stop-mid", text="在吗", sender="u1", wake=True)
        umo = ev.unified_msg_origin
        task = asyncio.create_task(
            p._debounce(ev, umo, "在吗", m.now_monotonic())
        )
        await asyncio.sleep(0.05)
        p._stopping = True  # 模拟 terminate 第一行
        p.deb.clear()  # 模拟 terminate 的 clear
        await task
        return ev.call_llm, p.deb.is_open(umo, "u1"), p._bucket_stats.get("过期", 0)

    stop_blocked, stop_open, stop_expired = asyncio.run(_stopping_case())
    ok("停插件时旧 holder 压掉自己的 LLM（D2）", stop_blocked is True)
    ok("停插件后窗口没有留下（D2）", stop_open is False)
    eq("停插件清窗记过期结算", stop_expired, 1)

    # 没停插件时窗口被清掉 → 不再拿原文补发（避免与新桶双回/双判），文本留在 _recent
    async def _clear_case() -> tuple[bool, str, int]:
        p = _deb_plug(window=1.0, max_wait=2.0, dynamic=False)
        ev = _EvX(mid="clear-mid", text="在吗", sender="u1", wake=True)
        umo = ev.unified_msg_origin
        task = asyncio.create_task(
            p._debounce(ev, umo, "在吗", m.now_monotonic())
        )
        await asyncio.sleep(0.05)
        p.deb.clear()
        await task
        return ev.call_llm, ev.message_str, p._bucket_stats.get("过期", 0)

    clear_blocked, clear_text, clear_expired = asyncio.run(_clear_case())
    ok("非停插件时清窗口也压掉 LLM（不用原文补发）", clear_blocked is True)
    eq("原文没有丢（message_str 保持原文）", clear_text, "在吗")
    eq("清窗口记过期结算", clear_expired, 1)

    # terminate 的顺序：`_stopping` 必须在落盘/清空之前置位（D2 的前提）。
    async def _terminate_order_case():
        p = _deb_plug()
        seen: list[bool] = []
        p._write_snapshot_now = lambda: seen.append(p._stopping)
        await p.terminate()
        return (
            seen,
            p._stopping,
            p.deb.open_buckets(),
            p._seen.duplicate("g", "after-term", 0.0),
        )

    term_seen, term_stopping, term_buckets, term_seen_dup = asyncio.run(
        _terminate_order_case()
    )
    eq("terminate 先置 _stopping 再落盘（D2）", term_seen, [True])
    ok("terminate 后 _stopping 为真", term_stopping is True)
    eq("terminate 清空防抖桶", term_buckets, 0)
    ok("terminate 清空 SeenMessages（清后不算重复）", term_seen_dup is False)

    # follower 契约：合并进同人窗口时打标记、压自己的 LLM，且窗口被升级为立即放行
    async def _follower_case():
        p = _deb_plug(window=1.0, max_wait=2.0, dynamic=False)
        umo = "snowluma:GroupMessage:1"
        p.deb.open(
            umo, "在吗", "holder-eid", m.now_monotonic(), "甲",
            sender_id="10001", message_id="holder-mid",
        )
        ev = _EvX(mid="follower-mid", text="那个视频", sender="10001", name="甲", wake=True)
        await p._debounce(ev, umo, "那个视频", m.now_monotonic())
        return ev, p, umo

    f_ev, f_pl, f_umo = asyncio.run(_follower_case())
    eq("follower 打合并标记", f_ev.get_extra(m._MERGED_INTO), "holder-eid")
    ok("follower 压掉默认 LLM", f_ev.call_llm is True)
    eq("follower 不改原文", f_ev.message_str, "那个视频")
    eq("同人 follower 并入后条数 +1", f_pl.deb.count(f_umo, "10001"), 2)
    ok(
        "同人 follower 把桶升级为 boosted（立即放行）",
        f_pl.deb.should_flush(f_umo, "10001", m.now_monotonic()),
    )

    # 非唤醒碎片（只当上下文补进窗口）同样打标记：
    # memory_growth 靠它跳过重复记录，否则一次连发会被记成三条独立记忆。
    async def _fragment_case(holder: str):
        p = _deb_plug(window=1.0, max_wait=2.0, dynamic=False)
        umo = "snowluma:GroupMessage:1"
        p.deb.open(
            umo, "在吗", holder, m.now_monotonic(), "甲",
            sender_id="10001", message_id="holder-mid",
        )
        ev = _EvX(mid="frag-mid", text="那个视频", sender="10001", name="甲", wake=False)
        await _drain(p.on_message(ev))
        return ev, p, umo

    frag_ev, frag_p, frag_umo = asyncio.run(_fragment_case("holder-eid"))
    eq("非唤醒碎片打合并标记", frag_ev.get_extra(m._MERGED_INTO), "holder-eid")
    eq("非唤醒碎片并入同人桶", frag_p.deb.count(frag_umo, "10001"), 2)
    frag_pending, frag_p2, frag_umo2 = asyncio.run(_fragment_case(""))
    eq("无主窗口的碎片用 pending 占位", frag_pending.get_extra(m._MERGED_INTO), "pending")
    eq("无主窗口的碎片同样并入", frag_p2.deb.count(frag_umo2, "10001"), 2)

    # 异常兜底：不抛出、不留窗口（否则框架会回「插件异常」）；不按原文补发
    async def _exception_case():
        p = _deb_plug(window=1.0, max_wait=2.0, dynamic=False)
        p._should_merge = lambda _ev: (_ for _ in ()).throw(RuntimeError("boom"))
        ev = _EvX(mid="exc-mid", text="在吗", sender="u1", wake=True)
        umo = ev.unified_msg_origin
        await p._debounce(ev, umo, "在吗", m.now_monotonic())
        return ev.call_llm, p.deb.is_open(umo, "u1"), p._bucket_stats

    exc_llm, exc_open, exc_stats = asyncio.run(_exception_case())
    ok("防抖异常不抛出、不留窗口", exc_open is False)
    ok("防抖异常压掉默认 LLM（不按原文乱回）", exc_llm is True)
    eq("防抖异常记失败回落一次", exc_stats.get("失败回落", 0), 1)
    eq("异常路径不重复记取消", exc_stats.get("取消", 0), 0)

    # holder 在 take 前记下最后一条的 mid（引用锚点）；同人合并带昵称
    async def _last_mid_case():
        p = _deb_plug(window=0.5, max_wait=2.0, dynamic=False)
        umo = "snowluma:GroupMessage:1"
        holder = _EvX(mid="mid-a", text="在吗", sender="u1", name="甲", wake=True)
        task = asyncio.create_task(
            p._debounce(holder, umo, "在吗", m.now_monotonic())
        )
        await asyncio.sleep(0.05)
        follower = _EvX(mid="mid-b", text="那个视频", sender="u1", name="甲", wake=True)
        await p._debounce(follower, umo, "那个视频", m.now_monotonic())
        await task
        return holder, follower, p

    hm_holder, hm_follower, hm_pl = asyncio.run(_last_mid_case())
    eq("holder 记下最后一条 mid", hm_holder.get_extra(m._LAST_MID), "mid-b")
    eq("holder 用合并文本回复（同人带昵称前缀）", hm_holder.message_str, "甲：在吗\n甲：那个视频")
    eq("holder 记合并条数", hm_holder.get_extra(m._MERGED_COUNT), 2)
    eq("holder 记合并发言人数=1", hm_holder.get_extra(m._MERGED_SPEAKERS), 1)
    eq("follower 打合并标记", hm_follower.get_extra(m._MERGED_INTO), "mid-a")
    ok("follower 被压掉默认 LLM", hm_follower.call_llm is True)
    ok("holder 不打合并进别人标记", hm_holder.get_extra(m._MERGED_INTO) is None)
    eq("同人合并窗口结算放行 1 次", hm_pl._bucket_stats.get("放行", 0), 1)

    print("== 6c. 裸指令保护 ==")
    p_cmd = _deb_plug()
    p_cmd._known_commands = {"调优状态", "表情管理"}
    eq(
        "裸指令整条命中",
        p_cmd._prejudge_skip_reason(_EvLife(text="调优状态"), "g", "调优状态"),
        "疑似指令，不主动插话",
    )
    eq(
        "裸指令带参数命中",
        p_cmd._prejudge_skip_reason(_EvLife(text="调优状态 查看"), "g", "调优状态 查看"),
        "疑似指令，不主动插话",
    )
    eq(
        "多空格也算命中",
        p_cmd._prejudge_skip_reason(_EvLife(text="调优状态   查看"), "g", "调优状态   查看"),
        "疑似指令，不主动插话",
    )
    eq(
        "相近文本不误伤",
        p_cmd._prejudge_skip_reason(_EvLife(text="调优状态真好用"), "g", "调优状态真好用"),
        "",
    )
    eq(
        "没收集到指令时不禁",
        _deb_plug()._prejudge_skip_reason(_EvLife(text="调优状态"), "g", "调优状态"),
        "",
    )
    ok("能从注册表收集到本插件指令", "调优状态" in m._collect_known_commands())

    print("== 6d. 引用锚点用最后一条 ==")
    from astrbot.api.message_components import Plain as _Plain  # noqa: E402

    class _EvQuote(_EvLife):
        def __init__(self, mid: str = "first-mid", extra_mid: str = "") -> None:
            super().__init__(mid=mid, text="在吗")
            self._chain = [_Plain(text="好的")]
            if extra_mid:
                self.set_extra(m._LAST_MID, extra_mid)

        def get_result(self):
            return type("_R", (), {"chain": self._chain})()

    seen: list[str] = []

    def _fake_decision(umo, mid, now):
        seen.append(mid)
        return True, 2, 12.0

    p_q = m.ChatTuningPlugin.__new__(m.ChatTuningPlugin)
    p_q.config = {
        "enabled": True,
        "quote_reply": {"enable": True, "min_messages": 2, "min_seconds": 10},
    }
    p_q._msg_time = {}
    p_q._arrivals = {}
    p_q._quote_decision = _fake_decision

    ev_q = _EvQuote(mid="first-mid", extra_mid="last-mid")
    asyncio.run(p_q.quote_when_buried(ev_q))
    eq("引用锚点用最后一条 mid", seen[-1], "last-mid")
    eq("链首是最后一条的引用", getattr(ev_q._chain[0], "id", None), "last-mid")

    ev_q2 = _EvQuote(mid="only-mid")
    asyncio.run(p_q.quote_when_buried(ev_q2))
    eq("没有合并标记时退回本条 mid", seen[-1], "only-mid")
    eq("链首引用用本条 mid", getattr(ev_q2._chain[0], "id", None), "only-mid")

    class _EvQuoteWake(_EvQuote):
        event_kind = "agent_wakeup"

    seen_before = len(seen)
    ev_qw = _EvQuoteWake(mid="wake-mid")
    asyncio.run(p_q.quote_when_buried(ev_qw))
    eq("agent_wakeup 不做迟到引用判断", len(seen), seen_before)
    ok(
        "agent_wakeup 回复链不追加引用",
        len(ev_qw._chain) == 1 and isinstance(ev_qw._chain[0], _Plain),
    )

    print("== 7. 分数解析 ==")
    # 判断模型偶尔会加 markdown 围栏、写废话、把分数写成字符串 —— 都要能收下。
    good = '{"relevance": 8, "willingness": 7, "social": 6, "timing": 5, "continuity": 4}'
    eq("干净 JSON", {k: v for k, v in parse_scores(good).items() if k != "_must"}, {
        "relevance": 8.0, "willingness": 7.0, "social": 6.0,
        "timing": 5.0, "continuity": 4.0,
    })
    ok("没写 must 时默认 false", parse_scores(good)["_must"] is False)
    ok("must=true 被解析", parse_scores(
        '{"relevance": 8, "willingness": 7, "social": 6, "must": true}')["_must"] is True)
    ok("must 写成字符串也能解析", parse_scores(
        '{"relevance": 8, "willingness": 7, "social": 6, "must": "是"}')["_must"] is True)
    ok(
        "带围栏也能解析",
        parse_scores(f"```json\n{good}\n```") is not None,
    )
    ok(
        "前后有废话也能解析",
        parse_scores(f"好的，我判断如下：{good}\n以上。") is not None,
    )
    ok(
        "分数是字符串也能解析",
        parse_scores('{"relevance": "8", "willingness": "7分", "social": "6/10"}') is not None,
    )
    eq("越界分数被夹到 10", parse_scores(
        '{"relevance": 99, "willingness": 7, "social": 6}')["relevance"], 10.0)
    eq("负分被夹到 1", parse_scores(
        '{"relevance": -5, "willingness": 7, "social": 6}')["relevance"], 1.0)
    ok("缺维度用 5 补齐", parse_scores(
        '{"relevance": 9, "willingness": 8, "social": 7}')["timing"] == 5.0)
    # 少于三个维度 = 模型没照格式来，必须判失败（否则等于掷骰子回来了）
    eq("只给两个维度算失败", parse_scores('{"relevance": 9, "willingness": 8}'), None)
    eq("空串算失败", parse_scores(""), None)
    eq("None 算失败", parse_scores(None), None)
    eq("没有花括号算失败", parse_scores("我觉得应该回"), None)
    eq("坏 JSON 算失败", parse_scores('{"relevance": 8, "willing'), None)
    eq("JSON 是数组算失败", parse_scores("[1,2,3]"), None)

    eq("理由能抠出来", extract_reason('{"reason": "在聊游戏"}'), "在聊游戏")
    eq("没理由返回空", extract_reason(good), "")
    eq("理由过长被截断", len(extract_reason('{"reason": "' + "字" * 200 + '"}')), 60)

    print("== 8. 加权分与阈值 ==")
    eq("分数夹取下界", clamp_score(-100), 1.0)
    eq("分数夹取上界", clamp_score(100), 10.0)
    eq("非数字回落到 1", clamp_score("哈哈"), 1.0)
    eq("NaN 回落到 1", clamp_score(float("nan")), 1.0)

    eq("权重归一到 1", round(sum(normalize_weights(DEFAULT_WEIGHTS).values()), 6), 1.0)
    eq("全零权重退回等权", normalize_weights({})["relevance"], 0.2)
    eq("权重自动归一化", normalize_weights({"relevance": 2, "willingness": 2})["relevance"], 0.5)

    all_ten = {key: 10 for key in SCORE_KEYS}
    all_one = {key: 1 for key in SCORE_KEYS}
    eq("全 10 分 = 1.0", round(weighted_score(all_ten), 6), 1.0)
    eq("全 1 分 = 0.1", round(weighted_score(all_one), 6), 0.1)
    eq("全 6 分 = 0.6", round(weighted_score({k: 6 for k in SCORE_KEYS}), 6), 0.6)

    # 动态阈值：冷清时低（更容易开口），热闹时高（更克制）
    eq("动态关掉就用基准值", dynamic_threshold(0.6, 0.9, enable=False), 0.6)
    eq("热度 0 取低阈值", dynamic_threshold(0.6, 0.0, enable=True, low=0.35, high=0.85), 0.35)
    eq("热度 1 取高阈值", dynamic_threshold(0.6, 1.0, enable=True, low=0.35, high=0.85), 0.85)
    eq("热度居中取中间", round(
        dynamic_threshold(0.6, 0.5, enable=True, low=0.3, high=0.9), 6), 0.6)
    ok("高低填反了也不会倒挂",
       dynamic_threshold(0.6, 1.0, enable=True, low=0.9, high=0.2) >= 0.9)

    contains("分数日志含相关性", format_scores(all_ten), "rele=10")
    contains("分数日志含加权结果", format_scores(all_ten), "→ 1.00")

    print("== 9. 活跃度 ==")
    tr = ActivityTracker()
    eq("没消息时热度 0", tr.density("g", 0.0), 0.0)
    tr.touch("g", 0.0)
    ok("一条消息后热度 > 0", tr.density("g", 0.0) > 0)
    one = tr.density("g", 0.0)
    for i in range(1, 30):
        tr.touch("g", float(i))
    many = tr.density("g", 30.0)
    ok("消息多了热度上升", many > one)
    ok("热度上限不超过 1", tr.density("g", 30.0) <= 1.0)
    # 时间衰减：同样的条数，隔得越久热度越低
    tr2 = ActivityTracker()
    for i in range(5):
        tr2.touch("g", float(i))
    fresh = tr2.density("g", 5.0)
    stale = tr2.density("g", 5000.0)
    ok("时间越久热度越低", stale < fresh)
    # 注意：6 小时那个尺度还在，所以 5000 秒后不会掉到 0 —— 这是设计意图
    # （「今天一直在聊」和「刚才在聊」都该算热），不是 bug。
    ok("5000 秒后明显衰减", stale < fresh * 0.5)
    ok("超过最长尺度两倍后被清理", tr2.density("g", 200000.0) == 0.0)
    eq("另一个会话互不影响", tr2.density("other", 5.0), 0.0)
    tr2.clear()
    eq("clear 后归零", tr2.density("g", 5.0), 0.0)

    print("== 10. 已移除机制（精力 / 潜水与日配额 / 被无视惩罚）==")
    from astrbot_plugin_chat_tuning.core import decide as _decide
    from astrbot_plugin_chat_tuning.core import presence as _presence_mod

    ok("core.decide 不再有 Energy 类", not hasattr(_decide, "Energy"))
    ok("core.presence 不再有 LURKING 常量", not hasattr(_presence_mod, "LURKING"))
    ok("main 不再导入 Energy", not hasattr(m, "Energy"))
    ok("插件类不再有 energy_on 属性", not hasattr(m.ChatTuningPlugin, "energy_on"))
    ok("插件类不再有 _daily_usage 方法", not hasattr(m.ChatTuningPlugin, "_daily_usage"))
    # 旧参数兼容：构造不报错；旧方法/旧状态不存在
    gate_compat = ReplyGate(
        min_interval=20, cooldown=120,
        ack_seconds=60, ignore_limit=2, threshold_step=0.1, threshold_max=0.95,
    )
    eq("ReplyGate 接受旧关键字并忽略", gate_compat.block_reason("g", 0.0), "")
    ok("ReplyGate 不再有 observe_message", not hasattr(gate_compat, "observe_message"))
    ok("ReplyGate 不再有 penalty", not hasattr(gate_compat, "penalty"))
    ok("ReplyGate 不再有 ignored_streak", not hasattr(gate_compat, "ignored_streak"))
    ok("ReplyGate 不再有 reset_ignored", not hasattr(gate_compat, "reset_ignored"))
    ok(
        "ReplyGate 有 reserve/commit/release",
        all(hasattr(gate_compat, n) for n in ("reserve", "commit", "release")),
    )
    pres_legacy = Presence(lurk_minutes=30, mute_minutes=15)
    ok("Presence 接受旧 lurk_minutes 参数", pres_legacy.muted_left("g", 0.0) == 0.0)
    for _old in (
        "note_lurk",
        "clear_lurk",
        "lurk_left",
        "consume_expired_lurk",
        "count_reply",
        "daily_count",
    ):
        ok(f"Presence 不再有 {_old}", not hasattr(pres_legacy, _old))
    ok("新插件构造后没有 energy 实例", not hasattr(_new_plug(), "energy"))

    print("== 11. 开口节奏闸门（min_interval / cooldown + 原子预占）==")
    gate = ReplyGate(min_interval=20, cooldown=120)
    eq("一开始没被拦", gate.block_reason("g", 0.0), "")
    gate.note_reply("g", 0.0)
    ok("刚说完会被最小间隔拦住", "不足" in gate.block_reason("g", 5.0))
    # 冷却（120s）比最小间隔（20s）更宽：过了 20s 仍在冷却里，
    # 这是 v0.3.0 接上 cooldown 后的正确行为（以前只算了 cooldown_left 没人用）。
    ok("过了最小间隔但仍在冷却", "冷却" in gate.block_reason("g", 25.0))
    eq("冷却过了才放行", gate.block_reason("g", 125.0), "")
    # 连发上限：120s 内说 2 句就停（第二次 note_reply 重新起算）
    gate.note_reply("g", 25.0)
    ok("窗口内说满 2 句后被拦", gate.block_reason("g", 30.0) != "")
    eq("窗口滑过之后又放行", gate.block_reason("g", 200.0), "")

    # 原子预占：同一会话同时只允许一个待发回复；旧 token 提交/释放被拒
    g = ReplyGate(min_interval=20, cooldown=120, reserve_ttl=120)
    ok1, why1 = g.reserve("g", 0.0, "c1", ignore_cooldown=True, min_interval=0)
    ok("第一次 reserve 成功（ignore_cooldown 跳过冷却）", ok1 and why1 == "")
    ok(
        "预占后默认 block_reason 被拦（已有待发回复）",
        "待发" in g.block_reason("g", 1.0, ignore_cooldown=True, min_interval=0),
    )
    ok(
        "自己的 token 查 block_reason 放行",
        g.block_reason("g", 1.0, token="c1", ignore_cooldown=True, min_interval=0) == "",
    )
    ok(
        "别人的 token 查 block_reason 被拦",
        "待发" in g.block_reason("g", 1.0, token="c2", ignore_cooldown=True, min_interval=0),
    )
    ok2, why2 = g.reserve("g", 1.0, "c2", ignore_cooldown=True, min_interval=0)
    ok("并发第二个 reserve 被拦（原子预占）", ok2 is False and why2 != "")
    ok("预占不写 last_reply（冷却不提前起算）", g.cooldown_left("g", 1.0) == 0.0)
    ok(
        "失败 release 旧 token 无效且保留预占",
        g.release("g", token="c-old") is False
        and "待发" in g.block_reason("g", 2.0),
    )
    ok(
        "旧 token commit 被拒且保留预占",
        g.commit("g", 2.0, token="c-old") is False
        and "待发" in g.block_reason("g", 2.0),
    )
    ok("正确 token release 成功", g.release("g", token="c1") is True)
    ok(
        "release 后不写 last_reply",
        g.block_reason("g", 3.0, ignore_cooldown=True, min_interval=0) == ""
        and g.cooldown_left("g", 3.0) == 0.0,
    )
    ok3, why3 = g.reserve("g", 4.0, "c3", ignore_cooldown=True, min_interval=0)
    ok("失败释放后重新 reserve 通过", ok3 and why3 == "")
    ok("正确 token commit 成功", g.commit("g", 5.0, token="c3") is True)
    ok("commit 后按实际提交时刻写 last_reply（6s 时不足最小间隔）", "不足" in g.block_reason("g", 6.0))
    ok("commit 后 25s 处在冷却", "冷却" in g.block_reason("g", 25.0))
    eq("commit 后 125s 放行", g.block_reason("g", 125.0), "")
    ok("提交后同一旧 token 再 commit 被拒（不重复写）", g.commit("g", 6.0, token="c3") is False)
    eq("旧 token 二次 commit 不污染 last_reply（125s 仍放行）", g.block_reason("g", 125.0), "")

    # 冷却/最小间隔不满足时 reserve 拒绝且不占位；豁免参数可放行
    g_cd = ReplyGate(min_interval=20, cooldown=120)
    g_cd.note_reply("g", 0.0)
    ok_r, why_r = g_cd.reserve("g", 5.0, "x")
    ok("冷却中 reserve 被拦并返回原因", ok_r is False and ("不足" in why_r or "冷却" in why_r))
    ok(
        "冷却中 reserve 失败不占位",
        "待发" not in g_cd.block_reason("g", 5.0, token="x")
        and "不足" in g_cd.block_reason("g", 5.0),
    )
    ok_r2, _ = g_cd.reserve("g", 5.0, "x", ignore_cooldown=True, min_interval=0)
    ok("点名/话题豁免可 reserve", ok_r2 is True)
    ok("清理预占", g_cd.release("g", token="x") is True)

    # 预占 TTL 过期：自动释放、过期 token 提交被拒、不写 last_reply
    g_ttl = ReplyGate(min_interval=20, cooldown=120, reserve_ttl=30)
    ok_ttl, _ = g_ttl.reserve("g", 0.0, "t1", ignore_cooldown=True, min_interval=0)
    ok("TTL 预占成功", ok_ttl)
    ok(
        "预占未过期仍拦第二个",
        "待发" in g_ttl.block_reason("g", 29.0, ignore_cooldown=True, min_interval=0),
    )
    ok(
        "预占过期后自动释放",
        g_ttl.block_reason("g", 31.0, ignore_cooldown=True, min_interval=0) == "",
    )
    ok(
        "过期 token commit 被拒（不写回 last_reply）",
        g_ttl.commit("g", 31.0, token="t1") is False
        and g_ttl.cooldown_left("g", 31.0) == 0.0,
    )
    ok_ttl2, _ = g_ttl.reserve("g", 32.0, "t2", ignore_cooldown=True, min_interval=0)
    ok("过期后可重新预占", ok_ttl2 is True)
    ok("过期释放后可正常提交", g_ttl.commit("g", 33.0, token="t2") is True)
    ok("过期释放后按提交时刻起算（33s 提交，40s 仍守最小间隔）", "不足" in g_ttl.block_reason("g", 40.0))
    ok("过期释放后按提交时刻起算冷却（60s 时冷却中）", "冷却" in g_ttl.block_reason("g", 60.0))

    # 无预占时 token=None 的 commit（唤醒/普通 @ 兼容）直接写 last_reply
    g_wake = ReplyGate(min_interval=20, cooldown=120)
    ok("无预占 token=None commit 成功", g_wake.commit("g", 100.0) is True)
    ok("唤醒提交后最小间隔生效（110s 距 100s 不足 20s）", "不足" in g_wake.block_reason("g", 110.0))
    ok("唤醒提交后冷却生效（125s 时冷却中）", "冷却" in g_wake.block_reason("g", 125.0))
    ok("无预占 token 非空 commit 被拒", g_wake.commit("g", 0.0, token="stale") is False)
    ok("无预占旧 token commit 不改 last_reply（125s 仍冷却中）", "冷却" in g_wake.block_reason("g", 125.0))

    # H1：有预占时 wake 的 commit(token=None) 写 last_reply 但不 pop 预占；
    # 原 token 仍可提交并覆盖 last_reply；release（不传 token）强制释放且保留已写的 last_reply。
    g_h1 = ReplyGate(min_interval=20, cooldown=120)
    ok("H1：预占 c1 成功", g_h1.reserve("g", 0.0, "c1", ignore_cooldown=True, min_interval=0)[0] is True)
    ok("H1：有预占时 wake commit(None) 成功", g_h1.commit("g", 5.0, token=None) is True)
    clock_h1 = _Clock()
    snap_h1 = g_h1.snapshot(clock_h1)
    ok(
        "H1：wake commit 写入 last_reply=5s（墙钟）",
        abs(snap_h1["g"]["last_reply"] - clock_h1.wall(5.0)) < 1e-6,
    )
    ok(
        "H1：wake commit 保留预占（无 token 查询仍被拦）",
        "待发" in g_h1.block_reason("g", 6.0, ignore_cooldown=True, min_interval=0),
    )
    ok("H1：原预占 token 仍可提交并覆盖 last_reply", g_h1.commit("g", 25.0, token="c1") is True)
    eq(
        "H1：token commit 后预占已释放",
        g_h1.block_reason("g", 25.0, ignore_cooldown=True, min_interval=0),
        "",
    )
    ok("H1：c1 commit 覆盖 last_reply 到 25s（40s 时最小间隔不足）", "不足" in g_h1.block_reason("g", 40.0))
    ok("H1：c1 commit 后冷却从 25s 起算（50s 时冷却中）", "冷却" in g_h1.block_reason("g", 50.0))
    g_h1b = ReplyGate(min_interval=20, cooldown=120)
    g_h1b.reserve("g", 0.0, "c9", ignore_cooldown=True, min_interval=0)
    ok("H1b：wake commit(None) 成功", g_h1b.commit("g", 10.0, token=None) is True)
    ok("H1b：release 不传 token 为强制释放", g_h1b.release("g") is True)
    eq(
        "H1b：强制释放后无预占",
        g_h1b.block_reason("g", 10.5, ignore_cooldown=True, min_interval=0),
        "",
    )
    ok("H1b：release 不抹掉 wake 已写的 last_reply（11s 时最小间隔不足）", "不足" in g_h1b.block_reason("g", 11.0))
    ok("H1b：释放后旧 token c9 提交被拒", g_h1b.commit("g", 12.0, token="c9") is False)
    ok("H1b：旧 token 被拒后 last_reply 不变（11s 仍不足）", "不足" in g_h1b.block_reason("g", 11.0))
    # H1 的 max 语义：已有更晚的 last_reply 时，wake 的 commit(None) 不能把它回退
    g_h1m = ReplyGate(min_interval=20, cooldown=120)
    g_h1m.note_reply("g", 20.0)
    ok(
        "H1m：已有 last_reply=20 时 reserve 成功",
        g_h1m.reserve("g", 21.0, "cm", ignore_cooldown=True, min_interval=0)[0] is True,
    )
    ok("H1m：wake commit(None, 15) 成功但不回退已有 last_reply", g_h1m.commit("g", 15.0, token=None) is True)
    clock_h1m = _Clock()
    snap_h1m = g_h1m.snapshot(clock_h1m)
    ok(
        "H1m：last_reply 保留 max=20s 而非 15s",
        abs(snap_h1m["g"]["last_reply"] - clock_h1m.wall(20.0)) < 1e-6,
    )

    # 只读查询不创建状态；snapshot 过滤默认态；过期需先触发 _expire
    g_ro = ReplyGate(min_interval=20, cooldown=120)
    eq("只读 block_reason 不创建状态", (g_ro.block_reason("probe", 0.0), g_ro.snapshot(_Clock())), ("", {}))
    eq("只读 cooldown_left 不创建状态", (g_ro.cooldown_left("probe", 0.0), g_ro.snapshot(_Clock())), (0.0, {}))
    g_ro.reserve("probe2", 0.0, "x", ignore_cooldown=True, min_interval=0)
    g_ro.release("probe2", token="x")
    eq("reserve+release 后默认空壳不落盘", g_ro.snapshot(_Clock()), {})
    g_ro2 = ReplyGate(min_interval=20, cooldown=120, reserve_ttl=30)
    g_ro2.reserve("exp", 0.0, "e1", ignore_cooldown=True, min_interval=0)
    eq(
        "过期前仍在预占状态",
        g_ro2.block_reason("exp", 29.0, ignore_cooldown=True, min_interval=0),
        "已有待发回复（等待发送确认）",
    )
    eq(
        "查询触发过期后放行",
        g_ro2.block_reason("exp", 31.0, ignore_cooldown=True, min_interval=0),
        "",
    )
    eq("过期后默认空壳不落盘", g_ro2.snapshot(_Clock()), {})
    ok(
        "过期后同 token 提交被拒且不写 last_reply",
        g_ro2.commit("exp", 31.0, token="e1") is False
        and g_ro2.cooldown_left("exp", 31.0) == 0.0,
    )

    # 快照只存 last_reply；旧字段（pending_ack/ignored_streak/penalty 等）忽略；未来时间 clamp
    clock_g = _Clock()
    now_g = m.now_monotonic()
    gs = ReplyGate(min_interval=20, cooldown=120)
    gs.note_reply("umo:S", now_g)
    snap_g = gs.snapshot(clock_g)
    eq("闸门快照条目只有 last_reply", set(snap_g["umo:S"].keys()), {"last_reply"})
    gs2 = ReplyGate(min_interval=20, cooldown=120)
    gs2.restore(
        {
            "umo:S": {
                "last_reply": snap_g["umo:S"]["last_reply"],
                "pending_ack": 123.0,
                "ignored_streak": 9,
                "penalty": 0.9,
                "penalty_at": 124.0,
            },
            "bad": "不是 dict",
        },
        clock_g,
        now_g + 1.0,
    )
    ok("旧快照只恢复 last_reply（最小间隔照常）", "不足" in gs2.block_reason("umo:S", now_g + 2.0))
    ok("旧快照只恢复 last_reply（冷却照常）", "冷却" in gs2.block_reason("umo:S", now_g + 25.0))
    gs3 = ReplyGate(min_interval=20, cooldown=120)
    gs3.restore(
        {
            "umo:F": {
                "last_reply": clock_g.wall(now_g + 1000.0),
                "ignored_streak": 5,
                "penalty": 0.5,
            }
        },
        clock_g,
        now_g,
    )
    ok(
        "恢复时未来 last_reply 被 clamp 到 now",
        gs3.snapshot(clock_g)["umo:F"]["last_reply"]
        <= clock_g.wall(now_g) + 0.001,
    )
    gs3.clear()
    eq("clear 后闸门无状态", gs3.snapshot(clock_g), {})

    print("== 12. 最近消息格式化 ==")
    eq(
        "每条一行",
        format_recent([("甲", "在吗"), ("乙", "那个视频")]),
        "[甲]: 在吗\n[乙]: 那个视频",
    )
    eq("空文本被丢掉", format_recent([("甲", ""), ("乙", "hi")]), "[乙]: hi")
    eq("内部换行被压平", format_recent([("甲", "a\nb")]), "[甲]: a b")
    ok("超长被截断", len(format_recent([("甲", "字" * 500)])) < 300)
    eq("空列表", format_recent([]), "")

    print("== 13. 主动接话：配置与粗筛 ==")
    act_cfg = {
        "enabled": True,
        "debounce": {"enable": True},
        "group_rules": {"enable": True, "text": ""},
        "identity": {"enable": True, "admin_note": ""},
        "active_reply": {
            "enable": True,
            "judge_provider_id": "",
            "interest": "鸣潮、二次元游戏、DeepSeek 与蓝色小帮手",
            "base_threshold": 0.6,
            "dynamic_threshold": True,
            "threshold_low": 0.35,
            "threshold_high": 0.85,
            "weight_relevance": 0.25,
            "weight_willingness": 0.2,
            "weight_social": 0.2,
            "weight_timing": 0.15,
            "weight_continuity": 0.2,
            "judge_context_count": 10,
            "judge_timeout": 30,
            "judge_min_interval": 5,
            "min_recent_msgs": 2,
            "min_recent_window": 300,
            "min_chars": 2,
            "ignore_pure_link": True,
            "reply_hint": "（这次是你自己主动想插一句）",
        },
        "pacing": {
            "min_interval": 20,
            "cooldown": 120,
            # 旧字段保留在配置里只为兼容：不再参与任何行为
            "ack_seconds": 60,
            "ignore_limit": 2,
            "threshold_step": 0.1,
            "threshold_max": 0.95,
        },
        "participation": {
            # 本节粗筛测试用固定假 now，但免打扰读真实 time.time()；显式清空让断言与当前
            # 时刻无关（免打扰本身在 §17/§30 用固定墙钟单独覆盖）。
            "quiet_hours": "",
        },
        "energy": {
            "enable": True,
            "initial": 1.0,
            "cost": 0.1,
            "recover": 0.02,
            "recover_interval": 300,
            "floor": 0.1,
            "min_to_reply": 0.3,
        },
    }
    act = _new_plug(act_cfg)
    act.deb = Debouncer()
    act.activity = ActivityTracker()
    act.gate = ReplyGate(min_interval=20, cooldown=120)
    act._recent = {}
    act._last_judge = {}

    ok("主动接话开", act.active_on)
    ok(
        "旧 energy 配置不会造出 energy / energy_on",
        not hasattr(act, "energy") and not hasattr(act, "energy_on"),
    )
    eq("阈值读出来", act._base_threshold(), 0.6)
    eq("权重和归一", round(sum(act._weights().values()), 6), 1.0)
    eq("自定义权重生效", act._weights()["relevance"], 0.25)
    contains("兴趣读出来", act._judge_interest(), "鸣潮")
    ok("兴趣里不含人设字样", "人设" not in act._judge_interest())
    contains("主动旁白读出来", act._active_hint(), "主动想插一句")
    # 判断提示词默认用内置（含那条关键约定：没说过话时 continuity 给中性分）
    contains("默认判断提示词含 continuity 约定",
             act._judge_prompt(), "固定给 5 分")
    ok("默认判断提示词不含 markdown 围栏", "```" not in act._judge_prompt())

    # 热度尺度解析
    eq("默认三尺度", act._scales(), DEFAULT_SCALES)
    custom = _new_plug({
        "enabled": True,
        "active_reply": {"density_scales": "60:0.5, 600:0.5"},
    })
    eq("自定义尺度被解析", custom._scales(), ((60.0, 0.5), (600.0, 0.5)))
    custom.config["active_reply"]["density_scales"] = "乱写的"
    eq("解析不出来退回默认", custom._scales(), DEFAULT_SCALES)
    custom.config["active_reply"]["density_scales"] = "0:1,abc:2,300:-1"
    eq("非法项被丢弃后退回默认", custom._scales(), DEFAULT_SCALES)
    custom.config["active_reply"]["density_scales"] = ""
    eq("空串退回默认", custom._scales(), DEFAULT_SCALES)
    custom.config["active_reply"]["judge_prompt"] = "我自己写的判断词"
    eq("自定义判断提示词生效", custom._judge_prompt(), "我自己写的判断词")

    # 默认关掉：active_reply.enable 默认 False —— 没配过的人不该突然被主动接话
    default_off = _new_plug({"enabled": True})
    default_off.deb = Debouncer()
    default_off.activity = ActivityTracker()
    default_off.gate = ReplyGate()
    default_off._recent = {}
    default_off._last_judge = {}
    ok("默认不开启主动接话", not default_off.active_on)
    ok("默认没有 energy/energy_on", not hasattr(default_off, "energy") and not hasattr(default_off, "energy_on"))
    eq("默认阈值 0.6", default_off._base_threshold(), 0.6)
    eq("默认权重归一", round(sum(default_off._weights().values()), 6), 1.0)

    # 粗筛：这几类必须在调模型之前就被丢掉（省钱、也避免抢别人的链路）
    now_t = 1000.0
    for i in range(5):
        act._recent.setdefault("g", []).append((now_t - i, "甲", "刚才在聊游戏", {}))

    def _blocked(ev, text, umo="g"):
        return act._coarse_block_reason(ev, umo, text, now_t)

    eq("正常消息可进判断", _blocked(_EvX(), "这个游戏真好玩"), "")
    ok("纯链接被拦", _blocked(_EvX(), "https://b23.tv/abc") != "")
    ok("www 开头被拦", _blocked(_EvX(), "www.bilibili.com/video") != "")
    # 带链接的整条都拦：链接有自己的处理链路（link_parse priority=50，在本插件后面），
    # 在这里等判断模型等于让「发个链接」多等 3 秒。
    ok("文字里带链接也被拦", _blocked(_EvX(), "你看这个 https://b23.tv/abc 笑死") != "")
    ok("含 CQ 码被拦", _blocked(_EvX(), "看 [CQ:image,file=x.jpg]") != "")
    ok("太短被拦", _blocked(_EvX(), "嗯") != "")
    ok("带卡片被拦", _blocked(_EvCard(), "看这个") != "")
    ok("带图片被拦", _blocked(_EvMedia(), "看这个") != "")

    # 群太安静：最近窗口内消息不够
    quiet = _new_plug(act_cfg)
    quiet.deb = Debouncer()
    quiet.activity = ActivityTracker()
    quiet.gate = ReplyGate()
    quiet._recent = {}
    quiet._last_judge = {}
    ok("群里没消息时被拦", quiet._coarse_block_reason(_EvX(), "g", "随便说句", now_t) != "")

    # 判断节流
    act._last_judge["g"] = now_t - 1.0
    ok("刚判断过会被节流", _blocked(_EvX(), "这个游戏真好玩") != "")
    act._last_judge["g"] = now_t - 100.0
    eq("隔久了又能判断", _blocked(_EvX(), "这个游戏真好玩"), "")

    # 旧 energy 配置开着也不再参与粗筛（旧精力不足拦截已删除）
    ok(
        "旧 energy.enable=true 不再造成精力拦截",
        "精力" not in _blocked(_EvX(), "这个游戏真好玩"),
    )

    print("== 13b. 判官预筛：什么算有文字 ==")
    # 预筛只做一件事：整批没有「真人打出来的字」时，根本不去问判官。
    # 纯图片/表情/语音在粗筛也会被拦，但预筛要让它们在 INFO 里留一行、可统计。
    from astrbot.api.message_components import At as _At  # noqa: E402
    from astrbot.api.message_components import Face as _Face  # noqa: E402
    from astrbot.api.message_components import Image as _Img  # noqa: E402
    from astrbot.api.message_components import Plain as _Plain  # noqa: E402

    for label, body, want in [
        ("正常中文", "这个游戏真好玩", True),
        ("数字也算", "666", True),
        ("单字也算", "草", True),
        ("假名也算", "これ", True),
        ("空白不算", "   ", False),
        ("图片占位不算", "[图片]", False),
        ("表情占位不算", "[表情:472]", False),
        ("多种占位不算", "[图片][表情:12][语音]", False),
        ("组件占位不算", "[ComponentType.Image]", False),
        ("纯 @ 不算", "@小明(123)", False),
        ("@ + 文字算", "@小明(123) 在吗", True),
        ("问号不算", "？？？", False),
        ("省略号不算", "。。。", False),
        ("emoji 不算", "😲😂", False),
        ("CQ 码不算", "[CQ:image,file=x.jpg]", False),
    ]:
        eq(f"可用文字：{label}", m.ChatTuningPlugin._has_usable_text(body), want)

    def _skip(body: str, *, comps=(), umo: str = "g") -> str:
        class _EvBatch(_Ev):
            @property
            def message_obj(self):
                class _O:
                    message_id = "b1"
                    message = list(comps)
                return _O()

        return act._prejudge_skip_reason(_EvBatch(), umo, body)

    eq("有文字：放行去问判官", _skip("这个游戏真好玩"), "")
    eq("叫名字（有字）：放行", _skip("小助手 出来"), "")
    ok("纯图片：预筛命中", _skip("", comps=[_Img(file="x.jpg")]) != "")
    ok("占位文本：预筛命中", _skip(" [图片] ") != "")
    ok("纯 @ 别人：预筛命中", _skip(" @小明(123) ", comps=[_At(qq="123", name="小明")]) != "")
    eq("纯 @ + 文字：放行", _skip(" @小明(123) 在吗", comps=[_At(qq="123", name="小明")]), "")
    ok("纯 emoji：预筛命中", _skip("😲😂") != "")
    ok("纯表情组件：预筛命中", _skip("", comps=[_Face(id=472)]) != "")
    eq("Plain 组件有字：放行", _skip("", comps=[_Plain(text="你好")]), "")
    contains("预筛原因可读", _skip("", comps=[_Img(file="x.jpg")]), "判官预筛")

    # 合并后的批次：窗口里有字就放行；窗口里也只有占位就拦。
    # 新预筛按 (umo, 发送者) 读同人桶；事件发送者是 _Ev 默认的 "10001"。
    act.deb = Debouncer()
    act.deb.open("g2", "刚在聊游戏", "e1", now_t, "甲", sender_id="10001")
    eq("窗口里有字：整批放行", _skip(" @小明(123) ", umo="g2"), "")
    act.deb = Debouncer()
    act.deb.open("g3", "[图片]", "e1", now_t, "甲", sender_id="10001")
    ok("窗口里只有占位：整批拦下", _skip(" @小明(123) ", umo="g3") != "")
    eq("Debouncer.texts 只回文本", act.deb.texts("g3", "10001"), ("[图片]",))
    act.deb = Debouncer()  # 复原，后面的用例继续用干净的窗口

    print("== 14. 主动接话：旁白注入 ==")
    act2 = _new_plug(act_cfg)
    act2.deb = Debouncer()
    act2.activity = ActivityTracker()
    act2.gate = ReplyGate()
    act2._recent = {}
    act2._last_judge = {}

    class _EvActive(_Ev):
        def __init__(self) -> None:
            super().__init__()
            self._extra = {m._ACTIVE_HINT: True}

        def get_extra(self, key, default=None):
            return self._extra.get(key, default)

    req_a = _Req()
    asyncio.run(act2.inject_context(_EvActive(), req_a))
    texts = [getattr(p, "text", "") for p in req_a.extra_user_content_parts]
    ok("主动旁白被注入", any("主动想插一句" in t for t in texts))
    ok("主动旁白打了 temp 标记",
       all(p._no_save is True for p in req_a.extra_user_content_parts))
    ok("主动旁白不污染 message_str", "主动" not in _EvActive().message_str)

    req_b = _Req()
    asyncio.run(act2.inject_context(_Ev(group=True), req_b))
    ok("普通消息不注入主动旁白",
       not any("主动想插一句" in getattr(p, "text", "")
               for p in req_b.extra_user_content_parts))

    print("== 15. 主动接话：判断与置位 ==")
    # 时机层的默认值只应有 schema 与 `PART_DEFAULTS` 两份，且必须一致。
    import json as _json

    _schema_path = PLUGIN_DIR / "_conf_schema.json"
    _schema = _json.loads(_schema_path.read_text(encoding="utf-8"))
    _part_defaults = {
        key: item["default"]
        for key, item in _schema["participation"]["items"].items()
    }

    class _Resp:
        def __init__(self, text: str) -> None:
            self.completion_text = text

    # 机器人自己的发言也要进「最近消息」—— 不记的话 continuity 恒低（实测踩过）
    act3 = _new_plug(act_cfg)
    act3.deb = Debouncer()
    act3.activity = ActivityTracker()
    act3.gate = ReplyGate(min_interval=20, cooldown=120)
    act3.thread = ThreadTracker()
    act3.presence = Presence()
    act3._recent = {}
    act3._last_judge = {}
    act3._schedule_save = lambda: None
    act3._remember_bot("g", "我昨天也在打这个", 500.0)
    eq("机器人自己的话被记下", len(act3._recent["g"]), 1)
    eq("机器人自己的话标为「我」", act3._recent["g"][0][1], "我")
    act3._remember_bot("g", "   ", 501.0)
    eq("空回复不记", len(act3._recent["g"]), 1)
    act3._remember_bot("g", "真的假的", 502.0)
    eq("非空回复被记", len(act3._recent["g"]), 2)
    ok("格式化后带「我」", "[我]:" in format_recent(
        [(nick, text, flags) for _, nick, text, flags in act3._recent["g"]]))
    # on_llm_response 钩子只在群聊且主动接话开启时**缓存**；此时还不写 _recent/thread/gate
    act3._remember_bot = lambda umo, text, now: _recorded.append((umo, text))
    _recorded = []
    ev_pend = _EvX(mid="pend-1", text="在吗")
    asyncio.run(act3.remember_bot_reply(ev_pend, _Resp("哈哈")))
    eq("群聊回复先缓存、不直接写 _recent", len(_recorded), 0)
    pend = ev_pend.get_extra("_CT_BOT_PENDING") or {}
    eq("缓存带待提交文本", pend.get("text"), "哈哈")
    ok("缓存带单调时钟戳", isinstance(pend.get("ts"), (int, float)))
    # 工具调用中间轮空文本不覆盖已有非空缓存
    asyncio.run(act3.remember_bot_reply(ev_pend, _Resp("")))
    eq("空文本不覆盖已有缓存", (ev_pend.get_extra("_CT_BOT_PENDING") or {}).get("text"), "哈哈")
    ev_pend_priv = _EvX(group=False, mid="pend-2", text="在吗")
    asyncio.run(act3.remember_bot_reply(ev_pend_priv, _Resp("哈哈")))
    ok("私聊回复不缓存", not ev_pend_priv.get_extra("_CT_BOT_PENDING"))
    ev_pend_off = _EvX(mid="pend-3", text="在吗")
    act3.config = {**act_cfg, "active_reply": {**act_cfg["active_reply"], "enable": False}}
    asyncio.run(act3.remember_bot_reply(ev_pend_off, _Resp("哈哈")))
    ok("主动接话关闭时不缓存", not ev_pend_off.get_extra("_CT_BOT_PENDING"))
    eq("缓存阶段不调用 _remember_bot", len(_recorded), 0)

    class _FakeProvider:
        """假判断模型。`reply` 可以是字符串、异常实例、或 "timeout"。"""

        def __init__(self, reply) -> None:
            self.reply = reply
            self.calls = 0

        async def text_chat(self, **kwargs):
            self.calls += 1
            if self.reply == "timeout":
                raise asyncio.TimeoutError()
            if isinstance(self.reply, Exception):
                raise self.reply
            return _Resp(self.reply)

    def _make_plug(provider, *, threshold=0.6, dynamic=False) -> m.ChatTuningPlugin:
        cfg = {
            "enabled": True,
            "debounce": {"enable": True, "private_chat": False},
            "group_rules": {"enable": True, "text": ""},
            "identity": {"enable": True, "admin_note": ""},
            "active_reply": dict(act_cfg["active_reply"]),
            "pacing": dict(act_cfg["pacing"]),
            "participation": {
                **_part_defaults,
                "enable": True,
                "gap_wait_max": 0.05,  # 单测里最多等 0.05s
                "reaction_delay_ms": "0-0",
                "daily_cap": 0,
                "quiet_hours": "",
            },
        }
        ar = dict(cfg["active_reply"])
        ar["base_threshold"] = threshold
        ar["dynamic_threshold"] = dynamic
        ar["min_recent_msgs"] = 0  # 单测里不铺历史消息
        ar["judge_min_interval"] = 0
        ar["aliases"] = "小助手,小帮手,蓝色小帮手,鲸鱼助手,深度助手"  # 测试用别名（产品默认留空）
        cfg["active_reply"] = ar
        plug = _new_plug(cfg)
        plug.deb = Debouncer()
        plug.activity = ActivityTracker()
        plug.gate = ReplyGate(min_interval=20, cooldown=120)
        plug.thread = ThreadTracker()
        plug.presence = Presence()
        plug._recent = {"g": [(1000.0 - i, "甲", "刚在聊游戏", {}) for i in range(5)]}
        plug._last_judge = {}
        plug._last_other = {}
        plug._last_poke = {}
        plug._judge_times = []
        plug.judge_breaker = m.JudgeBreaker()
        plug._last_block_reason = {}
        plug._judge_inflight = {}
        plug._candidates = {}
        plug._bucket_stats = {}
        plug._seen = SeenMessages()
        # 单测默认不落盘、不碰真实状态文件；落盘用例自己用临时路径并恢复真实方法。
        plug._schedule_save = lambda: None
        plug._write_snapshot_now = lambda: None
        plug.context = type("_Ctx", (), {
            "get_provider_by_id": staticmethod(lambda pid: provider),
            "get_using_provider_async": staticmethod(
                lambda umo=None: _async_value(provider)
            ),
        })()
        return plug

    def _async_value(value):
        async def _inner(*args, **kwargs):
            return value
        return _inner()

    high = '{"relevance": 9, "willingness": 9, "social": 8, "timing": 8, "continuity": 8, "reason": "在聊游戏"}'
    low = '{"relevance": 1, "willingness": 1, "social": 1, "timing": 1, "continuity": 1}'

    # 高分 → 置位，借道正常 LLM 链路
    ev_hi = _EvX(text="这个游戏真好玩", mid="hi-1")
    p_hi = _FakeProvider(high)
    plug_hi = _make_plug(p_hi)
    asyncio.run(plug_hi._maybe_active(ev_hi, "g", "这个游戏真好玩", 1000.0))
    ok("高分时置位 is_at_or_wake_command", ev_hi.is_at_or_wake_command is True)
    ok("高分时打了主动标记", ev_hi.get_extra(m._ACTIVE_HINT, False) is True)
    ok(
        "高分时已原子预占闸门（待发送确认，未提交）",
        "待发" in plug_hi.gate.block_reason(
            "g", m.now_monotonic(), ignore_cooldown=True, min_interval=0
        ),
    )
    eq("高分时判官调用 1 次", p_hi.calls, 1)

    # 低分 → 不置位，不预占闸门，记桶结算「判官不接」
    ev_lo = _EvX(text="这个游戏真好玩", mid="lo-1")
    plug_lo = _make_plug(_FakeProvider(low))
    asyncio.run(plug_lo._maybe_active(ev_lo, "g", "这个游戏真好玩", 1000.0))
    ok("低分时不置位", ev_lo.is_at_or_wake_command is False)
    ok("低分时没有主动标记", not ev_lo.get_extra(m._ACTIVE_HINT, False))
    eq(
        "低分时不预占闸门",
        plug_lo.gate.block_reason(
            "g", m.now_monotonic(), ignore_cooldown=True, min_interval=0
        ),
        "",
    )
    ok("低分时记桶结算「判官不接」", plug_lo._bucket_stats.get("判官不接", 0) >= 1)

    # v0.4.0：没 @、但直接叫名字 → 本地点名通道，不叫判官也要回。
    ev_addr = _EvX(text="小助手在吗", mid="addr-1")
    prov_addr = _FakeProvider(low)
    plug_addr = _make_plug(prov_addr)
    asyncio.run(plug_addr._maybe_active(ev_addr, "g", "小助手在吗", 1000.0))
    ok("点名：不判官也置位", ev_addr.is_at_or_wake_command is True)
    eq("点名：判官调用次数 0", prov_addr.calls, 0)
    eq("点名：写入被点名旁白", ev_addr.get_extra(m._ADDRESS_HINT), "小助手")
    ok("点名：仍算主动轮（失败可静默）", ev_addr.get_extra(m._ACTIVE_HINT, False))

    # 只是聊她（“小助手好可爱”）不能走点名通道，要照常问判官。
    ev_about = _EvX(text="小助手好可爱", mid="about-1")
    prov_about = _FakeProvider(low)
    plug_about = _make_plug(prov_about)
    asyncio.run(plug_about._maybe_active(ev_about, "g", "小助手好可爱", 1000.0))
    ok("聊她不算点名：仍问判官", prov_about.calls == 1)
    ok("聊她不算点名：低分不回", ev_about.is_at_or_wake_command is False)

    # v0.4.0：发送拟人化 —— 长文本拆条，且发送前等一会儿（不真等）。
    class _ResHuman:
        def __init__(self, chain):
            self.chain = chain
            self.result_content_type = None

        def is_llm_result(self):
            return True

    class _EvHuman(_Ev):
        def __init__(self, text, group=True):
            super().__init__(group=group)
            self._result = _ResHuman([m.Plain(text=text)])

        def get_result(self):
            return self._result

    slept: list[float] = []

    async def _fake_sleep(seconds):
        slept.append(seconds)

    plug_h = _make_plug(_FakeProvider(low))
    plug_h._sleep = _fake_sleep
    plug_h.config["humanize"] = {"split_long_threshold": 20}
    long_body = "今天声骸又歪了，刷了一晚上一个双爆都没有。明天再刷吧，反正也不急。这游戏真难玩，先下了。"
    ev_h = _EvHuman(long_body)
    asyncio.run(plug_h.humanize_reply(ev_h))
    ok("拟人化：长回复被拆成多条", len(ev_h.get_result().chain) >= 2)
    ok("拟人化：发送前真的等了", bool(slept) and slept[0] > 0)
    eq("拟人化：拆条后总文本不变", "".join(c.text for c in ev_h.get_result().chain), long_body)

    slept.clear()
    plug_priv = _make_plug(_FakeProvider(low))
    plug_priv._sleep = _fake_sleep
    plug_priv.config["humanize"] = {"split_long_threshold": 20}
    ev_priv = _EvHuman(long_body, group=False)
    asyncio.run(plug_priv.humanize_reply(ev_priv))
    ok("拟人化：默认不碰私聊", len(ev_priv.get_result().chain) == 1 and not slept)

    # 三种失败都必须是「不回」——保守优先
    for idx, (label, reply) in enumerate([
        ("判断超时", "timeout"),
        ("判断抛异常", RuntimeError("网络炸了")),
        ("判断输出无法解析", "我觉得应该回"),
        ("判断只给两个维度", '{"relevance": 9, "willingness": 8}'),
    ]):
        ev_f = _EvX(text="这个游戏真好玩", mid=f"fail-{idx}")
        plug_f = _make_plug(_FakeProvider(reply))
        asyncio.run(plug_f._maybe_active(ev_f, "g", "这个游戏真好玩", 1000.0))
        ok(f"{label}时不接话", ev_f.is_at_or_wake_command is False)

    # 判断模型缺失 → 也不接话
    ev_np = _EvX(text="这个游戏真好玩", mid="no-prov")
    plug_np = _make_plug(None)
    asyncio.run(plug_np._maybe_active(ev_np, "g", "这个游戏真好玩", 1000.0))
    ok("没有判断模型时不接话", ev_np.is_at_or_wake_command is False)

    # 阈值抬高到顶 → 同样的高分也过不去
    ev_hi2 = _EvX(text="这个游戏真好玩", mid="hi-2")
    plug_hi2 = _make_plug(_FakeProvider(high), threshold=0.99)
    asyncio.run(plug_hi2._maybe_active(ev_hi2, "g", "这个游戏真好玩", 1000.0))
    ok("阈值 0.99 时高分也过不去", ev_hi2.is_at_or_wake_command is False)

    # ── A6 契约（2026-12-06）：提问标记的**位置**是契约本身 ──────────────
    #
    # 判官判出「在提问」后必须先落 extra，再进阈值/闸门 —— 被拦掉的那条也要留标记。
    # 反过来（先判阈值再标）会让标注只覆盖「刚好接上话」的消息，样本严重有偏。
    high_q = (
        '{"relevance": 9, "willingness": 9, "social": 8, "timing": 8, '
        '"continuity": 8, "must": false, "question": true, "reason": "在问问题"}'
    )
    ev_q = _EvX(text="这个游戏怎么玩", mid="q-1")
    plug_q = _make_plug(_FakeProvider(high_q), threshold=0.99)  # 分数不够、被阈值拦
    asyncio.run(plug_q._maybe_active(ev_q, "g", "这个游戏怎么玩", 1000.0))
    eq("A6：被阈值拦掉也写提问标记", ev_q.get_extra(m._IS_QUESTION), True)
    ok("A6：被阈值拦掉仍然不接话", ev_q.is_at_or_wake_command is False)

    ev_nq = _EvX(text="这个游戏真好玩", mid="nq-1")
    plug_nq = _make_plug(_FakeProvider(high))  # 输出里没有 question 字段
    asyncio.run(plug_nq._maybe_active(ev_nq, "g", "这个游戏真好玩", 1000.0))
    # v0.7.0 B5 语义迁移：批级旧键改为「True=已确认；False/缺=未知/未确认」，
    # 每次发布显式写 False；逐项真相在 v2（仅确认时写 true，缺省=未知）。
    eq("A6/B5：判官没给提问 → 批级旧键显式 False（不再不写）",
       ev_nq.get_extra(m._IS_QUESTION, None), False)

    # A6 契约：命令标记。必须在**唤醒分支之前**算 —— @ 唤醒的指令走防抖路径
    # 之后直接 return，放后面就永远写不到。这里把防抖关掉，免得真等窗口。
    plug_cmd = _make_plug(_FakeProvider(high))
    plug_cmd.config = {**plug_cmd.config, "debounce": {"enable": False}}
    plug_cmd._msg_time = {}
    plug_cmd._arrivals = {}
    plug_cmd._known_commands = {"调优状态"}

    ev_bare = _EvX(text="调优状态", mid="cmd-bare", wake=True)  # 群里不打 `/` 的裸指令
    asyncio.run(_drain(plug_cmd.on_message(ev_bare)))
    eq("A6：裸指令（唤醒路径）写命令标记",
       ev_bare.get_extra(m._IS_COMMAND_LIKE), True)

    ev_parsed = _EvX(text="调优状态", mid="cmd-parsed", wake=True)
    ev_parsed.set_extra("handlers_parsed_params", {"调优状态": {}})
    asyncio.run(_drain(plug_cmd.on_message(ev_parsed)))
    eq("A6：已解析指令写命令标记", ev_parsed.get_extra(m._IS_COMMAND_LIKE), True)

    class _EvRawPrefix(_Ev):
        """带唤醒前缀的假事件：`_triggered_by_prefix` 只认原始 `message_str`。"""

        def __init__(self, raw: str) -> None:
            super().__init__()
            self._raw = raw

        @property
        def message_obj(self):
            raw = self._raw

            class _O:
                message_id = "pk9"
                message: list = []
                message_str = raw

            return _O()

    ev_prefix = _EvRawPrefix("/表情管理")
    ev_prefix.is_at_or_wake_command = True
    ev_prefix.message_str = "表情管理"  # 框架已剥掉前缀，这里只是流程需要
    asyncio.run(_drain(plug_cmd.on_message(ev_prefix)))
    eq("A6：带前缀但没注册的命令写标记", ev_prefix.get_extra(m._IS_COMMAND_LIKE), True)

    ev_plain = _EvX(text="今天天气不错", mid="cmd-plain", wake=True)
    asyncio.run(_drain(plug_cmd.on_message(ev_plain)))
    eq("A6：普通聊天不写命令标记", ev_plain.get_extra(m._IS_COMMAND_LIKE, None), None)

    # 粗筛拦下的根本不调模型（省钱的关键）
    ev_blk = _EvX(text="嗯", mid="blk-1")
    p_blk = _FakeProvider(high)
    plug_blk = _make_plug(p_blk)
    asyncio.run(plug_blk._maybe_active(ev_blk, "g", "嗯", 1000.0))
    ok("粗筛拦下时不调判断模型", p_blk.calls == 0)
    ok("粗筛拦下时不置位", ev_blk.is_at_or_wake_command is False)

    print("== 15b. 判官预筛：命中不调模型，唤醒路径不被吃掉 ==")

    class _EvAtOther(_Ev):
        """纯 @ 别人：适配器拼出的 message_str 只有 ` @昵称(QQ) `。"""

        @property
        def message_obj(self):
            class _O:
                message_id = "pk1"
                message = [_At(qq="123", name="小明")]
            return _O()

    p_pre = _FakeProvider(high)  # 就算判官会给高分 / must，也不该被调到
    plug_pre = _make_plug(p_pre)
    ev_pre = _EvAtOther()
    ev_pre.is_at_or_wake_command = False
    ev_pre.message_str = " @小明(123) "
    asyncio.run(plug_pre._maybe_active(ev_pre, "g", ev_pre.message_str, 1000.0))
    eq("预筛命中：判官调用 0 次", p_pre.calls, 0)
    ok("预筛命中：不置位", ev_pre.is_at_or_wake_command is False)
    ok("预筛命中：不占判官节流预算", "g" not in plug_pre._last_judge)
    eq(
        "预筛命中：不预占闸门",
        plug_pre.gate.block_reason(
            "g", m.now_monotonic(), ignore_cooldown=True, min_interval=0
        ),
        "",
    )

    class _EvImgOnly(_Ev):
        @property
        def message_obj(self):
            class _O:
                message_id = "pk2"
                message = [_Img(file="x.jpg")]
            return _O()

    p_img = _FakeProvider(high)
    plug_img = _make_plug(p_img)
    ev_img = _EvImgOnly()
    ev_img.is_at_or_wake_command = False
    ev_img.message_str = ""
    asyncio.run(plug_img._maybe_active(ev_img, "g", "", 1000.0))
    eq("纯图片：判官调用 0 次", p_img.calls, 0)

    # 有文字的批次照旧：预筛放行后确实调判官（must 通道本身在 18 里覆盖）
    p_txt = _FakeProvider(high)
    plug_txt = _make_plug(p_txt)
    ev_txt = _EvX(text="这个游戏真好玩", mid="txt-1")
    asyncio.run(plug_txt._maybe_active(ev_txt, "g", "这个游戏真好玩", 1000.0))
    eq("有文字：判官被调 1 次", p_txt.calls, 1)

    # 被 @ 的纯图片消息走的是唤醒分支：不进预筛、不拦、照常交给 LLM。
    p_wake = _FakeProvider(high)
    plug_wake = _make_plug(p_wake)
    plug_wake._msg_time = {}
    plug_wake._arrivals = {}

    class _EvAtMeImg(_Ev):
        def __init__(self) -> None:
            super().__init__()
            self.is_at_or_wake_command = True
            self.message_str = ""  # 纯图片：没有任何文字

        def get_self_id(self):
            return "1000001551"

        @property
        def message_obj(self):
            class _O:
                message_id = "pk3"
                message = [_Img(file="x.jpg")]
            return _O()

    ev_wake = _EvAtMeImg()
    asyncio.run(_drain(plug_wake.on_message(ev_wake)))
    ok("被 @ 的图片消息仍被当作唤醒（没被预筛拦）", ev_wake.is_at_or_wake_command is True)
    eq("被 @ 的图片消息不调判官", p_wake.calls, 0)

    print("== 16. 时机层：气口与反应延迟 ==")
    for _key, _value in PART_DEFAULTS.items():
        eq(
            f"schema 默认与代码一致：{_key}",
            _schema["participation"]["items"][_key]["default"],
            _value,
        )
    eq("区间解析", parse_range_ms("400-1200"), (400.0, 1200.0))
    eq("单值区间", parse_range_ms("800"), (800.0, 800.0))
    eq("乱写退回默认", parse_range_ms("很快"), (400.0, 1200.0))
    eq("区间反了自动换", parse_range_ms("1200-400"), (400.0, 1200.0))
    eq("支持波浪号", parse_range_ms("400~1200"), (400.0, 1200.0))
    eq("反应延迟取中点", reaction_delay_ms("400-1200"), 800.0)
    ok("反应延迟有上限", reaction_delay_ms("999999") <= 5000.0)

    eq("must 立刻说", plan_timing(must=True, prev_other_age=0.1).action, NOW)
    eq("must 标豁免", plan_timing(must=True, prev_other_age=0.1).exempt, "must")
    eq("群里第一句立刻说", plan_timing(must=False, prev_other_age=None).action, NOW)
    eq("上一条隔很久立刻说", plan_timing(must=False, prev_other_age=5.0).action, NOW)
    p_burst = plan_timing(must=False, prev_other_age=0.5)
    eq("正在对刷时等气口", p_burst.action, GAP)
    ok("等气口有预计时长", p_burst.wait_ms > 0)
    eq("差一点到气口也等", plan_timing(must=False, prev_other_age=2.2).action, GAP)
    contains("时机计划可读", format_plan(p_burst), "等气口")

    print("== 17. 在场状态：闭嘴 / 免打扰（潜水与日配额已移除）==")
    import time as _time

    def _wall_at(hour: int, minute: int = 0) -> float:
        return _time.mktime((2026, 1, 1, hour, minute, 0, 0, 0, -1))

    ok("空时段不静音", not in_quiet_hours(""))
    ok("格式错不静音", not in_quiet_hours("晚上"))
    ok("起止相同不静音", not in_quiet_hours("08:00-08:00"))
    ok("全天时段命中（固定中午 wall）", in_quiet_hours("00:00-23:59", wall=_wall_at(12)))
    ok("全天时段命中（固定凌晨 3 点 wall）", in_quiet_hours("00:00-23:59", wall=_wall_at(3)))
    ok("跨夜凌晨命中", in_quiet_hours("23:00-07:00", wall=_wall_at(2)))
    ok("跨夜白天不命中", not in_quiet_hours("23:00-07:00", wall=_wall_at(12)))
    ok("普通时段命中", in_quiet_hours("01:00-08:00", wall=_wall_at(3)))
    ok("普通时段外侧不命中", not in_quiet_hours("01:00-08:00", wall=_wall_at(9)))

    pres = Presence(lurk_minutes=30, mute_minutes=15)
    eq("初始正常", pres.state("g", 1000.0, _wall_at(12)), NORMAL)
    pres.note_mute("g", 1000.0)
    eq("闭嘴优先", pres.state("g", 1000.0, _wall_at(12)), MUTED)
    ok("闭嘴有剩余时间", pres.muted_left("g", 1000.0) > 0)
    eq("闭嘴开始时刻", pres.mute_started_at("g", 1000.0), 1000.0)
    eq("静默结束后无开始时刻", pres.mute_started_at("g", 1000.0 + 15 * 60 + 1), None)
    contains("闭嘴原因可读", pres.state_reason("g", 1000.0, _wall_at(12)), "闭嘴中（还剩")
    # 旧关键字（ignored_streak / lurk_after）接受并忽略：不再触发任何状态
    eq("旧 ignored_streak 不再决定状态", pres.state("h", 1000.0, _wall_at(12), ignored_streak=9, lurk_after=3), NORMAL)
    eq("旧 ignored_streak 下 reason 为空", pres.state_reason("h", 1000.0, _wall_at(12), ignored_streak=9, lurk_after=3), "")
    eq("免打扰时段进入 SLEEPING", pres.state("q", 1000.0, _wall_at(2), quiet_hours="01:00-08:00"), SLEEPING)
    contains("免打扰原因可读", pres.state_reason("q", 1000.0, _wall_at(2), quiet_hours="01:00-08:00"), "免打扰时段")
    eq("闭嘴优先于免打扰", pres.state("g", 1000.0, _wall_at(2), quiet_hours="01:00-08:00"), MUTED)
    pres.clear_mute("g")
    eq("解除闭嘴", pres.state("g", 1000.0, _wall_at(12)), NORMAL)
    eq("正常状态 reason 为空", pres.state_reason("g", 1000.0, _wall_at(12)), "")
    eq("解除闭嘴后免打扰仍生效", pres.state("g", 1000.0, _wall_at(2), quiet_hours="01:00-08:00"), SLEEPING)

    # 快照只含 muted；旧 lurk/daily 段忽略；过期 muted 不恢复
    clock_p = _Clock()
    now_s = m.now_monotonic()
    pres_s = Presence(mute_minutes=15)
    pres_s.note_mute("umo:M", now_s)
    snap_p = pres_s.snapshot(clock_p)
    eq("快照只有 muted 段", set(snap_p.keys()), {"muted"})
    eq("快照记下 mute 会话", list(snap_p["muted"].keys()), ["umo:M"])
    data_old_p = {
        "muted": {
            "umo:M": clock_p.wall(now_s + 600),
            "umo:EXPIRED": clock_p.wall(now_s - 100),
        },
        "lurk": {"umo:L": clock_p.wall(now_s + 1800)},
        "daily": {"umo:L": ["2026-01-01", 12]},
    }
    pres_r = Presence(mute_minutes=15)
    pres_r.restore(data_old_p, clock_p, now_s + 1.0)
    ok("恢复未过期 mute", pres_r.muted_left("umo:M", now_s + 1.0) > 0)
    ok("恢复过期 mute 被忽略", pres_r.muted_left("umo:EXPIRED", now_s + 1.0) == 0.0)
    eq("旧 lurk 段被忽略（不产生潜水状态）", pres_r.state("umo:L", now_s + 1.0, _wall_at(12)), NORMAL)
    ok("旧 daily 段被忽略（没有 count_reply/daily_count）",
       not hasattr(pres_r, "count_reply") and not hasattr(pres_r, "daily_count"))
    pres_r.clear()
    eq("clear 清掉 mute", pres_r.muted_left("umo:M", now_s + 1.0), 0.0)
    eq("clear 后正常", pres_r.state("umo:M", now_s + 1.0, _wall_at(12)), NORMAL)
    # 非法/超长 mute 截止值：非有限跳过、未来值夹到一个 mute 周期内、坏数据不抛
    pres_f = Presence(mute_minutes=15)
    pres_f.restore(
        {
            "muted": {
                "umo:INF": float("inf"),
                "umo:NAN": float("nan"),
                "umo:STR": "abc",
                "umo:FUTURE": clock_p.wall(now_s + 10**9),
            }
        },
        clock_p,
        now_s,
    )
    ok(
        "restore 跳过非有限/坏值 mute",
        pres_f.muted_left("umo:INF", now_s) == 0.0
        and pres_f.muted_left("umo:NAN", now_s) == 0.0
        and pres_f.muted_left("umo:STR", now_s) == 0.0,
    )
    ok(
        "restore 未来 mute 被夹到一个 mute 周期内",
        pres_f.muted_left("umo:FUTURE", now_s) <= 15 * 60 + 0.001,
    )
    ok(
        "restore 坏 data 不抛",
        pres_f.restore("bad", clock_p, now_s) is None
        and pres_f.restore({"muted": "bad"}, clock_p, now_s) is None,
    )

    print("== 18. 主动接话：时机与必须接 ==")
    high_must = (
        '{"relevance": 9, "willingness": 9, "social": 8, "timing": 8, '
        '"continuity": 8, "must": true, "reason": "在接她的话"}'
    )
    ev_must = _EvX(text="我刚才说的那个", mid="must-1")
    plug_must = _make_plug(_FakeProvider(high_must))
    fresh = m.now_monotonic()
    plug_must._last_other["g"] = fresh
    asyncio.run(plug_must._maybe_active(ev_must, "g", "我刚才说的那个", 1000.0, fresh))
    ok("must 时对刷也立刻说", ev_must.is_at_or_wake_command is True)

    # 正在对刷、没有 must、等不到气口 → 放弃
    ev_gap = _EvX(text="这个游戏真好玩", mid="gap-1")
    plug_gap = _make_plug(_FakeProvider(high))
    fresh2 = m.now_monotonic()
    plug_gap._last_other["g"] = fresh2
    asyncio.run(plug_gap._maybe_active(ev_gap, "g", "这个游戏真好玩", 1000.0, fresh2))
    ok("等不到气口时放弃", ev_gap.is_at_or_wake_command is False)
    ok(
        "放弃时不预占闸门（未交付不占位）",
        plug_gap.gate.block_reason(
            "g", m.now_monotonic(), ignore_cooldown=True, min_interval=0
        ) == "",
    )
    ok("等不到气口时记桶结算「判官不接」", plug_gap._bucket_stats.get("判官不接", 0) >= 1)

    # 时机层关闭 → 旧行为：判定通过立刻说
    ev_off = _EvX(text="这个游戏真好玩", mid="off-1")
    plug_off = _make_plug(_FakeProvider(high))
    plug_off.config["participation"]["enable"] = False
    fresh3 = m.now_monotonic()
    plug_off._last_other["g"] = fresh3
    asyncio.run(plug_off._maybe_active(ev_off, "g", "这个游戏真好玩", 1000.0, fresh3))
    ok("时机层关闭时立刻说", ev_off.is_at_or_wake_command is True)

    # 热度只算别人：她说过话不代表群变热
    plug_c = _make_plug(_FakeProvider(high))
    plug_c._recent = {"g": [(999.0, "甲", "a", {}), (999.0, "我", "b", {})]}
    eq("热度统计不含自己", plug_c._count_recent("g", 1000.0, 300), 1)

    # 冷却中：无 must 被拦；must 也只豁免阈值，**不再豁免冷却**（v0.3.10）
    # 12-04 实测：Laya 的 must 26/26 恒真，豁免节奏后 15 分钟连发 13 句。
    ev_cd = _EvX(text="这个游戏真好玩", mid="cd-1")
    plug_cd = _make_plug(_FakeProvider(high))
    plug_cd.gate.note_reply("g", 900.0)  # 1000 时仍在 120s 冷却里
    asyncio.run(plug_cd._maybe_active(ev_cd, "g", "这个游戏真好玩", 1000.0, None))
    ok("冷却中不接话", ev_cd.is_at_or_wake_command is False)
    eq("冷却中仍调了判断模型（must 需要判定）", plug_cd._last_judge.get("g"), 1000.0)

    ev_cdm = _EvX(text="我刚才说的那个", mid="cdm-1")
    plug_cdm = _make_plug(_FakeProvider(high_must))
    plug_cdm.gate.note_reply("g", 900.0)
    fresh_cd = m.now_monotonic() - 5.0
    plug_cdm._last_other["g"] = fresh_cd
    asyncio.run(plug_cdm._maybe_active(ev_cdm, "g", "我刚才说的那个", 1000.0, fresh_cd))
    ok(
        "must 不豁免冷却（v0.3.10 起频率闸门照常）",
        ev_cdm.is_at_or_wake_command is False,
    )

    # must 仍豁免阈值：五维都低、没有冷却，也必须开口
    low_must = (
        '{"relevance": 5, "willingness": 5, "social": 5, "timing": 5, '
        '"continuity": 5, "must": true, "reason": "在接她的话"}'
    )
    ev_lm = _EvX(text="我刚才说的那个", mid="lm-1")
    plug_lm = _make_plug(_FakeProvider(low_must))
    fresh_lm = m.now_monotonic()
    plug_lm._last_other["g"] = fresh_lm
    asyncio.run(plug_lm._maybe_active(ev_lm, "g", "我刚才说的那个", 1000.0, fresh_lm))
    ok("must 仍豁免阈值", ev_lm.is_at_or_wake_command is True)

    # 日配额已移除：participation.daily_cap 配 0/1/12 都不再拦截（不再有「今日已达上限」）
    for cap in (0, 1, 12):
        ev_cap = _EvX(text="这个游戏真好玩", mid=f"cap-{cap}")
        plug_cap = _make_plug(_FakeProvider(high))
        plug_cap.config["participation"]["daily_cap"] = cap
        plug_cap.gate = ReplyGate(min_interval=0, cooldown=0)
        asyncio.run(plug_cap._maybe_active(ev_cap, "g", "这个游戏真好玩", 1000.0))
        ok(f"daily_cap={cap} 仍正常接话（不再硬拦）", ev_cap.is_at_or_wake_command is True)
        ok(
            f"daily_cap={cap} 不写「今日已达上限」原因",
            "上限" not in plug_cap._last_block_reason.get("g", ""),
        )

    print("== 19. 闭嘴词与静默期 ==")
    plug_w = _make_plug(_FakeProvider(high))
    ok("非管理员说闭嘴不触发（T-CT-02）", not plug_w._note_mute_words(_Ev(), "g", "闭嘴", 1000.0))
    eq("非管理员被忽略后没有静默", plug_w.presence.muted_left("g", 1000.0), 0.0)
    ok(
        "管理员说闭嘴触发静默",
        plug_w._note_mute_words(_Ev(admin=True), "g", "闭嘴", 1000.0),
    )
    ok("静默有剩余时间", plug_w.presence.muted_left("g", 1000.0) > 0)
    eq("默认静默 600 秒", round(plug_w.presence.mute_seconds, 3), 600.0)

    plug_w.presence.clear_mute("g")
    ok(
        "叙述句「我让他闭嘴了」不触发",
        not plug_w._note_mute_words(
            _Ev(admin=True), "g", "预期是不会说话，我让他闭嘴了", 1000.0
        ),
    )
    eq("叙述句不产生静默", plug_w.presence.muted_left("g", 1000.0), 0.0)
    ok(
        "命令式「你闭嘴吧」触发",
        plug_w._note_mute_words(_Ev(admin=True), "g", "你闭嘴吧", 1000.0),
    )
    ok(
        "命令式「都闭嘴」触发",
        plug_w._note_mute_words(_Ev(admin=True), "g", "都闭嘴", 1000.0),
    )
    ok(
        "带 @ 标记的命令也触发",
        plug_w._note_mute_words(
            _Ev(admin=True), "g", "@小助手(1000001551) 闭嘴", 1000.0
        ),
    )
    plug_w.presence.clear_mute("g")

    class _EvStop(_Ev):
        def __init__(self) -> None:
            super().__init__(admin=True)
            self.stopped = False
            self.call_llm = False

        def stop_event(self) -> None:
            self.stopped = True

        def should_call_llm(self, value) -> None:
            self.call_llm = bool(value)

    ev_stop = _EvStop()
    ev_stop.message_str = "闭嘴"
    asyncio.run(_drain(plug_w.on_message(ev_stop)))
    ok(
        "「@ 着说闭嘴」本条不回复且不 stop_event（AUD-038）",
        ev_stop.stopped is False
        and ev_stop.call_llm is True
        and ev_stop.is_at_or_wake_command is False,
    )
    plug_w.presence.clear_mute("g")

    print("== 19b. 戳一戳 ==")

    class _PokeEv(_Ev):
        """notice 事件：message_str 为空、带一个 Poke 组件、self_id 是自己。"""

        def __init__(self, mid: str = "p1") -> None:
            super().__init__(group=True, mid=mid)
            self.message_str = ""
            self.is_at_or_wake_command = False
            self.sent: list = []

        def get_self_id(self):
            return "1000001551"

        @property
        def message_obj(self):
            obj = type("_O", (), {})()
            obj.message_id = self._mid
            obj.self_id = "1000001551"
            obj.message = [Poke(id="1000001551")]
            return obj

        def plain_result(self, text):
            self.sent.append(text)
            return text

    plug_p = _make_plug(_FakeProvider(high))
    ev_p = _PokeEv()
    asyncio.run(_drain(plug_p.on_message(ev_p)))
    ok("被戳会回一句", len(ev_p.sent) == 1)
    ev_p2 = _PokeEv(mid="p1b")
    asyncio.run(_drain(plug_p.on_message(ev_p2)))
    ok("戳一戳有冷却，不连回", len(ev_p2.sent) == 0)

    class _PokeOther(_PokeEv):
        def __init__(self) -> None:
            super().__init__(mid="p2")

        @property
        def message_obj(self):
            obj = type("_O", (), {})()
            obj.message_id = self._mid
            obj.self_id = "1000001551"
            obj.message = [Poke(id="99999")]  # 戳的是别人
            return obj

    ev_p3 = _PokeOther()
    asyncio.run(_drain(plug_p.on_message(ev_p3)))
    ok("戳别人不插嘴", len(ev_p3.sent) == 0)

    class _EvQuiet(_Ev):
        def __init__(self, admin: bool = False) -> None:
            super().__init__(group=True, admin=admin)
            self.is_at_or_wake_command = False

    plug_w._note_mute_words(_EvQuiet(), "g", "这里好安静", 1000.0)
    eq("普通群友的「安静」不触发", plug_w.presence.muted_left("g", 1000.0), 0.0)
    plug_w._note_mute_words(_EvQuiet(admin=True), "g", "别说了", 1000.0)
    ok("管理员说也会触发", plug_w.presence.muted_left("g", 1000.0) > 0)
    contains("静默期内粗筛被拦", plug_w._coarse_block_reason(
        _Ev(), "g", "这个游戏真好玩", 1000.0), "闭嘴")

    print("== 19c. 判官超时与熔断（T-CT-01）==")
    # 配置默认值：8 秒；schema 也必须是 8（新装用户与代码兜底一致）。
    _schema_ar = _schema["active_reply"]["items"]
    eq("judge_timeout schema 默认 8s", _schema_ar["judge_timeout"]["default"], 8)
    eq("threshold_low schema 默认 0.56（v0.5.0 校准）", _schema_ar["threshold_low"]["default"], 0.56)
    eq("threshold_high schema 默认 0.61（v0.5.0 校准）", _schema_ar["threshold_high"]["default"], 0.61)
    eq(
        "mute_minutes schema 默认 10（600s）",
        _schema["participation"]["items"]["mute_minutes"]["default"],
        10,
    )
    eq(
        "mute_at_penetrate 默认 false",
        _schema["participation"]["items"]["mute_at_penetrate"]["default"],
        False,
    )
    ok(
        "pacing 不再有 burst",
        "burst_window" not in _schema["pacing"]["items"]
        and "burst_limit" not in _schema["pacing"]["items"],
    )
    eq(
        "dedup_titles 默认保持旧标题",
        _schema["group_rules"]["items"]["dedup_titles"]["default"],
        ["# 群聊里的说话方式"],
    )

    # 熔断纯逻辑（假时钟）
    br = JudgeBreaker(failures=3, open_seconds=60)
    ok("熔断初始放行", br.allow(0.0))
    br.record_failure(0.0)
    br.record_failure(1.0)
    ok("两次失败仍放行", br.allow(2.0))
    br.record_failure(2.0)
    ok("第三次失败后熔断", not br.allow(3.0))
    contains("熔断状态可读", br.state(3.0), "熔断中")
    ok("60s 后放探测", br.allow(62.0))
    br.record_failure(62.0)
    ok("探测失败立刻重新熔断", not br.allow(63.0))
    br.record_success()
    eq("成功后恢复", br.state(1000.0), "正常")

    # `_judge` 用配置的 timeout（替换 wait_for，不真等）
    captured: list[float] = []
    real_wait_for = m.asyncio.wait_for

    async def _fake_wait_for(coro, timeout):
        captured.append(timeout)
        coro.close()
        raise asyncio.TimeoutError()

    plug_t = _make_plug(_FakeProvider(high))
    plug_t.config["active_reply"]["judge_timeout"] = 4
    m.asyncio.wait_for = _fake_wait_for
    try:
        got_t, why_t = asyncio.run(plug_t._judge(_EvX(mid="judge-timeout"), "g", 1000.0))
    finally:
        m.asyncio.wait_for = real_wait_for
    ok("判官超时返回不回", got_t is None)
    eq("判官 timeout 用配置值", captured, [4.0])

    # 运行端旧配置还是 30：代码必须夹到 12，否则「不改 config」等于没修。
    plug_old = _make_plug(_FakeProvider(high))
    plug_old.config["active_reply"]["judge_timeout"] = 30
    captured.clear()
    m.asyncio.wait_for = _fake_wait_for
    try:
        asyncio.run(plug_old._judge(_EvX(mid="judge-old"), "g", 1000.0))
    finally:
        m.asyncio.wait_for = real_wait_for
    eq("旧配置 30s 被夹到 12s", captured, [12.0])

    # 连续 3 次超时 → 第 4 次不再调用 provider；60s 后探测成功恢复
    prov_b = _FakeProvider("timeout")
    plug_b = _make_plug(prov_b)
    for i in range(3):
        ev_b = _EvX(text="这个游戏真好玩", mid=f"breaker-{i}")
        asyncio.run(plug_b._maybe_active(ev_b, "g", "这个游戏真好玩", 1000.0 + i))
    eq("3 次超时后 provider 调用 3 次", prov_b.calls, 3)
    ok("熔断期状态可读", "熔断中" in plug_b.judge_breaker.state(1003.0))
    ev_b4 = _EvX(text="这个游戏真好玩", mid="breaker-4")
    asyncio.run(plug_b._maybe_active(ev_b4, "g", "这个游戏真好玩", 1003.0))
    eq("熔断期不再调用 provider", prov_b.calls, 3)
    ok("熔断期按不回", ev_b4.is_at_or_wake_command is False)
    contains(
        "熔断原因进 block_reason",
        plug_b._last_block_reason.get("g", ""),
        "熔断",
    )
    # 60s 到期后放一次探测；这次成功 → 恢复并真的开口
    prov_b.reply = high
    ev_b5 = _EvX(text="这个游戏真好玩", mid="breaker-5")
    asyncio.run(plug_b._maybe_active(ev_b5, "g", "这个游戏真好玩", 1062.1))
    eq("熔断到期后放探测", prov_b.calls, 4)
    ok("探测成功后恢复开口", ev_b5.is_at_or_wake_command is True)
    eq("探测成功后熔断清零", plug_b.judge_breaker.state(1062.2), "正常")

    # 熔断只拦主动接话；@ / 回复走唤醒路径，根本不进判官。
    plug_wake = _make_plug(_FakeProvider(high))
    for _ in range(3):
        plug_wake.judge_breaker.record_failure(m.now_monotonic())
    wake_calls: list[str] = []

    async def _fake_debounce(ev, umo, text, now):
        wake_calls.append(text)

    plug_wake._debounce = _fake_debounce
    ev_wake_br = _EvX(text="在吗", mid="breaker-wake", wake=True)
    asyncio.run(_drain(plug_wake.on_message(ev_wake_br)))
    eq("熔断期 @ 仍走唤醒路径", wake_calls, ["在吗"])

    print("== 19d. 闸门时间序列 / 预占与确认后记账（T-CT-03）==")
    g_seq = ReplyGate(min_interval=20, cooldown=120)
    g_seq.note_reply("g", 0.0)
    contains("119s 仍在冷却", g_seq.block_reason("g", 119.0), "冷却")
    eq("120s 到点放行", g_seq.block_reason("g", 120.0), "")
    eq("121s 也放行", g_seq.block_reason("g", 121.0), "")

    # 主动接话：判定通过后先原子预占；未确认发送前不写 last_reply / _recent / thread
    plug_act = _make_plug(_FakeProvider(high))
    ev_act = _EvX(text="这个游戏真好玩", mid="act-1", umo="g")
    asyncio.run(plug_act._maybe_active(ev_act, "g", "这个游戏真好玩", 1000.0))
    ok("主动接话通过后置位", ev_act.is_at_or_wake_command is True)
    ok(
        "主动接话已预占闸门（待发送确认，未提交）",
        "待发"
        in plug_act.gate.block_reason(
            "g", m.now_monotonic(), ignore_cooldown=True, min_interval=0
        ),
    )
    eq("主动接话未提交 last_reply（冷却未起算）", plug_act.gate.cooldown_left("g", m.now_monotonic()), 0.0)
    ok(
        "发送前不写 _recent 的我行",
        not any(row[1] == "我" for row in plug_act._recent.get("g", [])),
    )
    ok("发送前不开话题状态", not plug_act.thread.has_state("g"))
    eq("候选交付前已从入口表移除（入口不再并入已交付候选）", len(plug_act._candidates), 0)

    # 冷却期内非 must 的主动接话被拦，且原因进 block_reason（T-CT-03）
    plug_cd2 = _make_plug(_FakeProvider(high))
    plug_cd2.gate.note_reply("g", 900.0)
    ev_cd2 = _EvX(text="这个游戏真好玩", mid="cd2-1", umo="g")
    asyncio.run(plug_cd2._maybe_active(ev_cd2, "g", "这个游戏真好玩", 1000.0, None))
    ok("冷却期内不接话", ev_cd2.is_at_or_wake_command is False)
    contains("冷却原因可读", plug_cd2._last_block_reason.get("g", ""), "冷却")

    # 指令不记「回复账」：on_message 与 after_message_sent 都不提交
    plug_cmd = _make_plug(_FakeProvider(high))
    plug_cmd._debounce = lambda *a, **k: asyncio.sleep(0)
    ev_cmd = _EvX(text="/调优状态", mid="cmd-acct-1", wake=True, umo="g")
    ev_cmd.set_extra("handlers_parsed_params", {"调优状态": {}})
    asyncio.run(_drain(plug_cmd.on_message(ev_cmd)))
    eq(
        "指令 on_message 不记回复账",
        plug_cmd.gate.block_reason("g", m.now_monotonic(), ignore_cooldown=True, min_interval=0),
        "",
    )
    asyncio.run(plug_cmd.remember_bot_reply(ev_cmd, _Resp("状态输出")))
    ev_cmd._result = _ResFake("状态输出")
    cmd_after_cnt = asyncio.run(_after_sent(plug_cmd, ev_cmd))
    eq("after_message_sent 钩子已注册", cmd_after_cnt, 1)
    eq(
        "指令 after_message_sent 不提交频率账",
        plug_cmd.gate.block_reason("g", m.now_monotonic(), ignore_cooldown=True, min_interval=0),
        "",
    )
    ok(
        "指令不写 bot 最近消息/不开话题",
        not any(row[1] == "我" for row in plug_cmd._recent.get("g", []))
        and not plug_cmd.thread.has_state("g"),
    )

    # 普通 @ 唤醒回复：on_message 放行时不提交；确认发出后 after_message_sent 按实际时刻提交
    plug_at = _make_plug(_FakeProvider(high))
    plug_at.deb = Debouncer(window=0.05, max_wait=0.1, dynamic=False)
    ev_at = _EvX(text="在吗", mid="wake-acct-1", wake=True, umo="g")
    asyncio.run(_drain(plug_at.on_message(ev_at)))
    eq("唤醒防抖放行后事件仍置位", ev_at.is_at_or_wake_command, True)
    eq(
        "on_message 放行阶段不提交频率账",
        plug_at.gate.block_reason("g", m.now_monotonic(), ignore_cooldown=True, min_interval=0),
        "",
    )
    asyncio.run(plug_at.remember_bot_reply(ev_at, _Resp("在的")))
    eq(
        "唤醒回复 on_llm_response 也不提交",
        plug_at.gate.block_reason("g", m.now_monotonic(), ignore_cooldown=True, min_interval=0),
        "",
    )
    ev_at._result = _ResFake("在的")
    before_at = m.now_monotonic()
    wake_after_cnt = asyncio.run(_after_sent(plug_at, ev_at))
    after_at = m.now_monotonic()
    eq("普通 @ after_message_sent 提交", wake_after_cnt, 1)
    ok(
        "普通 @ 确认发出后写入 last_reply（按提交实际时刻）",
        "不足" in plug_at.gate.block_reason("g", after_at + 1.0),
    )
    at_left = plug_at.gate.cooldown_left("g", after_at)
    at_committed = after_at - (plug_at.gate.cooldown - at_left)
    ok("唤醒提交记账用实际时刻", before_at - 0.02 <= at_committed <= after_at + 0.02)
    ok(
        "普通 @ 确认发出后写入 _recent 的我行",
        any(row[1] == "我" and "在的" in row[2] for row in plug_at._recent.get("g", [])),
    )
    ok("普通 @ 确认发出后打开话题状态", plug_at.thread.has_state("g"))

    # 闭嘴命中 → 窗口清空，holder 的 LLM 被压掉
    async def _mute_drop_case():
        p = _deb_plug(window=1.0, max_wait=2.0, dynamic=False)
        p.config["participation"] = {
            "enable": True,
            "mute_words": "闭嘴,别说了",
        }
        umo = "snowluma:GroupMessage:1"
        ev = _EvX(mid="mute-holder", text="在吗", sender="10001", wake=True)
        task = asyncio.create_task(
            p._debounce(ev, umo, "在吗", m.now_monotonic())
        )
        await asyncio.sleep(0.05)
        opened = p.deb.is_open(umo, "10001")
        muted = p._note_mute_words(
            _Ev(admin=True), umo, "闭嘴", m.now_monotonic()
        )
        dropped = not p.deb.is_open(umo, "10001")
        await task
        return opened, muted, dropped, ev.call_llm, p._bucket_stats

    m_open, m_hit, m_drop, m_llm, m_stats = asyncio.run(_mute_drop_case())
    ok("闭嘴前窗口已开", m_open)
    ok("管理员闭嘴命中", m_hit)
    ok("闭嘴立即清窗口", m_drop)
    ok("holder 的 LLM 被压掉（T-CT-02）", m_llm is True)
    eq("闭嘴取消桶结算记一次", m_stats.get("取消", 0), 1)

    # 静默期内 @ 是否穿透
    async def _penetrate_case(penetrate: bool):
        p = _make_plug(_FakeProvider(high))
        p.config["participation"]["mute_at_penetrate"] = penetrate
        ev = _EvX(text="在吗", mid=f"pen-{penetrate}", wake=True)
        p.presence.note_mute(ev.unified_msg_origin, m.now_monotonic())
        calls: list[str] = []

        async def _fake_debounce(ev, umo, text, now):
            calls.append(text)

        p._debounce = _fake_debounce
        await _drain(p.on_message(ev))
        return (
            ev.stopped,
            ev.call_llm,
            ev.is_at_or_wake_command,
            len(calls),
            p.presence.muted_left(ev.unified_msg_origin, m.now_monotonic()),
        )

    p_stop, p_llm, p_wake_flag, p_calls, p_left = asyncio.run(_penetrate_case(False))
    ok(
        "默认不穿透：@ 被压制且不 stop_event（AUD-038）",
        p_stop is False
        and p_llm is True
        and p_wake_flag is False
        and p_calls == 0,
    )
    ok("默认不穿透：静默仍在", p_left > 0)
    p2_stop, p2_llm, p2_wake_flag, p2_calls, p2_left = asyncio.run(_penetrate_case(True))
    ok(
        "at_penetrate=true：@ 可回",
        not p2_stop and not p2_llm and p2_wake_flag and p2_calls == 1,
    )
    eq("穿透后解除静默", p2_left, 0.0)

    # 自动唤醒（AgentWakeupEvent）：不是用户发言，不记账/防抖/主动接话；
    # 只守群聊静默期，且不解除静默/潜水。
    print("== 18a. AgentWakeupEvent 豁免（自动唤醒） ==")

    class _EvWake(_Ev):
        event_kind = "agent_wakeup"

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.message_str = "后台视频分析已完成，请根据笔记发一条通知"

    def _wake_spy_plug():
        p = _make_plug(_FakeProvider(high))
        calls: list[str] = []
        p._msg_time = {}
        p._arrivals = {}
        p._recent = {}
        p._remember = lambda *a, **k: calls.append("remember")
        p._note_mute_words = lambda *a, **k: (calls.append("mute_words"), False)[1]

        async def _spy_debounce(*a, **k):
            calls.append("debounce")

        async def _spy_active(*a, **k):
            calls.append("active")

        p._debounce = _spy_debounce
        p._maybe_active = _spy_active
        return p, calls

    p_wake, calls_wake = _wake_spy_plug()
    ev_wake = _EvWake()
    asyncio.run(_drain(p_wake.on_message(ev_wake)))
    eq("唤醒：不记账/不防抖/不主动接话", calls_wake, [])
    eq("唤醒：不记消息到达时间", p_wake._msg_time, {})
    eq("唤醒：不记群消息到达流水", p_wake._arrivals, {})
    ok("唤醒：非静默期不停事件", not ev_wake.stopped)

    p_wake_mute, calls_wake_mute = _wake_spy_plug()
    ev_wake_mute = _EvWake()
    umo_wake_mute = ev_wake_mute.unified_msg_origin
    t_wake = m.now_monotonic()
    p_wake_mute.presence.note_mute(umo_wake_mute, t_wake)
    asyncio.run(_drain(p_wake_mute.on_message(ev_wake_mute)))
    eq("唤醒静默期：不记账/不防抖", calls_wake_mute, [])
    ok("唤醒静默期：stop_event", ev_wake_mute.stopped)
    ok(
        "唤醒静默期：保留 mute",
        p_wake_mute.presence.muted_left(umo_wake_mute, m.now_monotonic()) > 0,
    )

    p_wake_pen, calls_wake_pen = _wake_spy_plug()
    p_wake_pen.config["participation"]["mute_at_penetrate"] = True
    ev_wake_pen = _EvWake()
    umo_wake_pen = ev_wake_pen.unified_msg_origin
    t_pen = m.now_monotonic()
    p_wake_pen.presence.note_mute(umo_wake_pen, t_pen)
    asyncio.run(_drain(p_wake_pen.on_message(ev_wake_pen)))
    eq("唤醒穿透：不走普通消息路径", calls_wake_pen, [])
    ok("唤醒穿透：不停事件", not ev_wake_pen.stopped)
    ok(
        "唤醒穿透：不解除 mute",
        p_wake_pen.presence.muted_left(umo_wake_pen, m.now_monotonic()) > 0,
    )

    p_wake_private, calls_wake_private = _wake_spy_plug()
    ev_wake_private = _EvWake(group=False)
    asyncio.run(_drain(p_wake_private.on_message(ev_wake_private)))
    eq("私聊唤醒：不走普通消息路径", calls_wake_private, [])
    ok("私聊唤醒：不停事件", not ev_wake_private.stopped)

    p_normal_ctl = _make_plug(_FakeProvider(high))
    normal_calls: list[str] = []
    p_normal_ctl._msg_time = {}
    p_normal_ctl._arrivals = {}
    p_normal_ctl._recent = {}

    async def _spy_normal_debounce(*a, **k):
        normal_calls.append("debounce")

    p_normal_ctl._debounce = _spy_normal_debounce
    ev_normal_ctl = _EvX(text="在吗", mid="normal-ctl-1", wake=True)
    asyncio.run(_drain(p_normal_ctl.on_message(ev_normal_ctl)))
    ok("普通 @ 仍走防抖", normal_calls == ["debounce"])
    ok("普通 @ 仍记到达时间", "normal-ctl-1" in p_normal_ctl._msg_time)

    # agent_wakeup：on_llm_response 与 after_message_sent 也都排除，不写任何状态
    p_hook_wake = _make_plug(_FakeProvider(high))
    p_hook_wake._recent = {}
    ev_hook_wake = _EvWake(mid="hook-wake-1")
    ev_hook_wake.unified_msg_origin = "g"
    asyncio.run(p_hook_wake.remember_bot_reply(ev_hook_wake, _Resp("后台分析通知")))
    eq(
        "agent_wakeup：on_llm_response 不缓存待提交",
        ev_hook_wake.get_extra("_CT_BOT_PENDING", None),
        None,
    )
    ev_hook_wake._result = _ResFake("后台分析通知")
    wire_cnt = asyncio.run(_after_sent(p_hook_wake, ev_hook_wake))
    eq("after_message_sent 钩子已注册（agent_wakeup 用例）", wire_cnt, 1)
    eq(
        "agent_wakeup：after_message_sent 不提交频率账",
        p_hook_wake.gate.block_reason(
            "g", m.now_monotonic(), ignore_cooldown=True, min_interval=0
        ),
        "",
    )
    ok(
        "agent_wakeup：不写 _recent / 不开话题",
        not p_hook_wake._recent.get("g") and not p_hook_wake.thread.has_state("g"),
    )

    # v0.3.7：闭嘴前已进 LLM 的在途回复，发送前拦截（2026-12-03 真机泄漏）
    class _MuteResult:
        def __init__(self) -> None:
            self.chain = ["在呢，说。"]

    class _EvMuteSend(_Ev):
        def __init__(self, mid: str = "m1", command: bool = False) -> None:
            super().__init__()
            self._extras = {m._LAST_MID: mid}
            if command:
                self._extras["handlers_parsed_params"] = {"shown": "1"}
            self._result = _MuteResult()

        def get_result(self):
            return self._result

    plug_send = _make_plug(_FakeProvider(high))
    t0 = m.now_monotonic()
    plug_send._msg_time = {"m1": t0 - 50, "m2": t0 - 1}
    umo_send = _EvMuteSend().unified_msg_origin
    plug_send.presence.note_mute(umo_send, t0 - 5)
    ev_inflight = _EvMuteSend("m1")
    asyncio.run(plug_send.drop_inflight_when_muted(ev_inflight))
    eq("在途回复发送前被清空", ev_inflight._result.chain, [])
    ev_after = _EvMuteSend("m2")
    asyncio.run(plug_send.drop_inflight_when_muted(ev_after))
    eq("闭嘴后到达的消息不误杀", ev_after._result.chain, ["在呢，说。"])
    ev_cmd = _EvMuteSend("m1", command=True)
    asyncio.run(plug_send.drop_inflight_when_muted(ev_cmd))
    eq("显式指令不受影响", ev_cmd._result.chain, ["在呢，说。"])
    plug_send.presence.clear_mute(umo_send)
    ev_free = _EvMuteSend("m1")
    asyncio.run(plug_send.drop_inflight_when_muted(ev_free))
    eq("非静默期不拦截", ev_free._result.chain, ["在呢，说。"])

    class _EvWakeMute(_EvMuteSend):
        event_kind = "agent_wakeup"

    plug_wake_send = _make_plug(_FakeProvider(high))
    plug_wake_send._msg_time = {}
    ev_wake_send = _EvWakeMute("wake-no-arrival")
    umo_wake_send = ev_wake_send.unified_msg_origin
    plug_wake_send.presence.note_mute(umo_wake_send, m.now_monotonic())
    asyncio.run(plug_wake_send.drop_inflight_when_muted(ev_wake_send))
    eq("唤醒静默期：无 _msg_time 也发送前拦截", ev_wake_send._result.chain, [])

    plug_wake_send.config["participation"]["mute_at_penetrate"] = True
    ev_wake_pen_send = _EvWakeMute("wake-no-arrival")
    asyncio.run(plug_wake_send.drop_inflight_when_muted(ev_wake_pen_send))
    eq("唤醒静默期：允许穿透时不拦截", ev_wake_pen_send._result.chain, ["在呢，说。"])

    plug_wake_send.config["participation"]["mute_at_penetrate"] = False
    ev_normal_no_arrival = _EvMuteSend("normal-no-arrival")
    asyncio.run(plug_wake_send.drop_inflight_when_muted(ev_normal_no_arrival))
    eq("普通消息缺失到达时间仍放行（不误杀）", ev_normal_no_arrival._result.chain, ["在呢，说。"])

    plug_wake_send.presence.clear_mute(umo_wake_send)
    ev_wake_free = _EvWakeMute("wake-no-arrival")
    asyncio.run(plug_wake_send.drop_inflight_when_muted(ev_wake_free))
    eq("非静默期：唤醒回复不拦截", ev_wake_free._result.chain, ["在呢，说。"])

    print("== 19e. 提示词标记/判重/管理员去号（T-CT-04/05/06）==")

    class _EvAtMe(_Ev):
        def get_self_id(self):
            return "1000001551"

        def get_messages(self):
            return [m.At(qq="1000001551", name="甲")]

    plug_c7 = _make_plug(_FakeProvider(high))
    req_c7 = _Req()
    asyncio.run(plug_c7.inject_context(_EvAtMe(), req_c7))
    parts_c7 = [getattr(p, "text", "") for p in req_c7.extra_user_content_parts]
    turn_c7 = [t for t in parts_c7 if "DIRECTED AT YOU" in t]
    eq("C7 旁白用真实标记", len(turn_c7), 1)
    ok(
        "C7 不再引用不存在的标记",
        all("⚠️@你" not in t and "→引用你" not in t for t in parts_c7),
    )

    plug_c12 = m.ChatTuningPlugin.__new__(m.ChatTuningPlugin)
    plug_c12.config = {
        "enabled": True,
        "group_rules": {
            "enable": True,
            "text": "自定义群规正文",
            "dedup_titles": ["# 自定义群规"],
        },
    }
    plug_c12.deb = Debouncer()
    plug_c12._msg_time = {}
    req_c12 = _Req()
    req_c12.system_prompt = "# 自定义群规\n已有"
    asyncio.run(plug_c12.inject_context(_Ev(group=True), req_c12))
    ok("C12 自定义标题命中不重复注入", "自定义群规正文" not in req_c12.system_prompt)
    req_c12b = _Req()
    req_c12b.system_prompt = "# 群聊里的说话方式\n旧标题"
    asyncio.run(plug_c12.inject_context(_Ev(group=True), req_c12b))
    ok("C12 默认标题不再硬编码", "自定义群规正文" in req_c12b.system_prompt)

    plug_c6 = m.ChatTuningPlugin.__new__(m.ChatTuningPlugin)
    plug_c6.config = {
        "identity": {
            "admin_note": "（这个人是管理员（QQ 1000000001），也就是你的管理员。认 QQ 号。）"
        }
    }
    note_c6 = plug_c6._admin_note()
    ok("C6 管理员 note 去号", "1000000001" not in note_c6 and "QQ" not in note_c6)
    contains("C6 保留管理员语义", note_c6, "管理员")
    # 2026-12-07（治「认不出管理员」）：不能只删「认 QQ 号」，要换成「系统已核验」。
    # 只删的话模型没有任何核验依据，会把管理员本人当冒充怼回去（12-03 群聊现场）。
    contains("C6 换成系统核验", note_c6, "系统核验")
    ok("C6 不再出现「认 QQ 号」", "认 QQ 号" not in note_c6)

    # 2026-12-07：管理员轮次补一条紧贴当前消息的旁白（管理员本人、已核验）。
    plug_an = _make_plug(_FakeProvider(high))
    req_an = _Req()
    asyncio.run(plug_an.inject_context(_Ev(admin=True), req_an))
    parts_an = [getattr(p, "text", "") for p in req_an.extra_user_content_parts]
    ok("管理员轮次补「管理员本人」旁白", any("管理员本人" in t for t in parts_an))
    ok("管理员旁白声明已核验", any("系统核验" in t for t in parts_an))
    req_an2 = _Req()
    asyncio.run(plug_an.inject_context(_Ev(admin=False), req_an2))
    parts_an2 = [getattr(p, "text", "") for p in req_an2.extra_user_content_parts]
    ok("非管理员不补管理员旁白", all("管理员本人" not in t for t in parts_an2))

    print("== 19f. /调优状态 判官指标 ==")
    plug_st = _make_plug(_FakeProvider(high))
    plug_st.config["active_reply"]["judge_timeout"] = 5
    plug_st._judge_times = [0.4, 0.5, 4.0]
    plug_st._bucket_stats = {"放行": 2, "判官不接": 1, "失败回落": 0, "取消": 0, "过期": 0}
    plug_st.judge_breaker = m.JudgeBreaker(open_seconds=1e9)
    for _ in range(3):
        plug_st.judge_breaker.record_failure(m.now_monotonic())
    plug_st._last_block_reason["g"] = "冷却中（还剩 100s）"
    plug_st._judge_inflight["g"] = m.now_monotonic()
    ev_st = _Ev(admin=True)
    ev_st.unified_msg_origin = "g"
    asyncio.run(_drain(plug_st.status_command(ev_st)))
    status_text = "\n".join(ev_st.sent)
    contains("状态显示 p50", status_text, "p50=")
    contains("状态显示 p95", status_text, "p95=")
    contains("状态显示熔断", status_text, "熔断中")
    contains("状态显示 block_reason", status_text, "冷却中")
    contains("状态显示判官超时", status_text, "超时 5s")
    contains("状态显示当前排队桶数量", status_text, "个桶")
    contains("状态显示当前排队会话数", status_text, "个会话")
    contains("状态显示桶结算统计（含放行）", status_text, "放行")
    contains("状态显示判官在途", status_text, "判官在途")
    ok(
        "状态输出不含已移除的日配额/精力/潜水/被无视旧文案",
        all(
            word not in status_text
            for word in ("今日已说", "今日主动", "日配额", "已达上限", "被无视", "精力", "潜水", "ignored", "penalty", "lurk", "energy", "daily")
        ),
    )
    eq("percentile p50", percentile([1, 2, 3], 50), 2.0)
    eq("percentile p95", percentile([1, 2, 3], 95), 3.0)

    print("== 19g. /调优试判（O-CT-01）与配置分层（O-CT-02）==")

    # 非管理员：静默返回，不产生消息、也不调判官
    prov_dry0 = _FakeProvider(high)
    plug_dry0 = _make_plug(prov_dry0)
    ev_dry0 = _Ev(admin=False)
    ev_dry0.unified_msg_origin = "g"
    ev_dry0.message_str = "/调优试判 这个游戏真好玩"
    asyncio.run(_drain(plug_dry0.dry_run_command(ev_dry0)))
    eq("试判：非管理员无输出", ev_dry0.sent, [])
    eq("试判：非管理员不调判官", prov_dry0.calls, 0)

    # 管理员：输出完整判定链，且**不改任何状态**
    prov_dry = _FakeProvider(high)
    plug_dry = _make_plug(prov_dry)
    plug_dry._dry_run_at = {}
    plug_dry._gap_times = []
    ev_dry = _Ev(admin=True)
    ev_dry.unified_msg_origin = "g"
    ev_dry.message_str = "/调优试判 这个游戏真好玩"
    judge_before = dict(plug_dry._last_judge)
    times_before = list(plug_dry._judge_times)
    fails_before = plug_dry.judge_breaker.fail_streak()
    asyncio.run(_drain(plug_dry.dry_run_command(ev_dry)))
    dry_text = "\n".join(ev_dry.sent)
    contains("试判：输出五维", dry_text, "rele=")
    contains("试判：输出加权分", dry_text, "加权分")
    contains("试判：输出阈值", dry_text, "阈值")
    contains("试判：输出 must", dry_text, "must=")
    contains("试判：输出 grounded", dry_text, "grounded=")
    contains("试判：输出 adds", dry_text, "adds=")
    contains("试判：声明没发消息", dry_text, "没发消息")
    eq("试判：不写节流时间", plug_dry._last_judge, judge_before)
    eq("试判：不记判官样本", plug_dry._judge_times, times_before)
    eq("试判：不动熔断计数", plug_dry.judge_breaker.fail_streak(), fails_before)
    eq("试判：不置位主动标记", ev_dry.get_extra(m._ACTIVE_HINT, False), False)
    eq(
        "试判：不记回复账（不预占/不提交）",
        plug_dry.gate.block_reason(
            "g", m.now_monotonic(), ignore_cooldown=True, min_interval=0
        ),
        "",
    )
    eq("试判：不写 last_reply（冷却未起算）", plug_dry.gate.cooldown_left("g", m.now_monotonic()), 0.0)
    ok(
        "试判输出不含已移除的旧记账文案",
        all(
            word not in dry_text
            for word in ("今日已说", "已达上限", "被无视", "精力", "潜水")
        ),
    )

    # 冷却：同一会话立刻再试会被挡
    ev_dry2 = _Ev(admin=True)
    ev_dry2.unified_msg_origin = "g"
    ev_dry2.message_str = "/调优试判 别的"
    asyncio.run(_drain(plug_dry.dry_run_command(ev_dry2)))
    contains("试判：冷却生效", "\n".join(ev_dry2.sent), "冷却中")
    eq("试判：冷却不调判官", prov_dry.calls, 1)

    # 没写正文 → 用法提示，且不调判官
    ev_dry3 = _Ev(admin=True)
    ev_dry3.unified_msg_origin = "g"
    ev_dry3.message_str = "/调优试判"
    asyncio.run(_drain(plug_dry.dry_run_command(ev_dry3)))
    contains("试判：空正文给用法", "\n".join(ev_dry3.sent), "用法")
    eq("试判：空正文不调判官", prov_dry.calls, 1)

    # 预筛：整条没有可用文字 → 不进判官
    prov_pre = _FakeProvider(high)
    plug_pre = _make_plug(prov_pre)
    plug_pre._dry_run_at = {}
    ev_pre = _Ev(admin=True)
    ev_pre.unified_msg_origin = "g"
    ev_pre.message_str = "/调优试判 ？？"
    asyncio.run(_drain(plug_pre.dry_run_command(ev_pre)))
    contains("试判：预筛拦纯符号", "\n".join(ev_pre.sent), "预筛：不通过")
    eq("试判：预筛不调判官", prov_pre.calls, 0)

    # 粗筛：太短会拦，但仍给出分数（供参考）
    prov_short = _FakeProvider(high)
    plug_short = _make_plug(prov_short)
    plug_short._dry_run_at = {}
    ev_short = _Ev(admin=True)
    ev_short.unified_msg_origin = "g"
    ev_short.message_str = "/调优试判 嗯"
    asyncio.run(_drain(plug_short.dry_run_command(ev_short)))
    short_text = "\n".join(ev_short.sent)
    contains("试判：粗筛给出拦截原因", short_text, "粗筛：会拦")
    contains("试判：粗筛拦了仍给分数", short_text, "rele=")

    # 判官失败：不推熔断（record=False）
    prov_to = _FakeProvider("timeout")
    plug_to = _make_plug(prov_to)
    before_to = plug_to.judge_breaker.fail_streak()
    asyncio.run(plug_to._judge(_Ev(), "g", 1000.0, sample_text="随便", record=False))
    eq("试判：判官失败不推熔断", plug_to.judge_breaker.fail_streak(), before_to)
    eq("试判：判官失败不记样本", plug_to._judge_times, [])

    # 冷却属性缺失时也不崩（热重载旧实例）
    plug_old_dry = _make_plug(_FakeProvider(high))
    ev_old_dry = _Ev()
    ev_old_dry.message_str = "在吗"
    eq(
        "试判：旧实例无冷却表也不崩",
        plug_old_dry._strip_command(ev_old_dry, "调优试判"),
        "在吗",
    )

    # `_strip_command` 两种形态都能剥
    ev_strip = _Ev()
    ev_strip.message_str = "/调优试判 这个游戏真好玩"
    eq(
        "试判：剥前缀与指令名",
        plug_dry._strip_command(ev_strip, "调优试判"),
        "这个游戏真好玩",
    )
    ev_strip2 = _Ev()
    ev_strip2.message_str = "这个游戏真好玩"
    eq(
        "试判：正文已剥过也能用",
        plug_dry._strip_command(ev_strip2, "调优试判"),
        "这个游戏真好玩",
    )

    # 气口等待 p50/p95
    plug_gap = _make_plug(_FakeProvider(high))
    plug_gap._gap_times = [0.5, 1.0, 2.0]
    gap_perf = plug_gap._gap_perf()
    contains("状态显示气口 p50", gap_perf, "p50=1.00s")
    contains("状态显示气口 p95", gap_perf, "p95=")
    plug_gap._gap_times = []
    eq("气口无样本", plug_gap._gap_perf(), "暂无样本")

    # schema 分层：advanced 默认关，核心恰好 8 项
    import json as _json

    schema = _json.loads(
        (Path(__file__).resolve().parent.parent / "_conf_schema.json").read_text(
            encoding="utf-8"
        )
    )
    eq("schema：advanced 默认关", schema["advanced"]["default"], False)
    eq("schema：advanced 是 bool", schema["advanced"]["type"], "bool")
    folded = [
        sec
        for sec in ("pacing", "energy", "quote_reply", "identity")
        if schema[sec].get("condition") == {"advanced": True}
    ]
    eq("schema：四段整段折叠", folded, ["pacing", "energy", "quote_reply", "identity"])
    visible = []
    for top, node in schema.items():
        if top == "advanced":
            continue
        if top != "enabled" and node.get("condition") == {"advanced": True}:
            continue
        if node.get("type") == "object":
            visible.extend(
                f"{top}.{k}"
                for k, child in node.get("items", {}).items()
                if child.get("condition") != {"advanced": True}
            )
        else:
            visible.append(top)
    eq("schema：开箱 12 项（v0.4.0 加入点名与拟人化开关）", len(visible), 12)
    contains("schema：核心含主动接话开关", "|".join(visible), "active_reply.enable")
    contains("schema：核心含闭嘴分钟", "|".join(visible), "participation.mute_minutes")

    from astrbot_plugin_chat_tuning.core import config_migrate as _cm

    eq("schema：版本号 v2", _cm.SCHEMA_VERSION, 2)
    eq("schema：有 advanced 默认值", _cm.load_schema_defaults()["advanced"], False)

    print("== 20. handler 优先级 ==")
    # 不声明 priority 会退化成 os.listdir() 顺序，防抖整个失效（见模块 docstring）。
    from astrbot.core.star.star_handler import star_handlers_registry  # noqa: E402

    # full name 的格式是 f"{module}_{funcname}"，不是「模块.类.方法」
    md = star_handlers_registry.get_handler_by_full_name(f"{m.__name__}_on_message")
    ok("on_message 已注册", md is not None)
    if md is not None:
        eq("on_message priority", md.extras_configs.get("priority"), m._PRIORITY)
        ok("priority 高于默认 0", m._PRIORITY > 0)
        ok(
            "priority 低于内置 persist_group_message（maxsize-2）",
            m._PRIORITY < sys.maxsize - 2,
        )

    # 注册表整体按 priority 降序（StarHandlerRegistry.append 里 sort 的不变量）
    prios = [h.extras_configs.get("priority", 0) for h in star_handlers_registry]
    eq("注册表按 priority 降序", prios, sorted(prios, reverse=True))

    # 如果内置 astrbot 插件已加载，本插件必须排在它的 persist_group_message 之前
    # （不能抢它前面去改 message_str，否则群上下文会记成合并后的文本）
    names = [h.handler_full_name for h in star_handlers_registry]
    mine = f"{m.__name__}_on_message"
    builtin = "astrbot.builtin_stars.astrbot.main_persist_group_message"
    if builtin in names:
        ok("本插件排在 persist_group_message 之前", names.index(mine) < names.index(builtin))
    else:
        ok("内置插件未加载（跳过顺序对比）", True)

    # `on_llm_request` 也必须显式声明 priority（2026-10-28 补）。
    #
    # 原来这里是 `@filter.on_llm_request()`，priority 默认 0。框架的
    # `StarHandlerRegistry.append()` 对没声明 priority 的钩子一律设 0 后
    # `sort(key=lambda h: -priority)` —— **稳定排序**，所以同优先级之间
    # 顺序 = 注册顺序 = `os.listdir()` × `inspect.getmembers`，换机器就可能变。
    # 本插件负责铺本轮语境（合并旁白 / 主动接话旁白 / 群规则 / 管理员身份），
    # 其余插件都在其后追加或读取，所以必须是正数且大于它们。
    md_llm = star_handlers_registry.get_handler_by_full_name(
        f"{m.__name__}_inject_context"
    )
    ok("inject_context 已注册", md_llm is not None)
    if md_llm is not None:
        eq(
            "inject_context priority 已显式声明",
            md_llm.extras_configs.get("priority"),
            m._LLM_PRIO_CONTEXT,
        )
        ok("inject_context priority 为正（不是默认 0）", m._LLM_PRIO_CONTEXT > 0)

    print("== 21. 状态落盘与热重载接续（3.1）==")
    _test_persist()

    print("== 22. 日志会话标识（3.11）==")
    _test_logkit()

    print("== 23. 指向信号（@/引用）与安静静默 ==")

    from astrbot.api.message_components import At as _At, Reply as _Reply

    class _EvDirected(_Ev):
        """带组件的假事件：用来测 @ 自己 / 引用自己 的识别。"""

        def __init__(self, comps=None) -> None:
            super().__init__(group=True)
            self._comps = list(comps or [])

        def get_self_id(self):
            return "1000001551"

        def get_messages(self):
            return self._comps

    plug_d = _make_plug(_FakeProvider({}))

    f_at = plug_d._directed_flags(_EvDirected([_At(qq="1000001551", name="甲")]))
    eq("@ 自己 → at", f_at["at"], True)
    eq("@ 自己 → 不误标引用", f_at["quote"], False)
    f_q = plug_d._directed_flags(
        _EvDirected([_Reply(id="m1", sender_id="1000001551", sender_nickname="甲")])
    )
    eq("引用自己 → quote", f_q["quote"], True)
    f_o = plug_d._directed_flags(_EvDirected([_At(qq="10001", name="乙")]))
    eq("@ 别人 → 不标 at", f_o["at"], False)
    f_n = plug_d._directed_flags(_EvDirected())
    ok("无组件 → 全 false", not f_n["at"] and not f_n["quote"])

    # `_remember` 必须把标记一起写进 `_recent`，否则判断模型看不到。
    plug_d._recent = {}
    ev_r = _EvDirected([_At(qq="1000001551", name="甲")])
    ev_r.message_str = "在吗"
    plug_d._remember("g", ev_r, 100.0)
    row = plug_d._recent["g"][0]
    eq("_remember 存 4 项", len(row), 4)
    eq("_remember 存 at 标记", row[3].get("at"), True)

    contains("format_recent 标 @你", format_recent([("甲", "在吗", {"at": True})]), "⚠️@你")
    contains(
        "format_recent 标 引用你",
        format_recent([("甲", "你说的", {"quote": True})]),
        "→引用你",
    )
    ok("无标记不加前缀", "⚠️" not in format_recent([("甲", "普通", {})]))

    # 安静静默：距上一条别人消息 ≥ idle_minutes（默认 5）就拦。
    # @ / 引用走唤醒路径，不经过粗筛，所以这里只测非唤醒消息。
    plug_i = _make_plug(_FakeProvider({}))
    plug_i._recent = {"g": [(1000.0, "甲", "刚才聊过", {})]}
    quiet_11 = plug_i._coarse_block_reason(_Ev(), "g", "随便说句", 1000.0 + 660, 1000.0)
    contains("安静 11 分钟被拦", quiet_11, "安静中")
    quiet_1 = plug_i._coarse_block_reason(_Ev(), "g", "随便说句", 1000.0 + 60, 1000.0)
    ok("安静 1 分钟不拦", "安静中" not in quiet_1)

    # 落盘：recent 的第 4 项要原样保留（否则热重载后指向标记全丢）。
    from astrbot_plugin_chat_tuning.core.persist import Clock as _Clock, build_snapshot as _build

    snap = _build(
        _Clock(),
        now=1000.0,
        deb=plug_d.deb,
        activity=plug_d.activity,
        gate=plug_d.gate,
        recent={"g": [(1000.0, "甲", "在吗", {"at": True})]},
        last_judge={},
    )
    ok("快照不再写入 energy 键", "energy" not in snap)
    eq("快照 recent 保留 4 项", len(snap["recent"]["g"][0]), 4)
    eq("快照保留 at 标记", snap["recent"]["g"][0][3].get("at"), True)

    # 时间戳与「刚到的」标记：判断模型要能分清「刚发的」和「半小时前的」。
    txt_hm = format_recent([("甲", "在吗", {"hm": "18:45"})])
    contains("format_recent 带时间戳", txt_hm, "[18:45]")
    txt_last = format_recent([("甲", "a", {}), ("乙", "b", {})], mark_last=True)
    contains("最后一条标 刚到的", txt_last, "← 刚到的")
    ok("非最后一条不标", txt_last.count("← 刚到的") == 1)

    plug_d._recent = {}
    plug_d._push_recent("g", "甲", "你好", 100.0)
    row_hm = plug_d._recent["g"][0][3]
    ok("_push_recent 自动补 hm", bool(row_hm.get("hm")) and ":" in str(row_hm.get("hm")))

    req_time = _Req()
    asyncio.run(plug.inject_context(_Ev(), req_time))
    ok("时间旁白被注入", any("现在是" in getattr(p, "text", "") for p in req_time.extra_user_content_parts))

    print("== 24. 迟到回复带引用 ==")
    _test_quote()

    print("== 25. 私有 API 降级（U-X-02）==")
    _test_compat()

    print("== 26. Laya 判官 ==")
    _test_laya()

    print("== 27. A6 契约：命令/提问标记（2026-12-06）==")
    _test_a6_contract()

    print("== 28. v0.4.0：直接点名 / 指向阅读 / 发送拟人化 ==")
    _test_v04()

    print("== 29. v0.4.1：话题续接 ==")
    _test_thread()

    # 话题续接的接线：她刚说过话 + 判官说在接她 → 跳过 4 分钟冷却。
    ev_thread = _Ev()
    ev_thread.is_at_or_wake_command = False
    plug_thread = _make_plug(_FakeProvider(high_must))
    plug_thread.thread.note_bot("g", 980.0, "刚才那句")
    plug_thread.gate.note_reply("g", 980.0)
    fresh_thread = m.now_monotonic()
    plug_thread._last_other["g"] = fresh_thread
    asyncio.run(
        plug_thread._maybe_active(
            ev_thread, "g", "我刚才说的那个", 1000.0, fresh_thread
        )
    )
    ok("话题续接：must 可跳过冷却", ev_thread.is_at_or_wake_command is True)

    ev_thread2 = _Ev()
    ev_thread2.is_at_or_wake_command = False
    plug_thread2 = _make_plug(_FakeProvider(high))
    plug_thread2.thread.note_bot("g", 980.0, "刚才那句")
    plug_thread2.gate.note_reply("g", 980.0)
    fresh_thread2 = m.now_monotonic() - 5.0
    plug_thread2._last_other["g"] = fresh_thread2
    asyncio.run(
        plug_thread2._maybe_active(
            ev_thread2, "g", "这个游戏真好玩", 1000.0, fresh_thread2
        )
    )
    ok("话题续接：承接分够也可跳过冷却", ev_thread2.is_at_or_wake_command is True)

    print("== 30. v0.5.0：判官质量闸门 / continuity 不计权 / 点名免打扰 ==")
    # —— 判官新字段：提示词 + 容错解析 ——
    ok("v0.5.0：提示词含 grounded", "grounded（布尔）" in m.JUDGE_SYSTEM_PROMPT)
    ok("v0.5.0：提示词含 adds", "adds（布尔）" in m.JUDGE_SYSTEM_PROMPT)
    ok("v0.5.0：示例带 grounded", '"grounded": true' in m.JUDGE_SYSTEM_PROMPT)
    ok("v0.5.0：示例带 adds", '"adds": true' in m.JUDGE_SYSTEM_PROMPT)
    ok("v0.5.0：grounded=false 被解析", not m.judge_bool_field('{"grounded": false}', "grounded"))
    ok("v0.5.0：grounded 写成「否」", not m.judge_bool_field('{"grounded": "否"}', "grounded"))
    ok("v0.5.0：缺 grounded 默认 true（兼容旧判官）", m.judge_bool_field('{"relevance": 8}', "grounded") is True)
    ok("v0.5.0：坏 JSON 默认 true", m.judge_bool_field("不是 JSON", "adds") is True)
    ok("v0.5.0：围栏里的 adds=false 被解析", not m.judge_bool_field('```json\n{"adds": false}\n```', "adds"))

    gate_base = (
        '"relevance": 9, "willingness": 9, "social": 8, "timing": 8, '
        '"continuity": 5, "must": false, "question": false'
    )
    # grounded=false：分数再高、must 也不行
    ev_g0 = _Ev()
    ev_g0.is_at_or_wake_command = False
    plug_g0 = _make_plug(_FakeProvider(
        "{" + gate_base + ', "grounded": false, "adds": true, "reason": "碎片看不出所指"}'
    ))
    asyncio.run(plug_g0._maybe_active(ev_g0, "g", "笑死我了", 1000.0))
    ok("v0.5.0：grounded=false 时高分也不接", ev_g0.is_at_or_wake_command is False)
    contains("v0.5.0：grounded 拦截写入原因", plug_g0._last_block_reason.get("g", ""), "grounded=false")
    ev_gm = _Ev()
    ev_gm.is_at_or_wake_command = False
    plug_gm = _make_plug(_FakeProvider(
        "{" + gate_base.replace('"must": false', '"must": true') + ', "grounded": false, "adds": true}'
    ))
    asyncio.run(plug_gm._maybe_active(ev_gm, "g", "笑死我了", 1000.0))
    ok("v0.5.0：grounded=false 时 must 也不能硬接", ev_gm.is_at_or_wake_command is False)

    # adds=false：非 must 不硬凑；must 豁免 adds（但仍然要 grounded）
    ev_a0 = _Ev()
    ev_a0.is_at_or_wake_command = False
    plug_a0 = _make_plug(_FakeProvider(
        "{" + gate_base + ', "grounded": true, "adds": false, "reason": "只能附和"}'
    ))
    asyncio.run(plug_a0._maybe_active(ev_a0, "g", "这个游戏真好玩", 1000.0))
    ok("v0.5.0：adds=false 时高分也不硬凑", ev_a0.is_at_or_wake_command is False)
    contains("v0.5.0：adds 拦截写入原因", plug_a0._last_block_reason.get("g", ""), "adds=false")
    ev_am = _Ev()
    ev_am.is_at_or_wake_command = False
    plug_am = _make_plug(_FakeProvider(
        "{" + gate_base.replace('"must": false', '"must": true') + ', "grounded": true, "adds": false}'
    ))
    asyncio.run(plug_am._maybe_active(ev_am, "g", "那你觉得呢", 1000.0))
    ok("v0.5.0：must 豁免 adds 硬闸门", ev_am.is_at_or_wake_command is True)

    # continuity 不计权：没有她自己的话时，权重归一化到其他维度
    cont_json = (
        '{"relevance": 8, "willingness": 7, "social": 6, "timing": 7, '
        '"continuity": 5, "must": false, "question": false, '
        '"grounded": true, "adds": true, "reason": "正中兴趣"}'
    )
    ev_c0 = _Ev()
    ev_c0.is_at_or_wake_command = False
    plug_c0 = _make_plug(_FakeProvider(cont_json), threshold=0.70, dynamic=False)
    asyncio.run(plug_c0._maybe_active(ev_c0, "g", "鸣潮声骸怎么刷", 1000.0))
    ok("v0.5.0：她没说过话时 continuity 不计权，0.706 过 0.70 线", ev_c0.is_at_or_wake_command is True)

    ev_c1 = _Ev()
    ev_c1.is_at_or_wake_command = False
    plug_c1 = _make_plug(_FakeProvider(cont_json), threshold=0.70, dynamic=False)
    plug_c1._recent["g"] = [
        (999.0, "甲", "刚在聊声骸", {}),
        (999.5, "我", "我昨天也在刷声骸", {}),
    ]
    asyncio.run(plug_c1._maybe_active(ev_c1, "g", "鸣潮声骸怎么刷", 1000.0))
    ok("v0.5.0：她说过话时 continuity 照常计权（0.665 不过 0.70）", ev_c1.is_at_or_wake_command is False)
    ok("v0.5.0：_recent_has_own 能认出自己", plug_c1._recent_has_own("g", 10) is True)
    ok("v0.5.0：_recent_has_own 没有自己时为 False", plug_c0._recent_has_own("g", 10) is False)

    # 免打扰只拦主动；被直接点名仍要应，但闭嘴优先级更高。
    # `_text_block_reason` 读真实 time.time() 的本地时分，所以这里把墙钟固定到
    # 凌晨 2 点（落在 01:00-08:00 窗口内），断言不再随实际运行时刻漂移。
    quiet_night = "01:00-08:00"
    with _frozen_wall(_wall_at(2)):
        ev_q1 = _Ev()
        ev_q1.is_at_or_wake_command = False
        plug_q1 = _make_plug(_FakeProvider(high))
        plug_q1.config["participation"]["quiet_hours"] = quiet_night
        asyncio.run(plug_q1._maybe_active(ev_q1, "g", "这个游戏真好玩", 1000.0))
        ok("v0.5.0：免打扰时段仍拦主动接话", ev_q1.is_at_or_wake_command is False)
        contains("v0.5.0：免打扰拦截原因可读", plug_q1._last_block_reason.get("g", ""), "免打扰时段")
        ev_q2 = _Ev()
        ev_q2.is_at_or_wake_command = False
        plug_q2 = _make_plug(_FakeProvider(low))
        plug_q2.config["participation"]["quiet_hours"] = quiet_night
        asyncio.run(plug_q2._maybe_active(ev_q2, "g", "小助手在吗", 1000.0))
        ok("v0.5.0：免打扰时段被直接点名仍会回应", ev_q2.is_at_or_wake_command is True)
        ev_q3 = _Ev()
        ev_q3.is_at_or_wake_command = False
        plug_q3 = _make_plug(_FakeProvider(low))
        plug_q3.config["participation"]["quiet_hours"] = quiet_night
        plug_q3.presence.note_mute("g", 1000.0)
        asyncio.run(plug_q3._maybe_active(ev_q3, "g", "小助手在吗", 1000.0))
        ok("v0.5.0：闭嘴期点名仍被拦住（免打扰修复不穿透 muted）", ev_q3.is_at_or_wake_command is False)
    # 同一配置在窗口外（固定中午 12 点）不应被免打扰拦：证明上面拦的是时段而不是一律拦
    with _frozen_wall(_wall_at(12)):
        ev_q1b = _Ev()
        ev_q1b.is_at_or_wake_command = False
        plug_q1b = _make_plug(_FakeProvider(high))
        plug_q1b.config["participation"]["quiet_hours"] = quiet_night
        asyncio.run(plug_q1b._maybe_active(ev_q1b, "g", "这个游戏真好玩", 1000.0))
        ok("v0.5.0：免打扰窗口外（固定中午）主动接话放行", ev_q1b.is_at_or_wake_command is True)

    # 直接点名跳过 cooldown，但仍守全局 min_interval（pacing 只拦新开话头）
    ev_addr_cd = _EvX(text="小助手在吗", mid="addr-cd-1")
    p_addr_cd = _make_plug(_FakeProvider(low))
    p_addr_cd.gate = ReplyGate(min_interval=40, cooldown=240)
    p_addr_cd.gate.note_reply("g", 900.0)  # 相对 _maybe_active 传入 now=1000：已过 40s 最小间隔，仍在 240s 冷却
    asyncio.run(p_addr_cd._maybe_active(ev_addr_cd, "g", "小助手在吗", 1000.0))
    ok("点名跳过 cooldown：过了 min_interval 仍可交付", ev_addr_cd.is_at_or_wake_command is True)
    ev_addr_cd2 = _EvX(text="小助手在吗", mid="addr-cd-2")
    p_addr_cd2 = _make_plug(_FakeProvider(low))
    p_addr_cd2.gate = ReplyGate(min_interval=40, cooldown=240)
    p_addr_cd2.gate.note_reply("g", 990.0)  # 距 1000 仅 10s < 40s
    asyncio.run(p_addr_cd2._maybe_active(ev_addr_cd2, "g", "小助手在吗", 1000.0))
    ok("点名仍守全局 min_interval（10s < 40s 被拦）", ev_addr_cd2.is_at_or_wake_command is False)
    contains("点名被 min_interval 拦时原因可读", p_addr_cd2._last_block_reason.get("g", ""), "不足")

    print("== 31. v0.5.1：点名轮先读前文（别被外号带偏 / 找清代词）==")
    md_read = star_handlers_registry.get_handler_by_full_name(
        f"{m.__name__}_inject_addressed_reading"
    )
    ok("v0.5.1：inject_addressed_reading 已注册", md_read is not None)
    if md_read is not None:
        eq(
            "v0.5.1：读前文钩子 priority 显式声明",
            md_read.extras_configs.get("priority"),
            m._LLM_PRIO_ADDRESS_CONTEXT,
        )
        ok(
            "v0.5.1：读前文钩子排在 memory_growth(-10) 之后",
            m._LLM_PRIO_ADDRESS_CONTEXT < -10,
        )

    # 取节选：只取可用文字，跳过图片占位；不含当前这条；按时间顺序回放。
    plug_tail = _make_plug(_FakeProvider(low))
    plug_tail._recent["g"] = [
        (900.0, "甲", "很早以前的话", {"hm": "16:20"}),
        (901.0, "甲", "更早但还算有字的第一句", {"hm": "16:21"}),
        (902.0, "甲", "更早但还算有字的第二句", {"hm": "16:22"}),
        (903.0, "甲", "更早但还算有字的第三句", {"hm": "16:23"}),
        (991.0, "乙", "[图片]", {"hm": "16:39:03"}),
        (991.5, "乙", "[图片或卡片]", {"hm": "16:39:05"}),
        (992.0, "丙", "[引用消息(某人: x)]", {"hm": "16:39:10"}),
        (993.0, "管理员", "每次不是版本末都有吗", {"hm": "16:38:58"}),
        (994.0, "群友小安", "真的假的", {"hm": "16:39:24"}),
        (995.0, "群友小安", "那我之前不血亏几百万", {"hm": "16:39:28"}),
        (1000.0, "管理员", "叫蓝色小帮手，告诉他", {"hm": "16:39:40"}),
    ]
    tail = plug_tail._address_context_tail("g", "叫蓝色小帮手，告诉他", limit=6)
    contains("v0.5.1：节选包含前文问句", tail, "每次不是版本末都有吗")
    contains("v0.5.1：节选包含安稳的追问", tail, "真的假的")
    contains("v0.5.1：节选包含安稳的后果句", tail, "血亏几百万")
    ok("v0.5.1：节选不含当前这句", "叫蓝色小帮手，告诉他" not in tail)
    ok("v0.5.1：节选跳过纯图片占位", "[图片]" not in tail)
    ok("v0.5.1：节选跳过 [图片或卡片] 复合占位", "[图片或卡片]" not in tail)
    ok(
        "v0.5.1：_has_usable_text 不把 [图片或卡片] 当有字",
        plug_tail._has_usable_text("[图片或卡片]") is False,
    )
    ok("v0.5.1：节选按时间正序（问句在追问前）", tail.index("每次不是版本末都有吗") < tail.index("真的假的"))
    ok("v0.5.1：节选超过 limit 时不留更早的无关话", "很早以前的话" not in tail)

    # 端到端点名：_maybe_active 拍下节选；inject_addressed_reading 在请求末尾注入。
    ev_read = _Ev()
    ev_read.is_at_or_wake_command = False
    ev_read.message_str = "叫蓝色小帮手，告诉他"
    plug_read = _make_plug(_FakeProvider(low))
    plug_read._recent["g"] = [
        (993.0, "管理员", "每次不是版本末都有吗", {"hm": "16:38:58"}),
        (994.0, "群友小安", "真的假的", {"hm": "16:39:24"}),
        (995.0, "群友小安", "那我之前不血亏几百万", {"hm": "16:39:28"}),
        (1000.0, "管理员", "叫蓝色小帮手，告诉他", {"hm": "16:39:40"}),
    ]
    asyncio.run(plug_read._maybe_active(ev_read, "g", ev_read.message_str, 1000.0))
    ok("v0.5.1：点名命中后置位", ev_read.is_at_or_wake_command is True)
    ctx_tail = ev_read.get_extra(m._ADDRESS_CONTEXT, "")
    contains("v0.5.1：点名时拍下的节选含前文话题", ctx_tail, "每次不是版本末都有吗")
    ok("v0.5.1：点名时拍下的节选不含自己这句", "叫蓝色小帮手，告诉他" not in ctx_tail)

    req_read = _Req()
    req_read.extra_user_content_parts.append(m.TextPart(text="（已有的记忆块，测试排在它后面）"))
    asyncio.run(plug_read.inject_addressed_reading(ev_read, req_read))
    read_texts = [getattr(p, "text", "") for p in req_read.extra_user_content_parts]
    end_note = read_texts[-1] if read_texts else ""
    contains("v0.5.1：请求末尾提示先看前文", end_note, "先看前文")
    contains("v0.5.1：请求末尾提示找代词所指", end_note, "指的是谁和哪件事")
    contains("v0.5.1：请求末尾提示别被外号带偏", end_note, "外号")
    contains("v0.5.1：请求末尾提示别反问要告诉我啥", end_note, "要告诉我啥")
    contains("v0.5.1：请求末尾带前文节选", end_note, "每次不是版本末都有吗")
    ok(
        "v0.5.1：读前文提示排在已有 extra parts 之后（紧贴生成）",
        len(read_texts) == 2 and "已有的记忆块" in read_texts[0] and end_note == read_texts[-1],
    )
    ok(
        "v0.5.1：读前文提示打了 temp 标记",
        getattr(req_read.extra_user_content_parts[-1], "_no_save", None) is True,
    )
    eq("v0.5.1：读前文提示不改 message_str", ev_read.message_str, "叫蓝色小帮手，告诉他")

    # 只对被叫的轮次生效：普通消息/私聊不加；@ 轮也补泛用读前文提示。
    req_plain = _Req()
    asyncio.run(plug_read.inject_addressed_reading(_Ev(), req_plain))
    ok(
        "v0.5.1：普通群消息不补读前文提示",
        all("先看前文" not in getattr(p, "text", "") for p in req_plain.extra_user_content_parts),
    )
    req_at = _Req()
    asyncio.run(plug_read.inject_addressed_reading(_EvAtMe(), req_at))
    at_texts = [getattr(p, "text", "") for p in req_at.extra_user_content_parts]
    ok("v0.5.1：@ 轮也补读前文提示", any("先看前文" in t for t in at_texts))
    ok(
        "v0.5.1：@ 轮提示不冒称被叫外号",
        any("这一轮有人在叫你" in t for t in at_texts)
        and all("你被点名了（对方叫你「" not in t for t in at_texts),
    )
    req_priv = _Req()
    asyncio.run(plug_read.inject_addressed_reading(_Ev(group=False), req_priv))
    ok(
        "v0.5.1：私聊不补读前文提示",
        all(
            "先看前文" not in getattr(p, "text", "")
            for p in req_priv.extra_user_content_parts
        ),
    )

    print()
    print("== 32. 第一批：防抖入口接线（分桶 / 同人合并 / 多人 @ / token）==")
    dmulti = Debouncer(window=1.0, max_wait=2.0, dynamic=False)
    dmulti.open("gm", "a", "e1", 0.0, "甲", sender_id="u1")
    dmulti.open("gm", "b", "e2", 0.0, "乙", sender_id="u2")
    ok("drop(umo) 丢该会话所有发送者的桶", dmulti.drop("gm") is True and dmulti.open_buckets() == 0)

    # 32a. 同人非唤醒碎片并入已开的同人桶后立即返回：不再进入 _maybe_active（P0 双回修复）
    async def _entry_fragment_case():
        p = _make_plug(_FakeProvider(high))
        umo = "snowluma:GroupMessage:900001"
        p._recent = {}
        p._msg_time = {}
        p._arrivals = {}
        p.deb.open(
            umo, "在吗", "holder-eid", m.now_monotonic(), "甲",
            sender_id="u1", message_id="h-mid",
        )
        active_calls: list = []

        async def _spy_active(*a, **k):
            active_calls.append(a)

        p._maybe_active = _spy_active
        ev = _EvX(umo=umo, sender="u1", name="甲", mid="frag-mid", text="那个视频", wake=False)
        await _drain(p.on_message(ev))
        return p, umo, ev, active_calls

    p_frag, umo_frag, ev_frag, active_calls_frag = asyncio.run(_entry_fragment_case())
    eq("同人非唤醒碎片：标 _MERGED_INTO=holder eid", ev_frag.get_extra(m._MERGED_INTO), "holder-eid")
    eq("同人非唤醒碎片：不进入 _maybe_active（不再双回）", len(active_calls_frag), 0)
    eq(
        "同人非唤醒碎片：并入同人桶",
        (p_frag.deb.count(umo_frag, "u1"), p_frag.deb.texts(umo_frag, "u1")),
        (2, ("在吗", "那个视频")),
    )
    ok(
        "同人非唤醒碎片：到达即记 _recent（只记一次）",
        sum(1 for r in p_frag._recent.get(umo_frag, []) if "那个视频" in r[2]) == 1,
    )

    # 32b. 不同发送者：不并入、不续期、不标 _MERGED_INTO；自己的消息自己走判定
    async def _entry_other_sender_case():
        p = _make_plug(_FakeProvider(low))
        umo = "snowluma:GroupMessage:900002"
        p._recent = {}
        p._msg_time = {}
        p._arrivals = {}
        p.deb = Debouncer(window=0.1, max_wait=1.0, dynamic=False)
        now0 = m.now_monotonic()
        p.deb.open(
            umo, "在吗", "holder-u1", now0, "甲",
            sender_id="u1", message_id="h-mid",
        )
        active_calls = []

        async def _spy_active(event, *a, **k):
            active_calls.append((event.get_sender_id(), event.message_str))

        p._maybe_active = _spy_active
        ev = _EvX(umo=umo, sender="u2", name="乙", mid="other-mid", text="别人说的", wake=False)
        await _drain(p.on_message(ev))
        u1_remaining_at_06 = p.deb.remaining(umo, "u1", now0 + 0.06)
        return p, umo, ev, active_calls, u1_remaining_at_06, now0

    p_other, umo_other, ev_other, active_calls_other, u1_rem, now_other = asyncio.run(
        _entry_other_sender_case()
    )
    eq("别人的消息不并入 u1 桶", p_other.deb.count(umo_other, "u1"), 1)
    eq("别人的消息不改 u1 桶 opener", p_other.deb.opened_at(umo_other, "u1"), now_other)
    ok("别人的消息不续期 u1 桶（剩 0.06s 时已不足 0.06s）", u1_rem < 0.06)
    eq("别人的消息不标 _MERGED_INTO", ev_other.get_extra(m._MERGED_INTO, None), None)
    eq("别人的非唤醒消息走自己的判定（调 _maybe_active）", active_calls_other, [("u2", "别人说的")])
    ok("别人的非唤醒消息不为他开防抖桶", not p_other.deb.is_open(umo_other, "u2"))

    # 32c. 同人桶 @ 升级：holder 等窗期间同发送者再 @ → boosted 立即放行，不另起第二个并发候选
    async def _entry_boost_case():
        p = _make_plug(_FakeProvider(high))
        umo = "snowluma:GroupMessage:900003"
        p._recent = {}
        p._msg_time = {}
        p._arrivals = {}
        p.deb = Debouncer(window=2.5, max_wait=4.0, dynamic=False)
        holder = _EvX(umo=umo, sender="u1", name="甲", mid="boost-holder", text="在吗", wake=True)
        t0 = m.now_monotonic()
        task = asyncio.create_task(_drain(p.on_message(holder)))
        opened = False
        for _ in range(60):
            if p.deb.is_open(umo, "u1"):
                opened = True
                break
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.03)
        follower = _EvX(
            umo=umo, sender="u1", name="甲", mid="boost-follower",
            text="@小助手 那个视频", wake=True,
        )
        await _drain(p.on_message(follower))
        await asyncio.wait_for(task, timeout=1.0)
        return p, umo, holder, follower, t0, opened

    p_boost, umo_boost, ev_boost_h, ev_boost_f, t0_boost, opened_boost = asyncio.run(
        _entry_boost_case()
    )
    boost_elapsed = m.now_monotonic() - t0_boost
    ok("升级用例：holder 窗口先打开", opened_boost)
    eq("同人 @ 升级：follower 标并入 holder", ev_boost_f.get_extra(m._MERGED_INTO), "boost-holder")
    ok("同人 @ 升级：follower 压掉自己的 LLM", ev_boost_f.call_llm is True)
    eq(
        "同人 @ 升级：holder 用合并原文回复",
        ev_boost_h.message_str,
        "甲：在吗\n甲：@小助手 那个视频",
    )
    eq("同人 @ 升级：holder 记最后一条 mid", ev_boost_h.get_extra(m._LAST_MID), "boost-follower")
    eq("同人 @ 升级：holder 记条数 2", ev_boost_h.get_extra(m._MERGED_COUNT), 2)
    eq("同人 @ 升级：holder 记人数 1", ev_boost_h.get_extra(m._MERGED_SPEAKERS), 1)
    ok("同人 @ 升级：不必等满 2.5s 窗口即放行（<1.5s）", boost_elapsed < 1.5)
    eq("同人 @ 升级：桶已结算一次放行", p_boost._bucket_stats.get("放行", 0), 1)
    eq("同人 @ 升级：无残留桶", p_boost.deb.open_buckets(), 0)

    # 32d. 多人同时 @：各自窗口、各自文本、各自回复（不合并成一条、不串文本）
    async def _entry_multi_at_case():
        p = _make_plug(_FakeProvider(high))
        umo = "snowluma:GroupMessage:900004"
        p._recent = {}
        p._msg_time = {}
        p._arrivals = {}
        p.deb = Debouncer(window=0.12, max_wait=0.3, dynamic=False)
        ev1 = _EvX(umo=umo, sender="u1", name="甲", mid="at-u1", text="在吗", wake=True)
        ev2 = _EvX(umo=umo, sender="u2", name="乙", mid="at-u2", text="那个视频发我一下", wake=True)
        await asyncio.gather(_drain(p.on_message(ev1)), _drain(p.on_message(ev2)))
        return p, umo, ev1, ev2

    p_multi, umo_multi, ev_multi1, ev_multi2 = asyncio.run(_entry_multi_at_case())
    eq("多人同时 @：甲收到自己的文本", ev_multi1.message_str, "在吗")
    eq("多人同时 @：乙收到自己的文本", ev_multi2.message_str, "那个视频发我一下")
    ok("多人同时 @：各自 holder 标记", ev_multi1.get_extra(m._HOLDER) is True and ev_multi2.get_extra(m._HOLDER) is True)
    ok("多人同时 @：都不带 _MERGED_INTO", ev_multi1.get_extra(m._MERGED_INTO, None) is None and ev_multi2.get_extra(m._MERGED_INTO, None) is None)
    ok("多人同时 @：都未被压掉默认 LLM", ev_multi1.call_llm is False and ev_multi2.call_llm is False)
    eq("多人同时 @：无残留桶", p_multi.deb.open_buckets(), 0)
    eq("多人同时 @：两次放行结算", p_multi._bucket_stats.get("放行", 0), 2)
    eq("多人同时 @：两人都被记进 _recent 且各一次", len(p_multi._recent.get(umo_multi, [])), 2)

    # 32e. 热重载恢复的无主桶：同发送者 wake 消息 claim + 并入旧文本，一次回复
    async def _entry_restored_claim_case():
        p = _make_plug(_FakeProvider(high))
        p.deb = Debouncer(window=0.08, max_wait=0.2, dynamic=False)
        p._msg_time = {}
        p._arrivals = {}
        p._recent = {}
        umo = "snowluma:GroupMessage:900005"
        clock = _Clock()
        now_m = m.now_monotonic()
        p.deb.restore(
            {"format": 2, "buckets": [{
                "umo": umo, "sender_id": "u1", "items": [["甲", "热重载前"]],
                "meta": [{"sender_id": "u1", "message_id": "old-mid", "ts": clock.wall(now_m)}],
                "opened": clock.wall(now_m), "last": clock.wall(now_m),
            }]},
            clock, now_m, 300.0, [],
        )
        ev = _EvX(umo=umo, sender="u1", name="甲", mid="claimed-mid", text="重载后新消息", wake=True)
        await _drain(p.on_message(ev))
        return p, umo, ev

    p_claim, umo_claim, ev_claim = asyncio.run(_entry_restored_claim_case())
    eq("恢复桶被新 wake 接手并合并旧文本", ev_claim.message_str, "甲：热重载前\n甲：重载后新消息")
    ok("恢复桶接手事件仍是 holder", ev_claim.get_extra(m._HOLDER) is True)
    eq("恢复桶合并条数 2", ev_claim.get_extra(m._MERGED_COUNT), 2)
    eq("恢复桶最后 mid 为新消息", ev_claim.get_extra(m._LAST_MID), "claimed-mid")
    eq("恢复桶不标 _MERGED_INTO", ev_claim.get_extra(m._MERGED_INTO, None), None)
    eq("恢复桶放行一次", p_claim._bucket_stats.get("放行", 0), 1)
    eq("恢复桶已清空", p_claim.deb.open_buckets(), 0)

    # 32e'. 带媒体唤醒事件：只把同发送者已开的桶 force_flush，不影响别人，也不倒拨 opened
    d_mf_before = m.now_monotonic()
    p_mf = _deb_plug(window=2.0, max_wait=8.0, dynamic=False)
    umo_mf = "snowluma:GroupMessage:900009"
    p_mf.deb.open(
        umo_mf, "甲的话", "h-u1", d_mf_before, "甲",
        sender_id="u1", message_id="mf-u1",
    )
    p_mf.deb.open(
        umo_mf, "乙的话", "h-u2", d_mf_before, "乙",
        sender_id="u2", message_id="mf-u2",
    )

    class _EvMediaWake(_EvX):
        @property
        def message_obj(self):
            obj = type("_O", (), {})()
            obj.message_id = self._mid
            obj.message = [_Image(file="x.jpg")]
            obj.message_str = self.message_str
            return obj

    ev_mf = _EvMediaWake(
        umo=umo_mf, sender="u2", name="乙", mid="mf-media",
        text="[图片]", wake=True,
    )
    asyncio.run(p_mf._debounce(ev_mf, umo_mf, "[图片]", m.now_monotonic()))
    ok("媒体插队：u2 自己的桶立即到点", p_mf.deb.should_flush(umo_mf, "u2", m.now_monotonic()))
    ok("媒体插队：u1 的桶不被强制放行（不串发送者）", not p_mf.deb.should_flush(umo_mf, "u1", m.now_monotonic()))
    # v0.7.0 X8：媒体/卡片事件不再 add 进旧桶（它自己还会走 LLM、由 MG 记一次）。
    eq("X8：媒体插队不再把本条文字加进旧桶（仍 1 条）", p_mf.deb.count(umo_mf, "u2"), 1)
    eq("X8：旧桶文本仍只有旧句", p_mf.deb.texts(umo_mf, "u2"), ("乙的话",))
    ok("X8：媒体事件自身未被压掉 LLM（继续走自己的链路）", ev_mf.call_llm is False)
    eq("媒体插队：u1 桶条数不变", p_mf.deb.count(umo_mf, "u1"), 1)
    eq("媒体插队：u2 opened_at 保持真实开窗时刻（不因 force_flush 倒拨）", p_mf.deb.opened_at(umo_mf, "u2"), d_mf_before)

    # 32f. 入站去重：同 (umo, message_id) 只处理一次；不同 umo 互不影响
    async def _entry_dedupe_case():
        prov = _FakeProvider(low)
        p = _make_plug(prov)
        p._msg_time = {}
        p._arrivals = {}
        p._recent = {}
        umo = "snowluma:GroupMessage:900006"
        umo2 = "snowluma:GroupMessage:900007"
        arrivals: list[str] = []
        orig_note = p._note_arrival

        def _spy_arrival(event, now):
            arrivals.append(p._event_mid(event))
            return orig_note(event, now)

        p._note_arrival = _spy_arrival
        await _drain(p.on_message(_EvX(umo=umo, sender="u1", mid="dup-1", text="在吗", wake=False)))
        await _drain(p.on_message(_EvX(umo=umo, sender="u1", mid="dup-1", text="在吗", wake=False)))
        await _drain(p.on_message(_EvX(umo=umo, sender="u2", mid="dup-1", text="在吗", wake=False)))
        await _drain(p.on_message(_EvX(umo=umo2, sender="u1", mid="dup-1", text="在吗", wake=False)))
        await _drain(p.on_message(_EvX(umo=umo, sender="u1", mid="dup-2", text="那个视频", wake=False)))
        return p, umo, umo2, arrivals, prov

    p_dedupe, umo_dedupe, umo_dedupe2, arrivals_dedupe, prov_dedupe = asyncio.run(
        _entry_dedupe_case()
    )
    eq("入站去重：重复 message_id 不再到达记账", arrivals_dedupe, ["dup-1", "dup-1", "dup-2"])
    eq("入站去重：同 umo 只记两条（重复的未记）", len(p_dedupe._recent.get(umo_dedupe, [])), 2)
    eq("入站去重：不同 umo 的同 id 正常处理", len(p_dedupe._recent.get(umo_dedupe2, [])), 1)
    eq("入站去重：判官只被真实处理的消息调用", prov_dedupe.calls, 3)
    ok("入站去重：处理过的 id 留在 SeenMessages", p_dedupe._seen.duplicate(umo_dedupe, "dup-1", m.now_monotonic()) is True)

    # 32g. 旧 token 的延迟结算不能污染后来新开的同人桶
    async def _stale_token_case():
        p = _deb_plug(window=0.8, max_wait=2.0, dynamic=False)
        umo = "snowluma:GroupMessage:900008"
        ev_old = _EvX(umo=umo, sender="u1", name="甲", mid="old-holder", text="旧消息", wake=True)
        task = asyncio.create_task(p._debounce(ev_old, umo, "旧消息", m.now_monotonic()))
        await asyncio.sleep(0.03)
        t_old = p.deb.token_at(umo, "u1")
        old_taken = p.deb.take_bucket(umo, "u1", token=t_old)
        t_new = p.deb.open(
            umo, "新消息", "new-holder", m.now_monotonic(), "乙",
            sender_id="u1", message_id="new-mid",
        )
        p.deb.boost(umo, "u1")
        await asyncio.wait_for(task, timeout=1.0)
        return p, umo, ev_old, t_old, t_new, old_taken

    p_stale, umo_stale, ev_stale, to_stale, tn_stale, taken_stale = asyncio.run(_stale_token_case())
    ok("旧 token 用例：旧桶确实被取走", isinstance(taken_stale, dict) and taken_stale["text"] == "旧消息")
    ok("旧 holder 的延迟结算被压掉 LLM", ev_stale.call_llm is True)
    ok("旧 token 不弹掉新桶", p_stale.deb.is_open(umo_stale, "u1"))
    eq("旧 token 结算后新桶仍是新 token", p_stale.deb.token_at(umo_stale, "u1"), tn_stale)
    eq("新桶只有自己的 1 条文本", p_stale.deb.texts(umo_stale, "u1"), ("新消息",))
    ok("旧 token 过期结算记一次", p_stale._bucket_stats.get("过期", 0) >= 1)
    eq("旧 token 的 finally 不冒记取消", p_stale._bucket_stats.get("取消", 0), 0)

    print("== 33. 第一批：候选合并升级 / 失败回落 / memory_growth 契约 ==")

    class _GateProvider:
        """可控闸门的慢判官：调用后停在 release 上，用来测并发/升级。"""

        def __init__(self, reply):
            self.reply = reply
            self.calls = 0
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def text_chat(self, **kwargs):
            self.calls += 1
            self.started.set()
            await self.release.wait()
            if isinstance(self.reply, Exception):
                raise self.reply
            return _Resp(self.reply)

    # 33a. 同人先弱后强：候选等判官期间同人 @ → 升级必回、不并发第二个判官；确认发出后才结算放行
    async def _cand_upgrade_case():
        prov = _GateProvider(low)
        p = _make_plug(prov)
        umo = "g-cand-upgrade"
        p._recent = {umo: [(1000.0, "甲", "刚在聊游戏", {})]}
        p._last_other = {}
        ev1 = _EvX(umo=umo, sender="u1", name="甲", mid="cand-weak", text="这个游戏真好玩", wake=False)
        t1 = asyncio.create_task(p._maybe_active(ev1, umo, "这个游戏真好玩", 1000.0, None))
        for _ in range(100):
            if prov.started.is_set():
                break
            await asyncio.sleep(0.01)
        started_ok = prov.started.is_set()
        ev2 = _EvX(umo=umo, sender="u1", name="甲", mid="cand-up", text="@小助手 快来看", wake=True)
        await _drain(p.on_message(ev2))
        merged_after_upgrade = ev1.message_str
        calls_after_upgrade = prov.calls
        prov.release.set()
        await asyncio.wait_for(t1, timeout=2.0)
        return p, umo, ev1, ev2, prov, started_ok, merged_after_upgrade, calls_after_upgrade

    (
        p_up, umo_up, ev_up1, ev_up2, prov_up, started_up,
        merged_up, calls_up_after,
    ) = asyncio.run(_cand_upgrade_case())
    ok("候选升级：首判官已启动", started_up)
    eq("候选升级：同人 @ 并入候选并更新 holder 文本", merged_up, "甲：这个游戏真好玩\n甲：@小助手 快来看")
    eq("候选升级：同人 @ 不另起第二个判官", calls_up_after, 1)
    eq("候选升级：唤醒事件标并入 holder", ev_up2.get_extra(m._MERGED_INTO), "cand-weak")
    ok("候选升级：唤醒事件压掉自己的 LLM", ev_up2.call_llm is True)
    eq("候选升级：低分候选升级后仍交付", ev_up1.is_at_or_wake_command, True)
    ok("候选升级：写主动旁白而非点名旁白", ev_up1.get_extra(m._ACTIVE_HINT, False) is True and ev_up1.get_extra(m._ADDRESS_HINT, None) is None)
    eq("候选升级：holder 记最后 mid", ev_up1.get_extra(m._LAST_MID), "cand-up")
    eq("候选升级：holder 记条数 2", ev_up1.get_extra(m._MERGED_COUNT), 2)
    eq("候选升级：holder 记人数 1", ev_up1.get_extra(m._MERGED_SPEAKERS), 1)
    ok(
        "候选升级：已预占闸门（交付后未提交）",
        "待发" in p_up.gate.block_reason(umo_up, m.now_monotonic(), ignore_cooldown=True, min_interval=0),
    )
    eq("候选升级：入口候选表已移除已交付候选", len(p_up._candidates), 0)
    eq("候选升级：确认发送前不记放行", p_up._bucket_stats.get("放行", 0), 0)
    ev_up1._result = _ResFake("好嘞")
    asyncio.run(p_up.remember_bot_reply(ev_up1, _Resp("好嘞")))
    asyncio.run(_after_sent(p_up, ev_up1))
    ok("候选升级：after_message_sent 提交频率账", "不足" in p_up.gate.block_reason(umo_up, m.now_monotonic() + 0.5))
    eq("候选升级：after_message_sent 记放行一次", p_up._bucket_stats.get("放行", 0), 1)
    ok("候选升级：after_message_sent 写 _recent 我", any(r[1] == "我" and "好嘞" in r[2] for r in p_up._recent[umo_up]))

    # 33b. 跨发送者的 @ 不升级别人的候选/桶
    async def _cand_cross_sender_case():
        prov = _GateProvider(low)
        p = _make_plug(prov)
        umo = "g-cand-cross"
        p._recent = {umo: [(1000.0, "甲", "刚在聊", {})]}
        p._last_other = {}
        p.deb = Debouncer(window=0.05, max_wait=0.1, dynamic=False)
        ev1 = _EvX(umo=umo, sender="u1", name="甲", mid="cross-c1", text="这个游戏真好玩", wake=False)
        t1 = asyncio.create_task(p._maybe_active(ev1, umo, "这个游戏真好玩", 1000.0, None))
        for _ in range(100):
            if prov.started.is_set():
                break
            await asyncio.sleep(0.01)
        ev2 = _EvX(umo=umo, sender="u2", name="乙", mid="cross-c2", text="@小助手 帮我看看", wake=True)
        await _drain(p.on_message(ev2))
        prov.release.set()
        await asyncio.wait_for(t1, timeout=2.0)
        return p, umo, ev1, ev2, prov

    p_cross, umo_cross, ev_cross1, ev_cross2, prov_cross = asyncio.run(_cand_cross_sender_case())
    eq("跨发送者：u1 低分候选不被 u2 的 @ 升级（不交付）", ev_cross1.is_at_or_wake_command, False)
    eq("跨发送者：u1 事件不被标并入", ev_cross1.get_extra(m._MERGED_INTO, None), None)
    eq("跨发送者：u2 只拿自己的文本", ev_cross2.message_str, "@小助手 帮我看看")
    eq("跨发送者：u2 不并入 u1 候选", ev_cross2.get_extra(m._MERGED_INTO, None), None)
    eq("跨发送者：u2 wake 不额外调判官", prov_cross.calls, 1)
    eq("跨发送者：桶与候选都清理完", (p_cross.deb.open_buckets(), len(p_cross._candidates)), (0, 0))

    # 33c. 防抖桶失败回落：文本保留在 _recent、不重复触发、不按原文乱回
    async def _fail_fallback_case():
        prov = _FakeProvider(high)
        p = _make_plug(prov)
        umo = "g-fail-fallback"
        p._recent = {}
        p._msg_time = {}
        p._arrivals = {}
        p.deb = Debouncer(window=0.15, max_wait=0.3, dynamic=False)

        def _boom(*a, **k):
            raise RuntimeError("take boom")

        p.deb.take_bucket = _boom
        ev1 = _EvX(umo=umo, sender="u1", name="甲", mid="fail-1", text="在吗", wake=True)
        task = asyncio.create_task(_drain(p.on_message(ev1)))
        for _ in range(60):
            if p.deb.is_open(umo, "u1"):
                break
            await asyncio.sleep(0.005)
        ev2 = _EvX(umo=umo, sender="u1", name="甲", mid="fail-2", text="那个视频", wake=False)
        await _drain(p.on_message(ev2))
        await asyncio.wait_for(task, timeout=1.0)
        return p, umo, ev1, ev2, prov

    p_fbf, umo_fbf, ev_fbf1, ev_fbf2, prov_fbf = asyncio.run(_fail_fallback_case())
    ok("失败回落：holder 的 LLM 被压掉（不按原文乱回）", ev_fbf1.call_llm is True)
    eq("失败回落：不写合并文本（message_str 保原文）", ev_fbf1.message_str, "在吗")
    eq("失败回落：触发事件的碎片标并入", ev_fbf2.get_extra(m._MERGED_INTO), "fail-1")
    eq("失败回落：桶已清空", p_fbf.deb.open_buckets(), 0)
    eq("失败回落：记一次失败回落", p_fbf._bucket_stats.get("失败回落", 0), 1)
    eq("失败回落：不重复记取消", p_fbf._bucket_stats.get("取消", 0), 0)
    eq("失败回落：不触发第二个判官/候选", prov_fbf.calls, 0)
    eq("失败回落：文本保留在 _recent 上下文", [r[2] for r in p_fbf._recent.get(umo_fbf, [])], ["在吗", "那个视频"])
    ok("失败回落：after_message_sent 不误提交（无结果/无 pending）", ev_fbf1.get_extra("_CT_BOT_PENDING", None) is None)

    # 33d. memory_growth 契约：同人同文本重复去重（不重复拼接），碎片仍带 _MERGED_INTO
    async def _same_text_dedupe_case():
        p = _make_plug(_FakeProvider(high))
        umo = "g-same-dedupe"
        p._recent = {}
        p._msg_time = {}
        p._arrivals = {}
        p.deb = Debouncer(window=0.08, max_wait=0.2, dynamic=False)
        holder = _EvX(umo=umo, sender="u1", name="甲", mid="dup-h", text="在吗", wake=True)
        task = asyncio.create_task(_drain(p.on_message(holder)))
        for _ in range(60):
            if p.deb.is_open(umo, "u1"):
                break
            await asyncio.sleep(0.005)
        frag = _EvX(umo=umo, sender="u1", name="甲", mid="dup-f", text="在吗", wake=False)
        await _drain(p.on_message(frag))
        await asyncio.wait_for(task, timeout=1.0)
        return p, umo, holder, frag

    p_sd, umo_sd, ev_sd_h, ev_sd_f = asyncio.run(_same_text_dedupe_case())
    eq("memory_growth：同人重复文本合并去重只留一句", ev_sd_h.message_str, "在吗")
    eq("memory_growth：重复碎片仍标 _MERGED_INTO 供下游跳过", ev_sd_f.get_extra(m._MERGED_INTO), "dup-h")
    ok("memory_growth：holder 自身不打 _MERGED_INTO", ev_sd_h.get_extra(m._MERGED_INTO, None) is None)
    eq("memory_growth：两条到达各自记一次 _recent（交由下游按标记去重）", len(p_sd._recent.get(umo_sd, [])), 2)
    eq("memory_growth：合并窗口仍只放行一次", p_sd._bucket_stats.get("放行", 0), 1)

    print("== 34. 第一批：无精力 / 无日配额（旧 runtime 兼容 + 静态检查）==")
    # 34a. 同一会话同一天连说 13 句（daily_cap=12、旧 energy 配置开着）都不拦
    prov_many = _FakeProvider(high)
    p_many = _make_plug(prov_many)
    p_many.config["participation"]["daily_cap"] = 12
    p_many.config["energy"] = {"enable": True, "initial": 0.1, "min_to_reply": 0.9}
    umo_many = "g-many"
    p_many._recent = {umo_many: [(1000.0 - i, "甲", "刚在聊游戏", {}) for i in range(5)]}
    p_many._last_other = {}
    many_ok = 0
    for idx in range(13):
        ev_m = _EvX(umo=umo_many, sender="u1", name="甲", mid=f"many-{idx}", text="这个游戏真好玩", wake=False)
        asyncio.run(p_many._maybe_active(ev_m, umo_many, "这个游戏真好玩", 1000.0 + idx, None))
        if ev_m.is_at_or_wake_command is True:
            many_ok += 1
        p_many.gate.clear()  # 单测直接复用闸门，模拟上一条已确认发出后的下一轮
        p_many.presence.clear()
    eq("旧配置 daily_cap=12 / energy=0.1 下同会话连说 13 句均放行", many_ok, 13)
    eq("连说 13 句判官实际调用 13 次（每句都判，没有被日配额提前拦）", prov_many.calls, 13)
    ok("连说 13 句没有「今日已达上限/精力」拦截原因", all(w not in p_many._last_block_reason.get(umo_many, "") for w in ("上限", "精力", "配额", "潜水")))

    # 34b. 旧 runtime.json（energy / presence.lurk / daily / gate 旧字段）恢复不报错、不拦截
    tmp_rt_dir = _mk_tmpdir("runtime")
    rt_path = tmp_rt_dir / "runtime.json"
    now_wall = _time.time()
    legacy_runtime = {
        "version": 1,
        "saved_wall": now_wall - 5,
        "buffers": {
            "g-legacy": {
                "texts": ["老消息"],
                "opened": now_wall - 20,
                "last": now_wall - 10,
                "holder": "old-holder",
            }
        },
        "activity": {},
        "energy": {"g-legacy": {"value": 0.0, "ticked": now_wall - 5}},
        "gate": {
            "g-legacy": {
                "last_reply": now_wall - 30,
                "pending_ack": now_wall - 20,
                "ignored_streak": 9,
                "penalty": 0.95,
                "penalty_at": now_wall - 20,
            }
        },
        "presence": {
            "muted": {},
            "lurk": {"g-legacy": now_wall + 1800},
            "daily": {"g-legacy": ["2026-12-19", 12]},
        },
        "recent": {"g-legacy": [[now_wall - 20, "甲", "在聊", {}]]},
        "last_judge": {},
    }
    rt_path.write_text(_json.dumps(legacy_runtime, ensure_ascii=False), encoding="utf-8")
    p_rt = _make_plug(_FakeProvider(high))
    p_rt._state_path = rt_path
    p_rt._recent = {}
    p_rt._last_judge = {}
    p_rt._last_other = {}
    p_rt._msg_time = {}
    p_rt._arrivals = {}
    p_rt._restore_state()
    p_rt.config["energy"] = {"enable": True, "initial": 0.0, "min_to_reply": 0.9}
    p_rt.config["participation"]["daily_cap"] = 12
    ok("旧 runtime：迁移恢复防抖桶", p_rt.deb.is_open("g-legacy", ""))
    eq("旧 runtime：旧 holder 不恢复", p_rt.deb.holder("g-legacy", ""), "")
    eq("旧 runtime：recent 恢复", len(p_rt._recent.get("g-legacy", [])), 1)
    ok("旧 runtime：没有 energy 实例/属性", not hasattr(p_rt, "energy") and not hasattr(p_rt, "energy_on"))
    eq("旧 runtime：旧 lurk/daily 被忽略", p_rt.presence.state("g-legacy", m.now_monotonic(), _time.time()), NORMAL)
    ok("旧 runtime：gate last_reply 保留（冷却仍在）", "冷却" in p_rt.gate.block_reason("g-legacy", m.now_monotonic()))
    ok("旧 runtime：闸门无 ignored_streak/penalty 旧字段", not hasattr(p_rt.gate, "penalty") and not hasattr(p_rt.gate, "ignored_streak"))
    p_rt.gate = ReplyGate(min_interval=0, cooldown=0)
    p_rt.presence.clear()
    p_rt._recent["g-legacy"] = [(m.now_monotonic() - i, "甲", "刚在聊游戏", {}) for i in range(5)]
    p_rt._last_block_reason = {}
    ev_rt = _EvX(umo="g-legacy", sender="u1", name="甲", mid="rt-deliver", text="这个游戏真好玩", wake=False)
    asyncio.run(p_rt._maybe_active(ev_rt, "g-legacy", "这个游戏真好玩", 1000.0, None))
    ok("旧 runtime 含 energy=0 / daily=12 / lurk 也不拦新接话", ev_rt.is_at_or_wake_command is True)
    ok("旧 runtime 拦截原因不含上限/精力/潜水/配额", all(w not in p_rt._last_block_reason.get("g-legacy", "") for w in ("上限", "精力", "潜水", "被无视", "配额")))
    # 恢复后重新落盘：不再写 energy / lurk / daily / 惩罚字段
    payload_rt = p_rt._build_snapshot()
    ok("旧 runtime 恢复后再落盘不含 energy", "energy" not in payload_rt)
    eq("旧 runtime 恢复后再落盘 presence 只有 muted", set(payload_rt["presence"].keys()), {"muted"})
    ok("旧 runtime 恢复后再落盘 gate 只有 last_reply", all(set(v.keys()) == {"last_reply"} for v in payload_rt["gate"].values()))
    import shutil as _shutil_mod
    _shutil_mod.rmtree(tmp_rt_dir, ignore_errors=True)

    # 34c. 静态检查 main.py：无已移除机制的活跃标识符/用户可见旧文案
    import ast as _ast

    src_main = (PLUGIN_DIR / "main.py").read_text(encoding="utf-8")
    tree_main = _ast.parse(src_main)
    doc_const_ids: set[int] = set()
    for node in _ast.walk(tree_main):
        if isinstance(node, (_ast.Module, _ast.FunctionDef, _ast.AsyncFunctionDef, _ast.ClassDef)):
            body = getattr(node, "body", None) or []
            if (
                body
                and isinstance(body[0], _ast.Expr)
                and isinstance(body[0].value, _ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                doc_const_ids.add(id(body[0].value))
    forbidden_idents = {
        "Energy", "energy", "energy_on", "_daily_usage", "daily_used",
        "count_reply", "daily_count", "daily_cap", "observe_message",
        "ignored_streak", "penalty", "reset_ignored", "note_lurk",
        "clear_lurk", "lurk_left", "lurk_seconds", "consume_expired_lurk",
        "_lurk_until", "LURKING", "lurk_after", "lurk_after_ignored",
        "lurk_minutes", "pending_ack", "threshold_step", "threshold_max",
        "ignore_limit", "ack_seconds",
    }
    bad_idents: list = []
    for node in _ast.walk(tree_main):
        if isinstance(node, _ast.Name) and node.id in forbidden_idents:
            bad_idents.append((node.lineno, node.id))
        elif isinstance(node, _ast.Attribute) and node.attr in forbidden_idents:
            bad_idents.append((node.lineno, "." + node.attr))
        elif isinstance(node, _ast.keyword) and node.arg in forbidden_idents:
            bad_idents.append((node.lineno, node.arg + "="))
        elif isinstance(node, _ast.arg) and node.arg in forbidden_idents:
            bad_idents.append((node.lineno, "arg:" + node.arg))
        elif isinstance(node, _ast.ImportFrom):
            for alias in node.names:
                if alias.name in forbidden_idents:
                    bad_idents.append((node.lineno, "import " + alias.name))
    ok(f"静态：main.py 无已移除机制的活跃标识符（违规：{bad_idents[:6]}）", not bad_idents)
    active_strings = [
        n.value for n in _ast.walk(tree_main)
        if isinstance(n, _ast.Constant) and isinstance(n.value, str) and id(n) not in doc_const_ids
    ]
    bad_phrases = [
        phrase for phrase in ("今日已说", "今日主动", "已达上限", "被无视", "精力不足", "被无视惩罚", "潜水中")
        if any(phrase in s for s in active_strings)
    ]
    ok(f"静态：main.py 不再有旧机制的用户可见文案（命中：{bad_phrases}）", not bad_phrases)
    ok(
        "静态：main.py 仍有桶结算/判官在途等新可观测文案",
        any("桶结算" in s for s in active_strings) and any("判官在途" in s for s in active_strings),
    )

    print("== 35. 第一批：记账时序（after_message_sent / 失败占位 / 回滚）==")
    # 35a. 主动接话完整时序：预占 → 生成只缓存 → 确认发出提交 + 记 _recent/thread + 候选结算放行
    p_acct = _make_plug(_FakeProvider(high_must))
    umo_acct = "g-acct"
    p_acct._recent = {umo_acct: [(1000.0 - i, "甲", "刚在聊游戏", {}) for i in range(5)]}
    p_acct._last_other = {}
    p_acct.thread = ThreadTracker()
    p_acct.deb = Debouncer(window=1.0, max_wait=2.0, dynamic=False)
    ev_acct = _EvX(umo=umo_acct, sender="u1", name="甲", mid="acct-1", text="我刚才说的那个", wake=False)
    asyncio.run(p_acct._maybe_active(ev_acct, umo_acct, "我刚才说的那个", 1000.0, None))
    ok("记账：主动交付置位并打主动旁白", ev_acct.is_at_or_wake_command is True and ev_acct.get_extra(m._ACTIVE_HINT, False) is True)
    ok("记账：交付后闸门已预占未提交", "待发" in p_acct.gate.block_reason(umo_acct, m.now_monotonic(), ignore_cooldown=True, min_interval=0))
    eq("记账：交付瞬间桶结算「放行」尚未记", p_acct._bucket_stats.get("放行", 0), 0)
    eq("记账：交付瞬间候选已从入口表移除（防再并入）", len(p_acct._candidates), 0)
    ok("记账：交付瞬间未写 _recent 我 / 未开话题", (not any(r[1] == "我" for r in p_acct._recent[umo_acct])) and not p_acct.thread.has_state(umo_acct))
    asyncio.run(p_acct.remember_bot_reply(ev_acct, _Resp("接住了")))
    ok(
        "记账：on_llm_response 后仍只缓存（预占仍在、不写 _recent/thread）",
        "待发" in p_acct.gate.block_reason(umo_acct, m.now_monotonic(), ignore_cooldown=True, min_interval=0)
        and not any(r[1] == "我" for r in p_acct._recent[umo_acct])
        and not p_acct.thread.has_state(umo_acct),
    )
    ev_acct._result = _ResFake("接住了")
    asyncio.run(_after_sent(p_acct, ev_acct))
    ok("记账：after_message_sent 提交闸门（按实际时刻起算）", "不足" in p_acct.gate.block_reason(umo_acct, m.now_monotonic() + 0.5))
    ok("记账：after_message_sent 写 _recent 我", any(r[1] == "我" and "接住了" in r[2] for r in p_acct._recent[umo_acct]))
    ok("记账：after_message_sent 开话题状态", p_acct.thread.has_state(umo_acct))
    eq(
        "记账：thread.note_bot 归因主动接话",
        p_acct.thread.snapshot(_Clock()).get(umo_acct, {}).get("last_reason"),
        "主动接话",
    )
    eq("记账：after_message_sent 桶结算放行一次", p_acct._bucket_stats.get("放行", 0), 1)
    ok("记账：after_message_sent 清最近拦截原因", p_acct._last_block_reason.get(umo_acct) is None)

    # 35a'. @ 唤醒回复不走 gate（冷却中也照常交付），但确认发出后按 wake 提交 last_reply
    p_wg = _make_plug(_FakeProvider(high))
    umo_wg = "g-wake-nogate"
    p_wg.deb = Debouncer(window=0.04, max_wait=0.08, dynamic=False)
    p_wg._msg_time = {}
    p_wg._arrivals = {}
    p_wg._recent = {}
    p_wg.gate = ReplyGate(min_interval=40, cooldown=240)
    p_wg.gate.note_reply(umo_wg, m.now_monotonic() - 100.0)  # 仍在 240s 冷却里
    ev_wg = _EvX(umo=umo_wg, sender="u1", name="甲", mid="wake-nogate-1", text="@小助手 在吗", wake=True)
    asyncio.run(_drain(p_wg.on_message(ev_wg)))
    eq("唤醒 @ 不走 gate：冷却中仍交付", ev_wg.message_str, "@小助手 在吗")
    ok("唤醒 @ 由防抖 holder 放行", ev_wg.get_extra(m._HOLDER) is True)
    contains("唤醒 @ 不预占也不提交：闸门仍显示冷却", p_wg.gate.block_reason(umo_wg, m.now_monotonic()), "冷却")
    ev_wg._result = _ResFake("在的")
    asyncio.run(p_wg.remember_bot_reply(ev_wg, _Resp("在的")))
    asyncio.run(_after_sent(p_wg, ev_wg))
    ok(
        "唤醒 @ 确认发出后按 wake 提交（last_reply 推进到当前 → 最小间隔不足）",
        "不足" in p_wg.gate.block_reason(umo_wg, m.now_monotonic()),
    )
    ok("唤醒 @ 确认发出后写入 _recent 我", any(r[1] == "我" and "在的" in r[2] for r in p_wg._recent.get(umo_wg, [])))
    ok("唤醒 @ after_message_sent 开话题状态", p_wg.thread.has_state(umo_wg))
    eq(
        "唤醒 @ thread.note_bot 归因唤醒回复",
        p_wg.thread.snapshot(_Clock()).get(umo_wg, {}).get("last_reason"),
        "唤醒回复",
    )

    # 35b. 失败占位（两种）不提交
    for idx_ph, placeholder in enumerate((m._LLM_FAIL_SILENT, m._LLM_FAIL_REPLY)):
        p_ph = _make_plug(_FakeProvider(high))
        umo_ph = f"g-fail-placeholder-{idx_ph}"
        p_ph._recent = {umo_ph: [(1000.0, "甲", "刚在聊", {})]}
        p_ph.thread = ThreadTracker()
        ev_ph = _EvX(umo=umo_ph, sender="u1", name="甲", mid=f"ph-{idx_ph}", text="这个游戏真好玩", wake=False)
        asyncio.run(p_ph._maybe_active(ev_ph, umo_ph, "这个游戏真好玩", 1000.0, None))
        ok(f"失败占位[{idx_ph}]：交付后已预占", "待发" in p_ph.gate.block_reason(umo_ph, m.now_monotonic(), ignore_cooldown=True, min_interval=0))
        ev_ph._result = _ResFake(placeholder)
        asyncio.run(p_ph.remember_bot_reply(ev_ph, _Resp(placeholder)))
        asyncio.run(_after_sent(p_ph, ev_ph))
        ok(
            f"失败占位[{idx_ph}]：after_message_sent 不提交并立即释放预占（无我/thread）",
            p_ph.gate.block_reason(umo_ph, m.now_monotonic(), ignore_cooldown=True, min_interval=0) == ""
            and p_ph.gate.cooldown_left(umo_ph, m.now_monotonic()) == 0.0
            and not any(r[1] == "我" for r in p_ph._recent[umo_ph])
            and not p_ph.thread.has_state(umo_ph),
        )

    # 35c. 主动接话失败被清空（silence_active_fail）→ release 预占、记失败回落、不提交
    p_sil = _make_plug(_FakeProvider(high))
    umo_sil = "g-silence"
    p_sil._recent = {umo_sil: [(1000.0, "甲", "刚在聊", {})]}
    p_sil.thread = ThreadTracker()
    ev_sil = _EvX(umo=umo_sil, sender="u1", name="甲", mid="sil-1", text="这个游戏真好玩", wake=False)
    asyncio.run(p_sil._maybe_active(ev_sil, umo_sil, "这个游戏真好玩", 1000.0, None))
    ev_sil._result = _ResFake(m._LLM_FAIL_SILENT)
    asyncio.run(p_sil.remember_bot_reply(ev_sil, _Resp(m._LLM_FAIL_SILENT)))
    asyncio.run(p_sil.silence_active_fail(ev_sil))
    eq("silence_active_fail：清空失败占位 chain", ev_sil._result.chain, [])
    ok(
        "silence_active_fail：释放预占且不写 last_reply",
        p_sil.gate.block_reason(umo_sil, m.now_monotonic(), ignore_cooldown=True, min_interval=0) == ""
        and p_sil.gate.cooldown_left(umo_sil, m.now_monotonic()) == 0.0,
    )
    ok("silence_active_fail：不写 _recent 我 / 不开话题", (not any(r[1] == "我" for r in p_sil._recent[umo_sil])) and not p_sil.thread.has_state(umo_sil))
    eq("silence_active_fail：记失败回落一次", p_sil._bucket_stats.get("失败回落", 0), 1)
    eq("silence_active_fail：不记放行", p_sil._bucket_stats.get("放行", 0), 0)
    ev_sil._result = _ResFake(m._LLM_FAIL_SILENT)
    asyncio.run(_after_sent(p_sil, ev_sil))
    ok("silence 后再跑 after_message_sent 仍不提交", p_sil.gate.block_reason(umo_sil, m.now_monotonic(), ignore_cooldown=True, min_interval=0) == "")

    # 35d. 闭嘴在途拦截（drop_inflight_when_muted）→ 清 chain、release、记失败回落、不提交
    p_drop = _make_plug(_FakeProvider(high_must))
    umo_drop = "g-drop-inflight"
    p_drop._recent = {umo_drop: [(1000.0, "甲", "刚在聊", {})]}
    p_drop.thread = ThreadTracker()
    p_drop._msg_time = {}
    ev_drop = _EvX(umo=umo_drop, sender="u1", name="甲", mid="drop-mid-1", text="我刚才说的那个", wake=False)
    asyncio.run(p_drop._maybe_active(ev_drop, umo_drop, "我刚才说的那个", 1000.0, None))
    ok("drop 用例：主动交付已预占", "待发" in p_drop.gate.block_reason(umo_drop, m.now_monotonic(), ignore_cooldown=True, min_interval=0))
    ev_drop._result = _ResFake("在呢，说。")
    t_drop = m.now_monotonic()
    p_drop._msg_time["drop-mid-1"] = t_drop - 50.0
    p_drop.presence.note_mute(umo_drop, t_drop - 5.0)
    asyncio.run(p_drop.drop_inflight_when_muted(ev_drop))
    eq("drop_inflight：清空在途回复 chain", ev_drop._result.chain, [])
    ok(
        "drop_inflight：释放预占且不写 last_reply",
        p_drop.gate.block_reason(umo_drop, m.now_monotonic(), ignore_cooldown=True, min_interval=0) == ""
        and p_drop.gate.cooldown_left(umo_drop, m.now_monotonic()) == 0.0,
    )
    ok("drop_inflight：不写 _recent 我 / 不开话题", (not any(r[1] == "我" for r in p_drop._recent[umo_drop])) and not p_drop.thread.has_state(umo_drop))
    eq("drop_inflight：记失败回落一次", p_drop._bucket_stats.get("失败回落", 0), 1)
    eq("drop_inflight：不记放行", p_drop._bucket_stats.get("放行", 0), 0)

    # 35e. 并发预占：同会话第二个候选被拦（不丢第一个预占）；失败释放后下一条可通过
    p_conc = _make_plug(_FakeProvider(high))
    umo_conc = "g-concurrent"
    p_conc._recent = {umo_conc: [(1000.0 - i, "甲", "刚在聊游戏", {}) for i in range(5)]}
    p_conc._last_other = {}
    ev_ca = _EvX(umo=umo_conc, sender="u1", name="甲", mid="conc-a", text="这个游戏真好玩", wake=False)
    asyncio.run(p_conc._maybe_active(ev_ca, umo_conc, "这个游戏真好玩", 1000.0, None))
    ok("并发：A 已预占", ev_ca.is_at_or_wake_command is True and "待发" in p_conc.gate.block_reason(umo_conc, m.now_monotonic(), ignore_cooldown=True, min_interval=0))
    ev_cb = _EvX(umo=umo_conc, sender="u2", name="乙", mid="conc-b", text="这个游戏真好玩", wake=False)
    asyncio.run(p_conc._maybe_active(ev_cb, umo_conc, "这个游戏真好玩", 1001.0, None))
    eq("并发：B 被已有预占拦下不交付", ev_cb.is_at_or_wake_command, False)
    contains("并发：B 的 block_reason 记明已有待发", p_conc._last_block_reason.get(umo_conc, ""), "待发")
    ok("并发：B 的失败没有释放 A 的预占", "待发" in p_conc.gate.block_reason(umo_conc, m.now_monotonic(), ignore_cooldown=True, min_interval=0))
    eq("并发：B 候选已结算移除", len(p_conc._candidates), 0)
    # A 失败（LLM 失败占位）→ release；之后 C 仍可通过（last_reply 从未写入）
    ev_ca._result = _ResFake(m._LLM_FAIL_SILENT)
    asyncio.run(p_conc.silence_active_fail(ev_ca))
    ok("并发：A 失败清空后释放预占", p_conc.gate.block_reason(umo_conc, m.now_monotonic(), ignore_cooldown=True, min_interval=0) == "")
    ev_cc = _EvX(umo=umo_conc, sender="u3", name="丙", mid="conc-c", text="这个游戏真好玩", wake=False)
    asyncio.run(p_conc._maybe_active(ev_cc, umo_conc, "这个游戏真好玩", 1002.0, None))
    ok("并发：失败 release 后 C 可通过并预占", ev_cc.is_at_or_wake_command is True and "待发" in p_conc.gate.block_reason(umo_conc, m.now_monotonic(), ignore_cooldown=True, min_interval=0))
    # 旧 token（A 的）再跑 after_message_sent 不得提交/破坏 C 的预占
    ev_ca._result = _ResFake("旧的迟到回复")
    asyncio.run(p_conc.remember_bot_reply(ev_ca, _Resp("旧的迟到回复")))
    asyncio.run(_after_sent(p_conc, ev_ca))
    ok("并发：A 的旧 token 迟到提交不破坏 C 的预占", "待发" in p_conc.gate.block_reason(umo_conc, m.now_monotonic(), ignore_cooldown=True, min_interval=0))
    eq("并发：C 未提交前 last_reply 仍未写", p_conc.gate.cooldown_left(umo_conc, m.now_monotonic()), 0.0)
    ev_cc._result = _ResFake("C 的回复")
    asyncio.run(p_conc.remember_bot_reply(ev_cc, _Resp("C 的回复")))
    asyncio.run(_after_sent(p_conc, ev_cc))
    ok("并发：C 正常提交后起算冷却", "不足" in p_conc.gate.block_reason(umo_conc, m.now_monotonic() + 0.5))

    print("== 36. 第一批：判官 in-flight 防重复 ==")
    # 36a. 同 UMO 首判官未返回（慢判官）→ 第二个候选被拦、不并发调判官
    async def _inflight_same_umo_case():
        prov = _GateProvider(high)
        p = _make_plug(prov)
        umo = "g-inflight-same"
        p._recent = {umo: [(1000.0, "甲", "刚在聊", {})]}
        p._last_other = {}
        ev1 = _EvX(umo=umo, sender="u1", name="甲", mid="inflight-1", text="这个游戏真好玩", wake=False)
        t1 = asyncio.create_task(p._maybe_active(ev1, umo, "这个游戏真好玩", 1000.0, None))
        for _ in range(100):
            if prov.started.is_set():
                break
            await asyncio.sleep(0.01)
        inflight_during = dict(p._judge_inflight)
        ev2 = _EvX(umo=umo, sender="u2", name="乙", mid="inflight-2", text="这个游戏真好玩", wake=False)
        blocked_quickly = False
        try:
            await asyncio.wait_for(
                p._maybe_active(ev2, umo, "这个游戏真好玩", 1000.5, None), timeout=0.5
            )
            blocked_quickly = True
        except asyncio.TimeoutError:
            blocked_quickly = False
        calls_after_second = prov.calls
        block2 = p._last_block_reason.get(umo, "")
        prov.release.set()
        await asyncio.wait_for(t1, timeout=2.0)
        return p, umo, ev1, ev2, prov, inflight_during, blocked_quickly, calls_after_second, block2

    (
        p_if, umo_if, ev_if1, ev_if2, prov_if, inflight_during_if,
        quick_if, calls_if_after, block_if2,
    ) = asyncio.run(_inflight_same_umo_case())
    ok("in-flight：首判官未返回时同 UMO 记在途", umo_if in inflight_during_if)
    ok("in-flight：第二个候选立即被拦（不等待慢判官）", quick_if is True)
    eq("in-flight：第二个候选不并发调用判官", calls_if_after, 1)
    contains("in-flight：block_reason 记明判官在途", block_if2, "判官在途")
    eq("in-flight：第二个候选不交付", ev_if2.is_at_or_wake_command, False)
    eq("in-flight：判官返回后 finally 释放在途状态", p_if._judge_inflight, {})
    eq("in-flight：第一个候选正常交付", ev_if1.is_at_or_wake_command, True)
    eq("in-flight：候选表清理完", len(p_if._candidates), 0)

    # 36b. 跨 UMO 并发不受影响
    async def _inflight_cross_umo_case():
        prov = _GateProvider(high)
        p = _make_plug(prov)
        p._recent = {"g-a": [(1000.0, "甲", "刚在聊", {})], "g-b": [(1000.0, "乙", "刚在聊", {})]}
        p._last_other = {}
        ev1 = _EvX(umo="g-a", sender="u1", name="甲", mid="cross-a", text="这个游戏怎么玩", wake=False)
        ev2 = _EvX(umo="g-b", sender="u2", name="乙", mid="cross-b", text="这个游戏怎么玩", wake=False)
        t1 = asyncio.create_task(p._maybe_active(ev1, "g-a", ev1.message_str, 1000.0, None))
        for _ in range(100):
            if prov.calls >= 1:
                break
            await asyncio.sleep(0.01)
        t2 = asyncio.create_task(p._maybe_active(ev2, "g-b", ev2.message_str, 1000.0, None))
        for _ in range(100):
            if prov.calls >= 2:
                break
            await asyncio.sleep(0.01)
        both = ("g-a" in p._judge_inflight) and ("g-b" in p._judge_inflight)
        prov.release.set()
        await asyncio.wait_for(asyncio.gather(t1, t2), timeout=2.0)
        return p, ev1, ev2, prov, both

    p_ic, ev_ic1, ev_ic2, prov_ic, both_ic = asyncio.run(_inflight_cross_umo_case())
    ok("in-flight：跨 UMO 可同时各有一个判官在途", both_ic is True)
    eq("in-flight：跨 UMO 共调用 2 次判官", prov_ic.calls, 2)
    ok("in-flight：跨 UMO 两条都正常交付", ev_ic1.is_at_or_wake_command is True and ev_ic2.is_at_or_wake_command is True)
    eq("in-flight：跨 UMO 结束后在途表清空", p_ic._judge_inflight, {})

    # 36c. 超时/异常后释放 in-flight，不卡死后续判官
    for kind in ("timeout", "exception"):
        prov_bad = _FakeProvider("timeout" if kind == "timeout" else RuntimeError("boom"))
        p_bad = _make_plug(prov_bad)
        umo_bad = f"g-inflight-{kind}"
        p_bad._recent = {umo_bad: [(1000.0, "甲", "刚在聊", {})]}
        p_bad._last_other = {}
        ev_b1 = _EvX(umo=umo_bad, sender="u1", name="甲", mid=f"bad-{kind}-1", text="这个游戏真好玩", wake=False)
        asyncio.run(p_bad._maybe_active(ev_b1, umo_bad, "这个游戏真好玩", 1000.0, None))
        eq(f"in-flight[{kind}]：失败后立即释放", p_bad._judge_inflight, {})
        p_bad._candidates.clear()
        ev_b2 = _EvX(umo=umo_bad, sender="u2", name="乙", mid=f"bad-{kind}-2", text="这个游戏真好玩", wake=False)
        asyncio.run(p_bad._maybe_active(ev_b2, umo_bad, "这个游戏真好玩", 1000.1, None))
        eq(f"in-flight[{kind}]：后续候选可再次调用判官（不永久卡死）", prov_bad.calls, 2)
        eq(f"in-flight[{kind}]：第二条结束后表为空", p_bad._judge_inflight, {})

    # 36d. 试判（record=False）只读：不被 in-flight 阻止也不改 in-flight
    p_dry_if = _make_plug(_FakeProvider(high))
    p_dry_if._judge_inflight["g-dry-if"] = m.now_monotonic()
    reason_if = p_dry_if._text_block_reason("g-dry-if", "这个游戏真好玩", 1000.0, None, check_throttle=True)
    contains("in-flight：文本粗筛给出判官在途原因", reason_if, "判官在途")
    res_dry_if = asyncio.run(
        p_dry_if._judge(
            _EvX(mid="dry-if"), "g-dry-if", 1000.0,
            sample_text="这个游戏真好玩", record=False,
        )
    )
    ok("in-flight：试判 record=False 仍可调判官", res_dry_if[0] is not None)
    ok("in-flight：试判不改在途表", p_dry_if._judge_inflight.get("g-dry-if") is not None)

    print("== 37. 第一批：_schedule_save 非阻塞 / 合并写 / terminate 落盘 ==")
    import threading as _threading
    tmp_save_dir = _mk_tmpdir("save")
    # 37a. _schedule_save 不在事件循环里做同步原子写；写盘在线程中；失败只告警
    p_save = _new_plug({"enabled": True})
    p_save._state_path = tmp_save_dir / "runtime-async.json"
    p_save._recent = {"g-save": [(m.now_monotonic(), "甲", "异步保存测试", {})]}
    calls_save: list[str] = []
    saved_payloads: list[dict] = []
    real_atomic = m.atomic_write_json

    def _slow_atomic(path, payload):
        calls_save.append("start")
        index = len(saved_payloads)
        saved_payloads.append(payload)
        if index == 0:
            _threading.Event().wait(0.12)  # 第一次写慢 120ms
        real_atomic(path, payload)
        calls_save.append("end")

    async def _save_nonblocking_case():
        m.atomic_write_json = _slow_atomic
        try:
            t0 = m.now_monotonic()
            p_save._schedule_save()
            schedule_cost = m.now_monotonic() - t0
            task = p_save._save_task
            # 事件循环在写盘期间仍可调度其它协程
            await asyncio.sleep(0.01)
            loop_responsive = (m.now_monotonic() - t0) < 0.08
            if task is not None:
                await asyncio.wait_for(task, timeout=2.0)
            return schedule_cost, loop_responsive, task
        finally:
            m.atomic_write_json = real_atomic

    sched_cost, sched_loop_ok, sched_task = asyncio.run(_save_nonblocking_case())
    ok(f"_schedule_save 立即返回（耗时 {sched_cost * 1000:.1f}ms < 60ms）", sched_cost < 0.06)
    ok("_schedule_save 写盘期间事件循环仍可调度协程", sched_loop_ok is True)
    ok("_schedule_save 分配给后台 _save_task", sched_task is not None)
    ok("线程写盘实际完成文件存在", p_save._state_path.exists())
    eq("后台写只写了一次", calls_save.count("start"), 1)
    ok("后台写完成后 _save_task 清空", p_save._save_task is None)
    ok("后台写完成后 _save_dirty 为假", p_save._save_dirty is False)
    saved_data = _json.loads(p_save._state_path.read_text(encoding="utf-8"))
    ok("后台落盘快照含最近消息且无 energy", "g-save" in saved_data.get("recent", {}) and "energy" not in saved_data)

    # 37b. 合并写：第一次写盘在途时的多次 _schedule_save 不重复起任务，只再补写一次最新状态
    p_merge_save = _new_plug({"enabled": True})
    p_merge_save._state_path = tmp_save_dir / "runtime-merge.json"
    p_merge_save._recent = {"g-m": [(m.now_monotonic(), "甲", "第一版", {})]}
    start_ev = _threading.Event()
    release_ev = _threading.Event()
    merge_calls: list[dict] = []

    def _gated_atomic(path, payload):
        idx = len(merge_calls)
        merge_calls.append(payload)
        if idx == 0:
            start_ev.set()
            release_ev.wait(timeout=3.0)
        real_atomic(path, payload)

    async def _save_merge_case():
        m.atomic_write_json = _gated_atomic
        try:
            p_merge_save._schedule_save()
            first_task = p_merge_save._save_task
            for _ in range(200):
                if start_ev.is_set():
                    break
                await asyncio.sleep(0.005)
            started = start_ev.is_set()
            p_merge_save._recent["g-m"].append((m.now_monotonic(), "甲", "第二版", {}))
            same_task_kept = True
            for _ in range(5):
                p_merge_save._schedule_save()
                if p_merge_save._save_task is not first_task:
                    same_task_kept = False
                await asyncio.sleep(0.002)
            release_ev.set()
            if first_task is not None:
                await asyncio.wait_for(first_task, timeout=2.0)
            return started, same_task_kept
        finally:
            m.atomic_write_json = real_atomic

    merge_started, merge_same_task = asyncio.run(_save_merge_case())
    ok("合并写：第一次写盘已在途", merge_started is True)
    ok("合并写：在途期间再次调度复用同一 _save_task", merge_same_task is True)
    eq("合并写：多次调度只写两次（首写 + 合并后的最新一次）", len(merge_calls), 2)
    final_merge = _json.loads(p_merge_save._state_path.read_text(encoding="utf-8"))
    texts_final = [row[2] for row in final_merge.get("recent", {}).get("g-m", [])]
    ok("合并写：最终文件含最后一次最新状态", "第二版" in texts_final)
    ok("合并写：结束后 _save_task 清空", p_merge_save._save_task is None)

    # 37c. 写盘失败只告警不抛；同步上下文退化为同步写
    p_fail_save = _new_plug({"enabled": True})
    p_fail_save._state_path = tmp_save_dir / "runtime-fail.json"

    def _raise_atomic(path, payload):
        raise OSError("disk full")

    async def _save_fail_case():
        m.atomic_write_json = _raise_atomic
        try:
            p_fail_save._schedule_save()
            if p_fail_save._save_task is not None:
                await asyncio.wait_for(p_fail_save._save_task, timeout=2.0)
            return True
        except Exception:
            return False
        finally:
            m.atomic_write_json = real_atomic

    ok("写盘失败不抛出（异步路径）", asyncio.run(_save_fail_case()) is True)
    p_sync_save = _new_plug({"enabled": True})
    p_sync_save._state_path = tmp_save_dir / "runtime-sync.json"
    p_sync_save._recent = {"g-sync": [(m.now_monotonic(), "甲", "同步兜底", {})]}
    p_sync_save._schedule_save()  # 同步上下文（无 running loop）→ 同步写兜底
    ok("同步上下文 _schedule_save 直接落盘", p_sync_save._state_path.exists())
    ok("同步兜底快照含数据", "g-sync" in _json.loads(p_sync_save._state_path.read_text(encoding="utf-8")).get("recent", {}))

    # 37d. terminate：等待在途写完成 + 同步写最终快照；停止后旧实例不再写，不覆盖新实例
    p_term = _new_plug({"enabled": True})
    p_term._state_path = tmp_save_dir / "runtime-terminate.json"
    p_term._recent = {"g-t": [(m.now_monotonic(), "甲", "旧版本", {})]}
    term_started = _threading.Event()
    term_release = _threading.Event()
    term_writes: list[list[str]] = []

    def _term_atomic(path, payload):
        rows = [row[2] for row in payload.get("recent", {}).get("g-t", [])]
        term_writes.append(rows)
        if len(term_writes) == 1:
            term_started.set()
            term_release.wait(timeout=3.0)
        real_atomic(path, payload)

    async def _terminate_case():
        m.atomic_write_json = _term_atomic
        try:
            p_term._schedule_save()
            for _ in range(200):
                if term_started.is_set():
                    break
                await asyncio.sleep(0.005)
            # 在途写还没完成时状态更新，然后立即 terminate
            p_term._recent["g-t"].append((m.now_monotonic(), "甲", "最终版本", {}))
            term_task = asyncio.create_task(p_term.terminate())
            await asyncio.sleep(0.03)
            still_waiting = not term_task.done()
            term_release.set()
            await asyncio.wait_for(term_task, timeout=3.0)
            return still_waiting
        finally:
            m.atomic_write_json = real_atomic

    term_waited = asyncio.run(_terminate_case())
    ok("terminate 会等待在途保存任务完成", term_waited is True)
    ok("terminate 后状态文件存在", p_term._state_path.exists())
    final_term = _json.loads(p_term._state_path.read_text(encoding="utf-8"))
    final_rows = [row[2] for row in final_term.get("recent", {}).get("g-t", [])]
    ok("terminate 最终落盘含最新状态（不是旧版本）", "最终版本" in final_rows)
    ok("terminate 结束后 _stopping 为真、_save_task 清空", p_term._stopping is True and p_term._save_task is None)
    # 停止后旧实例的 _schedule_save 不再写，不会覆盖新实例
    p_new_inst = _new_plug({"enabled": True})
    p_new_inst._state_path = p_term._state_path
    p_new_inst._recent = {"g-t": [(m.now_monotonic(), "乙", "新实例快照", {})]}
    writes_before = len(term_writes)
    p_term._recent = {"g-t": [(m.now_monotonic(), "甲", "旧实例停止后的脏写", {})]}
    p_term.config["enabled"] = True
    p_term._schedule_save()
    eq("terminate 后旧实例 _schedule_save 不写盘", len(term_writes), writes_before)
    p_new_inst._schedule_save()
    p_new_inst._write_snapshot_now()
    final_new = _json.loads(p_term._state_path.read_text(encoding="utf-8"))
    new_rows = [row[2] for row in final_new.get("recent", {}).get("g-t", [])]
    ok("新实例快照生效、不被旧实例覆盖", "新实例快照" in new_rows and "旧实例停止后的脏写" not in new_rows)
    _shutil_mod.rmtree(tmp_save_dir, ignore_errors=True)


    print()
    print("== 38. 第二轮复核：H1 升级兜底 / M1 命令隔离 / M2 停机在途 / L1 附件 / L2 静默穿透 ==")

    class _EvAtt(_EvX):
        """带附件的假事件（图片/视频/卡片）；其余行为同 _EvX。"""

        def __init__(self, *args, comps=(), **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self._comps = list(comps)

        @property
        def message_obj(self):
            obj = type("_O", (), {})()
            obj.message_id = self._mid
            obj.message = list(self._comps)
            obj.message_str = self.message_str
            obj.self_id = "1000001551"
            return obj

        def get_messages(self):
            return list(self._comps)

    def _raw_scores(**kw):
        base = {
            "relevance": 9,
            "willingness": 9,
            "social": 9,
            "timing": 9,
            "continuity": 9,
            "_must": False,
            "_question": False,
            "_grounded": True,
            "_adds": True,
        }
        base.update(kw)
        return base

    def _judge_setup(p, outcome: str):
        """把 p._judge 换成可控的阻塞判官：started 置位后停在 release 上。"""

        started = asyncio.Event()
        release = asyncio.Event()
        state = {"calls": 0}

        async def _judge(event, umo, now):
            state["calls"] += 1
            started.set()
            await release.wait()
            if outcome == "timeout":
                return None, "判断超时"
            if outcome == "exception":
                raise RuntimeError("judge boom")
            if outcome == "low":
                return (
                    _raw_scores(
                        relevance=1,
                        willingness=1,
                        social=1,
                        timing=1,
                        continuity=5,
                        _adds=False,
                    ),
                    "低分",
                )
            return _raw_scores(), "可以接"

        p._judge = _judge
        return started, release, state

    async def _wait_ev(ev, timeout: float = 2.0) -> bool:
        end = m.now_monotonic() + timeout
        while m.now_monotonic() < end:
            if ev.is_set():
                return True
            await asyncio.sleep(0.005)
        return bool(ev.is_set())

    async def _wait_pred(pred, timeout: float = 2.0) -> bool:
        end = m.now_monotonic() + timeout
        while m.now_monotonic() < end:
            if pred():
                return True
            await asyncio.sleep(0.005)
        return bool(pred())

    def _fresh_candidate_plug(umo: str):
        p = _make_plug(_FakeProvider(high))
        p._recent = {
            umo: [
                (m.now_monotonic() - i, "甲", "刚在聊游戏", {})
                for i in range(5)
            ]
        }
        p._last_other = {}
        p._last_judge = {}
        return p

    # ── 38a. H1：升级必回在判官超时/异常/取消、他人预占下的兜底 ─────────────
    # 判官 timeout（返回 None）+ 同人 @ 升级：即使 min_interval=40 且 5s 前刚说过，
    # 仍强制交付；message_str 是合并后的含 @ 文本；确认发出后只结算「放行」。
    async def _h1_judge_fail_case(kind: str):
        umo = f"g-h1-{kind}"
        p = _fresh_candidate_plug(umo)
        p.gate = ReplyGate(min_interval=40, cooldown=240)
        p.gate.note_reply(umo, m.now_monotonic() - 5.0)  # 非升级本会被 min_interval 拦
        started, release, st = _judge_setup(p, kind)
        first = _EvX(
            umo=umo, sender="u1", name="甲", mid=f"h1-{kind}-1",
            text="这个游戏真好玩", wake=False,
        )
        task = asyncio.create_task(_drain(p.on_message(first)))
        started_ok = await _wait_ev(started)
        inflight_before = p._judge_inflight.get(umo) is not None
        cand_before = p._candidates.get((umo, "u1"))
        up = _EvX(
            umo=umo, sender="u1", name="甲", mid=f"h1-{kind}-2",
            text="@小助手 帮我看看", wake=True,
        )
        await _drain(p.on_message(up))
        cand_after_up = p._candidates.get((umo, "u1"))
        upgraded = (
            cand_before is not None
            and cand_after_up is cand_before
            and cand_before.upgraded is True
            and up.get_extra(m._MERGED_INTO) == f"h1-{kind}-1"
            and up.call_llm is True
        )
        release.set()
        await asyncio.wait_for(task, timeout=2.0)
        result = {
            "started": started_ok,
            "inflight_before": inflight_before,
            "upgraded": upgraded,
            "delivered": first.is_at_or_wake_command is True,
            "message": first.message_str,
            "kind": first.get_extra(m._CT_REPLY_KIND, None),
            "token": first.get_extra(m._CT_RESERVE_TOKEN, None),
            "reserved": p.gate.block_reason(
                umo, m.now_monotonic(), ignore_cooldown=True, min_interval=0
            ),
            "inflight_after": p._judge_inflight.get(umo),
            "candidates_after": dict(p._candidates),
            "stats_before_send": dict(p._bucket_stats),
            "calls": st["calls"],
        }
        first._result = _ResFake("升级必回")
        await p.remember_bot_reply(first, _Resp("升级必回"))
        await _after_sent(p, first)
        result["stats_after_send"] = dict(p._bucket_stats)
        result["gate_after_send"] = p.gate.block_reason(umo, m.now_monotonic() + 0.1)
        return result

    h1_to = asyncio.run(_h1_judge_fail_case("timeout"))
    ok("H1 超时：判官已启动且在途", h1_to["started"] and h1_to["inflight_before"])
    ok("H1 超时：同人 @ 并入同一候选并升级", h1_to["upgraded"])
    eq("H1 超时：判官 None + 已升级仍强制交付", h1_to["delivered"], True)
    eq(
        "H1 超时：message_str 含合并后的 @ 文本",
        h1_to["message"],
        "甲：这个游戏真好玩\n甲：@小助手 帮我看看",
    )
    eq("H1 超时：归因 active", h1_to["kind"], "active")
    eq("H1 超时：按候选 token c1 预占", h1_to["token"], "c1")
    eq("H1 超时：gate 已预占待发送确认", h1_to["reserved"], "已有待发回复（等待发送确认）")
    ok("H1 超时：in-flight 已释放、候选表已清", h1_to["inflight_after"] is None and h1_to["candidates_after"] == {})
    eq("H1 超时：判官只调用一次", h1_to["calls"], 1)
    eq("H1 超时：确认发送前不结算放行", h1_to["stats_before_send"].get("放行", 0), 0)
    eq("H1 超时：确认发送后结算放行一次", h1_to["stats_after_send"].get("放行", 0), 1)
    eq("H1 超时：不记判官不接", h1_to["stats_after_send"].get("判官不接", 0), 0)
    eq("H1 超时：不记失败回落", h1_to["stats_after_send"].get("失败回落", 0), 0)
    contains("H1 超时：确认发送后提交起算最小间隔", h1_to["gate_after_send"], "不足")

    h1_ex = asyncio.run(_h1_judge_fail_case("exception"))
    ok("H1 异常：判官异常后同人升级仍交付", h1_ex["delivered"] is True)
    eq(
        "H1 异常：message_str 含合并后的 @ 文本",
        h1_ex["message"],
        "甲：这个游戏真好玩\n甲：@小助手 帮我看看",
    )
    eq("H1 异常：按候选 token c1 预占", h1_ex["token"], "c1")
    ok("H1 异常：in-flight 释放、候选表清空", h1_ex["inflight_after"] is None and h1_ex["candidates_after"] == {})
    eq("H1 异常：确认发送后只记放行一次", h1_ex["stats_after_send"].get("放行", 0), 1)
    eq("H1 异常：不记判官不接", h1_ex["stats_after_send"].get("判官不接", 0), 0)

    # H1 取消：判官在途被 CancelledError → 升级了也不交付，结算取消一次，无预占
    async def _h1_cancel_case():
        umo = "g-h1-cancel"
        p = _fresh_candidate_plug(umo)
        p.gate = ReplyGate(min_interval=40, cooldown=240)
        started, release, st = _judge_setup(p, "high")
        ev = _EvX(
            umo=umo, sender="u1", name="甲", mid="h1-can-1",
            text="这个游戏真好玩", wake=False,
        )
        task = asyncio.create_task(_drain(p.on_message(ev)))
        started_ok = await _wait_ev(started)
        up = _EvX(
            umo=umo, sender="u1", name="甲", mid="h1-can-2",
            text="@小助手 别理我", wake=True,
        )
        await _drain(p.on_message(up))
        cand = p._candidates.get((umo, "u1"))
        upgraded = cand is not None and cand.upgraded is True
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return {
            "started": started_ok,
            "upgraded": upgraded,
            "delivered": ev.is_at_or_wake_command is True,
            "active_hint": ev.get_extra(m._ACTIVE_HINT, None),
            "token": ev.get_extra(m._CT_RESERVE_TOKEN, None),
            "gate_block": p.gate.block_reason(
                umo, m.now_monotonic(), ignore_cooldown=True, min_interval=0
            ),
            "inflight": dict(p._judge_inflight),
            "candidates": dict(p._candidates),
            "stats": dict(p._bucket_stats),
        }

    h1_can = asyncio.run(_h1_cancel_case())
    ok("H1 取消：取消前判官在途且候选已升级", h1_can["started"] and h1_can["upgraded"])
    eq("H1 取消：CancelledError 后不交付", (h1_can["delivered"], h1_can["active_hint"], h1_can["token"]), (False, None, None))
    eq("H1 取消：无预占", h1_can["gate_block"], "")
    ok("H1 取消：in-flight 与候选表清空", h1_can["inflight"] == {} and h1_can["candidates"] == {})
    eq("H1 取消：结算取消一次且无放行/判官不接", (h1_can["stats"].get("取消", 0), h1_can["stats"].get("放行", 0), h1_can["stats"].get("判官不接", 0)), (1, 0, 0))

    # H1 他人预占在途：升级仍无预占交付，不破坏/不释放他人预占，之后他人 commit 成功
    async def _h1_other_reserved_case():
        umo = "g-h1-other"
        p = _fresh_candidate_plug(umo)
        p.gate = ReplyGate(min_interval=40, cooldown=240)
        own_reserve, _ = p.gate.reserve(
            umo, m.now_monotonic(), "other-tok",
            ignore_cooldown=True, min_interval=0.0,
        )
        started, release, st = _judge_setup(p, "low")
        first = _EvX(
            umo=umo, sender="u1", name="甲", mid="h1-res-1",
            text="这个游戏真好玩", wake=False,
        )
        task = asyncio.create_task(_drain(p.on_message(first)))
        started_ok = await _wait_ev(started)
        up = _EvX(
            umo=umo, sender="u1", name="甲", mid="h1-res-2",
            text="@小助手 也看看", wake=True,
        )
        await _drain(p.on_message(up))
        release.set()
        await asyncio.wait_for(task, timeout=2.0)
        res = {
            "own_reserve": own_reserve,
            "started": started_ok,
            "delivered": first.is_at_or_wake_command is True,
            "message": first.message_str,
            "token": first.get_extra(m._CT_RESERVE_TOKEN, None),
            "watch": first.get_extra(m._CT_WATCH_TASK, None),
            "blocked_before_send": p.gate.block_reason(
                umo, m.now_monotonic(), ignore_cooldown=True, min_interval=0
            ),
            "wrong_release": p.gate.release(umo, token="c1"),
            "still_after_wrong_release": p.gate.block_reason(
                umo, m.now_monotonic(), ignore_cooldown=True, min_interval=0
            ),
            "stats_before_send": dict(p._bucket_stats),
        }
        first._result = _ResFake("升级回复")
        await p.remember_bot_reply(first, _Resp("升级回复"))
        await _after_sent(p, first)
        res["stats_after_send"] = dict(p._bucket_stats)
        res["blocked_after_send"] = p.gate.block_reason(
            umo, m.now_monotonic(), ignore_cooldown=True, min_interval=0
        )
        res["cd_left"] = p.gate.cooldown_left(umo, m.now_monotonic())
        res["other_commit"] = p.gate.commit(
            umo, m.now_monotonic() + 0.1, token="other-tok"
        )
        res["blocked_after_other"] = p.gate.block_reason(
            umo, m.now_monotonic() + 0.2
        )
        return res

    h1_other = asyncio.run(_h1_other_reserved_case())
    ok("H1 他人预占：已由 other-tok 预占", h1_other["own_reserve"] is True)
    ok("H1 他人预占：升级候选仍交付（低分也被升级强制）", h1_other["started"] and h1_other["delivered"] is True)
    contains("H1 他人预占：message_str 含 @ 合并文本", h1_other["message"], "也看看")
    eq("H1 他人预占：本次按无预占 token 交付", h1_other["token"], None)
    eq("H1 他人预占：无本次看门狗任务", h1_other["watch"], None)
    eq("H1 他人预占：交付后仍保留他人预占", h1_other["blocked_before_send"], "已有待发回复（等待发送确认）")
    ok("H1 他人预占：用旧 token 释放被拒且仍保留", h1_other["wrong_release"] is False and h1_other["still_after_wrong_release"] == "已有待发回复（等待发送确认）")
    eq("H1 他人预占：确认发送前未结算放行", h1_other["stats_before_send"].get("放行", 0), 0)
    eq("H1 他人预占：确认发送后结算放行一次", h1_other["stats_after_send"].get("放行", 0), 1)
    eq("H1 他人预占：不记判官不接/失败回落", (h1_other["stats_after_send"].get("判官不接", 0), h1_other["stats_after_send"].get("失败回落", 0)), (0, 0))
    eq("H1 他人预占：wake commit 保留他人预占", h1_other["blocked_after_send"], "已有待发回复（等待发送确认）")
    ok("H1 他人预占：wake commit 已写 last_reply", h1_other["cd_left"] > 0)
    eq("H1 他人预占：他人 commit 成功", h1_other["other_commit"], True)
    contains("H1 他人预占：他人 commit 后预占释放（按最小间隔拦）", h1_other["blocked_after_other"], "不足")

    # ── 38b. M1 命令隔离：候选在途时命令不并入/不升级/不压制 ────────────────
    async def _m1_command_case():
        umo = "g-m1"
        p = _fresh_candidate_plug(umo)
        p._known_commands = {"调优状态"}
        started, release, st = _judge_setup(p, "high")
        first = _EvX(
            umo=umo, sender="u1", name="甲", mid="m1-first",
            text="这个游戏真好玩", wake=False,
        )
        task = asyncio.create_task(_drain(p.on_message(first)))
        started_ok = await _wait_ev(started)
        cand = p._candidates.get((umo, "u1"))
        cand_before = cand is not None and st["calls"] == 1
        cmd = _EvX(
            umo=umo, sender="u1", name="甲", mid="m1-cmd",
            text="/调优状态", wake=True,
        )
        cmd.set_extra("handlers_parsed_params", {"调优状态": {}})
        await _drain(p.on_message(cmd))
        after_cmd = {
            "merged_into": cmd.get_extra(m._MERGED_INTO, None),
            "call_llm": cmd.call_llm,
            "cmd_like": cmd.get_extra(m._IS_COMMAND_LIKE, None),
            "kind": cmd.get_extra(m._CT_REPLY_KIND, None),
            "same_cand": p._candidates.get((umo, "u1")) is cand,
            "upgraded": bool(getattr(cand, "upgraded", False)),
            "settled": bool(getattr(cand, "settled", False)),
            "len": len(p._candidates),
            "calls": st["calls"],
        }
        bare = _EvX(
            umo=umo, sender="u1", name="甲", mid="m1-bare",
            text="调优状态", wake=False,
        )
        await _drain(p.on_message(bare))
        after_bare = {
            "merged_into": bare.get_extra(m._MERGED_INTO, None),
            "wake": bare.is_at_or_wake_command,
            "call_llm": bare.call_llm,
            "cmd_like": bare.get_extra(m._IS_COMMAND_LIKE, None),
            "block": p._last_block_reason.get(umo),
            "same_cand": p._candidates.get((umo, "u1")) is cand,
            "upgraded": bool(getattr(cand, "upgraded", False)),
            "settled": bool(getattr(cand, "settled", False)),
            "len": len(p._candidates),
            "calls": st["calls"],
        }
        release.set()
        await asyncio.wait_for(task, timeout=2.0)
        res = {
            "started": started_ok,
            "cand_before": cand_before,
            "after_cmd": after_cmd,
            "after_bare": after_bare,
            "delivered": first.is_at_or_wake_command is True,
            "token": first.get_extra(m._CT_RESERVE_TOKEN, None),
            "kind": first.get_extra(m._CT_REPLY_KIND, None),
            "stats_before_send": dict(p._bucket_stats),
        }
        first._result = _ResFake("可以接")
        await p.remember_bot_reply(first, _Resp("可以接"))
        await _after_sent(p, first)
        res["stats_after_send"] = dict(p._bucket_stats)
        return res

    m1 = asyncio.run(_m1_command_case())
    ok("M1：原候选在途且判官只调过 1 次", m1["started"] and m1["cand_before"])
    ac = m1["after_cmd"]
    eq("M1 唤醒命令：不并入候选/不压 LLM", (ac["merged_into"], ac["call_llm"]), (None, False))
    eq("M1 唤醒命令：写 A6 命令标记并归因 wake", (ac["cmd_like"], ac["kind"]), (True, "wake"))
    ok("M1 唤醒命令：原候选保持同对象、未升级未结算、未多建候选", ac["same_cand"] and not ac["upgraded"] and not ac["settled"] and ac["len"] == 1 and ac["calls"] == 1)
    ab = m1["after_bare"]
    eq("M1 裸指令：不并入候选、不置位、不压 LLM", (ab["merged_into"], ab["wake"], ab["call_llm"]), (None, False, False))
    eq("M1 裸指令：写 A6 命令标记并记「疑似指令，不主动插话」", (ab["cmd_like"], ab["block"]), (True, "疑似指令，不主动插话"))
    ok("M1 裸指令：不注册新候选、不进 _maybe_active、不结算原候选", ab["same_cand"] and not ab["upgraded"] and not ab["settled"] and ab["len"] == 1 and ab["calls"] == 1)
    eq("M1：原候选仍照常交付", (m1["delivered"], m1["token"], m1["kind"]), (True, "c1", "active"))
    eq("M1：全程无取消/判官不接结算", (m1["stats_after_send"].get("取消", 0), m1["stats_after_send"].get("判官不接", 0), m1["stats_after_send"].get("放行", 0)), (0, 0, 1))

    # ── 38c. M2 停机在途：窗口 holder 与候选判官均不交付 ────────────────────
    async def _m2_window_case():
        umo = "g-m2-window"
        p = _deb_plug(window=0.8, max_wait=1.2, dynamic=False)
        p._recent = {}
        p._msg_time = {}
        p._arrivals = {}
        ev = _EvX(
            umo=umo, sender="u1", name="甲", mid="m2-w-1",
            text="在吗", wake=True,
        )
        task = asyncio.create_task(_drain(p.on_message(ev)))
        opened = await _wait_pred(lambda: p.deb.is_open(umo, "u1"))
        p._stopping = True
        await asyncio.wait_for(task, timeout=2.0)
        return {
            "opened": opened,
            "call_llm": ev.call_llm,
            "bucket_open": p.deb.is_open(umo, "u1"),
            "open_buckets": p.deb.open_buckets(),
            "active_hint": ev.get_extra(m._ACTIVE_HINT, None),
            "token": ev.get_extra(m._CT_RESERVE_TOKEN, None),
            "stats": dict(p._bucket_stats),
            "candidates": dict(p._candidates),
        }

    m2w = asyncio.run(_m2_window_case())
    ok("M2 窗口：停机前 holder 已开窗等待", m2w["opened"] is True)
    eq("M2 窗口：停机让 holder 压掉自己的 LLM", m2w["call_llm"], True)
    ok("M2 窗口：桶被清空且未交付", m2w["bucket_open"] is False and m2w["open_buckets"] == 0 and m2w["active_hint"] is None and m2w["token"] is None)
    eq("M2 窗口：结算取消一次、无放行/过期", (m2w["stats"].get("取消", 0), m2w["stats"].get("放行", 0), m2w["stats"].get("过期", 0)), (1, 0, 0))
    eq("M2 窗口：无候选残留", m2w["candidates"], {})

    async def _m2_candidate_case():
        umo = "g-m2-candidate"
        p = _fresh_candidate_plug(umo)
        started, release, st = _judge_setup(p, "high")
        ev = _EvX(
            umo=umo, sender="u1", name="甲", mid="m2-c-1",
            text="这个游戏真好玩", wake=False,
        )
        task = asyncio.create_task(_drain(p.on_message(ev)))
        started_ok = await _wait_ev(started)
        cand = p._candidates.get((umo, "u1"))
        before = {
            "started": started_ok,
            "has_cand": cand is not None,
            "inflight": p._judge_inflight.get(umo) is not None,
        }
        p._stopping = True
        release.set()
        await asyncio.wait_for(task, timeout=2.0)
        return {
            "before": before,
            "delivered": ev.is_at_or_wake_command is True,
            "active_hint": ev.get_extra(m._ACTIVE_HINT, None),
            "token": ev.get_extra(m._CT_RESERVE_TOKEN, None),
            "gate_block": p.gate.block_reason(
                umo, m.now_monotonic(), ignore_cooldown=True, min_interval=0
            ),
            "stats": dict(p._bucket_stats),
            "candidates": dict(p._candidates),
            "inflight": dict(p._judge_inflight),
            "calls": st["calls"],
        }

    m2c = asyncio.run(_m2_candidate_case())
    ok("M2 候选：停机前候选在途/判官在途", m2c["before"]["started"] and m2c["before"]["has_cand"] and m2c["before"]["inflight"])
    eq("M2 候选：停机后不交付、不置主动标记/不写 token", (m2c["delivered"], m2c["active_hint"], m2c["token"]), (False, None, None))
    eq("M2 候选：不预占闸门", m2c["gate_block"], "")
    eq("M2 候选：结算取消一次、无放行/判官不接", (m2c["stats"].get("取消", 0), m2c["stats"].get("放行", 0), m2c["stats"].get("判官不接", 0)), (1, 0, 0))
    ok("M2 候选：候选表与 in-flight 清空", m2c["candidates"] == {} and m2c["inflight"] == {})
    eq("M2 候选：判官只调一次", m2c["calls"], 1)

    # ── 38d. L1 候选活跃 + 附件 ─────────────────────────────────────────────
    # T1 非唤醒「点名+图片/视频」：旧候选取消结算，新 addressed 候选交付（不吞附件）
    async def _l1_direct_media_case(media_kind: str):
        umo = f"g-l1-direct-{media_kind}"
        p = _fresh_candidate_plug(umo)
        started, release, st = _judge_setup(p, "high")
        old_ev = _EvX(
            umo=umo, sender="u1", name="甲", mid=f"l1-old-{media_kind}",
            text="这个游戏真好玩", wake=False,
        )
        old_task = asyncio.create_task(_drain(p.on_message(old_ev)))
        started_ok = await _wait_ev(started)
        old_cand = p._candidates.get((umo, "u1"))
        comp = (
            _Image(file="x.jpg")
            if media_kind == "image"
            else Video(file="C:/tmp/a.mp4")
        )
        direct_ev = _EvAtt(
            umo=umo, sender="u1", name="甲", mid=f"l1-dir-{media_kind}",
            text="小助手帮我看看", wake=False, comps=[comp],
        )
        await _drain(p.on_message(direct_ev))
        res = {
            "started": started_ok,
            "old_exists": old_cand is not None,
            "old_cancelled": bool(getattr(old_cand, "cancelled", False)),
            "old_settled": bool(getattr(old_cand, "settled", False)),
            "delivered": direct_ev.is_at_or_wake_command is True,
            "kind": direct_ev.get_extra(m._CT_REPLY_KIND, None),
            "token": direct_ev.get_extra(m._CT_RESERVE_TOKEN, None),
            "old_token": getattr(old_cand, "token", None),
            "addr": direct_ev.get_extra(m._ADDRESS_HINT, None),
            "candidates_after_new": dict(p._candidates),
            "stats_after_new": dict(p._bucket_stats),
            "reserved_after_new": p.gate.block_reason(
                umo, m.now_monotonic(), ignore_cooldown=True, min_interval=0
            ),
            "attached": len(getattr(direct_ev.message_obj, "message", [])),
        }
        release.set()
        await asyncio.wait_for(old_task, timeout=2.0)
        res["old_later_delivered"] = old_ev.is_at_or_wake_command is True
        res["old_later_hint"] = old_ev.get_extra(m._ACTIVE_HINT, None)
        res["reserved_after_old"] = p.gate.block_reason(
            umo, m.now_monotonic(), ignore_cooldown=True, min_interval=0
        )
        direct_ev._result = _ResFake("看到了")
        await p.remember_bot_reply(direct_ev, _Resp("看到了"))
        await _after_sent(p, direct_ev)
        res["stats_after_send"] = dict(p._bucket_stats)
        return res

    for _mk in ("image", "video"):
        l1d = asyncio.run(_l1_direct_media_case(_mk))
        ok(f"L1 点名+{_mk}：旧候选在途", l1d["started"] and l1d["old_exists"])
        ok(f"L1 点名+{_mk}：旧候选取消并结算", l1d["old_cancelled"] and l1d["old_settled"])
        ok(f"L1 点名+{_mk}：新 addressed 候选交付且保留附件", l1d["delivered"] is True and l1d["attached"] == 1)
        eq(f"L1 点名+{_mk}：归因 addressed、新 token c2、点名旁白", (l1d["kind"], l1d["token"], l1d["addr"]), ("addressed", "c2", "小助手"))
        ok(f"L1 点名+{_mk}：新 token 与旧候选不同", l1d["old_token"] == "c1" and l1d["token"] == "c2")
        eq(f"L1 点名+{_mk}：新候选已摘下入口表", l1d["candidates_after_new"], {})
        eq(f"L1 点名+{_mk}：取消结算一次，未结算放行", (l1d["stats_after_new"].get("取消", 0), l1d["stats_after_new"].get("放行", 0)), (1, 0))
        eq(f"L1 点名+{_mk}：新预占为 c2", l1d["reserved_after_new"], "已有待发回复（等待发送确认）")
        ok(f"L1 点名+{_mk}：旧任务后来不交付、不破坏新预占", l1d["old_later_delivered"] is False and l1d["old_later_hint"] is None and l1d["reserved_after_old"] == "已有待发回复（等待发送确认）")
        eq(f"L1 点名+{_mk}：确认发出后新候选结算放行一次", l1d["stats_after_send"].get("放行", 0), 1)

    # T2 非唤醒普通图片/卡片（未点名）：不结算旧候选、不新建候选、不触发新交付
    async def _l1_plain_att_case():
        umo = "g-l1-plain-att"
        p = _fresh_candidate_plug(umo)
        started, release, st = _judge_setup(p, "high")
        old_ev = _EvX(
            umo=umo, sender="u1", name="甲", mid="l1-plain-old",
            text="这个游戏真好玩", wake=False,
        )
        task = asyncio.create_task(_drain(p.on_message(old_ev)))
        started_ok = await _wait_ev(started)
        old_cand = p._candidates.get((umo, "u1"))
        img_ev = _EvAtt(
            umo=umo, sender="u1", name="甲", mid="l1-plain-img",
            text="看这个", wake=False, comps=[_Image(file="p.jpg")],
        )
        await _drain(p.on_message(img_ev))
        img_state = {
            "same_cand": p._candidates.get((umo, "u1")) is old_cand,
            "upgraded": bool(getattr(old_cand, "upgraded", False)),
            "cancelled": bool(getattr(old_cand, "cancelled", False)),
            "settled": bool(getattr(old_cand, "settled", False)),
            "len": len(p._candidates),
            "merged": img_ev.get_extra(m._MERGED_INTO, None),
            "delivered": img_ev.is_at_or_wake_command,
            "call_llm": img_ev.call_llm,
            "kind": img_ev.get_extra(m._CT_REPLY_KIND, None),
            "stats": dict(p._bucket_stats),
            "calls": st["calls"],
        }
        card_ev = _EvAtt(
            umo=umo, sender="u1", name="甲", mid="l1-plain-card",
            text="看这个卡片", wake=False,
            comps=[_Json(data={"url": "https://b23.tv/x"})],
        )
        await _drain(p.on_message(card_ev))
        card_state = {
            "same_cand": p._candidates.get((umo, "u1")) is old_cand,
            "upgraded": bool(getattr(old_cand, "upgraded", False)),
            "cancelled": bool(getattr(old_cand, "cancelled", False)),
            "settled": bool(getattr(old_cand, "settled", False)),
            "len": len(p._candidates),
            "merged": card_ev.get_extra(m._MERGED_INTO, None),
            "delivered": card_ev.is_at_or_wake_command,
            "call_llm": card_ev.call_llm,
            "kind": card_ev.get_extra(m._CT_REPLY_KIND, None),
            "stats": dict(p._bucket_stats),
            "calls": st["calls"],
        }
        release.set()
        await asyncio.wait_for(task, timeout=2.0)
        res = {
            "started": started_ok,
            "old_exists": old_cand is not None,
            "img": img_state,
            "card": card_state,
            "delivered": old_ev.is_at_or_wake_command is True,
            "token": old_ev.get_extra(m._CT_RESERVE_TOKEN, None),
            "kind": old_ev.get_extra(m._CT_REPLY_KIND, None),
        }
        old_ev._result = _ResFake("收到了")
        await p.remember_bot_reply(old_ev, _Resp("收到了"))
        await _after_sent(p, old_ev)
        res["stats_final"] = dict(p._bucket_stats)
        return res

    l1p = asyncio.run(_l1_plain_att_case())
    ok("L1 普通附件：旧候选仍在途", l1p["started"] and l1p["old_exists"])
    for _label in ("image", "card"):
        stt = l1p["img"] if _label == "image" else l1p["card"]
        ok(f"L1 普通{_label}：保留旧候选（同对象、未升级/未取消/未结算）", stt["same_cand"] and not stt["upgraded"] and not stt["cancelled"] and not stt["settled"])
        ok(f"L1 普通{_label}：不新建候选、不并入、不触发交付", stt["len"] == 1 and stt["merged"] is None and stt["delivered"] is False and stt["call_llm"] is False and stt["kind"] is None)
        eq(f"L1 普通{_label}：不产生结算、不再调判官", (stt["stats"], stt["calls"]), ({}, 1))
    eq("L1 普通附件：旧候选随后仍照常交付", (l1p["delivered"], l1p["token"], l1p["kind"]), (True, "c1", "active"))
    eq("L1 普通附件：最终放行一次、无取消/判官不接", (l1p["stats_final"].get("放行", 0), l1p["stats_final"].get("取消", 0), l1p["stats_final"].get("判官不接", 0)), (1, 0, 0))

    # T3 同人唤醒 @ + 附件：取消旧候选，不并入/不压制，走 wake 保留附件链路
    async def _l1_wake_media_case():
        umo = "g-l1-wake-media"
        p = _fresh_candidate_plug(umo)
        started, release, st = _judge_setup(p, "high")
        old_ev = _EvX(
            umo=umo, sender="u1", name="甲", mid="l1-wake-old",
            text="这个游戏真好玩", wake=False,
        )
        old_task = asyncio.create_task(_drain(p.on_message(old_ev)))
        started_ok = await _wait_ev(started)
        old_cand = p._candidates.get((umo, "u1"))
        wake_ev = _EvAtt(
            umo=umo, sender="u1", name="甲", mid="l1-wake-media",
            text="@小助手 看这个", wake=True, comps=[_Image(file="y.jpg")],
        )
        await _drain(p.on_message(wake_ev))
        res = {
            "started": started_ok,
            "old_exists": old_cand is not None,
            "old_cancelled": bool(getattr(old_cand, "cancelled", False)),
            "old_settled": bool(getattr(old_cand, "settled", False)),
            "merged": wake_ev.get_extra(m._MERGED_INTO, None),
            "call_llm": wake_ev.call_llm,
            "kind": wake_ev.get_extra(m._CT_REPLY_KIND, None),
            "merged_count": wake_ev.get_extra(m._MERGED_COUNT, None),
            "candidates": dict(p._candidates),
            "attached": len(getattr(wake_ev.message_obj, "message", [])),
            "stats_now": dict(p._bucket_stats),
            "calls": st["calls"],
        }
        release.set()
        await asyncio.wait_for(old_task, timeout=2.0)
        res["old_later_delivered"] = old_ev.is_at_or_wake_command is True
        res["old_later_hint"] = old_ev.get_extra(m._ACTIVE_HINT, None)
        res["stats_final"] = dict(p._bucket_stats)
        return res

    l1w = asyncio.run(_l1_wake_media_case())
    ok("L1 唤醒媒体：旧候选在途", l1w["started"] and l1w["old_exists"])
    ok("L1 唤醒媒体：取消旧候选并结算", l1w["old_cancelled"] and l1w["old_settled"])
    eq("L1 唤醒媒体：不并入候选、不压制 LLM", (l1w["merged"], l1w["call_llm"], l1w["merged_count"]), (None, False, None))
    eq("L1 唤醒媒体：归因 wake 并保留附件", (l1w["kind"], l1w["attached"]), ("wake", 1))
    eq("L1 唤醒媒体：不建新候选、不结算放行", (l1w["candidates"], l1w["stats_now"].get("取消", 0), l1w["stats_now"].get("放行", 0), l1w["calls"]), ({}, 1, 0, 1))
    ok("L1 唤醒媒体：旧候选后来不交付", l1w["old_later_delivered"] is False and l1w["old_later_hint"] is None)
    eq("L1 唤醒媒体：最终无放行记录", (l1w["stats_final"].get("放行", 0), l1w["stats_final"].get("取消", 0)), (0, 1))

    # ── 38e. L2 静默穿透：候选在途同人 @ 升级时的 mute_at_penetrate ──────────
    async def _l2_mute_case(penetrate: bool):
        umo = f"g-l2-{penetrate}"
        p = _fresh_candidate_plug(umo)
        p.config["participation"]["mute_at_penetrate"] = bool(penetrate)
        # 穿透=true 用低分判官：证明升级必回不被低分拦；穿透=false 用高分判官：证明静默仍优先
        started, release, st = _judge_setup(p, "low" if penetrate else "high")
        first = _EvX(
            umo=umo, sender="u1", name="甲", mid=f"l2-{penetrate}-1",
            text="这个游戏真好玩", wake=False,
        )
        task = asyncio.create_task(_drain(p.on_message(first)))
        started_ok = await _wait_ev(started)
        p.presence.note_mute(umo, m.now_monotonic())
        muted_before = p.presence.muted_left(umo, m.now_monotonic()) > 0
        cand_before = p._candidates.get((umo, "u1"))
        up = _EvX(
            umo=umo, sender="u1", name="甲", mid=f"l2-{penetrate}-2",
            text="@小助手 帮我看看", wake=True,
        )
        await _drain(p.on_message(up))
        cand_after = p._candidates.get((umo, "u1"))
        merged_up = (
            cand_before is not None
            and cand_after is cand_before
            and cand_before.upgraded is True
            and up.get_extra(m._MERGED_INTO) == f"l2-{penetrate}-1"
        )
        res = {
            "started": started_ok,
            "muted_before": muted_before,
            "merged_up": merged_up,
            "up_call_llm": up.call_llm,
            "muted_after_merge": p.presence.muted_left(umo, m.now_monotonic()) > 0,
            "calls_at_merge": st["calls"],
        }
        release.set()
        await asyncio.wait_for(task, timeout=2.0)
        res.update({
            "delivered": first.is_at_or_wake_command is True,
            "message": first.message_str,
            "token": first.get_extra(m._CT_RESERVE_TOKEN, None),
            "kind": first.get_extra(m._CT_REPLY_KIND, None),
            "active_hint": first.get_extra(m._ACTIVE_HINT, None),
            "gate_block": p.gate.block_reason(
                umo, m.now_monotonic(), ignore_cooldown=True, min_interval=0
            ),
            "muted_after": p.presence.muted_left(umo, m.now_monotonic()) > 0,
            "stats_before_send": dict(p._bucket_stats),
            "candidates": dict(p._candidates),
            "inflight": dict(p._judge_inflight),
            "block_reason": p._last_block_reason.get(umo),
            "calls": st["calls"],
        })
        if penetrate and first.is_at_or_wake_command:
            first._result = _ResFake("好的")
            await p.remember_bot_reply(first, _Resp("好的"))
            await _after_sent(p, first)
        res["stats_final"] = dict(p._bucket_stats)
        return res

    l2t = asyncio.run(_l2_mute_case(True))
    ok("L2 穿透=true：候选在途时已静默", l2t["started"] and l2t["muted_before"])
    ok("L2 穿透=true：同人 @ 并入并升级候选", l2t["merged_up"] and l2t["up_call_llm"] is True and l2t["calls_at_merge"] == 1)
    eq("L2 穿透=true：clear_mute 生效", l2t["muted_after_merge"], False)
    ok("L2 穿透=true：低分也被升级必回强制交付", l2t["delivered"] is True)
    eq("L2 穿透=true：合并文本含 @ 内容", l2t["message"], "甲：这个游戏真好玩\n甲：@小助手 帮我看看")
    eq("L2 穿透=true：按候选 token c1 预占/交付", (l2t["token"], l2t["kind"]), ("c1", "active"))
    eq("L2 穿透=true：gate 已预占待发送确认", l2t["gate_block"], "已有待发回复（等待发送确认）")
    eq("L2 穿透=true：确认发送后结算放行一次、无取消/判官不接", (l2t["stats_final"].get("放行", 0), l2t["stats_final"].get("取消", 0), l2t["stats_final"].get("判官不接", 0)), (1, 0, 0))
    ok("L2 穿透=true：候选与 in-flight 清空", l2t["candidates"] == {} and l2t["inflight"] == {})

    l2f = asyncio.run(_l2_mute_case(False))
    ok("L2 穿透=false：候选在途时已静默", l2f["started"] and l2f["muted_before"])
    ok("L2 穿透=false：同人 @ 仍并入并升级候选", l2f["merged_up"] and l2f["up_call_llm"] is True and l2f["calls_at_merge"] == 1)
    eq("L2 穿透=false：保持静默不解除", l2f["muted_after_merge"], True)
    eq("L2 穿透=false：放行前取消不交付", (l2f["delivered"], l2f["active_hint"], l2f["token"], l2f["kind"]), (False, None, None, None))
    eq("L2 穿透=false：无预占", l2f["gate_block"], "")
    contains("L2 穿透=false：拦截原因可读", l2f["block_reason"], "静默")
    eq("L2 穿透=false：结算取消一次、无放行/判官不接", (l2f["stats_final"].get("取消", 0), l2f["stats_final"].get("放行", 0), l2f["stats_final"].get("判官不接", 0)), (1, 0, 0))
    ok("L2 穿透=false：静默保留、候选/in-flight 清空", l2f["muted_after"] is True and l2f["candidates"] == {} and l2f["inflight"] == {})

    print()
    print("== 39. 2A 契约 v2（v0.7.0）：B2 结构化批次 / B5 逐项提问 / X5 / X8 / X10 ==")

    async def _test_2a_contract_flow() -> None:
        import json as _json
        import time as _time
        from datetime import datetime as _dt
        from types import SimpleNamespace as _NS

        def _iso(ts) -> str:
            return _dt.fromtimestamp(ts).isoformat(timespec="seconds")

        def _epoch(y, mo, d, h, mi, s) -> float:
            return _dt(y, mo, d, h, mi, s).timestamp()

        def _batch(ev) -> dict:
            batch = ev.get_extra(m._BATCH_V2)
            return batch if isinstance(batch, dict) else {}

        # ── 39a. take_bucket：at / batch_items / 旧快照 / 上限 ──────────────
        d39 = Debouncer(window=10.0, max_wait=20.0, dynamic=False)
        tnow39 = _time.monotonic()
        at1 = "2026-12-20T23:59:59"
        at2 = "2026-12-21T00:01:00"
        at3 = "2026-12-21T00:01:01"
        umo39 = "snowluma:GroupMessage:390001"
        tok39 = d39.open(
            umo39, "第一条", "e1", tnow39, "甲",
            sender_id="u1", message_id="m1", at=at1,
        )
        d39.add(umo39, "第二条", tnow39 + 0.1, "甲", sender_id="u1", message_id="m2", at=at2)
        # 紧邻同名同文：去重（不进展示文本，也不进 batch_items；meta 不影响保留项）
        d39.add(umo39, " 第二条 ", tnow39 + 0.2, "甲", sender_id="u1", message_id="m2b", at="2099-01-01T00:00:00")
        # 空白：不产项
        d39.add(umo39, "   ", tnow39 + 0.3, "甲", sender_id="u1", message_id="mblank", at="2099-01-01T00:00:02")
        d39.add(umo39, "第三条", tnow39 + 0.4, "甲", sender_id="u1", message_id="m3", at=at3)
        r39 = d39.take_bucket(umo39, "u1", token=tok39)
        ok("B2：take_bucket 返回 batch_items", isinstance((r39 or {}).get("batch_items"), list))
        eq(
            "B2：旧 text/count/speakers 仍由同一保留口径生成",
            (r39["text"], r39["count"], r39["speakers"]),
            ("甲：第一条\n甲：第二条\n甲：第三条", 3, 1),
        )
        eq(
            "B2：batch_items 与保留项同源（去重/空白不产项）",
            [x["text"] for x in r39["batch_items"]],
            ["第一条", "第二条", "第三条"],
        )
        eq(
            "B2：batch_items 逐项 at 取各自 at（不是 flush 时刻）",
            [x["at"] for x in r39["batch_items"]],
            [at1, at2, at3],
        )
        eq(
            "B2：batch_items 逐项 message_id 取保留项",
            [x["message_id"] for x in r39["batch_items"]],
            ["m1", "m2", "m3"],
        )
        eq(
            "B2：batch_items sender_id/sender_name/source",
            [
                (x["sender_id"], x["sender_name"], x["source"])
                for x in r39["batch_items"]
            ],
            [("u1", "甲", "debounce")] * 3,
        )
        eq("B2：take_bucket 的 items 旧形态不变", r39["items"][0], ("甲", "第一条"))
        eq(
            "B2：take 旧签名仍返回三元组",
            Debouncer(window=10.0, max_wait=20.0, dynamic=False).take("nope"),
            ("", 0, 0),
        )

        # snapshot 保留 at、不写 v2；restore 保留 at
        tok39b = d39.open(
            umo39, "快照一", "e2", tnow39, "甲",
            sender_id="u1", message_id="s1", at=at1,
        )
        d39.add(umo39, "快照二", tnow39 + 1.0, "甲", sender_id="u1", message_id="s2", at=at2)
        c39 = _Clock()
        snap39 = d39.snapshot(c39)
        b39 = [
            b for b in snap39["buckets"]
            if b["umo"] == umo39 and b["sender_id"] == "u1"
        ][0]
        eq("B2：snapshot meta 保留逐项 at", [x.get("at") for x in b39["meta"]], [at1, at2])
        ok(
            "B2：snapshot 不落 batch_v2",
            m._BATCH_V2 not in _json.dumps(snap39, ensure_ascii=False),
        )
        d39b = Debouncer(window=10.0, max_wait=20.0, dynamic=False)
        dropped39: list[str] = []
        d39b.restore(snap39, c39, now=_time.monotonic() + 0.001, ttl=600.0, dropped=dropped39)
        r39b = d39b.take_bucket(umo39, "u1")
        eq(
            "B2：restore 后 batch_items 保留 at",
            [x["at"] for x in (r39b or {}).get("batch_items", [])],
            [at1, at2],
        )

        # 旧快照缺 at → 空串（恢复不编造），旧快照仍能取 batch_items
        old_snap39 = _json.loads(_json.dumps(snap39))
        for row in old_snap39["buckets"][0]["meta"]:
            row.pop("at", None)
        d39c = Debouncer(window=10.0, max_wait=20.0, dynamic=False)
        d39c.restore(old_snap39, c39, now=_time.monotonic() + 0.001, ttl=600.0, dropped=[])
        r39c = d39c.take_bucket(umo39, "u1")
        eq(
            "B2：旧快照缺 at → batch_items at 为空串",
            [x["at"] for x in (r39c or {}).get("batch_items", [])],
            ["", ""],
        )
        eq(
            "B2：旧快照缺 at 固定仍可合并",
            (r39c or {}).get("text"),
            "甲：快照一\n甲：快照二",
        )
        d39d = Debouncer(window=10.0, max_wait=20.0, dynamic=False)
        d39d.restore(
            {
                "legacy39": {
                    "texts": ["老消息一", "老消息二"],
                    "opened": c39.wall(tnow39),
                    "last": c39.wall(tnow39),
                }
            },
            c39, _time.monotonic() + 0.001, 600.0, [],
        )
        r39d = d39d.take_bucket("legacy39", "")
        eq(
            "B2：旧 texts 快照 batch_items at/sender 为空串、文本原样",
            (
                [x["at"] for x in (r39d or {}).get("batch_items", [])],
                [x["sender_id"] for x in (r39d or {}).get("batch_items", [])],
                (r39d or {}).get("text"),
            ),
            (["", ""], ["", ""], "老消息一\n老消息二"),
        )
        d39e = Debouncer(window=10.0, max_wait=20.0, dynamic=False)
        tok39e = d39e.open("g39e", "无at", "e", tnow39, "甲", sender_id="u1", message_id="m4")
        eq(
            "B2：open/add 不传 at → batch_items at 默认空串",
            d39e.take_bucket("g39e", "u1", token=tok39e)["batch_items"][0]["at"],
            "",
        )

        # 上限 50：裁最旧后 items/meta/batch_items 仍逐项对齐
        d50 = Debouncer(window=10.0, max_wait=20.0, dynamic=False)
        umo50 = "snowluma:GroupMessage:390050"
        base50 = _epoch(2026, 12, 20, 0, 0, 0)
        for i in range(60):
            if i == 0:
                d50.open(
                    umo50, f"x{i}", "e", tnow39, "甲",
                    sender_id="u1", message_id=f"mm{i}", at=_iso(base50 + i),
                )
            else:
                d50.add(
                    umo50, f"x{i}", tnow39 + i, "甲",
                    sender_id="u1", message_id=f"mm{i}", at=_iso(base50 + i),
                )
        r50 = d50.take_bucket(umo50, "u1")
        eq("B2：防抖桶仍限 50 条", (r50["count"], len(r50["batch_items"])), (50, 50))
        eq(
            "B2：裁最旧后 batch_items 首尾对应最新 50 条",
            (
                r50["batch_items"][0]["text"],
                r50["batch_items"][0]["message_id"],
                r50["batch_items"][0]["at"],
                r50["batch_items"][-1]["text"],
            ),
            ("x10", "mm10", _iso(base50 + 10), "x59"),
        )

        # ── 39b. 同人 3 连发：旧合并文本/旧计数保留 + v2 逐项 + 真实 at ──
        p39 = _deb_plug(window=0.08, max_wait=0.5, dynamic=False)
        umo_b = "snowluma:GroupMessage:390002"
        ts_b = [
            _epoch(2026, 12, 20, 1, 52, 3),
            _epoch(2026, 12, 20, 1, 52, 4),
            _epoch(2026, 12, 20, 1, 52, 5),
        ]
        ev_b1 = _EvX(umo=umo_b, sender="u1", name="甲", mid="bm1", text="在吗", wake=True, timestamp=ts_b[0])
        ev_b2 = _EvX(umo=umo_b, sender="u1", name="甲", mid="bm2", text="那个视频", wake=False, timestamp=ts_b[1])
        ev_b3 = _EvX(umo=umo_b, sender="u1", name="甲", mid="bm3", text="帮我下一下", wake=False, timestamp=ts_b[2])
        task_b = asyncio.create_task(_drain(p39.on_message(ev_b1)))
        await asyncio.sleep(0.02)
        await _drain(p39.on_message(ev_b2))
        await _drain(p39.on_message(ev_b3))
        await asyncio.wait_for(task_b, 2.0)
        eq(
            "B2：同人 3 连发旧合并文本/旧计数不变",
            (ev_b1.message_str, ev_b1.get_extra(m._MERGED_COUNT), ev_b1.get_extra(m._MERGED_SPEAKERS)),
            ("甲：在吗\n甲：那个视频\n甲：帮我下一下", 3, 1),
        )
        batch_b = _batch(ev_b1)
        eq("B2：v2 v=2 / batch_id=holder eid", (batch_b.get("v"), batch_b.get("batch_id")), (2, "bm1"))
        items_b = batch_b.get("items") or []
        eq("B2：v2 items 3 项顺序/文本（不含昵称前缀）", [x.get("text") for x in items_b], ["在吗", "那个视频", "帮我下一下"])
        eq("B2：v2 items at 用各自 message_obj.timestamp", [x.get("at") for x in items_b], [_iso(t) for t in ts_b])
        eq("B2：v2 items message_id", [x.get("message_id") for x in items_b], ["bm1", "bm2", "bm3"])
        eq(
            "B2：v2 items source/sender_id/sender_name",
            [(x.get("source"), x.get("sender_id"), x.get("sender_name")) for x in items_b],
            [("debounce", "u1", "甲")] * 3,
        )
        ok("B2：未确认提问的 item 不写 is_question", all("is_question" not in x for x in items_b))
        eq("B2：len(items)==_MERGED_COUNT", len(items_b), ev_b1.get_extra(m._MERGED_COUNT))
        eq("B2：批级旧 _IS_QUESTION 未确认时显式为 False", ev_b1.get_extra(m._IS_QUESTION, None), False)
        ok(
            "B2：非唤醒 follower 标并入（它们本来就不触发 LLM）",
            ev_b2.call_llm is False and ev_b3.call_llm is False
            and ev_b2.get_extra(m._MERGED_INTO) == "bm1"
            and ev_b3.get_extra(m._MERGED_INTO) == "bm1",
        )
        ok(
            "B2：v2 不进 CT 快照（_build_snapshot 无该键）",
            m._BATCH_V2 not in _json.dumps(p39._build_snapshot(), ensure_ascii=False),
        )
        ok(
            "B2：holder 的 _LAST_MID 仍是最后一条",
            ev_b1.get_extra(m._LAST_MID) == "bm3",
        )

        # 多人交错：各自桶、count==1 不写 v2
        p39m = _deb_plug(window=0.06, max_wait=0.4, dynamic=False)
        umo_m = "snowluma:GroupMessage:390003"
        ev_m1 = _EvX(umo=umo_m, sender="u1", name="甲", mid="mm1", text="甲说的话", wake=True, timestamp=ts_b[0])
        ev_m2 = _EvX(umo=umo_m, sender="u2", name="乙", mid="mm2", text="乙说的话", wake=True, timestamp=ts_b[1])
        await asyncio.wait_for(
            asyncio.gather(_drain(p39m.on_message(ev_m1)), _drain(p39m.on_message(ev_m2))),
            2.0,
        )
        eq("B2：多人交错各回自己的文本", (ev_m1.message_str, ev_m2.message_str), ("甲说的话", "乙说的话"))
        ok(
            "B2：count==1 不写 v2（两人都无）",
            ev_m1.get_extra(m._BATCH_V2) is None and ev_m2.get_extra(m._BATCH_V2) is None,
        )
        ok("B2：多人交错不写 _MERGED_COUNT", ev_m1.get_extra(m._MERGED_COUNT) is None and ev_m2.get_extra(m._MERGED_COUNT) is None)

        # 跨午夜 at 不被 flush 覆盖
        p39x = _deb_plug(window=0.08, max_wait=0.5, dynamic=False)
        umo_x = "snowluma:GroupMessage:390004"
        ts_x = [
            _epoch(2026, 12, 20, 23, 59, 58),
            _epoch(2026, 12, 20, 23, 59, 59),
            _epoch(2026, 12, 21, 0, 1, 0),
        ]
        ev_x1 = _EvX(umo=umo_x, sender="u1", name="甲", mid="xm1", text="跨午夜一", wake=True, timestamp=ts_x[0])
        ev_x2 = _EvX(umo=umo_x, sender="u1", name="甲", mid="xm2", text="跨午夜二", wake=False, timestamp=ts_x[1])
        ev_x3 = _EvX(umo=umo_x, sender="u1", name="甲", mid="xm3", text="跨午夜三", wake=False, timestamp=ts_x[2])
        task_x = asyncio.create_task(_drain(p39x.on_message(ev_x1)))
        await asyncio.sleep(0.02)
        await _drain(p39x.on_message(ev_x2))
        await _drain(p39x.on_message(ev_x3))
        await asyncio.wait_for(task_x, 2.0)
        items_x = _batch(ev_x1).get("items") or []
        eq("B2：跨午夜 v2 3 项 at 保留各自原时刻", [x.get("at") for x in items_x], [_iso(t) for t in ts_x])
        eq(
            "B2：跨午夜日期逐项 20/20/21",
            [str(x.get("at") or "")[:10] for x in items_x],
            ["2026-12-20", "2026-12-20", "2026-12-21"],
        )
        eq(
            "B2：跨午夜旧合并文本/条数照旧",
            (ev_x1.get_extra(m._MERGED_COUNT), ev_x1.get_extra(m._MERGED_SPEAKERS)),
            (3, 1),
        )

        # 热重载旧快照（无 at）不编造 at；后续新并入项用自己的 timestamp
        p39r = _deb_plug(window=0.08, max_wait=0.5, dynamic=False)
        umo_r = "snowluma:GroupMessage:390005"
        c39r = _Clock()
        now_r = m.now_monotonic()
        p39r.deb.restore(
            {
                "format": 2,
                "buckets": [{
                    "umo": umo_r,
                    "sender_id": "u1",
                    "items": [["甲", "热重载前"]],
                    "meta": [{"sender_id": "u1", "message_id": "old-mid", "ts": c39r.wall(now_r)}],
                    "opened": c39r.wall(now_r),
                    "last": c39r.wall(now_r),
                }],
            },
            c39r, now_r, 300.0, [],
        )
        ts_r = _epoch(2026, 12, 21, 2, 0, 0)
        ev_r = _EvX(umo=umo_r, sender="u1", name="甲", mid="new-mid", text="重载后新消息", wake=True, timestamp=ts_r)
        await asyncio.wait_for(_drain(p39r.on_message(ev_r)), 2.0)
        items_r = _batch(ev_r).get("items") or []
        eq(
            "B2：旧快照项不编造 at（空串），新项用事件 timestamp",
            [x.get("at") for x in items_r],
            ["", _iso(ts_r)],
        )
        eq(
            "B2：旧快照合并文本/旧计数照旧",
            (ev_r.message_str, ev_r.get_extra(m._MERGED_COUNT), ev_r.get_extra(m._MERGED_SPEAKERS)),
            ("甲：热重载前\n甲：重载后新消息", 2, 1),
        )
        eq(
            "B2：旧快照项 meta 的 message_id 保留",
            [x.get("message_id") for x in items_r],
            ["old-mid", "new-mid"],
        )

        # ── 39c. 候选：B2 并入/升级 + B5 逐项提问不误标 + 旧批级 False ────
        p39c = _make_plug(_FakeProvider(low))
        umo_c = "g-2a-cand"
        p39c._recent = {umo_c: [(1000.0, "甲", "刚在聊游戏", {})]}
        p39c._last_other = {}
        started_c = asyncio.Event()
        release_c = asyncio.Event()
        judge_events_c: list = []

        async def _fake_judge_c(event, umo_arg, now):
            judge_events_c.append(event)
            started_c.set()
            await release_c.wait()
            return (
                {
                    "_question": True,
                    "relevance": 9,
                    "willingness": 9,
                    "social": 8,
                    "timing": 8,
                    "continuity": 8,
                    "_must": False,
                    "_grounded": True,
                    "_adds": True,
                },
                "fake-judge",
            )

        p39c._judge = _fake_judge_c
        ts_c = [_epoch(2026, 12, 20, 5, 0, 1), _epoch(2026, 12, 20, 5, 0, 2)]
        ev_c1 = _EvX(umo=umo_c, sender="u1", name="甲", mid="cq1", text="这个角色强不强？", wake=False, timestamp=ts_c[0])
        ev_c2 = _EvX(umo=umo_c, sender="u1", name="甲", mid="cq2", text="我在纠结要不要抽", wake=True, timestamp=ts_c[1])
        task_c = asyncio.create_task(_drain(p39c.on_message(ev_c1)))
        await asyncio.wait_for(started_c.wait(), 1.0)
        await _drain(p39c.on_message(ev_c2))
        mid_items_c = _batch(ev_c1).get("items") or []
        eq(
            "B5：候选并入即发布 v2（2 项 source=candidate）",
            [(x.get("text"), x.get("source")) for x in mid_items_c],
            [("这个角色强不强？", "candidate"), ("我在纠结要不要抽", "candidate")],
        )
        eq(
            "B5：判官在途时旧批级 _IS_QUESTION 显式 False",
            ev_c1.get_extra(m._IS_QUESTION, None),
            False,
        )
        release_c.set()
        await asyncio.wait_for(task_c, 2.0)
        items_c = _batch(ev_c1).get("items") or []
        eq(
            "B5：判官只标它当时看到的一项（item0 True / 后并入未知）",
            [x.get("is_question") for x in items_c],
            [True, None],
        )
        ok("B5：后并入项不写 is_question:false", len(items_c) > 1 and "is_question" not in items_c[1])
        eq(
            "B5：最后一项未知 → 旧批级 _IS_QUESTION False",
            ev_c1.get_extra(m._IS_QUESTION, None),
            False,
        )
        eq("B5：只调一次判官（无二次判官）", len(judge_events_c), 1)
        eq(
            "B5/B2：候选升级只交付一次，旧文本/旧计数保留",
            (ev_c1.message_str, ev_c1.get_extra(m._MERGED_COUNT), ev_c1.get_extra(m._MERGED_SPEAKERS)),
            ("甲：这个角色强不强？\n甲：我在纠结要不要抽", 2, 1),
        )
        eq(
            "B5：候选 v2 at 取各自事件 timestamp/message_id",
            (
                [x.get("at") for x in items_c],
                [x.get("message_id") for x in items_c],
            ),
            ([_iso(ts_c[0]), _iso(ts_c[1])], ["cq1", "cq2"]),
        )
        eq("B5：候选交付后候选表清空、只一次交付", len(p39c._candidates), 0)
        ok(
            "B5：后并入 @ 升级（ev_c2 被压掉自己的 LLM）",
            ev_c2.call_llm is True and ev_c2.get_extra(m._MERGED_INTO) == "cq1",
        )

        # A：判官说否（看的是陈述），等待期间并入一条带 @ 的提问 → 后项不误标
        p39d = _make_plug(_FakeProvider(low))
        umo_d = "g-2a-cand2"
        p39d._recent = {umo_d: [(1000.0, "甲", "刚在聊游戏", {})]}
        p39d._last_other = {}
        started_d = asyncio.Event()
        release_d = asyncio.Event()
        judge_events_d: list = []

        async def _fake_judge_d(event, umo_arg, now):
            judge_events_d.append(event)
            started_d.set()
            await release_d.wait()
            return (
                {
                    "_question": False,
                    "relevance": 9,
                    "willingness": 9,
                    "social": 8,
                    "timing": 8,
                    "continuity": 8,
                    "_must": False,
                    "_grounded": True,
                    "_adds": True,
                },
                "fake-judge",
            )

        p39d._judge = _fake_judge_d
        ev_d1 = _EvX(umo=umo_d, sender="u1", name="甲", mid="dq1", text="今天天气真不错", wake=False, timestamp=ts_c[0])
        ev_d2 = _EvX(umo=umo_d, sender="u1", name="甲", mid="dq2", text="这个角色强不强？", wake=True, timestamp=ts_c[1])
        task_d = asyncio.create_task(_drain(p39d.on_message(ev_d1)))
        await asyncio.wait_for(started_d.wait(), 1.0)
        await _drain(p39d.on_message(ev_d2))
        release_d.set()
        await asyncio.wait_for(task_d, 2.0)
        items_d = _batch(ev_d1).get("items") or []
        eq(
            "B5：判官说否后并入的提问不误标（两项都未知）",
            [x.get("is_question") for x in items_d],
            [None, None],
        )
        ok("B5：未确认项不写 is_question:false", all("is_question" not in x for x in items_d))
        eq("B5：判官只调一次（A）", len(judge_events_d), 1)
        eq("B5：旧批级 _IS_QUESTION 仍显式 False（A）", ev_d1.get_extra(m._IS_QUESTION, None), False)
        ok("B5：A 场景仍是一次交付", ev_d2.get_extra(m._CT_CANDIDATE) is None)

        # 单条被确认为提问：批级旧键 True；count==1 不写 v2
        p39s = _make_plug(_FakeProvider(high_q))
        umo_s = "g-2a-single"
        p39s._recent = {umo_s: [(1000.0, "甲", "刚在聊游戏", {})]}
        p39s._last_other = {}
        ev_s = _EvX(umo=umo_s, sender="u1", name="甲", mid="sq1", text="这个游戏怎么玩", wake=False, timestamp=ts_c[0])
        await _drain(p39s.on_message(ev_s))
        eq("B5：单条判官确认为提问 → 旧批级 True", ev_s.get_extra(m._IS_QUESTION, None), True)
        ok("B5：count==1 不写 v2（即使已确认提问）", ev_s.get_extra(m._BATCH_V2) is None)

        # 判官超时/异常：不标提问、不写 v2
        p39f = _make_plug(_FakeProvider("timeout"))
        umo_f = "g-2a-fail"
        p39f._recent = {umo_f: [(1000.0, "甲", "刚在聊游戏", {})]}
        p39f._last_other = {}
        ev_f = _EvX(umo=umo_f, sender="u1", name="甲", mid="fq1", text="这个游戏怎么玩", wake=False, timestamp=ts_c[0])
        await _drain(p39f.on_message(ev_f))
        ok(
            "B5：判官超时/异常不标提问（旧键不为 True、无 v2）",
            ev_f.get_extra(m._IS_QUESTION) is not True
            and ev_f.get_extra(m._BATCH_V2) is None,
        )

        # 候选限 50：裁最旧并重建合并文本/旧计数/v2
        p50c = _new_plug({"enabled": True})
        p50c._schedule_save = lambda: None
        umo_c50 = "g-2a-cand50"
        base_c50 = _epoch(2026, 12, 20, 6, 0, 0)
        ev_c50_0 = _EvX(umo=umo_c50, sender="u1", name="甲", mid="c50-0", text="c0", wake=False, timestamp=base_c50)
        cand50 = p50c._register_candidate(ev_c50_0, umo_c50, "u1", "甲", "c0", addressed=False)
        for i in range(1, 55):
            ev_c50_i = _EvX(umo=umo_c50, sender="u1", name="甲", mid=f"c50-{i}", text=f"c{i}", wake=False, timestamp=base_c50 + i)
            p50c._merge_into_candidate(cand50, ev_c50_i, umo_c50, f"c{i}", "甲", f"c50-{i}")
        eq(
            "B2：候选也限 50 条且三条并行列表等长",
            (len(cand50.items), len(cand50.item_meta), len(cand50.item_flags)),
            (50, 50, 50),
        )
        eq(
            "B2：候选裁最旧保留 c5..c54",
            (cand50.items[0][1], cand50.items[-1][1]),
            ("c5", "c54"),
        )
        eq("B2：候选裁后旧计数重建为 50", ev_c50_0.get_extra(m._MERGED_COUNT), 50)
        items_c50 = _batch(ev_c50_0).get("items") or []
        eq(
            "B2：候选 v2 50 项与保留项同源",
            ([x["text"] for x in items_c50[:2]], [x["text"] for x in items_c50[-1:]], len(items_c50)),
            (["c5", "c6"], ["c54"], 50),
        )
        eq(
            "B2：候选 v2 首项 at/message_id 对应 c5",
            (items_c50[0]["at"], items_c50[0]["message_id"]),
            (_iso(base_c50 + 5), "c50-5"),
        )
        ok(
            "B2：候选裁后旧文本不含最旧项（c0/c4）",
            "c0" not in ev_c50_0.message_str.split("\n")
            and "c4" not in ev_c50_0.message_str.split("\n"),
        )
        eq("B2：候选 batch 旧批级 _IS_QUESTION 显式 False", ev_c50_0.get_extra(m._IS_QUESTION, None), False)

        # ── 39d. X5：已知指令 TTL 惰性刷新 + 插件加载/卸载钩子 ───────────
        from astrbot.core.star.star_handler import (
            EventType as _EventType,
            star_handlers_registry as _handlers_registry,
        )
        import functools as _functools

        def _lifecycle_handlers(event_type_name: str) -> list:
            et = getattr(_EventType, event_type_name)
            return [
                hh for hh in list(_handlers_registry)
                if hh.event_type == et and hh.handler_module_path == m.__name__
            ]

        async def _call_lifecycle(hh, plug, metadata) -> None:
            fn = hh.handler
            if isinstance(fn, _functools.partial):
                await fn(metadata)
            else:
                await fn(plug, metadata)

        loaded_hooks = _lifecycle_handlers("OnPluginLoadedEvent")
        unloaded_hooks = _lifecycle_handlers("OnPluginUnloadedEvent")
        ok("X5：注册 on_plugin_loaded 钩子", len(loaded_hooks) >= 1)
        ok("X5：注册 on_plugin_unloaded 钩子", len(unloaded_hooks) >= 1)
        eq("X5：KNOWN_COMMANDS_TTL 是 30 秒内部常量", getattr(m, "KNOWN_COMMANDS_TTL", None), 30.0)
        p39k = _new_plug({"enabled": True})
        ok("X5：构造时即有 _known_commands_at", isinstance(getattr(p39k, "_known_commands_at", None), (int, float)))
        orig_collect = m._collect_known_commands
        try:
            kstate = {"calls": 0, "names": {"新指令"}, "boom": False}

            def _fake_collect():
                kstate["calls"] += 1
                if kstate["boom"]:
                    raise RuntimeError("registry boom")
                return set(kstate["names"])

            m._collect_known_commands = _fake_collect
            for hh in loaded_hooks:
                await _call_lifecycle(hh, p39k, _NS(name="fake-loaded"))
            eq("X5：插件加载钩子强制刷新到新指令", p39k._looks_like_bare_command("新指令"), True)
            eq("X5：新指令带参数也命中", p39k._looks_like_bare_command("新指令 参数"), True)
            eq("X5：普通聊天不误判", p39k._looks_like_bare_command("今天吃什么"), False)

            kstate["names"] = {"指令B"}
            p39k._known_commands_at = m.now_monotonic() - m.KNOWN_COMMANDS_TTL - 1.0
            eq("X5：TTL 过期后 _looks_like_bare_command 惰性刷新", p39k._looks_like_bare_command("指令B"), True)
            kstate["names"] = {"指令C"}
            calls_before = kstate["calls"]
            eq("X5：TTL 未过期时不重扫注册表", p39k._looks_like_bare_command("指令C"), False)
            eq("X5：TTL 未过期时收集函数调用次数不变", kstate["calls"], calls_before)
            for hh in unloaded_hooks:
                await _call_lifecycle(hh, p39k, _NS(name="fake-unloaded"))
            eq("X5：插件卸载钩子强制刷新", p39k._looks_like_bare_command("指令C"), True)

            # 收集异常 fail-open：保留旧集合、不抛、时间戳照推
            kstate["names"] = {"保底指令"}
            p39k._refresh_known_commands(force=True)
            ok("X5：刷新取得保底指令", p39k._looks_like_bare_command("保底指令"))
            kstate["boom"] = True
            p39k._refresh_known_commands(force=True)
            ok("X5：收集异常保留旧集合（fail-open）", p39k._looks_like_bare_command("保底指令"))
            kstate["boom"] = False

            # initialize 首次收集（enabled=false 时也在启用判断前收集）
            kstate["names"] = {"初始化指令"}
            p39init = _new_plug({"enabled": False})
            await p39init.initialize()
            ok("X5：initialize 首次收集指令", p39init._looks_like_bare_command("初始化指令"))
            ok("X5：initialize 后时间戳已刷新", isinstance(p39init._known_commands_at, (int, float)))
        finally:
            m._collect_known_commands = orig_collect

        # ── 39e. X8：文本桶待 flush + 同人媒体/卡片带文字 ─────────────────
        for label, comps in (
            ("图片", [m.Plain("新句带附件"), m.Image(file="x.jpg")]),
            (
                "卡片",
                [
                    m.Plain("新句带附件"),
                    m.Json(data={"meta": {"news": {"title": "卡片标题", "desc": "摘要", "jumpUrl": "https://b23.tv/x"}}}),
                ],
            ),
        ):
            p39x8 = _deb_plug(window=0.08, max_wait=0.5, dynamic=False)
            umo_x8 = f"snowluma:GroupMessage:39008{0 if label == '图片' else 1}"
            old_s = "旧句第一句"
            new_s = "新句带附件"
            h_x8 = _EvX(umo=umo_x8, sender="u1", name="甲", mid=f"x8h-{label}", text=old_s, wake=True, timestamp=ts_b[0])
            task_x8 = asyncio.create_task(_drain(p39x8.on_message(h_x8)))
            await asyncio.sleep(0.02)
            m_x8 = _EvX(
                umo=umo_x8, sender="u1", name="甲", mid=f"x8m-{label}",
                text=new_s, wake=True, timestamp=ts_b[1], components=comps,
            )
            await _drain(p39x8.on_message(m_x8))
            await asyncio.wait_for(task_x8, 2.0)
            eq(f"X8[{label}]：旧桶只含旧句（holder.message_str）", h_x8.message_str, old_s)
            eq(
                f"X8[{label}]：旧桶 count 未把媒体新句算进去",
                (h_x8.get_extra(m._MERGED_COUNT), p39x8.deb.open_buckets()),
                (None, 0),
            )
            ok(
                f"X8[{label}]：媒体事件仍走自己的 LLM（未被压）且文本未被改写",
                m_x8.call_llm is False and m_x8.message_str == new_s,
            )
            ok(
                f"X8[{label}]：媒体事件不标 _MERGED_INTO / 不写 v2",
                m_x8.get_extra(m._MERGED_INTO, None) is None
                and m_x8.get_extra(m._BATCH_V2, None) is None,
            )
        p39x8n = _deb_plug(window=0.08, max_wait=0.5, dynamic=False)
        ev_x8_alone = _EvX(
            umo="snowluma:GroupMessage:390089", sender="u1", name="甲",
            mid="x8-alone", text="孤图", wake=True, timestamp=ts_b[0],
            components=[m.Image(file="y.jpg")],
        )
        await _drain(p39x8n.on_message(ev_x8_alone))
        eq(
            "X8：无窗口时媒体事件行为不变（不开桶、不压 LLM、原文不变）",
            (p39x8n.deb.open_buckets(), ev_x8_alone.call_llm, ev_x8_alone.message_str),
            (0, False, "孤图"),
        )

        # ── 39f. X10：重复 message_id 标记 + 只禁默认 LLM + 不 stop ────────
        p39z = _deb_plug(window=0.06, max_wait=0.4, dynamic=False)
        umo_z = "snowluma:GroupMessage:390010"
        arrivals_z: list[str] = []
        orig_note_z = p39z._note_arrival

        def _spy_note_z(ev, now_arg):
            arrivals_z.append(p39z._event_mid(ev))
            return orig_note_z(ev, now_arg)

        p39z._note_arrival = _spy_note_z
        first_z = _EvX(umo=umo_z, sender="u1", name="甲", mid="dup-z", text="重复测试一", wake=True, timestamp=ts_b[0])
        await asyncio.wait_for(_drain(p39z.on_message(first_z)), 2.0)
        dup_z = _EvX(umo=umo_z, sender="u1", name="甲", mid="dup-z", text="重复测试一", wake=True, timestamp=ts_b[0])
        await _drain(p39z.on_message(dup_z))
        eq("X10：重推写 _chat_tuning_duplicate=True", dup_z.get_extra(m._DUPLICATE, None), True)
        eq("X10：重推只禁默认 LLM", dup_z.call_llm, True)
        eq("X10：重推不 stop_event（不截断其它插件）", dup_z.is_stopped(), False)
        eq("X10：重推不重复到达记账、不开新桶", (arrivals_z, p39z.deb.open_buckets()), (["dup-z"], 0))
        other_z = _EvX(umo=umo_z, sender="u1", name="甲", mid="dup-z2", text="重复测试一", wake=True, timestamp=ts_b[1])
        await asyncio.wait_for(_drain(p39z.on_message(other_z)), 2.0)
        eq("X10：不同 id 同文仍正常处理（到达记账 2 次）", arrivals_z, ["dup-z", "dup-z2"])
        ok("X10：不同 id 同文不标 duplicate", other_z.get_extra(m._DUPLICATE, None) is None)
        ok(
            "X10：不同 id 同文仍正常放行",
            other_z.message_str == "重复测试一" and other_z.call_llm is False,
        )
        ok(
            "X10：SeenMessages 的 TTL/容量语义未变（同 id 仍判重）",
            p39z._seen.duplicate(umo_z, "dup-z", m.now_monotonic()) is True,
        )

        # 旧格式回退守门：v2 之外旧字段齐（旧 MG 仍能读）；旧格式快照已在上文覆盖
        eq(
            "B2：旧字段仍齐（message_str/_MERGED_COUNT/_MERGED_SPEAKERS/_LAST_MID）",
            (
                ev_b1.message_str,
                ev_b1.get_extra(m._MERGED_COUNT),
                ev_b1.get_extra(m._MERGED_SPEAKERS),
                ev_b1.get_extra(m._LAST_MID),
            ),
            ("甲：在吗\n甲：那个视频\n甲：帮我下一下", 3, 1, "bm3"),
        )

    asyncio.run(_test_2a_contract_flow())

    print("== 40. AUD-001 / AUD-011：开桶时的附件与点名 + 状态 TTL 清理 ==")

    # ── 40a. AUD-001：同人桶开着时，附件/卡片立刻放行旧桶且不并入；纯文本点名 boost ──
    async def _aud001_scene(umo: str, kind: str):
        p = _make_plug(_FakeProvider(high))
        p.deb = Debouncer(window=5.0, max_wait=8.0, dynamic=False)
        p._recent = {}
        p._msg_time = {}
        p._arrivals = {}
        holder = _EvX(
            umo=umo, sender="u1", name="甲", mid=f"a1-{kind}-h",
            text="旧句", wake=True,
        )
        active_calls: list = []
        orig_maybe_active = p._maybe_active

        async def _spy_active(event, *a, **k):
            active_calls.append(event.get_sender_id())
            return await orig_maybe_active(event, *a, **k)

        p._maybe_active = _spy_active
        t0 = m.now_monotonic()
        task = asyncio.create_task(_drain(p.on_message(holder)))
        for _ in range(200):
            if p.deb.is_open(umo, "u1"):
                break
            await asyncio.sleep(0.005)
        opened = p.deb.is_open(umo, "u1")
        if kind == "direct_text":
            comps: list = []
            text = "小助手在吗"
        elif kind == "direct_media":
            comps = [m.Plain("小助手帮我看看"), m.Image(file="x.jpg")]
            text = "小助手帮我看看"
        elif kind == "direct_card":
            comps = [
                m.Plain("小助手在吗"),
                m.Json(data={"meta": {"news": {
                    "title": "卡片标题", "desc": "摘要", "jumpUrl": "https://b23.tv/x",
                }}}),
            ]
            text = "小助手在吗"
        elif kind == "plain_card":
            comps = [
                m.Plain("看看这个卡片"),
                m.Json(data={"meta": {"news": {
                    "title": "卡片标题", "desc": "摘要", "jumpUrl": "https://b23.tv/x",
                }}}),
            ]
            text = "看看这个卡片"
        else:  # plain_media
            comps = [m.Plain("看看这个图"), m.Image(file="x.jpg")]
            text = "看看这个图"
        ev = _EvX(
            umo=umo, sender="u1", name="甲", mid=f"a1-{kind}-m",
            text=text, wake=False, components=comps,
        )
        await _drain(p.on_message(ev))
        released_quick = False
        try:
            await asyncio.wait_for(task, timeout=1.5)
            released_quick = True
        except asyncio.TimeoutError:
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001
                pass
        elapsed = m.now_monotonic() - t0
        return {
            "opened": opened,
            "released_quick": released_quick,
            "elapsed": elapsed,
            "active_calls": list(active_calls),
            "merged": ev.get_extra(m._MERGED_INTO, None),
            "call_llm": ev.call_llm,
            "wake_flag": ev.is_at_or_wake_command,
            "addr_hits": getattr(p, "_address_hits", 0),
            "holder_text": holder.message_str,
            "holder_count": holder.get_extra(m._MERGED_COUNT),
            "holder_eid": holder.get_extra(m._CT_EID, None),
            "ev_text": ev.message_str,
            "attached_images": sum(
                1 for c in ev.message_obj.message if isinstance(c, m.Image)
            ),
            "stats": dict(p._bucket_stats),
            "block": p._last_block_reason.get(umo, ""),
            "bucket_after": p.deb.open_buckets(),
        }

    a1_direct_media = asyncio.run(
        _aud001_scene("snowluma:GroupMessage:400011", "direct_media")
    )
    ok("AUD-001 点名+图片：holder 先开桶", a1_direct_media["opened"])
    ok(
        "AUD-001 点名+图片：旧桶立刻放行（不等 5s 窗口）",
        a1_direct_media["released_quick"] and a1_direct_media["elapsed"] < 1.5,
    )
    eq(
        "AUD-001 点名+图片：旧桶只含旧句（新句未并入）",
        (a1_direct_media["holder_text"], a1_direct_media["holder_count"]),
        ("旧句", None),
    )
    eq(
        "AUD-001 点名+图片：新事件不标 _MERGED_INTO、不压 LLM",
        (a1_direct_media["merged"], a1_direct_media["call_llm"]),
        (None, False),
    )
    ok(
        "AUD-001 点名+图片：进入 _maybe_active 并被点名路径放行",
        a1_direct_media["active_calls"] == ["u1"]
        and a1_direct_media["wake_flag"] is True
        and a1_direct_media["addr_hits"] == 1,
    )
    eq(
        "AUD-001 点名+图片：附件保留、文本未改写、桶结算一次放行",
        (
            a1_direct_media["attached_images"],
            a1_direct_media["ev_text"],
            a1_direct_media["bucket_after"],
            a1_direct_media["stats"].get("放行", 0),
        ),
        (1, "小助手帮我看看", 0, 1),
    )

    a1_direct_card = asyncio.run(
        _aud001_scene("snowluma:GroupMessage:400012", "direct_card")
    )
    ok(
        "AUD-001 点名+纯卡片：旧桶立刻放行且只含旧句",
        a1_direct_card["opened"]
        and a1_direct_card["released_quick"]
        and a1_direct_card["elapsed"] < 1.5
        and a1_direct_card["holder_text"] == "旧句"
        and a1_direct_card["holder_count"] is None,
    )
    ok(
        "AUD-001 点名+纯卡片：继续走非唤醒判断但按既有逻辑止步",
        a1_direct_card["active_calls"] == ["u1"]
        and a1_direct_card["wake_flag"] is False
        and "带卡片或附件" in a1_direct_card["block"],
    )
    eq(
        "AUD-001 点名+纯卡片：不并入旧桶、不标 _MERGED_INTO、不压 LLM",
        (
            a1_direct_card["merged"],
            a1_direct_card["call_llm"],
            a1_direct_card["addr_hits"],
            a1_direct_card["bucket_after"],
        ),
        (None, False, 0, 0),
    )

    a1_plain_card = asyncio.run(
        _aud001_scene("snowluma:GroupMessage:400013", "plain_card")
    )
    ok(
        "AUD-001 无点名卡片：旧桶立刻放行、只含旧句、事件不并入",
        a1_plain_card["opened"]
        and a1_plain_card["released_quick"]
        and a1_plain_card["holder_text"] == "旧句"
        and a1_plain_card["holder_count"] is None
        and a1_plain_card["merged"] is None,
    )
    ok(
        "AUD-001 无点名卡片：按既有逻辑止步且不压 LLM",
        a1_plain_card["active_calls"] == ["u1"]
        and a1_plain_card["wake_flag"] is False
        and "带卡片或附件" in a1_plain_card["block"]
        and a1_plain_card["call_llm"] is False,
    )

    a1_plain_media = asyncio.run(
        _aud001_scene("snowluma:GroupMessage:400014", "plain_media")
    )
    ok(
        "AUD-001 非点名附件：旧桶立刻放行、不并入、按既有逻辑止步",
        a1_plain_media["opened"]
        and a1_plain_media["released_quick"]
        and a1_plain_media["elapsed"] < 1.5
        and a1_plain_media["holder_text"] == "旧句"
        and a1_plain_media["holder_count"] is None
        and a1_plain_media["merged"] is None
        and a1_plain_media["active_calls"] == ["u1"]
        and a1_plain_media["wake_flag"] is False
        and "带卡片或附件" in a1_plain_media["block"]
        and a1_plain_media["call_llm"] is False,
    )

    a1_direct_text = asyncio.run(
        _aud001_scene("snowluma:GroupMessage:400015", "direct_text")
    )
    ok(
        "AUD-001 纯文本点名：旧桶立即到点（boosted，不等 5s 窗口）",
        a1_direct_text["opened"]
        and a1_direct_text["released_quick"]
        and a1_direct_text["elapsed"] < 1.5,
    )
    eq(
        "AUD-001 纯文本点名：并入旧桶（2 条）并标 _MERGED_INTO",
        (
            a1_direct_text["holder_count"],
            a1_direct_text["holder_text"],
            a1_direct_text["merged"],
        ),
        (2, "甲：旧句\n甲：小助手在吗", a1_direct_text["holder_eid"]),
    )
    ok(
        "AUD-001 纯文本点名：不进入 _maybe_active、不置唤醒位（行为同原碎片并入）",
        a1_direct_text["active_calls"] == []
        and a1_direct_text["call_llm"] is False
        and a1_direct_text["wake_flag"] is False
        and a1_direct_text["addr_hits"] == 0,
    )
    eq(
        "AUD-001 纯文本点名：桶结算一次放行、无残留桶",
        (a1_direct_text["stats"].get("放行", 0), a1_direct_text["bucket_after"]),
        (1, 0),
    )

    # ── 40b. AUD-011：_push_recent 过期裁剪 / 500 字截断 / 条数上限 ─────────
    p_r = _new_plug({"enabled": True, "active_reply": {"judge_context_count": 2}})
    p_r._recent = {}
    p_r._push_recent("g-r", "甲", "旧句", 1000.0)
    p_r._push_recent("g-r", "乙", "边界句", 1000.0 + m.RECENT_TTL)
    eq(
        "AUD-011：_push_recent 保留窗口内（含恰好 1800s）行",
        [r[2] for r in p_r._recent["g-r"]],
        ["旧句", "边界句"],
    )
    p_r._push_recent("g-r", "丙", "过期后新句", 1000.0 + m.RECENT_TTL + 0.1)
    eq(
        "AUD-011：_push_recent 丢超过 RECENT_TTL 的旧条目",
        [r[2] for r in p_r._recent["g-r"]],
        ["边界句", "过期后新句"],
    )
    p_r._push_recent("g-r", "甲", "长" * 600, 1000.0 + m.RECENT_TTL + 1.0)
    _long_row = p_r._recent["g-r"][-1]
    eq(
        "AUD-011：_push_recent 单条原文截到 500 字（超出加省略号）",
        (len(_long_row[2]), _long_row[2][-1], _long_row[2][:3]),
        (500, "…", "长长长"),
    )
    ok(
        "AUD-011：_push_recent 截断保留前 499 字原文",
        _long_row[2].startswith("长" * 499),
    )
    p_r2 = _new_plug({"enabled": True, "active_reply": {"judge_context_count": 2}})
    p_r2._recent = {}
    for _idx in range(35):
        p_r2._push_recent("g-limit", "甲", f"第{_idx}条", 5000.0)
    eq(
        "AUD-011：_push_recent 条数上限不变 max(20, judge_context_count*3)",
        len(p_r2._recent["g-limit"]),
        20,
    )
    eq(
        "AUD-011：_push_recent 超限只留最新 20 条",
        (p_r2._recent["g-limit"][0][2], p_r2._recent["g-limit"][-1][2]),
        ("第15条", "第34条"),
    )

    # ── 40c. AUD-011：build_snapshot 过滤过期 recent / last_other / last_judge，
    #         并触发 ActivityTracker prune；单条原文同样截断 ────────────────
    from astrbot_plugin_chat_tuning.core.persist import (
        STATE_VERSION as _SV,
        build_snapshot as _buildP,
    )

    _snap_now = 10000.0
    _act_s = ActivityTracker(scales=((30.0, 1.0), (300.0, 0.3)))
    _act_s.touch("g-old", _snap_now - 1000.0)  # 超过 300*2=600 → 过期
    _act_s.touch("g-keep", _snap_now - 100.0)
    _snap_f = _buildP(
        _Clock(),
        now=_snap_now,
        deb=Debouncer(),
        activity=_act_s,
        gate=ReplyGate(min_interval=0, cooldown=0),
        recent={
            "g-old": [(_snap_now - 1800.1, "甲", "过期", {})],
            "g-mix": [
                (_snap_now - 1801.0, "甲", "过期句", {}),
                (_snap_now - 1800.0, "乙", "边界句", {"at": True}),
                (_snap_now - 10.0, "丙", "长" * 600, {}),
            ],
            "g-empty": [],
        },
        last_judge={
            "j-old": _snap_now - 3601.0,
            "j-keep": _snap_now - 3600.0,
            "j-zero": 0.0,
        },
        last_other={
            "o-old": _snap_now - 1801.0,
            "o-keep": _snap_now - 1800.0,
        },
    )
    ok(
        "AUD-011：快照 recent 不写空/全过期会话",
        "g-old" not in _snap_f["recent"] and "g-empty" not in _snap_f["recent"],
    )
    eq(
        "AUD-011：快照 recent 过滤过期行并截断超长原文",
        [r[2] for r in _snap_f["recent"]["g-mix"]],
        ["边界句", "长" * 499 + "…"],
    )
    eq(
        "AUD-011：快照 recent 仍保留指向标记",
        _snap_f["recent"]["g-mix"][0][3].get("at"),
        True,
    )
    eq(
        "AUD-011：快照 last_judge 过滤超过 3600s 的",
        sorted(_snap_f["last_judge"].keys()),
        ["j-keep"],
    )
    eq(
        "AUD-011：快照 last_other 过滤超过 1800s 的",
        sorted(_snap_f.get("last_other", {}).keys()),
        ["o-keep"],
    )
    eq(
        "AUD-011：快照导出时 activity 已 prune 过期会话",
        sorted(_snap_f["activity"].keys()),
        ["g-keep"],
    )
    ok(
        "AUD-011：activity prune 同时删掉内存里的过期会话键",
        "g-old" not in _act_s._stamps,
    )

    # ── 40d. AUD-011：ActivityTracker.touch/prune/snapshot(now) ────────────
    tr_a = ActivityTracker(scales=((30.0, 1.0), (300.0, 0.3)))
    tr_a.touch("g", 1000.0)
    tr_a.touch("g", 1000.0 + 601.0)  # 旧的 1000.0 超过 300*2=600 → 过期
    eq(
        "AUD-011：ActivityTracker.touch 顺手裁掉本会话过期戳",
        len(tr_a._stamps.get("g", [])),
        1,
    )
    tr_a.touch("g2", 1000.0)
    tr_a.touch("g3", 1600.0)
    tr_a.prune(1601.0)
    ok(
        "AUD-011：ActivityTracker.prune 删过期戳并删空会话键",
        tr_a._stamps.get("g2") is None
        and len(tr_a._stamps.get("g", [])) == 1
        and len(tr_a._stamps.get("g3", [])) == 1,
    )
    _snap_old_sig = tr_a.snapshot(_Clock())
    ok(
        "AUD-011：ActivityTracker.snapshot(clock) 旧签名兼容",
        "g" in _snap_old_sig and "g3" in _snap_old_sig,
    )
    tr_b = ActivityTracker(scales=((30.0, 1.0), (300.0, 0.3)))
    tr_b.touch("g-old", 100.0)
    tr_b.touch("g-keep", 990.0)
    _snap_b = tr_b.snapshot(_Clock(), now=1000.0)
    ok(
        "AUD-011：ActivityTracker.snapshot(clock, now) 先 prune 再导出",
        "g-old" not in _snap_b
        and "g-keep" in _snap_b
        and "g-old" not in tr_b._stamps,
    )

    # ── 40e. AUD-011：插件 _prune_ephemeral_state 各字典清理 + LRU + 限频 ────
    p_ep = _new_plug({"enabled": True})
    _now_ep = 50000.0
    p_ep._last_other = {"old": _now_ep - 1800.1, "keep": _now_ep - 1800.0}
    p_ep._msg_time = {"old": _now_ep - 1801.0, "keep": _now_ep - 10.0}
    p_ep._last_judge = {"old": _now_ep - 3601.0, "keep": _now_ep - 3600.0}
    p_ep._last_poke = {"old": _now_ep - 301.0, "keep": _now_ep - 300.0}
    p_ep._dry_run_at = {"old": _now_ep - 61.0, "keep": _now_ep - 60.0}
    p_ep._arrivals = {
        "mix": [_now_ep - 1801.0, _now_ep - 1800.0, _now_ep - 5.0],
        "empty": [_now_ep - 5000.0],
    }
    p_ep._recent = {
        "old": [(_now_ep - 1801.0, "甲", "过期", {})],
        "mix": [
            (_now_ep - 1801.0, "甲", "过期", {}),
            (_now_ep - 10.0, "乙", "保留", {}),
        ],
        "empty": [],
    }
    for _idx in range(205):
        p_ep._last_block_reason[f"u{_idx}"] = f"原因{_idx}"
    p_ep._prune_ephemeral_state(_now_ep)
    eq("AUD-011：清理 _last_other 超 1800s", sorted(p_ep._last_other), ["keep"])
    eq("AUD-011：清理 _msg_time 超 1800s", sorted(p_ep._msg_time), ["keep"])
    eq("AUD-011：清理 _last_judge 超 3600s", sorted(p_ep._last_judge), ["keep"])
    eq("AUD-011：清理 _last_poke 超 300s", sorted(p_ep._last_poke), ["keep"])
    eq("AUD-011：清理 _dry_run_at 超 60s", sorted(p_ep._dry_run_at), ["keep"])
    eq(
        "AUD-011：清理 _arrivals 只留 1800s 窗口内、空列表删键",
        (p_ep._arrivals.get("mix"), "empty" in p_ep._arrivals),
        ([_now_ep - 1800.0, _now_ep - 5.0], False),
    )
    eq(
        "AUD-011：清理 _recent 过期行、空桶删键",
        (
            p_ep._recent.get("old"),
            p_ep._recent.get("empty"),
            [r[2] for r in p_ep._recent.get("mix", [])],
        ),
        (None, None, ["保留"]),
    )
    eq(
        "AUD-011：_last_block_reason 只保留最近 200 个会话",
        (
            len(p_ep._last_block_reason),
            "u0" in p_ep._last_block_reason,
            "u4" in p_ep._last_block_reason,
            "u5" in p_ep._last_block_reason,
        ),
        (200, False, False, True),
    )

    p_ep._last_other = {"stale": _now_ep - 5000.0}
    p_ep._prune_ephemeral_state(_now_ep + 30.0)
    ok(
        "AUD-011：入口清理限频 60s 内不重复执行",
        "stale" in p_ep._last_other,
    )
    p_ep._prune_ephemeral_state(_now_ep + 60.0)
    ok(
        "AUD-011：超过 60s 后再次清理",
        "stale" not in p_ep._last_other,
    )

    p_lru = _new_plug({"enabled": True})
    p_lru._last_block_reason = {}
    for _idx in range(201):
        p_lru._note_block(f"u{_idx}", f"原因{_idx}")
    p_lru._note_block("u0", "最旧会话更新了原因")
    p_lru._prune_ephemeral_state(_now_ep)
    ok(
        "AUD-011：_last_block_reason LRU 上限 200（最近更新的最旧会话保留）",
        len(p_lru._last_block_reason) == 200
        and "u0" in p_lru._last_block_reason
        and "u1" not in p_lru._last_block_reason
        and p_lru._last_block_reason.get("u0") == "最旧会话更新了原因",
    )

    plug_bare = m.ChatTuningPlugin.__new__(m.ChatTuningPlugin)
    plug_bare._last_other = {"old": 0.0, "keep": 1000.0}
    try:
        plug_bare._prune_ephemeral_state(2000.0)
        _bare_ok = True
    except Exception:  # noqa: BLE001
        _bare_ok = False
    ok(
        "AUD-011：__new__ 构造（缺多数属性）清理不抛异常",
        _bare_ok
        and "old" not in plug_bare._last_other
        and "keep" in plug_bare._last_other,
    )

    p_on = _deb_plug(window=0.05, max_wait=0.2, dynamic=False)
    p_on._last_other = {"stale": m.now_monotonic() - 5000.0}
    _ev_on = _EvX(
        umo="snowluma:GroupMessage:400016", sender="u1", name="甲",
        mid="on-prune", text="在吗", wake=True,
    )
    asyncio.run(_drain(p_on.on_message(_ev_on)))
    ok(
        "AUD-011：on_message 入口触发限频清理",
        "stale" not in p_on._last_other
        and isinstance(getattr(p_on, "_last_ephemeral_prune", None), float),
    )

    # ── 40f. AUD-011：启动清理状态目录遗留 .tmp-*.json ──────────────────────
    _tmp_clean = _mk_tmpdir("ct_tmpclean")
    try:
        _rt_clean = _tmp_clean / "runtime.json"
        _rt_clean.write_text(
            _json.dumps({"version": _SV, "recent": {}}), encoding="utf-8"
        )
        (_tmp_clean / ".tmp-abc.json").write_text("{}", encoding="utf-8")
        (_tmp_clean / ".tmp-def.json").write_text("{}", encoding="utf-8")
        (_tmp_clean / ".tmp-note.txt").write_text("x", encoding="utf-8")
        (_tmp_clean / "other.tmp-keep.json").write_text("x", encoding="utf-8")
        _p_clean = _new_plug({"enabled": True})
        _p_clean._state_path = _rt_clean
        _p_clean._restore_state()
        ok(
            "AUD-011：启动清理状态目录遗留 .tmp-*.json",
            not list(_tmp_clean.glob(".tmp-*.json")),
        )
        ok(
            "AUD-011：启动清理不误删其他文件",
            (_tmp_clean / ".tmp-note.txt").exists()
            and (_tmp_clean / "other.tmp-keep.json").exists()
            and _rt_clean.exists(),
        )
    finally:
        import shutil as _shutil_clean

        _shutil_clean.rmtree(_tmp_clean, ignore_errors=True)

    # ── v0.7.3：DELTA-01/02/03/04/05/18 回归 ────────────────────────────────
    print("== 44. v0.7.3 核心缺陷修复回归 ==")
    # 1) DELTA-01：星期映射 0=周一..6=周日
    import json as _json73
    import time as _time73
    from astrbot.core.provider.entities import ProviderRequest as _PR73
    _p_wd = m.ChatTuningPlugin(None, {"enabled": True, "group_rules": {"enable": False}, "identity": {"enable": False}})
    _orig_localtime = m.time.localtime
    try:
        for _wday, _expect_wd in enumerate(("周一", "周二", "周三", "周四", "周五", "周六", "周日")):
            _ts_struct = _time73.struct_time((2027, 1, 4 + _wday, 10, 30, 0, _wday, 4 + _wday, -1))
            m.time.localtime = lambda *_a, _s=_ts_struct: _s
            _ev_wd = _EvX(umo="g-wd", sender="u1", name="甲", mid=f"wd-{_wday}", text="早", wake=True)
            _req_wd = _PR73(prompt="早")
            asyncio.run(_p_wd.inject_context(_ev_wd, _req_wd))
            _parts_txt = " ".join(str(getattr(pt, "text", "")) for pt in _req_wd.extra_user_content_parts)
            contains(f"DELTA-01：tm_wday={_wday} 注入 {_expect_wd}", _parts_txt, f"现在是 {_expect_wd} 10:30")
    finally:
        m.time.localtime = _orig_localtime

    # 2) DELTA-02：commit_sent_reply 在 result=None / 非 LLM / 空链时释放 ReplyGate 预占
    for _case_name, _res_obj in (
        ("result为None", None),
        ("非LLM结果", type("_NonLlm", (), {"chain": [m.Plain(text="hi")], "is_llm_result": lambda self: False})()),
        ("空链", type("_EmptyLlm", (), {"chain": [], "is_llm_result": lambda self: True})()),
    ):
        _p_rg = _make_plug(_FakeProvider(high))
        _umo_rg = f"g-rg-{_case_name}"
        _p_rg._recent = {_umo_rg: [(1000.0, "甲", "在聊游戏", {})]}
        _p_rg.thread = ThreadTracker()
        _ev_rg = _EvX(umo=_umo_rg, sender="u1", name="甲", mid=f"rg-{_case_name}", text="这个游戏真好玩", wake=False)
        asyncio.run(_p_rg._maybe_active(_ev_rg, _umo_rg, "这个游戏真好玩", 1000.0, None))
        ok(f"DELTA-02({_case_name})：交付后已预占", "待发" in _p_rg.gate.block_reason(_umo_rg, m.now_monotonic(), ignore_cooldown=True, min_interval=0))
        _ev_rg._result = _res_obj
        asyncio.run(_after_sent(_p_rg, _ev_rg))
        eq(
            f"DELTA-02({_case_name})：after_message_sent 立即释放预占",
            _p_rg.gate.block_reason(_umo_rg, m.now_monotonic(), ignore_cooldown=True, min_interval=0),
            "",
        )

    # 3) DELTA-03：humanize_reply 延迟期间进入静默期 → 清空 chain 并回滚预占
    _p_hum = _make_plug(_FakeProvider(high))
    _p_hum.config["humanize"] = {"enable": True, "group_only": True, "split_long": False, "typing_min_ms": 100, "typing_max_ms": 100}
    _umo_hum = "g-hum-mute"
    _p_hum._recent = {_umo_hum: [(1000.0, "甲", "在聊游戏", {})]}
    _ev_hum = _EvX(umo=_umo_hum, sender="u1", name="甲", mid="hum-1", text="这个游戏真好玩", wake=False)
    asyncio.run(_p_hum._maybe_active(_ev_hum, _umo_hum, "这个游戏真好玩", 1000.0, None))
    _ev_hum._result = _ResFake("这是一句拟人化延迟测试回复")

    async def _sleep_and_mute(_sec: float) -> None:
        _p_hum.presence.note_mute(_umo_hum, m.now_monotonic())

    _p_hum._sleep = _sleep_and_mute
    asyncio.run(_p_hum.humanize_reply(_ev_hum))
    eq("DELTA-03：humanize 延迟期被闭嘴后清空 chain", _ev_hum._result.chain, [])
    eq(
        "DELTA-03：humanize 延迟期被闭嘴后释放 ReplyGate 预占",
        _p_hum.gate.block_reason(_umo_hum, m.now_monotonic(), ignore_cooldown=True, min_interval=0),
        "",
    )

    # 4) DELTA-04：管理员闭嘴立即取消在途候选且不并入候选
    _p_mc = m.ChatTuningPlugin(None, {"enabled": True, "participation": {"enable": True, "mute_words": "闭嘴"}})
    _umo_mc = "g-mute-cand"
    _cand_mc = m._Candidate(
        key=(_umo_mc, "u_admin"),
        token="c-mc",
        holder_eid="mc-0",
        event=None,
        sender_id="u_admin",
        sender_name="管理",
        items=[("管理", "聊两句")],
        stage="judging",
        opened_at=m.now_monotonic(),
    )
    _p_mc._candidates[(_umo_mc, "u_admin")] = _cand_mc
    _ev_mc = _EvX(umo=_umo_mc, sender="u_admin", name="管理", mid="mc-1", text="闭嘴", wake=True)
    _ev_mc.role = "admin"
    _ev_mc.is_admin = lambda: True

    async def _run_mc():
        async for _ in _p_mc.on_message(_ev_mc):
            pass

    asyncio.run(_run_mc())
    ok("DELTA-04：管理员闭嘴立即取消在途候选", _cand_mc.cancelled is True and _cand_mc.settled is True)
    ok(
        "DELTA-04：管理员闭嘴压制本条回复且不并入候选、不 stop_event（AUD-038）",
        _ev_mc.stopped is False
        and _ev_mc.call_llm is True
        and _ev_mc.is_at_or_wake_command is False,
    )
    ok("DELTA-04：管理员闭嘴写入静默期", _p_mc.presence.muted_left(_umo_mc, m.now_monotonic()) > 0)

    # 5) DELTA-05：Presence/ThreadTracker/ReplyGate snapshot(clock, now) 裁剪过期项 + Clock 防漂移
    from astrbot_plugin_chat_tuning.core.persist import Clock as _Clock73
    _c73 = _Clock73()
    _now73 = m.now_monotonic()
    _pr73 = Presence(mute_minutes=1.0)
    _pr73.note_mute("g-old", _now73 - 120.0)
    _pr73.note_mute("g-live", _now73 - 10.0)
    _pr_snap = _pr73.snapshot(_c73, now=_now73)
    eq("DELTA-05：Presence.snapshot(clock, now) 裁掉过期静音", sorted(_pr_snap["muted"].keys()), ["g-live"])

    _th73 = ThreadTracker(ttl_seconds=60.0)
    _th73.note_bot("g-old", _now73 - 120.0, "旧话题")
    _th73.note_bot("g-live", _now73 - 10.0, "新话题")
    _th_snap = _th73.snapshot(_c73, now=_now73)
    eq("DELTA-05：ThreadTracker.snapshot(clock, now) 裁掉过期话题", sorted(_th_snap.keys()), ["g-live"])

    _gt73 = ReplyGate(min_interval=10.0, cooldown=60.0)
    _gt73.note_reply("g-old", _now73 - 120.0)
    _gt73.note_reply("g-live", _now73 - 10.0)
    _gt_snap = _gt73.snapshot(_c73, now=_now73)
    eq("DELTA-05：ReplyGate.snapshot(clock, now) 裁掉已过冷却会话", sorted(_gt_snap.keys()), ["g-live"])

    _orig_wall_t = _time73.time
    try:
        _time73.time = lambda: 2_000_000_000.0
        _w_jump = _c73.wall(_time73.monotonic())
    finally:
        _time73.time = _orig_wall_t
    ok("DELTA-05：Clock.wall 跟随实时墙钟（不因构造期 offset 漂移）", abs(_w_jump - 2_000_000_000.0) < 1.0)

    # 6) DELTA-18：threshold_low/high 代码默认与 schema 一致
    _schema73 = _json73.loads((PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8"))
    _ar_items = _schema73["active_reply"]["items"]
    eq(
        "DELTA-18：DEFAULT_THRESHOLD_LOW 与 schema 一致",
        m.DEFAULT_THRESHOLD_LOW,
        _ar_items["threshold_low"]["default"],
    )
    eq(
        "DELTA-18：DEFAULT_THRESHOLD_HIGH 与 schema 一致",
        m.DEFAULT_THRESHOLD_HIGH,
        _ar_items["threshold_high"]["default"],
    )
    eq(
        "DELTA-18：dynamic_threshold 缺省低/高阈值与 schema 一致",
        (dynamic_threshold(0.6, 0.0, enable=True), dynamic_threshold(0.6, 1.0, enable=True)),
        (0.56, 0.61),
    )

    # ── v0.7.4：AUD-038 / AUD-051 / AUD-113 回归 ─────────────────────────────
    print("== 45. v0.7.4 审计修复回归（AUD-038 / AUD-051 / AUD-113） ==")

    # 1) AUD-038：静默期 @ 带分享卡片/视频时不 stop_event，下游被动记录可执行，
    #    同时压制本轮 LLM 回复（call_llm=True 且 is_at_or_wake_command=False），
    #    并保持 AgentWakeupEvent 静默期仍 stop_event。
    async def _aud038_pipeline_case():
        p = _make_plug(_FakeProvider(high))
        p.config["participation"]["mute_at_penetrate"] = False
        umo = "snowluma:GroupMessage:1000000001"
        p.presence.note_mute(umo, m.now_monotonic())
        deb_called = []

        async def _spy_deb(*a, **k):
            deb_called.append(True)

        p._debounce = _spy_deb

        # 构造带分享卡片与视频组件的 @ 消息（占位号）
        card_comp = m.Json(data={"prompt": "[QQ小程序]测试卡片"})
        video_comp = m.Video(file="sample.mp4")
        ev = _EvX(
            umo=umo,
            sender="1000000002",
            mid="aud038-card-1",
            text="看看这个视频",
            wake=True,
            components=[card_comp, video_comp],
        )

        await _drain(p.on_message(ev))

        # 模拟 AstrBot ProcessStage：仅当 not event.is_stopped() 才运行下游 handler
        downstream = {"mg_buffered": False, "lp_pending": False, "lp_woke_llm": False, "mm_video_pending": False}
        if not ev.is_stopped():
            # MG(90)：只要事件没被 stop 且没标 _MERGED_INTO/_DUPLICATE，就会缓冲
            if not ev.get_extra("_chat_tuning_merged_into") and not ev.get_extra("_chat_tuning_duplicate"):
                downstream["mg_buffered"] = True
            # LP(50)：无条件记录 pending；仅当 is_at_or_wake_command 为真才唤醒 LLM
            downstream["lp_pending"] = True
            downstream["lp_woke_llm"] = bool(ev.is_at_or_wake_command)
            # MM(40)：仅当 not is_at_or_wake_command 才记录未触发 LLM 的视频 pending
            if not ev.is_at_or_wake_command:
                downstream["mm_video_pending"] = True

        # 模拟 ProcessStage LLM gate：`not event.is_stopped() and event.is_at_or_wake_command and not event.call_llm`
        would_call_default_llm = (
            not ev.is_stopped()
            and bool(ev.is_at_or_wake_command)
            and not bool(ev.call_llm)
        )
        return ev, deb_called, downstream, would_call_default_llm

    _ev38, _deb38, _ds38, _llm38 = asyncio.run(_aud038_pipeline_case())
    eq("AUD-038：静默期 @ 不调用 stop_event", _ev38.is_stopped(), False)
    eq("AUD-038：静默期 @ 压制默认 LLM（call_llm=True）", _ev38.call_llm, True)
    eq("AUD-038：静默期 @ 清除唤醒位（is_at_or_wake_command=False）", _ev38.is_at_or_wake_command, False)
    eq("AUD-038：静默期 @ 不进入防抖", _deb38, [])
    eq("AUD-038：下游 memory_growth 仍可入缓冲", _ds38["mg_buffered"], True)
    eq("AUD-038：下游 link_parse 仍可记 pending", _ds38["lp_pending"], True)
    eq("AUD-038：下游 link_parse 不会在静默期唤醒 LLM", _ds38["lp_woke_llm"], False)
    eq("AUD-038：下游 media_memory 仍可记视频 pending", _ds38["mm_video_pending"], True)
    eq("AUD-038：AstrBot ProcessStage 不会触发默认 LLM", _llm38, False)

    # AUD-038：防抖等待期间进入静默期（_wait_window / 放行前复查）同样不 stop_event 且清唤醒位
    async def _aud038_wait_mute_case():
        p = _make_plug(_FakeProvider(high))
        p.config["debounce"] = {"enable": True, "window_ms": 2000, "max_wait_ms": 4000, "dynamic": False}
        p.deb = Debouncer(window=2.0, max_wait=4.0, dynamic=False)
        umo = "snowluma:GroupMessage:1000000003"
        ev = _EvX(umo=umo, sender="1000000002", mid="aud038-wait-1", text="在吗", wake=True)
        task = asyncio.create_task(_drain(p.on_message(ev)))
        await asyncio.sleep(0.05)
        p.presence.note_mute(umo, m.now_monotonic())
        await task
        return ev

    _ev38_wait = asyncio.run(_aud038_wait_mute_case())
    eq("AUD-038：防抖等待遇静默不 stop_event", _ev38_wait.is_stopped(), False)
    eq("AUD-038：防抖等待遇静默压制默认 LLM", _ev38_wait.call_llm, True)
    eq("AUD-038：防抖等待遇静默清除唤醒位", _ev38_wait.is_at_or_wake_command, False)

    # 2) AUD-051：全仓日志脱敏（群号/私聊 QQ/判官原始输出/凭据/孤儿 holder）
    class _FakeLogger:
        def __init__(self) -> None:
            self.records: list[tuple[str, str]] = []

        def _fmt(self, msg, args) -> str:
            text = str(msg)
            if args:
                try:
                    text = text % args
                except Exception:  # noqa: BLE001
                    text = f"{text} {args}"
            return text

        def debug(self, msg, *args, **kwargs) -> None:
            self.records.append(("DEBUG", self._fmt(msg, args)))

        def info(self, msg, *args, **kwargs) -> None:
            self.records.append(("INFO", self._fmt(msg, args)))

        def warning(self, msg, *args, **kwargs) -> None:
            self.records.append(("WARNING", self._fmt(msg, args)))

        def error(self, msg, *args, **kwargs) -> None:
            self.records.append(("ERROR", self._fmt(msg, args)))

    def _with_fake_logger(fn):
        rec = _FakeLogger()
        orig = m.logger
        m.logger = rec
        try:
            res = fn(rec)
            return res, rec.records
        finally:
            m.logger = orig

    # 2a) 群聊 + 私聊日志不得泄露完整 QQ/群号（占位号 1000000001 / 1000000002）
    def _case_mask_logs(rec):
        p = _make_plug(_FakeProvider(high))
        p.config["debounce"] = {"enable": True, "window_ms": 20, "max_wait_ms": 40, "dynamic": False, "private_chat": True}
        p.deb = Debouncer(window=0.02, max_wait=0.04, dynamic=False)
        umo_g = "snowluma:GroupMessage:1000000001"
        umo_p = "snowluma:FriendMessage:1000000002"
        p.presence.note_mute(umo_g, m.now_monotonic())
        ev_g = _EvX(umo=umo_g, sender="1000000005", mid="aud051-g1", text="在吗", wake=True)
        ev_p = _EvX(umo=umo_p, sender="1000000002", mid="aud051-p1", text="私聊测试", wake=True, group=False)
        asyncio.run(_drain(p.on_message(ev_g)))
        asyncio.run(_drain(p.on_message(ev_p)))
        # 孤儿窗口告警里的 holder（含完整 UMO）也必须打码
        p.deb.open(umo_g, "旧消息", f"{umo_g}|999999999", m.now_monotonic() - 100.0, "甲", sender_id="1000000005")
        p.presence.clear_mute(umo_g)
        ev_orphan = _EvX(umo=umo_g, sender="1000000005", mid="aud051-o1", text="新消息", wake=True)
        asyncio.run(_drain(p.on_message(ev_orphan)))
        return True

    _, _logs51_id = _with_fake_logger(_case_mask_logs)
    _joined51_id = "\n".join(msg for _, msg in _logs51_id)
    ok("AUD-051：日志中有脱敏群标识 [群10****01]", "[群10****01]" in _joined51_id)
    ok("AUD-051：日志中有脱敏私聊标识 [私10****02]", "[私10****02]" in _joined51_id)
    ok("AUD-051：日志不泄露完整群号 1000000001", "1000000001" not in _joined51_id)
    ok("AUD-051：日志不泄露完整私聊 QQ 1000000002", "1000000002" not in _joined51_id)
    ok("AUD-051：日志不泄露发送者 QQ 1000000005", "1000000005" not in _joined51_id)
    ok("AUD-051：孤儿窗口 holder 不泄露原号 999999999", "999999999" not in _joined51_id)

    # 2b) 判官输出无法解析：模型原文不进日志、不进 _last_block_reason、不进 /调优状态
    _secret_raw = "机密聊天原文_SECRET_RAW_BODY_1000000009 Bearer supersecret_tok_987654"

    def _case_judge_parse_fail(rec):
        p = _make_plug(_FakeProvider(_secret_raw))
        umo = "snowluma:GroupMessage:1000000001"
        ev = _EvX(umo=umo, sender="1000000002", mid="aud051-j1", text="这个游戏好好玩啊", wake=False)
        p._recent[umo] = [
            (m.now_monotonic() - 10.0, "甲", "最近在玩什么", {"hm": "10:00"}),
            (m.now_monotonic() - 5.0, "乙", "这个游戏好好玩啊", {"hm": "10:01"}),
        ]
        asyncio.run(p._maybe_active(ev, umo, "这个游戏好好玩啊", m.now_monotonic()))
        ev_admin = _EvX(umo=umo, sender="1000000002", mid="aud051-st", text="/调优状态", admin=True, wake=True)
        out = []

        async def _run_status():
            async for res in p.status_command(ev_admin):
                out.append(str(res))

        asyncio.run(_run_status())
        return p._last_block_reason.get(umo, ""), "\n".join(out)

    (_br51, _st51), _logs51_parse = _with_fake_logger(_case_judge_parse_fail)
    _joined51_parse = "\n".join(msg for _, msg in _logs51_parse)
    ok("AUD-051：判官解析失败 reason 只含 len 与 sha1", "判断输出无法解析" in _br51 and "len=" in _br51 and "sha1=" in _br51)
    ok("AUD-051：判官解析失败原文不进 block_reason", "SECRET_RAW_BODY" not in _br51 and "1000000009" not in _br51 and "supersecret" not in _br51)
    ok("AUD-051：判官解析失败原文不进 /调优状态", "SECRET_RAW_BODY" not in _st51 and "1000000009" not in _st51)
    ok("AUD-051：判官解析失败原文不进日志", "SECRET_RAW_BODY" not in _joined51_parse and "1000000009" not in _joined51_parse and "supersecret" not in _joined51_parse)

    # 2c) 判官异常含凭据与 QQ + 判官 JSON reason 含 QQ/token：一律脱敏
    def _case_judge_exc_and_reason(rec):
        umo = "snowluma:GroupMessage:1000000001"
        p_exc = _make_plug(
            _FakeProvider(
                RuntimeError("HTTP 401 Authorization: Bearer sk_test_secret_123456 token=9988776655 qq=1000000008")
            )
        )
        p_exc._recent[umo] = [
            (m.now_monotonic() - 10.0, "甲", "hello", {"hm": "10:00"}),
            (m.now_monotonic() - 5.0, "乙", "聊聊这个游戏吧", {"hm": "10:01"}),
        ]
        ev1 = _EvX(umo=umo, sender="1000000002", mid="aud051-e1", text="聊聊这个游戏吧", wake=False)
        asyncio.run(p_exc._maybe_active(ev1, umo, "聊聊这个游戏吧", m.now_monotonic()))

        raw_with_qq = (
            '{"relevance": 9, "willingness": 9, "social": 8, "timing": 8, '
            '"continuity": 8, "must": false, "grounded": true, "adds": true, '
            '"reason": "用户 1000000007 带 token=my_secret_val 在聊游戏"}'
        )
        p_ok = _make_plug(_FakeProvider(raw_with_qq))
        p_ok._recent[umo] = list(p_exc._recent[umo])
        ev2 = _EvX(umo=umo, sender="1000000002", mid="aud051-e2", text="聊聊这个游戏吧", wake=False)
        asyncio.run(p_ok._maybe_active(ev2, umo, "聊聊这个游戏吧", m.now_monotonic()))
        return p_exc._last_block_reason.get(umo, "")

    _br51_exc, _logs51_exc = _with_fake_logger(_case_judge_exc_and_reason)
    _joined51_exc = "\n".join(msg for _, msg in _logs51_exc)
    ok(
        "AUD-051：判官异常日志打码 Authorization/token/QQ",
        "sk_test_secret_123456" not in _joined51_exc
        and "9988776655" not in _joined51_exc
        and "1000000008" not in _joined51_exc
        and "Authorization: ***" in _joined51_exc,
    )
    ok(
        "AUD-051：判官异常 block_reason 不含明文凭据与 QQ",
        "sk_test_secret_123456" not in _br51_exc
        and "9988776655" not in _br51_exc
        and "1000000008" not in _br51_exc,
    )
    ok(
        "AUD-051：判官 JSON reason 里的 QQ 与 token 在日志中脱敏",
        "1000000007" not in _joined51_exc
        and "my_secret_val" not in _joined51_exc
        and "10****07" in _joined51_exc,
    )

    # 3) AUD-113：高频每消息未接话降级为 DEBUG（0 条 INFO），关键动作与熔断保持 INFO/WARNING
    def _case_aud113_noise(rec):
        umo = "snowluma:GroupMessage:1000000001"
        now = m.now_monotonic()
        base_recent = [(now - 5.0, "甲", "今天天气不错", {"hm": "10:00"}), (now - 2.0, "乙", "吃啥好呢", {"hm": "10:01"})]
        raw_ungrounded = (
            '{"relevance": 9, "willingness": 9, "social": 8, "timing": 8, '
            '"continuity": 8, "must": false, "grounded": false, "adds": true, "reason": "没看清"}'
        )
        p1 = _make_plug(_FakeProvider(low))
        p1._recent[umo] = list(base_recent)
        p2 = _make_plug(_FakeProvider(low))
        p2._recent[umo] = list(base_recent)
        p3 = _make_plug(_FakeProvider(raw_ungrounded))
        p3._recent[umo] = list(base_recent)
        p4 = _make_plug(_FakeProvider(high))
        p4._recent[umo] = list(base_recent)
        p4.gate.note_reply(umo, now + 15)
        p5 = _make_plug(_FakeProvider(high))
        p5._recent[umo] = list(base_recent)
        p5._judge_inflight = {umo: now + 25}
        # 清掉构造期启动配置审阅日志，只测每消息处理路径本身。
        rec.records.clear()

        # 3a) 预筛失败（空文本/纯符号）→ 0 INFO
        asyncio.run(p1._maybe_active(_EvX(umo=umo, sender="1000000002", mid="n1", text="..."), umo, "...", now))
        # 3b) 粗筛失败（太短）→ 0 INFO
        asyncio.run(p1._maybe_active(_EvX(umo=umo, sender="1000000002", mid="n2", text="嗯"), umo, "嗯", now + 1))
        # 3c) 判官低分不接 → 0 INFO
        asyncio.run(p2._maybe_active(_EvX(umo=umo, sender="1000000002", mid="n3", text="吃啥好呢今晚"), umo, "吃啥好呢今晚", now + 2))
        # 3d) 判官 grounded=false 不接 → 0 INFO
        asyncio.run(p3._maybe_active(_EvX(umo=umo, sender="1000000002", mid="n4", text="这个怎么弄啊"), umo, "这个怎么弄啊", now + 10))
        # 3e) 频率闸门冷却拦截 → 0 INFO
        asyncio.run(p4._maybe_active(_EvX(umo=umo, sender="1000000002", mid="n5", text="这个游戏真好玩啊"), umo, "这个游戏真好玩啊", now + 20))
        # 3f) 判官在途跳过 → 0 INFO
        asyncio.run(p5._maybe_active(_EvX(umo=umo, sender="1000000002", mid="n6", text="这个游戏真好玩啊"), umo, "这个游戏真好玩啊", now + 26))

        return (
            p1._bucket_stats.get("判官不接", 0),
            p2._bucket_stats.get("判官不接", 0),
            p3._bucket_stats.get("判官不接", 0),
            p4._bucket_stats.get("判官不接", 0),
            p5._bucket_stats.get("判官不接", 0),
        )

    _stats113, _logs113_noise = _with_fake_logger(_case_aud113_noise)
    _info113_noise = [msg for lvl, msg in _logs113_noise if lvl == "INFO"]
    _warn113_noise = [msg for lvl, msg in _logs113_noise if lvl == "WARNING"]
    _debug113_noise = [msg for lvl, msg in _logs113_noise if lvl == "DEBUG"]
    eq("AUD-113：常规未接话路径 0 条 INFO", _info113_noise, [])
    eq("AUD-113：常规未接话路径 0 条 WARNING", _warn113_noise, [])
    ok("AUD-113：常规未接话路径保留 DEBUG 追踪", any("[桶结算]" in msg and "判官不接" in msg for msg in _debug113_noise))
    eq("AUD-113：_bucket_stats 判官不接计数仍准确累计", _stats113, (2, 1, 1, 1, 1))

    # 3g) 关键动作（主动接话放行 / 取消）保持 INFO；熔断 3 连败保持 WARNING，熔断期不刷 INFO
    def _case_aud113_important(rec):
        umo = "snowluma:GroupMessage:1000000001"
        now = m.now_monotonic()
        p_go = _make_plug(_FakeProvider(high))
        p_go._recent[umo] = [(now - 5.0, "甲", "在玩什么", {"hm": "10:00"}), (now - 2.0, "乙", "这个游戏超好玩", {"hm": "10:01"})]
        ev_go = _EvX(umo=umo, sender="1000000002", mid="imp-1", text="这个游戏超好玩啊", wake=False)
        asyncio.run(p_go._maybe_active(ev_go, umo, "这个游戏超好玩啊", now))
        p_go._bucket_log(umo, "1000000002", "c1", 1, 10.0, "放行")
        p_go._bucket_log(umo, "1000000002", "c2", 1, 10.0, "取消")

        # 熔断 3 连败 → WARNING；第 4 次在熔断期 → 0 INFO
        p_brk = _make_plug(_FakeProvider("无法解析文本"))
        p_brk._recent[umo] = list(p_go._recent[umo])
        for idx in range(4):
            ev_b = _EvX(umo=umo, sender="1000000002", mid=f"brk-{idx}", text="聊聊这个话题吧", wake=False)
            asyncio.run(p_brk._maybe_active(ev_b, umo, "聊聊这个话题吧", now + 100 + idx * 10))
        return True

    _, _logs113_imp = _with_fake_logger(_case_aud113_important)
    _info113_imp = [msg for lvl, msg in _logs113_imp if lvl == "INFO"]
    _warn113_imp = [msg for lvl, msg in _logs113_imp if lvl == "WARNING"]
    ok("AUD-113：主动接话放行保留 INFO", any("主动接话（" in msg for msg in _info113_imp))
    ok("AUD-113：桶结算「放行」保留 INFO", any("[桶结算]" in msg and "结果=放行" in msg for msg in _info113_imp))
    ok("AUD-113：桶结算「取消」保留 INFO", any("[桶结算]" in msg and "结果=取消" in msg for msg in _info113_imp))
    ok("AUD-113：判官 3 连败熔断保留 WARNING", any("熔断" in msg for msg in _warn113_imp))
    ok("AUD-113：熔断期内跳过不打 INFO", not any("熔断" in msg for msg in _info113_imp))

    # 4) metadata.yaml 版本升级至 v0.7.4
    _meta74 = (PLUGIN_DIR / "metadata.yaml").read_text(encoding="utf-8")
    ok("v0.7.4：metadata.yaml 版本为 v0.7.4", "version: v0.7.4" in _meta74)

    print()
    print(f"通过 {PASS} 项，失败 {FAIL} 项")

    if FAILED:
        print("失败项：")
        for name in FAILED:
            print(f"  - {name}")

    return 0 if FAIL == 0 else 1


def _test_laya() -> None:
    """§26：Laya 判官客户端（v0.3.9）。

    2026-12-04 实测：AstrBot 4.30.2 的 `system_one_decision` provider 要求
    `math.isclose(sum(probabilities), 1.0)`（`rel_tol=1e-9`，无 `abs_tol`），
    而 Laya 概率在 `agent.py:1514/1533` 硬编码 round 到 4 位小数，30 次里
    14 次被拒（47%）。所以插件自己解析。这里锁三件事：

    ① 地址归一化不会拼出 `/v1/v1/systemone`；
    ② 档位映射固定 1/4/7/10 —— 以后改档数必须同步改这里；
    ③ 概率和不是精确 1 也必须能解析（这是绕开原生 provider 的全部理由）。
    """
    # ① 地址
    eq(
        "laya：裸地址补 /v1/systemone",
        systemone_url("http://127.0.0.1:8000"),
        "http://127.0.0.1:8000/v1/systemone",
    )
    eq(
        "laya：带 /v1 只补 /systemone",
        systemone_url("http://127.0.0.1:8000/v1"),
        "http://127.0.0.1:8000/v1/systemone",
    )
    eq(
        "laya：完整端点不重复拼",
        systemone_url("http://127.0.0.1:8000/v1/systemone"),
        "http://127.0.0.1:8000/v1/systemone",
    )
    eq(
        "laya：尾斜杠被吃掉",
        systemone_url("http://127.0.0.1:8000/"),
        "http://127.0.0.1:8000/v1/systemone",
    )
    eq("laya：空地址=未启用", systemone_url(""), "")
    eq("laya：空白地址=未启用", systemone_url("   "), "")

    # ② 档位 0/1/2/3 → 1/4/7/10
    eq("laya：档位 0 → 1 分", map_level(0.0), 1.0)
    eq("laya：档位 1 → 4 分", map_level(1.0), 4.0)
    eq("laya：档位 2 → 7 分", map_level(2.0), 7.0)
    eq("laya：档位 3 → 10 分", map_level(3.0), 10.0)
    eq("laya：中间值线性", map_level(0.5), 2.5)
    eq("laya：越界夹到 10", map_level(9.0), 10.0)
    eq("laya：坏值给中性 5", map_level("x"), 5.0)

    # ③ 解析：真实响应里概率和是 0.9999/1.0001，也必须过
    body = {
        "answers": {
            "relevance": {
                "type": "score",
                "score": 2.0,
                "probabilities": {"0": 0.1, "1": 0.2, "2": 0.3, "3": 0.4001},
            },
            "willingness": {"type": "score", "score": 1.0},
            "social": {"type": "score", "score": 0.0},
            "timing": {"type": "score", "score": 3.0},
            "continuity": {"type": "score", "score": 1.0},
            "must": {"type": "noul", "noul": 0.5393},
        }
    }
    scores, reason = parse_answers(body)
    ok("laya：五维都能解析", scores is not None)
    eq("laya：relevance 2.0 → 7 分", scores["relevance"], 7.0)
    eq("laya：must 0.5393 → 是", scores["_must"], True)
    ok("laya：理由带档位", "相关7" in reason)

    # 第 7 题（A6 契约，2026-12-06）：提问只用于给记忆抽取打标注。
    # 三态：有且 ≥0.5 = 是；缺失（旧版 laya-serve 没这题）= False = 未知。
    eq("laya：缺 question 题 → False（未知）", scores["_question"], False)
    body_q = {"answers": dict(body["answers"], question={"type": "noul", "noul": 0.8001})}
    scores_q, reason_q = parse_answers(body_q)
    eq("laya：question 0.8001 → 是", scores_q["_question"], True)
    ok("laya：提问只进日志理由", "提问=是" in reason_q)
    body_q_low = {"answers": dict(body["answers"], question={"type": "noul", "noul": 0.4999})}
    eq("laya：question 0.4999 → 否", parse_answers(body_q_low)[0]["_question"], False)
    eq(
        "laya：question 不是数字 → 否",
        parse_answers({"answers": dict(body["answers"], question={"noul": "是"})})[0]["_question"],
        False,
    )

    # must 阈值边界：0.5 是中点，0.4999 不算
    body_low = {"answers": dict(body["answers"])}
    body_low["answers"]["must"] = {"type": "noul", "noul": 0.4999}
    scores_low, _ = parse_answers(body_low)
    eq("laya：must 0.4999 → 否", scores_low["_must"], False)

    # 少给维度：≥3 个即可，其余补 5 分
    body_partial = {
        "answers": {
            "relevance": {"score": 3.0},
            "willingness": {"score": 2.0},
            "social": {"score": 1.0},
        }
    }
    scores_partial, _ = parse_answers(body_partial)
    ok("laya：3 维就够", scores_partial is not None)
    eq("laya：缺的补中性 5", scores_partial["timing"], 5.0)

    # 少于 3 维 → 失败（和 parse_scores 同口径）
    body_thin = {"answers": {"relevance": {"score": 1.0}, "must": {"noul": 0.9}}}
    scores_thin, why = parse_answers(body_thin)
    eq("laya：少于 3 维 → 解析失败", scores_thin, None)
    ok("laya：失败给出原因", "维度" in why)

    # ④ 请求体：五条 score + 两条 noul（must + question；A6 契约加了第 7 题）
    payload = build_payload("multilingual", "【最近群聊】\n甲：在吗")
    eq("laya：模型名原样", payload["model"], "multilingual")
    eq("laya：问题数（五维 + must + question）", len(payload["questions"]), 7)
    eq("laya：must 是 noul", payload["questions"]["must"]["type"], "noul")
    eq("laya：question 是 noul", payload["questions"]["question"]["type"], "noul")
    ok("laya：question 说明写清「提问」", "提问" in payload["questions"]["question"]["instructions"])
    ok(
        "laya：question 说明声明不判该不该接",
        "不判该不该接话" in payload["questions"]["question"]["instructions"],
    )
    eq("laya：score 四档", len(payload["questions"]["relevance"]["criteria"]), 4)
    ok("laya：state 原样带入", "甲：在吗" in payload["state"])


def _test_a6_contract() -> None:
    """§27：A6 契约 —— 给 memory_growth 的「命令 / 提问」两个只读 extra。

    背景（`架构设计-A2-A6-20261206.md` §6）：抽取侧区分不了「提问 / 一次性请求 /
    陈述」，会把「今天几号」抽成「用户关注时间」。判官本来就知道最后一条是不是
    在提问，本地也知道是不是命令，以前没有出口。

    命令标记仍是三态：只在为真时写，缺失 = 未知（绝不写 False）。抽取侧对
    「未知」与「确认为否」处理相同，所以少一个键不丢信息。

    v0.7.0 B5 起提问标记改成逐项：判官只确认它当时看到的那一项
    （`_chat_tuning_batch_v2.items[].is_question`，仅确认时写 true，缺省=未知）；
    批级旧键 `_IS_QUESTION` 每次发布按**最后一项**是否已确认写 True，否则**显式写
    False**（True=已确认；False/缺=未知/未确认）。源码级断言随之改成锁新发布口。

    这里锁四件事（任何一件坏了都是静默失效 —— 标注永远不出现、或出现在错的消息上）：
    ① 两个键的**字面值**（与 memory_growth 侧逐字一致，错了就永远读不到）；
    ② 命令标记在**唤醒分支之前**、提问标记在**判官返回后且阈值/闸门之前**；
    ③ 普通判官提示词带 `question`，且解析容错（`true` / `"是"` / 围栏 / 缺字段）；
    ④ 裸指令判据：整条或「指令名 + 空格」开头才算，名单为空则绝不误判。
    """
    from astrbot_plugin_chat_tuning import main as m  # noqa: E402

    # ① 字面值：memory_growth 的 `_IS_QUESTION` / `_IS_COMMAND_LIKE` 必须与之一致
    eq("A6：命令标记键", m._IS_COMMAND_LIKE, "_chat_tuning_is_command_like")
    eq("A6：提问标记键", m._IS_QUESTION, "_chat_tuning_is_question")

    # ② 写点顺序（源码级）：契约的一部分，挪位置就是改语义。
    # v0.7.0 B5：提问标记由 `_publish_candidate_batch` 统一写（v2 + 旧批级键），
    # 但逐项 flag 的置位仍在判官返回后、阈值/闸门之前（被拦掉也留标记）。
    src = (PLUGIN_DIR / "main.py").read_text(encoding="utf-8")
    on_msg = src.find("async def on_message")
    wake = src.find("if event.is_at_or_wake_command:", on_msg)
    cmd_mark = src.find("event.set_extra(_IS_COMMAND_LIKE", on_msg)
    ok("A6：命令标记在唤醒分支之前", 0 < cmd_mark < wake)

    maybe = src.find("async def _maybe_active")
    judge_call = src.find(
        "scores, reason = await self._judge(event, umo, now)", maybe
    )
    judged_index = src.find("judged_index = len(cand.items) - 1", maybe)
    q_mark = src.find('judged_flag["is_question"] = True', maybe)
    publish = src.find("self._publish_candidate_batch(cand)", maybe)
    weights = src.find("weights = self._weights()", maybe)
    threshold_cmp = src.find("if score < threshold:", maybe)
    ok("B5：判官前记下它当时看到那一项的下标", 0 < judged_index < judge_call)
    ok("A6/B5：逐项提问标记在判官返回之后", 0 < judge_call < q_mark)
    ok(
        "A6/B5：逐项标记与批次发布在阈值/闸门之前",
        0 < q_mark < publish < weights < threshold_cmp,
    )
    # 旧批级 `_IS_QUESTION` 只在发布口按最后一项写（True/False 都写），不再有
    # "_maybe_active 里只在为真时写 True" 的旧写法。
    helper = src.find("def _publish_candidate_batch")
    helper_end = src.find("def _settle_candidate", helper)
    batch_q = src.find("event.set_extra(_IS_QUESTION", helper)
    ok(
        "B5：旧批级 _IS_QUESTION 由发布口显式写 True/False",
        0 < helper < batch_q < helper_end
        and "event.set_extra(_IS_QUESTION, True" not in src,
    )
    ok(
        "B5：发布口同处写 v2 与旧计数",
        0 < src.find("_BATCH_V2,", helper) < helper_end
        and 0 < src.find("event.set_extra(_MERGED_COUNT", helper) < helper_end,
    )

    # ③ 普通判官：提示词有题，解析容错
    ok("A6：判官提示词有 question 维度", "question（布尔）" in m.JUDGE_SYSTEM_PROMPT)
    ok("A6：判官输出示例带 question", '"question": false' in m.JUDGE_SYSTEM_PROMPT)
    ok(
        "A6：question=true 被解析",
        m.judge_question_flag('{"relevance": 8, "question": true}'),
    )
    ok(
        "A6：question 写成「是」也能解析",
        m.judge_question_flag('好的\n```json\n{"relevance": 8, "question": "是"}\n```'),
    )
    ok("A6：缺 question 字段 = 否", not m.judge_question_flag('{"relevance": 8}'))
    ok("A6：question=false = 否", not m.judge_question_flag('{"question": false}'))
    ok("A6：坏输出 = 否", not m.judge_question_flag("我觉得应该回"))
    ok("A6：空输入 = 否", not m.judge_question_flag(None))

    # ④ 裸指令判据
    plug = m.ChatTuningPlugin.__new__(m.ChatTuningPlugin)
    plug._known_commands = {"调优状态", "表情管理"}
    ok("A6：整条等于指令名", plug._looks_like_bare_command("调优状态"))
    ok("A6：指令名 + 空格开头", plug._looks_like_bare_command("调优状态 参数"))
    ok("A6：多余空白归一化后命中", plug._looks_like_bare_command("  调优状态  "))
    ok("A6：只沾前缀不算", not plug._looks_like_bare_command("调优状态怎么样"))
    ok("A6：普通聊天不算", not plug._looks_like_bare_command("今天天气不错"))
    ok("A6：空文本不算", not plug._looks_like_bare_command("   "))
    plug._known_commands = set()
    ok("A6：名单为空时绝不误判", not plug._looks_like_bare_command("调优状态"))


def _test_v04() -> None:
    """§28：v0.4.0 的「读得更准、叫得更准、发得更像人」。

    这一版最容易出的不是异常，而是**误触发**：把「小助手好可爱」当成叫它、
    把「引用别人」当成对它说、把正常短回复拖成 8 秒。所以测试以边界为主。
    """
    from astrbot_plugin_chat_tuning import main as m  # noqa: E402

    print("-- 28a. 别名归一化 --")
    eq(
        "别名：逗号分隔按长名优先",
        normalize_aliases("小助手，小帮手,蓝色小帮手"),
        ("蓝色小帮手", "小助手", "小帮手"),
    )
    eq("别名：空配置返回空元组", normalize_aliases(""), ())
    eq("别名：去重", normalize_aliases(["甲", "甲", "乙"]), ("甲", "乙"))

    print("-- 28b. 直接点名 --")
    _test_aliases = ("小助手", "小帮手", "蓝色小帮手", "鲸鱼助手", "深度助手")
    for text in (
        "小助手",
        "小助手在吗",
        "小助手在不在",
        "小助手帮我看看这个配队",
        "小助手，你觉得呢",
        "小助手这个怎么弄",
        "问下小助手",
        "小助手？",
        "蓝色小帮手",
        # v0.5.2：祈使式叫人（2026-12-15 17:33 真机漏掉的正是这两类）。
        "小助手出来玩",
        "小帮手出来玩",
        "小助手回去睡觉",
        "小助手快去上线",
    ):
        hit, alias, why = direct_address(text, _test_aliases)
        ok(f"点名命中：{text}", hit and bool(alias) and bool(why))
    for text in (
        "小助手好可爱",
        "小助手真棒",
        "今天聊到小助手了",
        "刚才谁说小助手是蓝色的",
        "我喜欢小助手",
        "小助手和今汐哪个强",
        "小助手今天真可爱",
        "小助手说的对",
    ):
        hit, _, _ = direct_address(text, _test_aliases)
        ok(f"聊她不算叫她：{text}", not hit)
    hit, _, _ = direct_address("小海豚在吗", ["小海豚"])
    ok("自定义别名生效", hit)
    hit, _, _ = direct_address("小海豚在吗")
    ok("默认别名不误认别的动物", not hit)
    ok("列表里没有的名字不算点名", not direct_address("小鲸鱼在吗", _test_aliases)[0])
    ok("空白消息不算点名", not direct_address("   ")[0])

    print("-- 28c. 指向标记阅读 --")
    class _EvDirected:
        def get_self_id(self):
            return "1000001551"

        def get_messages(self):
            return [
                m.At(qq="10001", name="乙"),
                m.Reply(
                    id="m2",
                    sender_id="10001",
                    sender_nickname="乙",
                    message_str="今晚打深塔吗",
                ),
            ]

    flags = m.ChatTuningPlugin._directed_flags(_EvDirected())
    eq("读：@ 别人进 at_names", flags.get("at_names"), ["乙"])
    eq("读：引用别人进 quote_name", flags.get("quote_name"), "乙")
    eq("读：引用原文进 quote_text", flags.get("quote_text"), "今晚打深塔吗")
    ok("读：@ 别人不标成 @你", not flags.get("at"))

    txt = format_recent([("乙", "今晚打深塔吗", flags)], mark_last=True)
    contains("format_recent 带 @别人", txt, "@乙")
    contains("format_recent 带引用原文", txt, "今晚打深塔吗")
    contains("format_recent 仍标刚到的", txt, "← 刚到的")
    contains(
        "format_recent 标被点名",
        format_recent([("甲", "小助手在吗", {"addr": "小助手"})]),
        "🗣️叫你",
    )
    # 旧标记不能被新逻辑冲掉
    contains("format_recent 仍标 @你", format_recent([("甲", "在吗", {"at": True})]), "⚠️@你")
    contains(
        "format_recent 仍标引用你",
        format_recent([("甲", "你说", {"quote": True})]),
        "→引用你",
    )

    print("-- 28d. 发送拟人化 --")
    eq("延迟：空文本 0", humanize_delay_ms(""), 0.0)
    d_short = humanize_delay_ms("在", rng=__import__("random").Random(0))
    ok("延迟：短句有下限", d_short >= 350.0)
    d_long = humanize_delay_ms("字" * 500, rng=__import__("random").Random(0))
    ok("延迟：长句有上限", d_long <= 2500.0 * 1.21)
    d_fast = humanize_delay_ms("字" * 80, chars_per_sec=40, rng=__import__("random").Random(0))
    d_slow = humanize_delay_ms("字" * 80, chars_per_sec=8, rng=__import__("random").Random(0))
    ok("延迟：打字越快等得越短", d_fast < d_slow)
    ok(
        "延迟：同一随机种子可复现",
        humanize_delay_ms("测试", rng=__import__("random").Random(7))
        == humanize_delay_ms("测试", rng=__import__("random").Random(7)),
    )

    eq("拆条：短句不拆", split_long_reply("短句", threshold=45), ["短句"])
    url = "看这个 https://example.com/" + "a" * 80
    eq("拆条：带链接不拆", split_long_reply(url, threshold=20), [url])
    no_punct = "字" * 100
    eq("拆条：没标点不硬切", split_long_reply(no_punct, threshold=20), [no_punct])
    long_text = "今天声骸又歪了。明天再刷吧，反正也不急。真难玩。"
    parts = split_long_reply(long_text, threshold=12, max_parts=3)
    ok("拆条：最多 3 段", 2 <= len(parts) <= 3)
    ok("拆条：拼回去还是原文", "".join(parts) == long_text)
    ok("拆条：每段都非空", all(p.strip() for p in parts))

    print("-- 28e. 判官输出容错与闸门 --")
    ok(
        "解析：JSON 后面带解释也能读",
        parse_scores(
            '{"relevance": 8, "willingness": 7, "social": 6, "timing": 7, '
            '"continuity": 5, "must": false} 这句是在说群聊'
        )
        is not None,
    )
    eq(
        "解析：理由截取",
        extract_reason(
            '{"relevance": 8, "willingness": 7, "social": 6, "reason": "在接她的话"} 后面还有字'
        ),
        "在接她的话",
    )
    gate = ReplyGate(min_interval=40, cooldown=240)
    gate.note_reply("g", 1000.0)
    ok("闸门：冷却期正常拦", "冷却" in gate.block_reason("g", 1100.0))
    eq("闸门：被点名跳过冷却", gate.block_reason("g", 1100.0, ignore_cooldown=True), "")
    ok("闸门：被点名仍守最小间隔", "不足" in gate.block_reason("g", 1010.0, ignore_cooldown=True))
    eq(
        "闸门：话题内用更短最小间隔",
        gate.block_reason("g", 1015.0, ignore_cooldown=True, min_interval=12),
        "",
    )
    ok(
        "闸门：话题内仍守 12 秒",
        "不足" in gate.block_reason("g", 1005.0, ignore_cooldown=True, min_interval=12),
    )


def _test_thread() -> None:
    """§29：话题续接窗口（v0.4.1）。

    只测纯逻辑：窗口、回合上限、判官承接分、快照。真正的「判官说 must →
    跳过冷却」在 `main()` 里用假插件接线测。
    """
    import json as _json

    print("-- 29a. 窗口与回合 --")
    eq("默认窗口 180s", ThreadTracker().ttl_seconds, 180.0)
    eq("默认回合上限 3", ThreadTracker().max_bot_turns, 3)
    eq("默认承接分 7", ThreadTracker().continuity_score, 7)

    tr = ThreadTracker(ttl_seconds=180, min_interval=12, max_bot_turns=3, continuity_score=7)
    ok("没说过话不能续接", not tr.can_continue("g", 1000.0)[0])
    ok("没说过话窗口是关的", not tr.active("g", 1000.0))
    tr.note_bot("g", 1000.0, "刚在聊鸣潮", reason="主动接话")
    ok("开口后窗口打开", tr.active("g", 1001.0))
    ok("must 可续接", tr.can_continue("g", 1001.0, must=True)[0])
    ok("承接分 7 可续接", tr.can_continue("g", 1001.0, continuity=7)[0])
    ok("承接分 6 不续接", not tr.can_continue("g", 1001.0, continuity=6)[0])

    tr.note_bot("g", 1001.0, "第二句")
    tr.note_bot("g", 1002.0, "第三句")
    ok("到回合上限后窗口关闭", not tr.active("g", 1003.0))
    ok("到回合上限后不能续接", not tr.can_continue("g", 1003.0, must=True)[0])

    print("-- 29b. 超时与关窗 --")
    tr2 = ThreadTracker(ttl_seconds=180, max_bot_turns=3)
    tr2.note_bot("g", 1000.0, "一句")
    ok("到期前仍开着", tr2.active("g", 1179.0))
    ok("到期后关闭", not tr2.active("g", 1181.0))
    ok("到期后不能续接", not tr2.can_continue("g", 1181.0, must=True)[0])
    contains("到期摘要说结束", tr2.summary("g", 1181.0), "已经结束")
    tr2.close("g", "测试")
    ok("关窗后没有状态", not tr2.has_state("g"))

    print("-- 29c. 摘要 --")
    tr3 = ThreadTracker(ttl_seconds=180, max_bot_turns=3)
    tr3.note_bot("g", 1000.0, "一句")
    contains("话题中摘要", tr3.summary("g", 1001.0), "续接窗口还开着")
    contains("摘要告诉判官怎么打分", tr3.summary("g", 1001.0), "continuity")

    print("-- 29d. 快照 --")
    from astrbot_plugin_chat_tuning.core.persist import Clock

    clock = Clock()
    import time as _time

    base = _time.monotonic()
    tr4 = ThreadTracker(ttl_seconds=180, max_bot_turns=3)
    tr4.note_bot("g", base, "一句", reason="主动接话")
    snap = tr4.snapshot(clock)
    tr5 = ThreadTracker(ttl_seconds=180, max_bot_turns=3)
    tr5.restore(snap, clock, base + 1.0)
    ok("快照恢复后窗口还在", tr5.active("g", base + 1.0))
    eq("快照恢复回合数", tr5.snapshot(clock)["g"]["bot_turns"], 1)
    tr_old = ThreadTracker(ttl_seconds=180, max_bot_turns=3)
    tr_old.note_bot("g", base - 200.0, "很久以前")
    snap_old = tr_old.snapshot(clock)
    tr6 = ThreadTracker(ttl_seconds=180, max_bot_turns=3)
    tr6.restore(snap_old, clock, base)
    ok("过期快照不恢复", not tr6.has_state("g"))

    print("-- 29e. schema 默认值 --")
    schema = _json.loads(
        (PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8")
    )
    section = schema["thread"]["items"]
    eq("schema 默认：窗口", section["ttl_seconds"]["default"], int(THREAD_DEFAULTS["ttl_seconds"]))
    eq("schema 默认：最小间隔", section["min_interval"]["default"], int(THREAD_DEFAULTS["min_interval"]))
    eq("schema 默认：回合上限", section["max_bot_turns"]["default"], THREAD_DEFAULTS["max_bot_turns"])
    eq("schema 默认：承接分", section["continuity_score"]["default"], THREAD_DEFAULTS["continuity_score"])


def _test_logkit() -> None:
    """§3.11：日志里必须能看出是哪个会话。

    改之前：五个插件 100+ 条日志，带会话标识的只有 1 条。
    现象是「群里不接话」与「私聊不接话」在日志里一模一样，
    并发时只能靠时间戳先后猜。

    这一节测两件事：
    ① `sid()` 对三种 umo 形态的映射（含认不出来时的兜底）
    ② 本插件里「手里有 umo 的地方」打日志必须带上标识
    """
    from astrbot_plugin_chat_tuning.core.logkit import mask_qq, redact, sanitize, sid, tag

    eq("sid：群消息", sid("snowluma:GroupMessage:100002122"), "群100002122")
    eq("sid：私聊", sid("snowluma:FriendMessage:1000001551"), "私1000001551")
    eq("sid：空 → 明确占位（不是空串）", sid(""), "-")
    eq("sid：None → 明确占位", sid(None), "-")
    eq("tag：短号不受打码影响", tag("snowluma:GroupMessage:1"), "[群1]")
    eq("tag：默认打码群号（mask=True）", tag("snowluma:GroupMessage:100002122"), "[群10****22]")
    eq("tag：默认打码私聊 QQ（mask=True）", tag("snowluma:FriendMessage:1000001551"), "[私10****51]")
    eq("tag：显式 mask=False 保留原号", tag("snowluma:GroupMessage:100002122", mask=False), "[群100002122]")
    eq("mask_qq：5 位以上数字打码", mask_qq("群1000000001 私12345"), "群10****01 私12****45")
    eq("mask_qq：4 位以下不动", mask_qq("群1 端口8080"), "群1 端口8080")
    eq("redact：Authorization 头打码", redact("Authorization: Bearer abc123456"), "Authorization: ***")
    eq("redact：裸 Bearer 令牌打码", redact("err bearer tok_xyz7890"), "err bearer ***")
    eq("redact：Cookie/token/api_key 打码", redact("token=abc123&api_key=k999"), "token=***&api_key=***")
    eq("redact：None 返回空串", redact(None), "")
    eq(
        "sanitize：先打码纯数字凭据再打码 QQ",
        sanitize("token=1000000001 qq=1000000002"),
        "token=*** qq=10****02",
    )
    # 认不出的形态不能返回空（否则等于没打标识）
    ok("sid：认不出也给出内容", sid("webchat:test:a") == "a")
    ok("sid：太长的兜底只取末 16 字", len(sid("x" * 40)) == 16)

    # ② 源码级：`_maybe_active` 的日志必须带 tag。
    #
    # ⚠️ 不能只 `src.find(needle)` 取第一处：注释/docstring 里也会出现
    #    「不主动接话」，A6 加契约注释后第一处正好落在 docstring，前 400 字
    #    自然没有 `logkit.tag(`（2026-12-06 实测误报）。这里取全部出现，
    #    只要**有一处**是带 tag 的日志就算过。
    src = (PLUGIN_DIR / "main.py").read_text(encoding="utf-8")
    for needle in ("不主动接话", "主动接话（"):
        positions = []
        start = 0
        while True:
            idx = src.find(needle, start)
            if idx < 0:
                break
            positions.append(idx)
            start = idx + 1
        ok(f"3.11：{needle} 这行还在", bool(positions))
        ok(
            f"3.11：{needle} 的日志带会话标识",
            any("logkit.tag(" in src[max(0, i - 400) : i] for i in positions),
        )


def _mk_tmpdir(prefix: str = "ct") -> Path:
    """建一个实测可写的临时目录（见下方 _test_persist 里对沙箱的说明）。"""
    import shutil
    import tempfile
    import uuid

    def _writable(d: Path) -> bool:
        try:
            probe = d / "probe"
            probe.write_text("x", encoding="utf-8")
            probe.unlink()
            return True
        except OSError:
            return False

    for root in (tempfile.gettempdir(), PLUGIN_DIR / "tests", Path.cwd()):
        d = Path(root) / f"_tmp_{prefix}_{uuid.uuid4().hex[:8]}"
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        if _writable(d):
            return d
        shutil.rmtree(d, ignore_errors=True)
    raise RuntimeError("找不到可写的临时目录")


def _test_persist() -> None:
    """状态落盘 → 恢复 的往返（新分桶快照 + 旧快照兼容；不含 energy / 潜水 / 日配额）。

    ## 为什么必须有这一节

    框架行为：面板改任何一个配置项 ⇒ `config_service.py:1116` 末尾
    `reload(plugin_name)` ⇒ `star_manager.py:1018` → `_terminate_plugin()`
    → `load()` 并在 `:1230-1241` **重新构造实例**。
    ⇒ 改一次配置 = 插件被销毁重建一次，内存状态全部归零。

    归零的后果按用户可感知程度排：
      1. 防抖窗口里正在攒的消息**直接丢**（「刚改完配置，那几条没回」）；
      2. 频率闸门 `last_reply` 归零 ⇒ 冷却被绕过；
      3. 闭嘴状态清零 ⇒ 刚被叫闭嘴、改个参数就又开始说话。

    ## 这里测什么、不测什么

    测**往返**：同一批状态存盘再读回来，各字段必须等价；旧快照能迁移且旧字段被忽略。
    状态目录一律用临时目录，**绝不碰真实的 `data/plugin_data/`**。
    """
    import shutil
    import time

    from astrbot_plugin_chat_tuning.core.persist import (
        STATE_VERSION,
        Clock,
        atomic_write_json,
        build_snapshot,
        read_json,
        restore_snapshot,
    )

    # ── 时间基换算 ──────────────────────────────────────────────────────────
    # 这是整件事的地基：`time.monotonic()` 的零点随进程启动而变，
    # 跨进程毫无意义。存盘一律用墙钟，载入时换算回当前进程的 monotonic。
    clock = Clock()
    now = time.monotonic()
    ok("wall(now) 接近墙钟", abs(clock.wall(now) - time.time()) < 0.5)
    # Windows 的 time.time() 粒度约 15ms，容差给 0.05
    ok(
        "mono(wall(now), now) 往返",
        abs(clock.mono(clock.wall(now), now) - now) < 0.05,
    )
    ok(
        "100 秒前的墙钟换算成 now-100",
        abs(clock.mono(time.time() - 100.0, now) - (now - 100.0)) < 0.5,
    )

    def fresh():
        return (
            Debouncer(window=2.5, max_wait=8.0),
            ActivityTracker(scales=((30.0, 1.0), (300.0, 0.6), (1800.0, 0.3))),
            ReplyGate(min_interval=20, cooldown=120),
            Presence(mute_minutes=10),
        )

    # ── 造一份有内容的状态 ──────────────────────────────────────────────────
    deb, act, gate, presence = fresh()
    now_m = time.monotonic()
    deb.open("umo:A", "第一条", "evt-1", now_m, "甲", sender_id="u1", message_id="m1")
    deb.add("umo:A", "第二条", now_m + 0.1, "甲", sender_id="u1", message_id="m2")
    deb.open("umo:A", "另一个人的", "evt-2", now_m + 0.2, "乙", sender_id="u2", message_id="m3")
    act.touch("umo:A", now_m - 10)
    act.touch("umo:A", now_m - 5)
    gate.note_reply("umo:A", now_m - 30)
    presence.note_mute("umo:B", now_m)

    recent = {
        "umo:A": [
            (now_m - 20, "小明", "在聊游戏", {"hm": "12:00"}),
            (now_m - 15, "小红", "对", {}),
        ]
    }
    last_judge = {"umo:A": now_m - 40}

    payload = build_snapshot(
        clock,
        now=now_m,
        deb=deb,
        activity=act,
        energy=None,
        gate=gate,
        recent=recent,
        last_judge=last_judge,
        presence=presence,
    )
    eq("快照带 version", payload.get("version"), STATE_VERSION)
    ok("快照带 saved_wall", abs(payload["saved_wall"] - time.time()) < 0.5)
    ok("快照不再写入 energy 键", "energy" not in payload)
    eq("快照 buffers 是新格式 format=2", payload["buffers"].get("format"), 2)
    eq("快照导出两个发送者桶", len(payload["buffers"]["buckets"]), 2)
    eq("闸门快照只保留 last_reply", set(payload["gate"]["umo:A"].keys()), {"last_reply"})
    eq("在场快照只保留 muted 段", set(payload["presence"].keys()), {"muted"})
    ok("在场快照记下闭嘴会话", "umo:B" in payload["presence"]["muted"])

    # ── 落盘 → 读回（真文件，但在临时目录里）────────────────────────────────
    # ⚠️ 不能用 `tempfile.mkdtemp()`：实测在本机的 DSH 沙箱下它建出来的目录
    # **能创建但拒绝一切访问**（`os.listdir` 直接 `WinError 5 拒绝访问`，
    # 写文件 `Errno 13`）—— 而同样位置用 `Path.mkdir()` 建的目录一切正常。
    tmpdir = _mk_tmpdir("persist")
    path = tmpdir / "runtime.json"
    atomic_write_json(path, payload)
    ok("状态文件已写", path.exists())
    data = read_json(path)
    eq("读回 version 正确", data.get("version"), STATE_VERSION)
    ok("读回内容含中文（UTF-8 未转义）", "在聊游戏" in path.read_text(encoding="utf-8"))

    # ── 模拟热重载：全新实例 + 全新时钟 ─────────────────────────────────────
    deb2, act2, gate2, presence2 = fresh()
    clock2 = Clock()
    now2 = time.monotonic()
    result = restore_snapshot(
        clock2,
        data,
        now=now2,
        deb=deb2,
        activity=act2,
        energy=None,
        gate=gate2,
        presence=presence2,
    )
    eq("恢复后没有丢弃项", result["dropped"], [])
    ok("防抖 u1 桶接回来", deb2.is_open("umo:A", "u1"))
    eq("防抖窗口条数接回来", deb2.count("umo:A", "u1"), 2)
    ok("防抖 u2 桶接回来", deb2.is_open("umo:A", "u2"))
    eq("u1 最后 mid 接回来", deb2.last_message_id("umo:A", "u1"), "m2")
    # ⚠️ 恢复后不能带着旧 holder：旧事件对象已随上一个实例销毁，带回来会让
    # 新实例以为「有人在等」，后续消息全部被吞（审计 P0-1）。
    eq("恢复后窗口无主（不接回旧 holder）", deb2.holder("umo:A", "u1"), "")
    t2 = deb2.token_at("umo:A", "u1")
    ok("新消息能接手无主窗口", deb2.claim("umo:A", "u1", "evt-2", token=t2) is True)
    eq("接手后 holder 是新事件", deb2.holder("umo:A", "u1"), "evt-2")
    ok("已有主的窗口不能再被抢", not deb2.claim("umo:A", "u1", "evt-3", token=t2))
    eq("热度时间戳接回来", len(act2._stamps.get("umo:A", [])), 2)
    ok("冷却时间接回来", gate2.cooldown_left("umo:A", now2) > 0)
    eq("闸门接回来仍只有 last_reply", set(gate2.snapshot(clock2)["umo:A"].keys()), {"last_reply"})
    ok("闭嘴接回来", presence2.muted_left("umo:B", now2) > 0)
    eq("最近消息接回来", len(result["recent"].get("umo:A", [])), 2)
    eq("最近消息标记接回来", result["recent"]["umo:A"][0][3].get("hm"), "12:00")
    ok("判断节流时间戳接回来", "umo:A" in result["last_judge"])

    # ── 过期必须丢弃，且必须留痕 ────────────────────────────────────────────
    # 十分钟前的三条消息现在补回给模型，它会把那当成「正在说的话」，
    # 答非所问比不回更糟。丢弃本身是对的，**静默丢弃才是缺陷**。
    deb3, act3, gate3, presence3 = fresh()
    stale = {
        "version": STATE_VERSION,
        "saved_wall": time.time() - 600,
        "buffers": {
            "umo:B": {
                "texts": ["老消息"],
                "opened": time.time() - 610,
                "last": time.time() - 600,
                "holder": "e9",
            }
        },
        "activity": {}, "energy": {}, "gate": {}, "recent": {}, "last_judge": {},
    }
    r3 = restore_snapshot(
        Clock(),
        stale,
        now=time.monotonic(),
        deb=deb3,
        activity=act3,
        energy=None,
        gate=gate3,
        presence=presence3,
    )
    ok("过期窗口不恢复", not deb3.is_open("umo:B", ""))
    eq("过期窗口记进 dropped（不静默）", len(r3["dropped"]), 1)

    # ── 旧 runtime.json 兼容：energy / presence.lurk / daily / gate 旧惩罚字段忽略 ──
    legacy_rt = {
        "version": STATE_VERSION,
        "saved_wall": time.time() - 5,
        "buffers": {
            "umo:C": {
                "texts": ["老消息"],
                "opened": time.time() - 20,
                "last": time.time() - 10,
                "holder": "old-holder",
            }
        },
        "activity": {},
        "energy": {"umo:C": {"value": 0.1, "ticked": time.time() - 5}},
        "gate": {
            "umo:C": {
                "last_reply": time.time() - 30,
                "pending_ack": time.time() - 20,
                "ignored_streak": 9,
                "penalty": 0.9,
                "penalty_at": time.time() - 20,
            }
        },
        "presence": {
            "muted": {},
            "lurk": {"umo:C": time.time() + 1800},
            "daily": {"umo:C": ["2026-01-01", 12]},
        },
        "recent": {},
        "last_judge": {},
    }
    deb_old, act_old, gate_old, presence_old = fresh()
    now_old = time.monotonic()
    legacy_before = set(globals().keys())
    r_old = restore_snapshot(
        Clock(),
        legacy_rt,
        now=now_old,
        deb=deb_old,
        activity=act_old,
        energy=None,
        gate=gate_old,
        presence=presence_old,
    )
    ok("旧 runtime 防抖窗口迁移恢复", deb_old.is_open("umo:C", ""))
    eq("旧 runtime 不恢复旧 holder", deb_old.holder("umo:C", ""), "")
    eq("旧 runtime 防抖文本接回", deb_old.take("umo:C", "")[0], "老消息")
    ok(
        "旧 runtime last_reply 恢复（冷却照常）且旧惩罚字段被忽略",
        "冷却" in gate_old.block_reason("umo:C", now_old),
    )
    eq("旧 runtime 闸门快照只剩 last_reply", set(gate_old.snapshot(Clock())["umo:C"].keys()), {"last_reply"})
    eq("旧 runtime presence.lurk/daily 被忽略", presence_old.state("umo:C", now_old, time.time()), NORMAL)
    eq("旧 runtime 在场快照只有 muted", set(presence_old.snapshot(Clock()).keys()), {"muted"})
    payload_after_old = build_snapshot(
        Clock(),
        now=now_old,
        deb=deb_old,
        activity=act_old,
        gate=gate_old,
        recent={},
        last_judge={},
        presence=presence_old,
    )
    ok(
        "旧 runtime 恢复后再落盘不含 energy / lurk / daily",
        "energy" not in payload_after_old
        and set(payload_after_old["presence"].keys()) == {"muted"},
    )
    eq("旧 runtime 恢复不遗留 energy 相关全局", set(globals().keys()), legacy_before)

    # ── 坏文件绝不抛 ────────────────────────────────────────────────────────
    # 状态文件是「尽力而为」的：读不出来就当没有，插件照常起。
    bad = Path(tmpdir) / "bad.json"
    bad.write_text("{ 这不是 json", encoding="utf-8")
    eq("坏 JSON 返回空 dict", read_json(bad), {})
    ok("坏 JSON 已备份（T-CT-07）", bool(list(tmpdir.glob("bad.json.bad-*"))))
    bad.write_text('{"version": 999, "buffers": {}}', encoding="utf-8")
    eq("版本不匹配返回空 dict", read_json(bad), {})
    eq("文件不存在返回空 dict", read_json(Path(tmpdir) / "nope.json"), {})
    # version 不是整数：以前 `int()` 在 try 外，会让插件加载失败。
    badver = Path(tmpdir) / "badver.json"
    badver.write_text('{"version": "abc", "buffers": {}}', encoding="utf-8")
    eq("坏 version 返回空 dict", read_json(badver), {})
    ok("坏 version 已备份", bool(list(tmpdir.glob("badver.json.bad-*"))))

    # 插件加载路径：坏状态文件不能让 `_restore_state` 抛异常。
    from astrbot_plugin_chat_tuning import main as _m

    plug_bad = _m.ChatTuningPlugin(None, {"enabled": True})
    plug_bad._state_path = Path(tmpdir) / "plugin_bad.json"
    plug_bad._state_path.write_text("{ 坏状态", encoding="utf-8")
    try:
        plug_bad._restore_state()
        restored_ok = True
    except Exception:  # noqa: BLE001
        restored_ok = False
    ok("坏状态文件不阻塞插件加载（T-CT-07）", restored_ok)
    eq("坏状态回退默认", plug_bad._recent, {})

    # ── AUD-005：状态文件版本治理（ok/newer/corrupt/migrate）──────────────────
    import astrbot_plugin_chat_tuning.core.persist as _persist_mod
    import json as _json_p
    from astrbot_plugin_chat_tuning.core.persist import read_json_ex

    cur = Path(tmpdir) / "cur.json"
    cur.write_text(
        _json_p.dumps({"version": STATE_VERSION, "recent": {}}), encoding="utf-8"
    )
    cur_data, cur_status = read_json_ex(cur)
    eq("AUD-005：当前版本 → ok", cur_status, "ok")
    eq("AUD-005：ok 返回原内容", cur_data.get("version"), STATE_VERSION)
    miss_data, miss_status = read_json_ex(Path(tmpdir) / "definitely-missing.json")
    eq("AUD-005：文件不存在 → missing", (miss_data, miss_status), ({}, "missing"))

    newer_path = Path(tmpdir) / "newer.json"
    newer_payload = {
        "version": STATE_VERSION + 7,
        "future_key": [1, 2, 3],
        "recent": {"g": [[0, "甲", "新版数据", {}]]},
    }
    newer_raw = _json_p.dumps(newer_payload, ensure_ascii=False)
    newer_path.write_text(newer_raw, encoding="utf-8")
    newer_data, newer_status = read_json_ex(newer_path)
    eq("AUD-005：version>STATE_VERSION → newer 且不加载", (newer_data, newer_status), ({}, "newer"))
    eq(
        "AUD-005：newer 保留原文件、不隔离不改名",
        (newer_path.read_text(encoding="utf-8"), list(tmpdir.glob("newer.json.bad-*"))),
        (newer_raw, []),
    )
    eq("AUD-005：read_json 兼容 newer 返回 {}", read_json(newer_path), {})

    # 坏 version / 顶层非 dict 都要先隔离再回退默认
    for _name, _raw in (
        ("ver-str", '{"version": "1"}'),
        ("ver-bool", '{"version": true}'),
        ("ver-zero", '{"version": 0}'),
        ("ver-neg", '{"version": -3}'),
        ("ver-missing", '{"buffers": {}}'),
        ("top-list", "[1, 2]"),
    ):
        _badp = Path(tmpdir) / f"{_name}.json"
        _badp.write_text(_raw, encoding="utf-8")
        _got, _st = read_json_ex(_badp)
        eq(f"AUD-005：{_name} → corrupt 且不加载", (_got, _st), ({}, "corrupt"))
        ok(
            f"AUD-005：{_name} 已隔离为 .bad-*",
            bool(list(tmpdir.glob(f"{_name}.json.bad-*"))) and not _badp.exists(),
        )
        eq(f"AUD-005：read_json 兼容 {_name} 返回 {{}}", read_json(_badp), {})

    # 非 UTF-8 文件按损坏处理：隔离 .bad-* 后回退默认
    nonutf8 = Path(tmpdir) / "nonutf8.json"
    nonutf8.write_bytes(b"\xff\xfe\x00bad")
    _nu_data, _nu_st = read_json_ex(nonutf8)
    eq("AUD-005：非 UTF-8 → corrupt 且不加载", (_nu_data, _nu_st), ({}, "corrupt"))
    ok(
        "AUD-005：非 UTF-8 已隔离为 .bad-*",
        bool(list(tmpdir.glob("nonutf8.json.bad-*"))) and not nonutf8.exists(),
    )

    # 读取失败（路径是目录）→ unreadable：不隔离、不加载；插件阻断写盘
    unreadable_dir = Path(tmpdir) / "unreadable.json"
    unreadable_dir.mkdir()
    _ur_data, _ur_st = read_json_ex(unreadable_dir)
    eq("AUD-005：读取 OSError → unreadable 且不加载", (_ur_data, _ur_st), ({}, "unreadable"))
    ok("AUD-005：unreadable 不隔离原路径", unreadable_dir.is_dir())

    # 损坏但隔离失败 → corrupt_unquarantined：保留原文件
    import os as _os_p

    badq = Path(tmpdir) / "badq.json"
    badq.write_text("{ 这不是 json", encoding="utf-8")
    _orig_replace = _os_p.replace

    def _replace_boom(*_a, **_k):
        raise OSError("replace denied")

    _os_p.replace = _replace_boom
    try:
        _q_data, _q_st = read_json_ex(badq)
        eq(
            "AUD-005：隔离失败 → corrupt_unquarantined 且不加载",
            (_q_data, _q_st),
            ({}, "corrupt_unquarantined"),
        )
        ok(
            "AUD-005：隔离失败保留原文件",
            badq.exists() and badq.read_text(encoding="utf-8") == "{ 这不是 json",
        )
        plug_q = _m.ChatTuningPlugin(None, {"enabled": True})
        plug_q._state_path = badq
        plug_q._restore_state()
        plug_q._write_snapshot_now()
        ok(
            "AUD-005：隔离失败阻断插件写盘并保留原文件",
            plug_q._state_write_blocked is True
            and badq.read_text(encoding="utf-8") == "{ 这不是 json",
        )
    finally:
        _os_p.replace = _orig_replace

    # 插件路径：unreadable 时阻断写盘，不改原对象
    plug_ur = _m.ChatTuningPlugin(None, {"enabled": True})
    plug_ur._state_path = unreadable_dir
    plug_ur._restore_state()
    plug_ur._write_snapshot_now()
    ok(
        "AUD-005：unreadable 阻断插件写盘",
        plug_ur._state_write_blocked is True and unreadable_dir.is_dir(),
    )

    # 旧版本迁移成功 / 失败：STATE_VERSION=1 没有历史旧版本，临时抬到 2 并
    # 注册 MIGRATIONS[1] 验证纯函数迁移链；finally 恢复原状。
    _orig_sv = _persist_mod.STATE_VERSION
    _orig_migrations = dict(_persist_mod.MIGRATIONS)
    try:
        _persist_mod.STATE_VERSION = 2
        old_v = Path(tmpdir) / "old-mig.json"
        old_raw = _json_p.dumps({"version": 1, "legacy": "旧字段"}, ensure_ascii=False)
        old_v.write_text(old_raw, encoding="utf-8")
        _mig_data, _mig_st = read_json_ex(old_v)
        eq("AUD-005：旧版本缺迁移 → migrate_failed 且不加载", (_mig_data, _mig_st), ({}, "migrate_failed"))
        eq(
            "AUD-005：迁移失败保留原文件（不改名、不改内容）",
            (old_v.read_text(encoding="utf-8"), list(tmpdir.glob("old-mig.json.bad-*"))),
            (old_raw, []),
        )

        _persist_mod.MIGRATIONS[1] = lambda d: {**d, "migrated_flag": True}
        _mig_data, _mig_st = read_json_ex(old_v)
        eq("AUD-005：旧版本迁移成功 → migrated", _mig_st, "migrated")
        eq(
            "AUD-005：迁移结果带新版本与迁移内容",
            (_mig_data.get("version"), _mig_data.get("migrated_flag"), _mig_data.get("legacy")),
            (2, True, "旧字段"),
        )
        _src_state = {"version": 1, "legacy": "旧字段"}
        _migrated = _persist_mod.migrate_state(_src_state, 1)
        ok(
            "AUD-005：migrate_state 返回新 dict 且不原地改入参",
            _migrated is not _src_state
            and "migrated_flag" not in _src_state
            and _src_state.get("version") == 1
            and _migrated.get("version") == 2,
        )

        def _boom_migration(d):
            raise ValueError("迁移炸了")

        _persist_mod.MIGRATIONS[1] = _boom_migration
        bad_mig = Path(tmpdir) / "old-mig-boom.json"
        bad_mig.write_text('{"version": 1}', encoding="utf-8")
        _got, _st = read_json_ex(bad_mig)
        eq("AUD-005：迁移抛错 → migrate_failed", (_got, _st), ({}, "migrate_failed"))
        ok(
            "AUD-005：迁移抛错保留原文件",
            bad_mig.read_text(encoding="utf-8") == '{"version": 1}'
            and not list(tmpdir.glob("old-mig-boom.json.bad-*")),
        )

        # 插件路径：新版文件 → 不加载、阻断本实例写盘、原文件不变
        plug_newer = _m.ChatTuningPlugin(None, {"enabled": True})
        plug_newer._state_path = newer_path
        plug_newer._recent = {}
        plug_newer._last_judge = {}
        plug_newer._last_other = {}
        plug_newer._restore_state()
        ok(
            "AUD-005：插件读到 newer → 不加载并阻断写盘",
            plug_newer._state_write_blocked is True and plug_newer._recent == {},
        )
        plug_newer._write_snapshot_now()
        plug_newer._write_payload({"version": STATE_VERSION, "recent": {"g": []}})
        eq(
            "AUD-005：newer 时 _write_snapshot_now/_write_payload 不改写原文件",
            newer_path.read_text(encoding="utf-8"),
            newer_raw,
        )
        eq("AUD-005：阻断写盘不产生 .bad-*", list(tmpdir.glob("newer.json.bad-*")), [])

        # 插件路径：迁移失败同样不加载并阻断写盘（不覆盖旧文件）
        plug_migfail = _m.ChatTuningPlugin(None, {"enabled": True})
        plug_migfail._state_path = bad_mig
        plug_migfail._recent = {}
        plug_migfail._restore_state()
        plug_migfail._write_snapshot_now()
        ok(
            "AUD-005：迁移失败阻断写盘并保留旧文件",
            plug_migfail._state_write_blocked is True
            and plug_migfail._recent == {}
            and bad_mig.read_text(encoding="utf-8") == '{"version": 1}',
        )

        # 插件路径：迁移成功可正常恢复，并可写回新版
        _mig_clock = _persist_mod.Clock()
        _mig_now = time.monotonic()
        _persist_mod.MIGRATIONS[1] = lambda d: {
            **d,
            "recent": {
                "g-mig": [[_mig_clock.wall(_mig_now - 5.0), "甲", "迁移来的", {}]]
            },
        }
        mig_ok = Path(tmpdir) / "old-mig-ok.json"
        mig_ok.write_text('{"version": 1, "legacy": "旧字段"}', encoding="utf-8")
        plug_migok = _m.ChatTuningPlugin(None, {"enabled": True})
        plug_migok._state_path = mig_ok
        plug_migok._recent = {}
        plug_migok._last_judge = {}
        plug_migok._last_other = {}
        plug_migok._restore_state()
        ok(
            "AUD-005：迁移成功可正常恢复旧状态且不阻断写盘",
            plug_migok._state_write_blocked is False
            and len(plug_migok._recent.get("g-mig", [])) == 1,
        )
        plug_migok._write_snapshot_now()
        _wrote = _json_p.loads(mig_ok.read_text(encoding="utf-8"))
        eq(
            "AUD-005：迁移成功后写回新版本",
            (_wrote.get("version"), "g-mig" in _wrote.get("recent", {})),
            (2, True),
        )
    finally:
        _persist_mod.STATE_VERSION = _orig_sv
        _persist_mod.MIGRATIONS.clear()
        _persist_mod.MIGRATIONS.update(_orig_migrations)

    # 当前版本状态照常恢复（版本治理不影响正常读取）
    plug_cur = _m.ChatTuningPlugin(None, {"enabled": True})
    plug_cur._state_path = cur
    plug_cur._recent = {}
    plug_cur._last_judge = {}
    plug_cur._restore_state()
    ok(
        "AUD-005：当前版本文件照常恢复且不阻断写盘",
        plug_cur._state_write_blocked is False,
    )

    # ── 清理 ────────────────────────────────────────────────────────────────
    shutil.rmtree(tmpdir, ignore_errors=True)


def _test_quote() -> None:
    """迟到回复带引用（v0.3.1）：阈值、计数口径、边界。"""

    from astrbot_plugin_chat_tuning import main as m  # noqa: E402

    # 这两本账只吃「事件对象 + 时间」，用最小的假事件就够了。
    class _MO:
        def __init__(self, mid: str) -> None:
            self.message_id = mid

    class _ArrEv:
        def __init__(self, mid, group=True, self_id="bot", sender="u1") -> None:
            self.message_obj = _MO(mid)
            self._group = group
            self._self = self_id
            self._sender = sender
            self.unified_msg_origin = "g"
            self.message_str = "x"

        def get_message_type(self):
            return (
                m.MessageType.GROUP_MESSAGE
                if self._group
                else m.MessageType.FRIEND_MESSAGE
            )

        def get_self_id(self) -> str:
            return self._self

        def get_sender_id(self) -> str:
            return self._sender

    def _quotable(cfg: dict) -> "m.ChatTuningPlugin":
        p = m.ChatTuningPlugin.__new__(m.ChatTuningPlugin)
        p.config = cfg
        p._msg_time = {}
        p._arrivals = {}
        return p

    q = _quotable(
        {"enabled": True, "quote_reply": {"enable": True, "min_messages": 2,
                                          "min_seconds": 10}}
    )
    ok("默认开引用", q.quote_on)
    q._note_arrival(_ArrEv("m1"), 100.0)
    eq("记下到达时间", q._msg_time.get("m1"), 100.0)
    # 刚回、中间没人插话 → 不引用
    ok("秒回不引用", q._quote_decision("g", "m1", 101.0)[0] is False)
    # 迟到够久但中间没人说话 → 也不引用（一对一慢聊不需要指向）
    ok("只是慢、没人插话不引用", q._quote_decision("g", "m1", 112.0)[0] is False)
    # 中间插了两条别人的话 + 迟到 12 秒 → 引用
    q._note_arrival(_ArrEv("m2"), 103.0)
    q._note_arrival(_ArrEv("m3"), 104.0)
    need, buried, lag = q._quote_decision("g", "m1", 112.0)
    ok("迟到且被两条盖过 → 引用", need is True)
    eq("被盖过条数", buried, 2)
    eq("迟到秒数", round(lag, 3), 12.0)
    # 时间够但只被一条盖过 → 不引用
    q2 = _quotable(
        {"enabled": True, "quote_reply": {"enable": True, "min_messages": 2,
                                          "min_seconds": 10}}
    )
    q2._note_arrival(_ArrEv("m1"), 100.0)
    q2._note_arrival(_ArrEv("m2"), 103.0)
    ok("只被一条盖过不引用", q2._quote_decision("g", "m1", 120.0)[0] is False)
    # 自己发的消息不算「别人插话」
    q2._note_arrival(_ArrEv("self1", self_id="bot", sender="bot"), 104.0)
    eq("自己的消息不计入盖过", q2._quote_decision("g", "m1", 120.0)[1], 1)
    # 私聊消息不计入
    q2._note_arrival(_ArrEv("p1", group=False, sender="u9"), 105.0)
    eq("私聊不计入盖过", q2._quote_decision("g", "m1", 120.0)[1], 1)
    # 别的会话的插话不算这个会话的
    q3 = _quotable(
        {"enabled": True, "quote_reply": {"enable": True, "min_messages": 2,
                                          "min_seconds": 10}}
    )
    q3._note_arrival(_ArrEv("m1"), 100.0)
    q3._arrivals["other"] = [103.0, 104.0]
    eq("别的会话不串账", q3._quote_decision("g", "m1", 120.0)[1], 0)
    # 不认识的 message_id（重启前的老消息 / 不是本实例收的）→ 不猜
    got = q3._quote_decision("g", "never-seen", 200.0)
    eq("未知消息不引用", got, (False, 0, 0.0))
    # 总开关关掉 → 不引用
    offq = _quotable({"enabled": False})
    ok("总开关关掉后不引用", not offq.quote_on)
    ok("关掉后判定为 False", offq._quote_decision("g", "m1", 999.0)[0] is False)
    # 配置段缺失 → 默认 2 条 / 10 秒
    dq = _quotable({"enabled": True})
    dq._note_arrival(_ArrEv("m1"), 100.0)
    dq._note_arrival(_ArrEv("m2"), 101.0)
    dq._note_arrival(_ArrEv("m3"), 102.0)
    ok("默认阈值：迟到 10 秒 + 两条 → 引用", dq._quote_decision("g", "m1", 110.0)[0])
    ok("默认阈值：不到 10 秒 → 不引用", not dq._quote_decision("g", "m1", 109.9)[0])
    # 条数上限：超出后丢最早的一批，不无限长
    big = _quotable({"enabled": True})
    for i in range(m._MSG_TIME_LIMIT + 50):
        big._note_arrival(_ArrEv(f"x{i}"), float(i))
    eq("消息时间表有上限", len(big._msg_time), m._MSG_TIME_LIMIT)
    ok("最早的被丢掉", "x0" not in big._msg_time)
    ok("最新的还在", f"x{m._MSG_TIME_LIMIT + 49}" in big._msg_time)


def _test_compat() -> None:
    """U-X-02：私有 API 导入失败时插件仍可加载、功能降级、warning 可见。

    入口：`main()` 末尾「== 25. 私有 API 降级（U-X-02）==」，随
    `python -X utf8 tests/selftest.py` 一起跑，不需要 pytest。

    「失败」是真的让 import 抛 ImportError：
    · 父进程：`builtins.__import__` 钩子 + 直接调插件调用点，
      验证降级标志与 warning；`astrbot_api` 已经导入过，钩子只影响
      插件里的 `from ... import` 语句，不影响测试进程本身。
    · 子进程：先导 `astrbot.api`（模拟「框架正常、私有模块被挪走」），
      再装钩子、导入整包，验证「插件模块可导入 + 名单为空 + 两项降级」。
    """
    import builtins
    import json
    import subprocess

    from astrbot_plugin_chat_tuning import main as m
    from astrbot_plugin_chat_tuning.core import compat

    class _Recorder:
        """接住 compat 的 warning，用来断言「warning 出现」。"""

        def __init__(self) -> None:
            self.messages: list[str] = []

        def warning(self, message: str) -> None:
            self.messages.append(str(message))

    class _Block:
        """临时把指定模块（含子模块）的 import 变成 ImportError。"""

        def __init__(self, *names: str) -> None:
            self.names = names
            self._orig = None

        def __enter__(self):
            self._orig = builtins.__import__

            def _hook(name, globals=None, locals=None, fromlist=(), level=0):
                if name in self.names or any(
                    name.startswith(f"{blocked}.") for blocked in self.names
                ):
                    raise ImportError(f"模拟缺失：{name}")
                return self._orig(name, globals, locals, fromlist, level)

            builtins.__import__ = _hook
            return self

        def __exit__(self, *_exc):
            builtins.__import__ = self._orig
            return False

    def _call(fn):
        """调一次调用点，把异常收成字符串（断言「不抛未捕获异常」）。"""
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - 这里就是要抓它
            return f"抛了 {type(exc).__name__}: {exc}"

    rec = _Recorder()
    compat._LOGGER = rec  # 测试内替换日志出口；生产走 astrbot.api.logger

    # ── 正常路径：能拿到、名单非空、没有降级记录 ─────────────────────────
    compat.reset()
    rec.messages.clear()
    ok("正常路径拿到 CommandFilter/CommandGroupFilter", compat.command_filter_types() is not None)
    ok("正常路径拿到 star_handlers_registry/EventType", compat.handler_registry() is not None)
    ok("正常路径拿到 persona_error_reply setter", compat.persona_error_setter() is not None)
    ok("正常路径收集到本插件指令", "调优状态" in m._collect_known_commands())
    eq("正常路径无降级记录", dict(compat.DEGRADED), {})
    eq("正常路径无 warning", rec.messages, [])

    # ── 失败样本 1/2：CommandFilter / CommandGroupFilter 缺失 ─────────────
    for blocked in (
        "astrbot.core.star.filter.command",
        "astrbot.core.star.filter.command_group",
    ):
        compat.reset()
        rec.messages.clear()
        with _Block(blocked):
            names = _call(m._collect_known_commands)
        eq(f"{blocked} 缺失：收集返回空集合（不抛）", names, set())
        ok(
            f"{blocked} 缺失：降级标志可读",
            "CommandFilter/CommandGroupFilter" in compat.DEGRADED,
        )
        ok(
            f"{blocked} 缺失：warning 含模块名与降级项",
            len(rec.messages) == 1
            and blocked in rec.messages[0]
            and "降级项" in rec.messages[0],
        )

    # ── 失败样本 3：star_handlers_registry 缺失 ───────────────────────────
    compat.reset()
    rec.messages.clear()
    with _Block("astrbot.core.star.star_handler"):
        names = _call(m._collect_known_commands)
    eq("star_handlers_registry 缺失：收集返回空集合（不抛）", names, set())
    ok(
        "star_handlers_registry 缺失：降级标志可读",
        "star_handlers_registry" in compat.DEGRADED,
    )
    ok(
        "star_handlers_registry 缺失：warning 含模块名与降级项",
        len(rec.messages) == 1
        and "astrbot.core.star.star_handler" in rec.messages[0]
        and "降级项" in rec.messages[0],
    )

    # ── 失败样本 4：persona_error_reply 缺失 ─────────────────────────────
    class _EvExtra:
        def __init__(self) -> None:
            self.extra: dict = {}

        def get_extra(self, key, default=None):
            return self.extra.get(key, default)

        def set_extra(self, key, value) -> None:
            self.extra[key] = value

    compat.reset()
    rec.messages.clear()
    ev_extra = _EvExtra()
    with _Block("astrbot.core.persona_error_reply"):
        _call(lambda: m.ChatTuningPlugin._ensure_llm_fail_reply(ev_extra))
    eq("persona_error_reply 缺失：不写 extra（维持框架默认行为）", ev_extra.extra, {})
    ok(
        "persona_error_reply 缺失：降级标志可读",
        "persona_error_reply" in compat.DEGRADED,
    )
    ok(
        "persona_error_reply 缺失：warning 含模块名与降级项",
        len(rec.messages) == 1
        and "astrbot.core.persona_error_reply" in rec.messages[0]
        and "降级项" in rec.messages[0],
    )

    # 正常路径下兜底话术仍然写入（上面失败样本不能掩盖默认行为）
    compat.reset()
    ev_ok = _EvExtra()
    _call(lambda: m.ChatTuningPlugin._ensure_llm_fail_reply(ev_ok))
    eq("正常路径：兜底话术写进 extra", len(ev_ok.extra), 1)

    # ── 失败样本 5：astr_main_agent 缺失 ─────────────────────────────────
    # 本插件没有 import 它（框架行为是照抄逻辑、不是调模块），所以「缺失」
    # 不该有任何影响。顺带把 4.30.2 的真实布局记进断言：旧模块已经不存在。
    import importlib.util

    ok(
        "4.30.2 上旧 astr_main_agent 模块确实不存在",
        importlib.util.find_spec("astrbot.core.astr_main_agent") is None,
    )
    compat.reset()
    rec.messages.clear()
    with _Block(
        "astrbot.core.astr_main_agent",
        "astrbot.core.astr_agent_runtime.main_agent",
    ):
        names = _call(m._collect_known_commands)
    ok("astr_main_agent 缺失：插件调用点照常工作", "调优状态" in names)
    eq("astr_main_agent 缺失：不产生降级记录（没有依赖就没有降级）", dict(compat.DEGRADED), {})

    # ── 子进程：框架正常、5 个私有模块全缺时整包可导入 ───────────────────
    blocked_modules = [
        "astrbot.core.star.filter.command",
        "astrbot.core.star.filter.command_group",
        "astrbot.core.star.star_handler",
        "astrbot.core.persona_error_reply",
        "astrbot.core.astr_main_agent",
        "astrbot.core.astr_agent_runtime.main_agent",
    ]
    child = (
        "import builtins, json, sys\n"
        "import astrbot.api  # 框架先正常起来（模拟运行时私有模块被挪走）\n"
        "blocked = json.loads(sys.argv[2])\n"
        "orig = builtins.__import__\n"
        "def hook(name, globals=None, locals=None, fromlist=(), level=0):\n"
        "    if name in blocked or any(name.startswith(b + '.') for b in blocked):\n"
        "        raise ImportError('模拟缺失：' + name)\n"
        "    return orig(name, globals, locals, fromlist, level)\n"
        "builtins.__import__ = hook\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import astrbot_plugin_chat_tuning.main as m\n"
        "from astrbot_plugin_chat_tuning.core import compat\n"
        "class Rec:\n"
        "    def __init__(self): self.messages = []\n"
        "    def warning(self, msg): self.messages.append(str(msg))\n"
        "rec = Rec()\n"
        "compat._LOGGER = rec\n"
        "names = sorted(m._collect_known_commands())\n"
        "print('RESULT=' + json.dumps({'import_ok': bool(getattr(m, 'ChatTuningPlugin', None)),\n"
        "      'names': names, 'degraded': sorted(compat.DEGRADED),\n"
        "      'warnings': rec.messages}))\n"
    )
    proc = subprocess.run(
        [
            sys.executable, "-X", "utf8", "-c", child,
            str(PLUGIN_DIR.parent), json.dumps(blocked_modules),
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    eq("子进程 returncode（5 个私有模块全缺）", proc.returncode, 0)
    lines = [ln for ln in (proc.stdout or "").splitlines() if ln.startswith("RESULT=")]
    ok("子进程打印结果", bool(lines))
    if lines:
        data = json.loads(lines[-1][len("RESULT="):])
        ok("5 个私有模块全缺：插件模块可导入", data["import_ok"])
        eq("5 个私有模块全缺：裸指令名单为空", data["names"], [])
        eq(
            "5 个私有模块全缺：两项降级标志可读",
            data["degraded"],
            ["CommandFilter/CommandGroupFilter", "star_handlers_registry"],
        )
        ok(
            "5 个私有模块全缺：warning 含缺失模块名",
            len(data["warnings"]) == 2
            and any("astrbot.core.star.filter.command" in w for w in data["warnings"])
            and any("astrbot.core.star.star_handler" in w for w in data["warnings"]),
        )
    else:
        print("--- 子进程输出（定位用）---")
        print(proc.stdout)
        print(proc.stderr[-2000:])

    # 收尾：把全局状态还原，别影响后续用例
    compat.reset()
    rec.messages.clear()


if __name__ == "__main__":
    raise SystemExit(main())

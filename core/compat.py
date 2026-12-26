"""版本敏感的 AstrBot 私有 API：懒加载 + 失败降级。

为什么要有这一层：
    `astrbot.core.*` 是框架内部实现，跟着版本走（4.30.2 上
    `astrbot/core/astr_main_agent.py` 已经挪成
    `astrbot/core/astr_agent_runtime/main_agent/`，`persona_error_reply`
    也是新加的模块）。在模块顶层 import 这些路径，等于让「私有模块改名」
    变成「插件加载失败」；本插件的约定是：

    - 首次**真正用到**时才导入，导入失败不抛给调用方，返回 None；
    - 打一条 warning（同一项只打一次），写明缺了哪个模块、哪个功能降级；
    - 记进 `DEGRADED`，运行期可读、自检可断言 —— 不靠翻日志猜。

覆盖范围（见 `私有 API 清单（开发期内部记录）`）：
    `CommandFilter`、`CommandGroupFilter`、`star_handlers_registry`
    （含 `EventType`）、`persona_error_reply`。
    `astr_main_agent` 本插件没有导入点（框架行为靠注释记录、不依赖模块），
    所以这里不提供 getter —— 免得为了「保护」写出永不使用的死代码。

本文件自包含：不 import 其它插件、不要求调用方先 import astrbot；
参考 `meme_manager/astrbot_compat.py` 的懒加载 getter 思路。
"""

from __future__ import annotations

import logging
from typing import Any

# 已降级项：{缺失的模块/符号: 降级说明}。只增不减，进程内可读。
DEGRADED: dict[str, str] = {}

# 成功导入后的缓存；失败也缓存 None，避免每次调用都重试一遍导入。
_CACHE: dict[str, Any] = {}
_MISSING = object()
_LOGGER: Any = None


def _logger() -> Any:
    """取 AstrBot 的 logger；拿不到就退回标准库。

    不能在模块顶层 `from astrbot.api import logger`：本文件要被自检在
    「astrbot 半残」的环境里导入，顶层依赖越少越好。
    """
    global _LOGGER
    if _LOGGER is not None:
        return _LOGGER
    try:
        from astrbot.api import logger as astrbot_logger

        _LOGGER = astrbot_logger
    except Exception:  # noqa: BLE001 - 日志组件缺失不该影响插件
        _LOGGER = logging.getLogger("astrbot_plugin_chat_tuning.compat")
    return _LOGGER


def warn_once(key: str, detail: str) -> None:
    """记录并打一条降级 warning；同一个 key 只打一次。

    Args:
        key: 降级项标识（通常是被缺失的模块/符号名），用于去重与断言。
        detail: 人话说明，必须含「缺失了什么」与「哪项功能降级」。
    """
    if key in DEGRADED:
        return
    DEGRADED[key] = detail
    try:
        _logger().warning(f"[chat_tuning][compat] 私有 API 降级：{detail}")
    except Exception:  # noqa: BLE001 - 日志本身失败不能拦主流程
        pass


def reset() -> None:
    """清空缓存与降级记录。

    自检用来逐个场景复现失败；插件热重载后想重新探测私有 API 时也可调用。
    """
    _CACHE.clear()
    DEGRADED.clear()


def command_filter_types() -> tuple[type, type] | None:
    """`(CommandFilter, CommandGroupFilter)`；取不到返回 None。

    用途：从 handler 注册表里认指令 filter，收集裸指令名单。
    缺失时降级项 = 裸指令保护失效（群里不带 `/` 的指令名会被当普通聊天，
    可能触发主动接话），其余功能不受影响。
    """
    hit = _CACHE.get("command_filter_types", _MISSING)
    if hit is not _MISSING:
        return hit
    try:
        from astrbot.core.star.filter.command import CommandFilter
        from astrbot.core.star.filter.command_group import CommandGroupFilter
    except Exception as exc:  # noqa: BLE001 - 私有模块可能整体移位
        warn_once(
            "CommandFilter/CommandGroupFilter",
            "缺 astrbot.core.star.filter.command(_group)"
            f"（{type(exc).__name__}: {exc}）；"
            "降级项：裸指令保护失效 —— 群里裸打「调优状态」这类指令名时"
            "可能被当成聊天并主动接话",
        )
        _CACHE["command_filter_types"] = None
        return None
    _CACHE["command_filter_types"] = (CommandFilter, CommandGroupFilter)
    return _CACHE["command_filter_types"]


def handler_registry() -> tuple[Any, Any] | None:
    """`(star_handlers_registry, EventType)`；取不到返回 None。

    用途：遍历 `EventType.AdapterMessageEvent` 的 handler 收集指令名。
    缺失时降级项 = 裸指令保护失效（与 `command_filter_types` 同一处功能）。
    """
    hit = _CACHE.get("handler_registry", _MISSING)
    if hit is not _MISSING:
        return hit
    try:
        from astrbot.core.star.star_handler import EventType, star_handlers_registry
    except Exception as exc:  # noqa: BLE001 - 私有模块可能整体移位
        warn_once(
            "star_handlers_registry",
            "缺 astrbot.core.star.star_handler"
            f"（{type(exc).__name__}: {exc}）；"
            "降级项：裸指令保护失效 —— 拿不到 handler 注册表，"
            "指令名名单为空",
        )
        _CACHE["handler_registry"] = None
        return None
    _CACHE["handler_registry"] = (star_handlers_registry, EventType)
    return _CACHE["handler_registry"]


def persona_error_setter():
    """`set_persona_custom_error_message_on_event`；取不到返回 None。

    用途：LLM 全挂时给本轮挂一句兜底话术，盖住框架默认的原始报错。
    缺失时降级项 = 失败话术不注入（框架默认报错文案可能直发），
    正常回复路径不受影响。
    """
    hit = _CACHE.get("persona_error_setter", _MISSING)
    if hit is not _MISSING:
        return hit
    try:
        from astrbot.core.persona_error_reply import (
            set_persona_custom_error_message_on_event,
        )
    except Exception as exc:  # noqa: BLE001 - 私有模块可能整体移位
        warn_once(
            "persona_error_reply",
            "缺 astrbot.core.persona_error_reply"
            f"（{type(exc).__name__}: {exc}）；"
            "降级项：LLM 全挂时的兜底话术不注入，"
            "群聊里可能看到框架默认的原始报错文案",
        )
        _CACHE["persona_error_setter"] = None
        return None
    _CACHE["persona_error_setter"] = set_persona_custom_error_message_on_event
    return _CACHE["persona_error_setter"]

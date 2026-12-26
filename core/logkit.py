"""日志里的会话标识（§3.11）。

## 为什么需要这个模块

排障时第一个问题永远是「这是**哪个会话**的日志」。改之前实测：
五个插件共 100+ 条日志，带会话标识的**只有 1 条**。后果是
「群里不接话」与「私聊不接话」在日志里长得完全一样，
只能靠时间戳先后去猜，而一旦有并发就猜不出来。

## 为什么取末段而不是整条 umo

`umo` 形如 `snowluma:GroupMessage:100002122`，整条打进每行日志
会把行宽翻倍，反而降低可读性。末段（群号 / QQ 号）已经足够定位，
且人一眼能认出来。类型前缀（群/私）保留 —— 「这条是群聊还是私聊」
本身就是关键信息。

## 为什么每个插件各存一份，而不是共用

AstrBot 的插件是**互相独立的目录**，没有共享的运行时包：
`data/plugins/<name>/` 之间不能互相 import（框架按目录加载，
跨目录 import 会随插件安装/卸载失效）。要共用只能发一个 pip 包，
为 40 行工具函数不值得。所以这里接受五份同构副本 ——
**这是有意的重复，不是漏了抽象**。
"""

from __future__ import annotations


def sid(umo: str | None) -> str:
    """把 umo 压成短标识，用于日志前缀。

    - `snowluma:GroupMessage:100002122` → `群100002122`
    - `snowluma:FriendMessage:1000001551` → `私1000001551`
    - 认不出来 → 原样末 16 字符（总比没有强）
    - 空 → `-`（明确表示「这里没有会话」，不是忘了传）
    """
    if not umo:
        return "-"
    text = str(umo).strip()
    if not text:
        return "-"
    parts = text.split(":")
    if len(parts) >= 3:
        kind = parts[1]
        ident = parts[-1]
        low = kind.lower()
        if "group" in low:
            return f"群{ident}"
        if "friend" in low or "private" in low or "temp" in low:
            return f"私{ident}"
        return ident
    if len(text) > 16:
        return text[-16:]
    return text


def tag(umo: str | None) -> str:
    """带方括号的标识，方便直接塞进 f-string。"""
    return f"[{sid(umo)}]"

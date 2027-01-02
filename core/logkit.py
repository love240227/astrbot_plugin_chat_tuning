"""日志里的会话标识（§3.11）与脱敏（AUD-051，与 link_parse 对齐）。

## 为什么需要这个模块

排障时第一个问题永远是「这是**哪个会话**的日志」。改之前实测：
五个插件共 100+ 条日志，带会话标识的**只有 1 条**。后果是
「群里不接话」与「私聊不接话」在日志里长得完全一样，
只能靠时间戳先后去猜，而一旦有并发就猜不出来。

## 两条日志纪律（AUD-051）

1. **凭据不进日志**：外部异常、HTTP 报错或判官返回文本可能附带
   `Authorization` / `Bearer` / `token=` / `api_key=` / `Cookie` 等片段；
   凡是把外部文本或异常写进日志的地方，都先过 `redact()` / `sanitize()`。
2. **QQ 号/群号默认打码**：README 承诺「日志里的 QQ 号会按 `mask_qq` 规则打码」。
   `tag(umo)` 默认 `mask=True`，把 5 位及以上的数字串打码成 `10****01`
   （`[群10****22]` / `[私10****51]`），短于 5 位的测试假号（`[群1]`）不受影响；
   仅在调用方显式传 `mask=False` 时保留未打码标识。

## 为什么取末段而不是整条 umo

`umo` 形如 `snowluma:GroupMessage:1000000001`，整条打进每行日志
会把行宽翻倍，反而降低可读性。末段（群号 / QQ 号）加上类型前缀（群/私）
已经足够定位会话并区分群聊与私聊。

## 为什么每个插件各存一份，而不是共用

AstrBot 的插件是**互相独立的目录**，没有共享的运行时包：
`data/plugins/<name>/` 之间不能互相 import（框架按目录加载，
跨目录 import 会随插件安装/卸载失效）。要共用只能发一个 pip 包，
为这点工具函数不值得。所以这里接受同构副本 ——
**这是有意的重复，不是漏了抽象**。
"""

from __future__ import annotations

import re

# 凭据类文本：日志里一旦出现就打码（与 link_parse/core/logkit.py 对齐）。
_CRED_PATTERNS = (
    # Authorization: Bearer xxx / Basic xxx —— 整个头的值都吃掉（最多到行尾/引号）
    (
        re.compile(r"(?i)\b(authorization|proxy-authorization)\b\s*[:=]\s*[^\r\n\"']+"),
        r"\1: ***",
    ),
    # 裸 Bearer 令牌（可能出现在 URL 或异常正文里，前面没有 Authorization）
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-+/=]{6,}"), r"\1 ***"),
    # cookie: xxx / token=xxx / SESSDATA=xxx / api_key=xxx …
    (
        re.compile(
            r"(?i)\b(cookie|token|access_token|refresh_token|api[_-]?key|secret|"
            r"password|passwd|sessdata|bili_jct|dedeuserid__ckmd5)\b"
            r"(\s*[:=]\s*)([^\s,;&\"'）)]*)"
        ),
        r"\1\2***",
    ),
)


def redact(value: object) -> str:
    """把文本里「像凭据」的片段打码。**只用于日志**，不要拿它改用户可见文案。

    · `Cookie: SESSDATA=abc` → `Cookie: ***`
    · `Authorization: Bearer xyz` → `Authorization: ***`
    · 其它文本原样返回（`None` → `""`）。
    """
    text = "" if value is None else str(value)
    for pattern, repl in _CRED_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def mask_qq(value: object) -> str:
    """把 5 位以上的数字串打码成 `10****01`。

    短于 5 位的不动（`[群1]` 这种测试用假号没有隐私含义）。
    """
    text = "" if value is None else str(value)

    def _mask(match: re.Match) -> str:
        digits = match.group(0)
        if len(digits) < 5:
            return digits
        return f"{digits[:2]}****{digits[-2:]}"

    return re.sub(r"\d{5,}", _mask, text)


def sanitize(value: object) -> str:
    """先做凭据打码，再对剩余 5 位及以上数字做 QQ/群号打码。

    专用于异常文案、外部/模型短理由、兜底标识等进入日志或状态的文本。
    先 `redact` 再 `mask_qq` 可保证纯数字凭据（如 `token=1000000001`）
    整段变成 `token=***` 而不是露出首尾数字。
    """
    return mask_qq(redact(value))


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


def tag(umo: str | None, mask: bool = True) -> str:
    """带方括号的标识，方便直接塞进 f-string。

    默认 `mask=True`（`[群10****22]` / `[私10****51]`），兑现 README 脱敏承诺；
    测试短号（如 `[群1]`）不受影响。仅当调用方显式传 `mask=False` 时保留原号。
    """
    text = sid(umo)
    return f"[{mask_qq(text) if mask else text}]"

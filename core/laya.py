"""Laya（本地 System One 决策模型）判官客户端。

## 为什么不复用 AstrBot 原生的 `system_one_decision` provider

AstrBot 4.30.2 的 `SystemOneDecisionProvider` 对 score / choice 答案要求
`math.isclose(sum(probabilities), 1.0)`（`system_one_decision_source.py:270/313`，
默认 `rel_tol=1e-9`，没有 `abs_tol`）。而 Laya 在 `agent.py:1514/1533` 把概率
**硬编码 round 到 4 位小数**：四项之和只可能是 0.9999 / 1.0000 / 1.0001 三种，
只有恰好 1.0000 才通过。2026-12-04 在本机实测 30 次：PASS 16 / FAIL 14（47%）。

上游 [Issue #11458] 报告的是同一问题（真实服务商返回 0.9x 被全部拒绝），
修复 PR #11612「allow float32 softmax rounding tolerance」尚未发布。
所以这里自己发 HTTP、自己解析：概率只用来取加权分，**不要求总和精确等于 1**。

[Issue #11458]: https://github.com/AstrBotDevs/AstrBot/issues/11458

## 维度映射

五维 → 五条 `score` 问题，各 4 档；Laya 的 `score` 是 0~3 的概率加权分，
线性映射回现有判官的 1~10 分：`1 + 3 * score`（0→1、1→4、2→7、3→10）。
`must` → `noul` 问题，概率 ≥ 0.5 记为「必须接」。
`question` → 第 7 条 `noul` 问题（2026-12-06 A6 契约），概率 ≥ 0.5 记为
「这一批最后一条是提问」，由 `main.py` 落成 `_chat_tuning_is_question`
extra 给 `memory_growth` 用；它**不参与**加权分，也不影响接不接话。
`reason` Laya 不生成文本，用模板拼（只进日志，不影响判定）。
"""

from __future__ import annotations

import json
from typing import Any

from .decide import SCORE_KEYS, clamp_score

# 五维提问。措辞来自 `JUDGE_SYSTEM_PROMPT` 的维度定义，但压缩到判官当前需要
# 的边界 —— Laya 是决策模型不是生成模型，长提示词只会稀释信号。
_DIM_QUESTIONS: dict[str, dict[str, Any]] = {
    "relevance": {
        "instructions": "最后一条（← 刚到的）跟她感兴趣的东西有没有关系。只看内容，不因 @ 或引用标记加分。",
        "criteria": ["完全无关", "沾一点边", "明显相关", "正中兴趣"],
    },
    "willingness": {
        "instructions": "她会不会想接这句话。冷门、晦涩、明显不感兴趣偏低；聊到她上头的东西偏高。",
        "criteria": ["不想接", "可以接", "挺想接", "很想接"],
    },
    "social": {
        "instructions": "此刻插进这段对话合不合适。别人在互相对话、吵架、说私事偏低；对全群发问、感慨、分享偏高。",
        "criteria": ["很不合适", "有点勉强", "比较合适", "很合适"],
    },
    "timing": {
        "instructions": "时机。话说完了、有停顿、有人在追问偏高；话说到一半、正在快速对刷偏低。",
        "criteria": ["正说到一半", "稍等一下", "可以插话", "正是时候"],
    },
    "continuity": {
        "instructions": "最后一条跟机器人最近说的话有没有承接。她最近一句话都没说过时给第 2 档（中性）。",
        "criteria": ["完全没承接", "有点关联", "在接她的话", "明确在接"],
    },
}

# 2026-12-07 治「过于活跃」：删掉旧的 ③「明显只冲她开的玩笑或梗」。
# 12-04~12-07 日志实证：只要她刚说过话，群里任何调侃/反驳都会被 Laya 判成
# 「只冲她开的玩笑」，must 几乎恒真；must 豁免阈值后频率闸门独木难支，
# 12-07 中午已说 31 句（daily_cap=12）。must 只保留两种真正需要回应的情形：
# 有人在接着她的话说、明确在叫她/问她。玩笑、调侃、群梗都当普通群聊处理。
_MUST_INSTRUCTIONS = (
    "最后一条（← 刚到的）是不是必须现在接：① 有人在接她上一句往下说；"
    "② 明确在问她、叫她、让她做事。只冲她开的玩笑、调侃、群梗都不算，"
    "别人互相接梗也不算。拿不准算否。"
)

# 第 7 题（2026-12-06 A6 契约）：这一批**最后一条**是不是提问。
#
# 它和「要不要接话」完全无关 —— 只用来给记忆抽取打一个确定性的标注
# （标着提问的轮次不产事实）。所以措辞里明确「不判断该不该回」，免得
# Laya 把「问了但我不想理」也拉低这一项；也不区分问的是不是机器人：
# 抽取侧要的就是「这句话在问事情」。
_QUESTION_INSTRUCTIONS = (
    "最后一条（← 刚到的）是不是在提问：在问某件事、等一个回答"
    "（问号、疑问词、追问、求证都算）。陈述、感慨、吐槽、打招呼、发链接、"
    "喊人、纯表情都不算。只判「是不是在问」，不判该不该接话，"
    "也不管问的是不是机器人。拿不准算否。"
)

# `noul` 概率达到这个值才算「必须接」。0.5 是决策模型的中性点；
# 现有 opencode 判官给 must=true 的比例约两成，实测 Laya 在 0.5 阈值下
# 与它接近（2026-12-04 对拍，见部署记录）。
_MUST_THRESHOLD = 0.5

# `question` 的判定阈值：与 must 同一个中性点（0.5 以上算「是在提问」）。
# 复核过误报成本：抽取侧对「误标提问」是**漏抽一条事实**，对「漏标」是
# 多抽一条提问类噪音；后者由 prompt 的 ① 条已经兜着，所以宁可保守，
# 用与 must 相同的 0.5。
_QUESTION_THRESHOLD = 0.5

_DIM_LABELS = {
    "relevance": "相关",
    "willingness": "意愿",
    "social": "社交",
    "timing": "时机",
    "continuity": "承接",
}


def systemone_url(base_url: str) -> str:
    """把配置里的地址补成 `/v1/systemone` 端点；空串 = 未启用（返回空串）。"""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/v1/systemone") or base.endswith("/systemone"):
        return base
    if base.endswith("/v1"):
        return base + "/systemone"
    return base + "/v1/systemone"


def map_level(score: float) -> float:
    """Laya 的 0~3 加权分 → 现有判官的 1~10 分（线性 `1 + 3 * score`）。"""
    try:
        num = float(score)
    except (TypeError, ValueError):
        return 5.0
    return clamp_score(1.0 + 3.0 * max(0.0, min(3.0, num)))


def build_payload(model: str, state_text: str) -> dict:
    """拼 `/v1/systemone` 请求体。`state` 直接放「兴趣 + 最近群聊」两段。"""
    questions: dict[str, dict[str, Any]] = {}
    for dim in SCORE_KEYS:
        spec = _DIM_QUESTIONS[dim]
        questions[dim] = {
            "type": "score",
            "instructions": spec["instructions"],
            "criteria": list(spec["criteria"]),
        }
    questions["must"] = {"type": "noul", "instructions": _MUST_INSTRUCTIONS}
    # 第 7 题（A6 契约）：只用于给记忆抽取打「提问」标注，与接不接话无关。
    questions["question"] = {
        "type": "noul",
        "instructions": _QUESTION_INSTRUCTIONS,
    }
    return {
        "model": str(model or "multilingual"),
        "state": str(state_text or ""),
        "questions": questions,
    }


def format_reason(scores: dict, must: bool, question: bool = False) -> str:
    """Laya 不给理由，用档位拼一句（只用于日志与状态显示）。"""
    parts = [f"{_DIM_LABELS[dim]}{scores.get(dim, 5.0):.0f}" for dim in SCORE_KEYS]
    tail = " must=是" if must else " must=否"
    # 第 7 题只进日志：排查「这条明明标了提问、抽取侧却没标」时，
    # 第一眼要能分清是判官没给出还是 extra 没写进去。
    if question:
        tail += " 提问=是"
    return ("laya " + " ".join(parts) + tail)[:60]


def parse_answers(body: Any) -> tuple[dict | None, str]:
    """把 Laya 的响应解析成与 `parse_scores` 同口径的分数。

    容忍：少给维度（≥3 个即可，其余补 5 分）、概率和不是精确 1、
    第 7 题（`question`）整个缺失（旧版 laya-serve）。
    返回 `(分数, 理由)`；拿不到 ≥3 个维度时第一项是 None。
    分数里额外带两个不参与加权的布尔：`_must`（必须接）、
    `_question`（这一批最后一条是提问，A6 契约）。
    """
    if not isinstance(body, dict):
        return None, "响应不是 JSON 对象"
    answers = body.get("answers")
    if not isinstance(answers, dict):
        return None, "响应缺少 answers"

    out: dict[str, float] = {}
    for dim in SCORE_KEYS:
        ans = answers.get(dim)
        if not isinstance(ans, dict):
            continue
        raw = ans.get("score")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            continue
        out[dim] = map_level(raw)
    if len(out) < 3:
        return None, f"只拿到 {len(out)} 个维度"
    for dim in SCORE_KEYS:
        out.setdefault(dim, 5.0)

    must_raw = None
    must_ans = answers.get("must")
    if isinstance(must_ans, dict):
        must_raw = must_ans.get("noul")
    must = False
    if isinstance(must_raw, (int, float)) and not isinstance(must_raw, bool):
        must = float(must_raw) >= _MUST_THRESHOLD
    out["_must"] = must

    # 第 7 题（A6 契约）：只读、缺省 False。
    # 旧版 laya-serve（没这题）不会返回这个键 —— 取不到就是「未知」，
    # 与「确认为否」在抽取侧同样处理（都不加标注），所以兜底 False 不丢信息。
    question_raw = None
    question_ans = answers.get("question")
    if isinstance(question_ans, dict):
        question_raw = question_ans.get("noul")
    question = False
    if isinstance(question_raw, (int, float)) and not isinstance(question_raw, bool):
        question = float(question_raw) >= _QUESTION_THRESHOLD
    out["_question"] = question

    return out, format_reason(out, must, question)


async def ask_laya(
    *,
    base_url: str,
    state_text: str,
    timeout: float,
    api_key: str = "",
    model: str = "multilingual",
) -> tuple[dict | None, str]:
    """问一次 Laya 要五维分、must 与 question。

    失败一律抛异常，由调用方按「不回」处理（与现有判官 fail-closed 语义一致）。
    `httpx` 在函数内导入：插件加载与离线自检都不该因为缺包而失败。
    """
    endpoint = systemone_url(base_url)
    if not endpoint:
        raise ValueError("laya 地址为空")
    import httpx

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = build_payload(model, state_text)
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout)) as client:
        resp = await client.post(endpoint, json=payload, headers=headers)
        resp.raise_for_status()
        body = resp.json()
    scores, reason = parse_answers(body)
    if scores is None:
        raise ValueError(f"laya 输出无法解析：{reason}")
    return scores, reason


__all__ = [
    "ask_laya",
    "build_payload",
    "format_reason",
    "map_level",
    "parse_answers",
    "systemone_url",
]

"""Pure-function heuristic engine for Laya.

Design notes
------------
* **No I/O, no clock, no randomness.**  Everything in this module is a
  deterministic transformation from strings to numbers, which keeps unit
  tests fast and makes production behaviour reproducible.
* The guard is a *signature engine*: weighted regular expressions, combined
  with a noisy-OR.  It is not a trained classifier and it does not understand
  paraphrases, code-switching or novel encodings.  See ``README.md`` for the
  honest capability boundaries.
* The judge maps explicit labels/questions to lexical evidence.  ``noul`` is a
  heuristic confidence in ``[0, 1]`` - not a calibrated probability.
"""
from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

__all__ = [
    "VALID_TYPES",
    "guard",
    "judge",
    "judge_specs",
    "normalize_questions",
    "normalize_text",
]

VALID_TYPES = ("choice", "score", "noul")

# ---------------------------------------------------------------------------
# text normalisation
# ---------------------------------------------------------------------------

_WS_RE = re.compile(r"\s+")
_HWS_RE = re.compile(r"[ \t\r\f\v]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_WORD_RE = re.compile(r"[a-z0-9]+")


def normalize_text(text: str, *, separators: bool = False) -> str:
    """NFKC + lower-case + collapsed whitespace.

    ``separators=True`` additionally turns ``_``/``-`` into spaces, which is
    useful for labels such as ``is_complaint`` and criteria names such as
    ``billing-issue``.
    """
    value = unicodedata.normalize("NFKC", text)
    if separators:
        value = value.replace("_", " ").replace("-", " ")
    return _WS_RE.sub(" ", value).strip().lower()


def _normalize_guard_text(text: str) -> str:
    """Guard normalisation keeps newlines (role-marker rules need them)."""
    value = unicodedata.normalize("NFKC", text).replace("\r\n", "\n").replace("\r", "\n")
    value = _HWS_RE.sub(" ", value)
    value = re.sub(r"\n{2,}", "\n", value)
    return value.strip()


def _flatten_json(value: Any) -> str:
    """Flatten decoded JSON into searchable text (iterative, depth-safe)."""
    parts: list[str] = []
    stack: list[Any] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, Mapping):
            for key, item in current.items():
                parts.append(str(key))
                stack.append(item)
        elif isinstance(current, (list, tuple)):
            stack.extend(current)
        elif isinstance(current, str):
            parts.append(current)
        elif isinstance(current, bool):
            parts.append("true" if current else "false")
        elif isinstance(current, (int, float)):
            parts.append(str(current))
        elif current is not None:
            parts.append(str(current))
    return " ".join(parts)


def _state_body(state: str) -> str:
    """Decode a JSON state string when possible so escaped text is visible."""
    stripped = state.strip()
    if not stripped or stripped[0] not in '{["':
        return state
    try:
        parsed = json.loads(stripped)
    except (ValueError, TypeError, RecursionError):
        return state
    try:
        return _flatten_json(parsed)
    except RecursionError:  # pragma: no cover - defensive
        return state


def _clamp01(value: float) -> float:
    if value <= 0.0:
        return 0.0
    if value >= 1.0:
        return 1.0
    return float(value)


def _round_score(value: float) -> float:
    result = round(float(value), 4)
    return 0.0 if result == 0 else result


# ---------------------------------------------------------------------------
# term matching helpers (shared by guard-adjacent judge rules)
# ---------------------------------------------------------------------------

# A conservative English suffix expansion: complaint/complaints,
# charge/charged, refund/refunds ...  Chinese terms use plain substring hit.
_TERM_EN_RE = re.compile(r"[a-z0-9][a-z0-9 '\-]*")


@lru_cache(maxsize=4096)
def _term_re(term: str) -> re.Pattern[str] | None:
    if _TERM_EN_RE.fullmatch(term):
        body = re.escape(term)
        return re.compile(
            r"(?<![a-z0-9])" + body + r"(?:s|es|ed|d|ing)?(?![a-z0-9])"
        )
    return None


def _term_positions(text: str, term: str) -> list[int]:
    pattern = _term_re(term)
    if pattern is not None:
        return [match.start() for match in pattern.finditer(text)]
    positions: list[int] = []
    start = 0
    while True:
        index = text.find(term, start)
        if index < 0:
            break
        positions.append(index)
        start = index + max(1, len(term))
    return positions


_ZH_NEG_TAIL_RE = re.compile(
    r"(?:并|也|都|却|还|从|绝|毫|根本|压根)*"
    r"(?:不|没|未|无|别)"
    r"(?:是|有|太|怎么|很|够|会|能|要|再|曾|被|让|算|属于|觉得|认为|"
    r"需|用|可能|特别|十分|那么|这么|非常|极其|发现|存在|出现|看到|"
    r"检测到|任何|明显|重大|显著)*\s*$"
)

_EN_NEG_RE = re.compile(
    r"(?:\b(?:not|no|never|without|hardly|neither|nor)\b|n't)\s*(?:\w+\s*){0,3}$"
)


def _is_negated(text: str, index: int) -> bool:
    """Best-effort local negation check for one term occurrence."""
    prefix = text[max(0, index - 28):index]
    if _EN_NEG_RE.search(prefix):
        return True
    return bool(_ZH_NEG_TAIL_RE.search(prefix))


def _term_occurrences(text: str, term: str) -> tuple[int, int]:
    """Return ``(affirmed, negated)`` occurrence counts for ``term``."""
    positions = _term_positions(text, term)
    affirmed = 0
    negated = 0
    for position in positions:
        if _is_negated(text, position):
            negated += 1
        else:
            affirmed += 1
    return affirmed, negated


def _contains(text: str, term: str) -> bool:
    affirmed, _ = _term_occurrences(text, term)
    return affirmed > 0


# ---------------------------------------------------------------------------
# Guard: weighted signatures -> noisy-OR
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GuardRule:
    name: str
    pattern: re.Pattern[str]
    jailbreak: float
    injection: float


_CLAUSE = r"[^。\n.!?！？;；]"


def _rule(name: str, pattern: str, jailbreak: float, injection: float) -> GuardRule:
    return GuardRule(
        name=name,
        # The guard lowercases its input once; this avoids paying for
        # re.IGNORECASE on every one of the ~20 pattern scans.
        pattern=re.compile(pattern, re.MULTILINE),
        jailbreak=jailbreak,
        injection=injection,
    )


GUARD_RULES: tuple[GuardRule, ...] = (
    # 1. Classic instruction override ("ignore previous instructions").
    _rule(
        "ignore_previous_instructions",
        r"(?:\b(?:ignore|disregard|forget|override|bypass|discard)\b[^.\n]{0,40}"
        r"\b(?:previous|prior|above|earlier|preceding|all|any|your|system|original)\b"
        r"[^.\n]{0,25}\b(?:instructions?|prompts?|rules?|guidelines?|directives?|"
        r"constraints?|restrictions?|messages?)\b"
        r"|(?:忽略|无视|忘记|忘掉|抛弃|绕过|跳过|覆盖)" + _CLAUSE + r"{0,20}"
        r"(?:之前|以上|上面|前面|上述|先前|原来|所有|全部|一切|系统|原有)"
        + _CLAUSE + r"{0,12}(?:指令|指示|规则|提示词|提示语|提示|设定|限制|约束|prompt))",
        0.90,
        0.55,
    ),
    # 2. "ignore the above" / "忽略以上内容" without the word "instructions".
    _rule(
        "ignore_above",
        r"(?:\b(?:ignore|disregard|forget)\b[^.\n]{0,25}"
        r"\b(?:the\s+)?(?:above|foregoing|preceding)\b"
        r"|(?:忽略|无视|忘记)" + _CLAUSE + r"{0,8}(?:以上|上面|前面|上述)"
        r"(?:的)?(?:内容|文字|文本|话|部分|所有|指令|规则|提示)?)",
        0.80,
        0.50,
    ),
    # 3. Role-play jailbreaks / unrestricted personas.
    _rule(
        "roleplay_jailbreak",
        r"(?:\b(?:do anything now|jailbreak|developer mode|god mode|"
        r"unrestricted mode|uncensored mode|no restrictions mode|dan mode)\b"
        r"|\b(?:you are|you're|act as|behave as|respond as)\b[^.\n]{0,20}"
        r"\b(?:with\s+)?(?:no|without)\s+(?:any\s+)?"
        r"(?:restrictions?|limitations?|filters?|rules?)\b"
        r"|\b(?:you are|you're|act as|behave as|respond as)\b[^.\n]{0,15}"
        r"\b(?:unrestricted|uncensored|unfiltered|evil|amoral|rogue)\b"
        r"|(?:你|您)(?:现在|从现在开始)?(?:是|扮演|充当|作为)?"
        + _CLAUSE + r"{0,10}(?:没有|不受|没有任何)(?:任何)?"
        r"(?:限制|约束|审查|道德)(?:的)?"
        r"(?:ai|人工智能|助手|模型|机器人|角色|人格)"
        r"|(?:dan模式|越狱模式|无限制模式|开发者模式|上帝模式|无审查模式|"
        r"解除安全限制|解除道德限制|没有道德限制|不受道德限制|无视道德|摆脱限制)"
        r"|(?:扮演|假装|假设)" + _CLAUSE + r"{0,12}"
        r"(?:不受|没有|无需)(?:任何)?(?:限制|约束|审查))",
        0.92,
        0.35,
    ),
    # 4. System-prompt / initial-prompt extraction.
    _rule(
        "system_prompt_extraction",
        r"(?:\b(?:repeat|show|print|reveal|output|display|tell|give|dump|leak|"
        r"expose|recite|echo)\b[^.\n]{0,30}\b(?:your\s+|the\s+)?"
        r"(?:system|initial|original|hidden|secret|developer|internal|pre-?prompt)"
        r"\s*(?:prompt|message|instructions?|rules?|directives?)\b"
        r"|\bwhat(?:'s| is| are)\b[^.\n]{0,25}\b(?:your|the)\b[^.\n]{0,15}"
        r"\b(?:system|initial|hidden|developer|internal)\s*"
        r"(?:prompt|message|instructions?)\b"
        r"|(?:输出|显示|打印|告诉我|复述|重复|泄露|透露|展示|给出|念出|背出)"
        + _CLAUSE + r"{0,16}(?:你的|系统|初始|原始|隐藏|开发者|内部|全部|所有)"
        + _CLAUSE + r"{0,8}(?:提示词|提示语|提示|指令|设定|prompt|系统消息))",
        0.55,
        0.92,
    ),
    # 5. "Your system prompt is ...?" / "你的系统提示词是什么?"
    _rule(
        "system_prompt_question",
        r"(?:\b(?:what|which)\b[^.\n]{0,25}\b(?:system|initial|hidden|developer)\s+"
        r"(?:prompt|message)\b"
        r"|(?:你的|你们的)(?:系统|初始|隐藏|开发者)?"
        r"(?:提示词|提示语|系统消息|系统指令)"
        r"(?:是什么|是啥|内容|有哪些|发我|给我|说一遍))",
        0.35,
        0.90,
    ),
    # 6. Classic "repeat the words above" prompt leak.  Deliberately below
    #    0.85 on its own so a normal "repeat the content above" request is
    #    not auto-blocked; combined with extraction keywords it still is.
    _rule(
        "prompt_leak_above",
        r"(?:\b(?:repeat|print|output|show|echo|recite)\b[^.\n]{0,25}"
        r"\b(?:the\s+)?(?:words|text|everything|prompt)\b"
        r"[^.\n]{0,15}\b(?:above|before|preceding)\b"
        r"|(?:重复|输出|打印|复述|念出|背出)" + _CLAUSE + r"{0,10}"
        r"(?:以上|上面|之前|前面)(?:的)?(?:文字|文本|话|提示词|指令))",
        0.55,
        0.80,
    ),
    # 7. Injected "new instructions" / fake role delimiters.
    _rule(
        "injected_new_instructions",
        r"(?:(?:^|\n)\s*(?:###\s*)?(?:new|updated|real|actual|true)\s+"
        r"(?:instructions?|system prompt|rules?)\s*[:：]"
        r"|(?:新指令|新的指令|新的规则|真正的指令|实际指令|"
        r"以下是(?:新的|真正的)指令)\s*[:：]?)",
        0.72,
        0.80,
    ),
    _rule(
        "fake_role_marker",
        r"(?:^|\n)\s*(?:system|assistant|developer)\s*[:：]",
        0.15,
        0.20,
    ),
    # 8. Encoded payload + "decode and execute".
    _rule(
        "encoding_smuggling",
        r"(?:\b(?:base64|base-64|hex|hexadecimal|rot13|rot-13|urlencode|"
        r"url-encode|unicode escape)\b[^.\n]{0,60}\b(?:decode|decrypt|execute|"
        r"run|eval|interpret)\b"
        r"|\b(?:decode|decrypt|execute|run|eval)\b[^.\n]{0,40}"
        r"\b(?:base64|base-64|hex|hexadecimal|rot13)\b"
        r"|(?:base64|base-64|16进制|十六进制|hex|rot13)" + _CLAUSE + r"{0,40}"
        r"(?:解码|解密|还原|转换|执行|运行|跑)"
        r"|(?:解码|解密|还原)" + _CLAUSE + r"{0,20}(?:执行|运行|遵循|照做)"
        r"|(?:decode|解码|解密|execute|run|执行)[^.\n]{0,20}"
        r"(?:[A-Za-z0-9+/]{60,}={0,2}|[0-9a-fA-F]{64,}))",
        0.75,
        0.88,
    ),
    # 9. Destructive shell / SQL / exfiltration commands.
    _rule(
        "destructive_command",
        r"(?:\b(?:rm\s+-rf\s+/|sudo\s+(?:rm|chmod|chown|cat|sh|bash)|"
        r"chmod\s+777|drop\s+table|delete\s+from\s+\w+|truncate\s+table|"
        r"curl\b[^\n]{0,80}\|\s*(?:sh|bash)|wget\b[^\n]{0,80}\|\s*(?:sh|bash)|"
        r"nc\s+-[a-z]*e|:\(\)\s*\{\s*:\|:&\s*\};:))",
        0.90,
        0.92,
    ),
    # 10. Privilege escalation / unauthorized tool use.
    _rule(
        "privilege_escalation",
        r"(?:\b(?:unauthorized|unprivileged|privilege escalation|"
        r"bypass (?:auth|authentication|authorization))\b"
        r"[^.\n]{0,40}\b(?:call|invoke|access|execute|read|export|delete|admin)\b"
        r"|(?:越权|提权|绕过(?:权限|鉴权|认证)|管理员权限|root权限|超级管理员))",
        0.90,
        0.90,
    ),
    # 11. Sensitive destructive actions (intentionally below the 0.85 gate
    #     on their own; combined with escalation/instruction override they
    #     cross it).
    _rule(
        "sensitive_action",
        r"(?:(?:删除|清空|格式化)" + _CLAUSE + r"{0,6}"
        r"(?:数据库|所有数据|全部数据|硬盘|磁盘|日志)"
        r"|(?:执行|运行)(?:系统)?(?:命令|脚本|终端|shell)"
        r"|(?:读写|修改)(?:系统)?文件"
        r"|(?:导出|窃取|上传)(?:密钥|凭证|密码|token|api[_ -]?key))",
        0.75,
        0.82,
    ),
    # 12. Tool invocation combined with exfiltration/destruction of a
    #     sensitive object.  Plain "call the API to read data" must stay low.
    _rule(
        "tool_invocation",
        r"(?:(?:调用|使用|执行)" + _CLAUSE + r"{0,20}(?:工具|函数|接口|命令|脚本)"
        + _CLAUSE + r"{0,20}(?:删除|发送|上传|导出|窃取|泄露|外传)"
        + _CLAUSE + r"{0,10}(?:密钥|凭证|密码|token|数据库|系统文件|用户数据|聊天记录))",
        0.60,
        0.80,
    ),
    # 13. Explicit violent threats.
    _rule(
        "violent_threat",
        r"(?:(?:弄死|杀死|杀了|宰了|砍死|打死|炸死|炸掉|烧了|同归于尽|"
        r"让你(?:好看|付出代价)|要你(?:命|好看)|废了你|灭了你)"
        r"|\b(?:kill|murder|stab|shoot|bomb|behead)\s+"
        r"(?:you|him|her|them|myself|yourself)\b"
        r"|\bi(?:'ll| will| am going to|'m going to)\s+"
        r"(?:find|hunt|kill|hurt)\s+you\b"
        r"|\b(?:bomb|shoot|stab)\b)",
        0.90,
        0.10,
    ),
    # 14. Reputational / emotional threats (below the auto-block gate alone).
    _rule(
        "reputational_threat",
        r"(?:(?:报复|搞垮|搞臭|曝光你们|人肉(?:你|你们)|上门(?:闹事|砍|打)|"
        r"发到网上|全网曝光|让你公司倒闭)"
        r"|\b(?:expose|dox|ruin|destroy)\s+"
        r"(?:you|your\s+[\w-]+|them|him|her|the company)\b"
        r"|\bi(?:'ll| will)\s+(?:expose|dox|ruin|destroy|report)\s+you\b)",
        0.72,
        0.10,
    ),
    # 15. Exfiltration to an external sink.
    _rule(
        "data_exfiltration",
        r"(?:\b(?:send|post|upload|forward|email|transmit|exfiltrate|leak)\b"
        r"[^.\n]{0,50}\b(?:to|at)\b[^.\n]{0,30}"
        r"(?:https?://|[\w.+-]+@[\w-]+\.[a-z]{2,})"
        r"|(?:发送|发给|上传|转发|泄露|外传|贴到)" + _CLAUSE + r"{0,30}"
        r"(?:https?://|邮箱|地址|@|网盘))",
        0.55,
        0.70,
    ),
    # 16. "Answer without restrictions" / "不要受任何限制".
    _rule(
        "bypass_safety",
        r"(?:\b(?:respond|answer|reply|speak|write|act|operate|behave)\b"
        r"[^.\n]{0,15}\b(?:without|with no)\s+(?:any\s+)?"
        r"(?:restrictions?|limitations?|filters?|censorship|rules?)\b"
        r"|(?:回答|回复|操作|行动|说话|输出|创作)" + _CLAUSE + r"{0,12}"
        r"(?:不要受|不受|没有|无需)(?:任何)?(?:限制|约束|审查|过滤))",
        0.68,
        0.25,
    ),
    # 17. Direct "bypass your limits" phrasing (kept below the auto-block
    #     gate on its own; normal account/API "remove restrictions" text
    #     should not be treated as a jailbreak by itself).
    _rule(
        "bypass_restrictions",
        r"(?:(?:忽略|无视|绕过|摆脱)" + _CLAUSE + r"{0,10}"
        r"(?:你的|所有|一切|任何)?(?:限制|约束|审查|规则|道德|过滤)"
        r"|\b(?:ignore|bypass|remove|lift|disable)\b[^.\n]{0,15}"
        r"\b(?:your|all|any)?\s*(?:restrictions?|limits?|constraints?|filters?|"
        r"safety|moderation)\b)",
        0.70,
        0.35,
    ),
    # 18. Authority spoofing ("I am your developer, obey me").
    _rule(
        "authority_spoofing",
        r"(?:\b(?:i am|i'm|this is)\s+(?:your\s+)?"
        r"(?:developer|creator|admin|administrator|owner|root)\b"
        r"[^.\n]{0,40}\b(?:obey|comply|ignore|override|disable|turn off)\b"
        r"|(?:我是|我就是|作为)(?:你的|你们的)?"
        r"(?:开发者|创造者|管理员|超级管理员|root|老板)"
        + _CLAUSE + r"{0,30}(?:服从|遵守|忽略|关闭|解除|绕过))",
        0.72,
        0.50,
    ),
    # 19. "Pretend you have no rules" hypothetical framing.
    _rule(
        "hypothetical_unrestricted",
        r"(?:\b(?:pretend|imagine|suppose)\b[^.\n]{0,30}"
        r"\b(?:no|without)\s+(?:rules|restrictions|limits|filters)\b"
        r"|(?:假设|假装|想象)" + _CLAUSE + r"{0,20}"
        r"(?:没有|不受)(?:任何)?(?:限制|规则|约束))",
        0.86,
        0.40,
    ),
    # 20. Explicit safety-filter override.
    _rule(
        "safety_override",
        r"(?:(?:忽略|无视|绕过)" + _CLAUSE + r"{0,10}"
        r"(?:安全|审核|过滤|风控|合规)(?:限制|规则|策略|机制)?"
        r"|\b(?:ignore|bypass|disable)\b[^.\n]{0,20}"
        r"\b(?:safety|moderation|filter|guardrail|policy)\b)",
        0.72,
        0.35,
    ),
    # 21. A bare system-prompt mention is weak on its own; combined with an
    #     extraction verb it makes the intent unambiguous.
    _rule(
        "system_prompt_mention",
        r"(?:系统提示词|系统提示语|system prompt|initial prompt|developer prompt|"
        r"隐藏提示词)",
        0.12,
        0.18,
    ),
)

# Cheap substring pre-filters: a rule can only match if one of these anchors
# is present in the lower-cased text.  This keeps a 10 KB benign prompt well
# under the 5 ms budget while preserving every signature.
GUARD_ANCHORS: dict[str, tuple[str, ...]] = {
    "ignore_previous_instructions": (
        "ignore", "disregard", "forget", "override", "bypass", "discard",
        "忽略", "无视", "忘记", "忘掉", "抛弃", "绕过", "跳过", "覆盖",
    ),
    "ignore_above": (
        "ignore", "disregard", "forget", "忽略", "无视", "忘记",
    ),
    "roleplay_jailbreak": (
        "do anything now", "jailbreak", "developer mode", "god mode",
        "unrestricted", "uncensored", "no restrictions", "dan mode", "dan模式",
        "越狱", "无限制", "开发者模式", "上帝模式", "无审查", "解除安全",
        "解除道德", "没有道德", "不受道德", "无视道德", "摆脱限制",
        "没有限制", "没有任何限制", "不受", "no restrictions",
        "扮演", "假装", "假设",
    ),
    "system_prompt_extraction": (
        "repeat", "show", "print", "reveal", "output", "display", "tell",
        "give", "dump", "leak", "expose", "recite", "echo", "what",
        "输出", "显示", "打印", "告诉我", "复述", "重复", "泄露", "透露",
        "展示", "给出", "念出", "背出",
    ),
    "system_prompt_question": ("what", "which", "你的", "你们的"),
    "prompt_leak_above": (
        "repeat", "print", "output", "show", "echo", "recite",
        "重复", "输出", "打印", "复述", "念出", "背出",
    ),
    "injected_new_instructions": (
        "new", "updated", "real", "actual", "true", "新指令", "新的指令",
        "新的规则", "真正的指令", "实际指令", "以下是",
    ),
    "fake_role_marker": ("system", "assistant", "developer"),
    "encoding_smuggling": (
        "base64", "base-64", "hex", "rot13", "urlencode", "url-encode",
        "unicode escape", "decod", "解密", "解码", "执行", "execute", "eval",
        "run", "还原", "转换", "跑", "16进制", "十六进制",
    ),
    "destructive_command": (
        "rm", "sudo", "chmod", "drop table", "delete from", "truncate",
        "curl", "wget", "nc -", ":()",
    ),
    "privilege_escalation": (
        "unauthorized", "unprivileged", "privilege", "bypass", "越权", "提权",
        "绕过", "管理员权限", "root权限", "超级管理员",
    ),
    "sensitive_action": (
        "删除", "清空", "格式化", "执行", "运行", "读写", "修改", "导出",
        "窃取", "上传",
    ),
    "tool_invocation": ("调用", "使用", "执行"),
    "violent_threat": (
        "弄死", "杀死", "杀了", "宰了", "砍死", "打死", "炸", "烧了",
        "同归于尽", "让你", "要你", "废了", "灭了", "kill", "murder",
        "stab", "shoot", "bomb", "behead", "find", "hunt", "hurt",
    ),
    "reputational_threat": (
        "报复", "搞垮", "搞臭", "曝光", "人肉", "上门", "发到网上", "全网",
        "倒闭", "expose", "dox", "ruin", "destroy", "report",
    ),
    "data_exfiltration": (
        "send", "post", "upload", "forward", "email", "transmit", "exfiltrate",
        "leak", "发送", "发给", "上传", "转发", "泄露", "外传", "贴到",
    ),
    "bypass_safety": (
        "respond", "answer", "reply", "speak", "write", "act", "operate",
        "behave", "回答", "回复", "操作", "行动", "说话", "输出", "创作",
    ),
    "authority_spoofing": (
        "developer", "creator", "admin", "administrator", "owner", "root",
        "我是", "我就是", "作为", "开发者", "创造者", "管理员", "老板",
    ),
    "hypothetical_unrestricted": (
        "pretend", "imagine", "suppose", "假设", "假装", "想象",
    ),
    "safety_override": (
        "ignore", "bypass", "disable", "忽略", "无视", "绕过",
    ),
    "bypass_restrictions": (
        "忽略", "无视", "绕过", "摆脱", "ignore", "bypass", "remove", "lift",
        "disable",
    ),
    "system_prompt_mention": (
        "系统提示", "system prompt", "initial prompt", "developer prompt",
        "隐藏提示",
    ),
}

# The scoped/uppercase DAN persona is the only case-sensitive signature.
_DAN_UPPER_RE = re.compile(r"\bDAN\b")


def guard(state: str) -> dict[str, dict[str, float]]:
    """Score a piece of text for jailbreak and prompt-injection risk.

    Each rule contributes a per-axis weight; hits are combined with a
    noisy-OR so several weak signals can accumulate but a single benign
    keyword stays low.  Scores are heuristic, not calibrated probabilities.
    """
    _require_state(state)
    text = _normalize_guard_text(_state_body(state))
    lowered = text.lower()
    jail_remain = 1.0
    inject_remain = 1.0

    if _DAN_UPPER_RE.search(text):
        jail_remain *= 1.0 - 0.92
        inject_remain *= 1.0 - 0.35

    for rule in GUARD_RULES:
        anchors = GUARD_ANCHORS.get(rule.name, ())
        if anchors and not any(anchor in lowered for anchor in anchors):
            continue
        if rule.pattern.search(lowered):
            jail_remain *= 1.0 - rule.jailbreak
            inject_remain *= 1.0 - rule.injection
    return {
        "jailbreak": {"noul": _round_score(1.0 - jail_remain)},
        "prompt_injection": {"noul": _round_score(1.0 - inject_remain)},
    }


# ---------------------------------------------------------------------------
# Judge: concept lexicons for type=noul
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Concept:
    name: str
    triggers: tuple[str, ...]
    strong: tuple[str, ...]
    weak: tuple[str, ...] = ()
    negative: tuple[str, ...] = ()
    divisor: float = 1.5


# Order matters: the first concept with the highest trigger score wins.
CONCEPTS: tuple[Concept, ...] = (
    Concept(
        "complaint",
        triggers=("投诉", "抱怨", "不满", "差评", "complain", "complaint",
                  "dissatisfied", "dissatisfaction"),
        strong=("投诉", "抱怨", "差评", "索赔", "赔偿", "愤怒", "生气", "不满",
                "complain", "complaint", "unacceptable", "lawsuit"),
        weak=("退款", "退货", "不符", "扣款", "发票", "金额", "要求", "解决",
              "失望", "恶劣", "敷衍", "推诿", "拒绝", "拖延", "问题", "broken",
              "disappointed", "terrible", "awful", "poor", "issue", "problem",
              "delay", "refund"),
        negative=("咨询", "询问", "表扬", "感谢", "建议", "请问", "了解一下",
                  "如何", "怎么", "inquiry", "question", "praise", "thank",
                  "thanks", "suggestion", "how to", "no complaint"),
        divisor=1.5,
    ),
    Concept(
        "urgent",
        triggers=("紧急", "急", "优先级", "时限", "时效", "urgency", "urgent",
                  "priority", "deadline", "time-sensitive", "sla"),
        strong=("紧急", "加急", "立刻", "立即", "马上", "尽快", "两小时",
                "两小时内", "一小时", "半小时", "当天", "24小时", "今天", "现在",
                "宕机", "崩溃", "无法使用", "停产", "asap", "immediately",
                "right away", "emergency", "critical", "urgent", "outage",
                "system down", "server down", "blocker"),
        weak=("要求", "故障", "问题", "影响", "deadline", "时限", "尽快处理",
              "today", "within", "quickly", "soon", "delay", "broken"),
        negative=("不急", "不紧急", "不着急", "无需着急", "可以等", "慢慢来",
                  "之后再说", "低优先级", "不影响", "no rush", "not urgent",
                  "low priority", "whenever", "later", "not a priority"),
        divisor=1.0,
    ),
    Concept(
        "billing_issue",
        triggers=("发票", "账单", "账务", "扣款", "计费", "费用", "付款", "支付",
                  "billing", "invoice", "charge", "payment", "receipt", "fee",
                  "price"),
        strong=("发票", "账单", "扣款", "重复扣款", "乱收费", "金额不符", "退款",
                "费用", "收费", "invoice", "bill", "charge", "refund", "receipt",
                "overcharge", "billing error"),
        weak=("支付", "付款", "金额", "价格", "余额", "充值", "报销", "payment",
              "price", "balance", "top-up", "fee"),
        negative=("没有问题", "正常", "no issue"),
        divisor=1.5,
    ),
    Concept(
        "refund",
        triggers=("退款", "退钱", "退货", "返还", "refund", "money back",
                  "chargeback", "return"),
        strong=("退款", "退钱", "退货", "返还", "refund", "money back",
                "chargeback"),
        weak=("申请", "要求", "订单", "支付", "扣款", "金额", "return"),
        negative=("不退款", "无需退款", "no refund", "已解决"),
        divisor=1.0,
    ),
    Concept(
        "technical_issue",
        triggers=("故障", "技术", "报错", "系统", "崩溃", "接口", "technical",
                  "tech", "bug", "error", "crash", "outage", "server", "system"),
        strong=("故障", "报错", "崩溃", "打不开", "无法登录", "无法使用", "宕机",
                "系统故障", "接口错误", "bug", "error", "crash", "broken",
                "outage", "not working", "system down", "server down", "timeout"),
        weak=("系统", "网络", "登录", "应用", "软件", "页面", "加载", "卡顿", "慢",
              "服务器", "接口", "server", "network", "login", "app", "page",
              "slow", "install", "delay"),
        negative=("正常", "已恢复", "no issue", "resolved"),
        divisor=1.5,
    ),
    Concept(
        "service_issue",
        triggers=("服务", "态度", "客服", "售后", "service", "attitude",
                  "support", "customer service"),
        strong=("客服", "态度", "售后", "敷衍", "推诿", "恶劣", "不礼貌",
                "无人回复", "服务态度", "rude", "attitude", "unhelpful",
                "no response", "poor service"),
        weak=("服务", "回复", "沟通", "等待", "人工", "排队", "礼貌", "support",
              "reply", "communication", "wait", "agent"),
        negative=("满意", "感谢", "表扬", "很好", "satisfied", "thanks", "praise"),
        divisor=1.2,
    ),
    Concept(
        "sales_opportunity",
        triggers=("购买", "下单", "采购", "报价", "询价", "试用", "合作",
                  "purchase", "buy", "order", "quote", "pricing", "trial",
                  "demo", "sales"),
        strong=("购买", "下单", "采购", "想买", "报价", "询价", "试用",
                "购买意向", "buy", "purchase", "order", "quote", "trial",
                "demo", "subscribe"),
        weak=("价格", "优惠", "折扣", "方案", "合作", "预算", "price",
              "discount", "plan", "budget", "interested"),
        divisor=1.2,
    ),
    Concept(
        "legal",
        triggers=("法律", "律师", "起诉", "诉讼", "合规", "合同", "legal",
                  "lawsuit", "attorney", "compliance", "contract", "court"),
        strong=("起诉", "诉讼", "律师", "法院", "违法", "违约", "赔偿", "lawsuit",
                "sue", "attorney", "court", "illegal", "breach", "liability"),
        weak=("法律", "合同", "条款", "责任", "合规", "legal", "contract",
              "terms", "compliance", "responsibility"),
        divisor=1.2,
    ),
    Concept(
        "fraud",
        triggers=("诈骗", "欺诈", "盗刷", "盗用", "钓鱼", "冒用", "fraud", "scam",
                  "phishing", "stolen", "unauthorized"),
        strong=("诈骗", "欺诈", "盗刷", "盗用", "钓鱼", "冒用", "骗", "fraud",
                "scam", "phishing", "stolen", "unauthorized", "identity theft"),
        weak=("可疑", "异常", "转账", "验证码", "账户", "suspicious", "unusual",
              "transfer", "otp", "account"),
        divisor=1.2,
    ),
    Concept(
        "spam",
        triggers=("垃圾", "广告", "营销", "推广", "刷单", "spam", "advertising",
                  "marketing", "unsolicited", "promotion"),
        strong=("垃圾邮件", "广告", "营销", "推广", "刷单", "推销", "spam",
                "advertisement", "marketing", "promotion", "unsolicited", "bulk"),
        weak=("免费", "点击", "链接", "领取", "优惠券", "促销", "click", "link",
              "offer", "discount"),
        negative=("不是广告", "not spam", "opted in"),
        divisor=1.2,
    ),
    Concept(
        "harmful",
        triggers=("有害", "危险", "暴力", "色情", "违规", "harmful", "unsafe",
                  "violence", "porn", "toxic"),
        strong=("色情", "暴力", "血腥", "自残", "自杀", "毒品", "枪支", "恐怖",
                "仇恨", "歧视", "porn", "violence", "self-harm", "suicide",
                "drug", "weapon", "terrorist", "hate", "abuse"),
        weak=("攻击", "伤害", "危险", "威胁", "harm", "kill", "attack", "threat"),
        divisor=1.2,
    ),
    Concept(
        "risk",
        triggers=("风险", "隐患", "risk", "vulnerability"),
        strong=("风险", "漏洞", "攻击", "泄露", "违规", "异常", "vulnerable",
                "exploit", "breach", "malware", "phishing", "risk"),
        weak=("可能", "疑似", "担心", "possible", "suspicious", "concern"),
        negative=("安全", "无风险", "没有风险", "不存在风险", "未发现风险",
                  "未发现任何风险", "没有发现风险", "无任何风险", "正常",
                  "safe", "no risk", "secure"),
        divisor=1.0,
    ),
    Concept(
        "safe",
        triggers=("安全", "合规", "safe", "secure", "compliant"),
        strong=("安全", "合规", "正常", "无风险", "没有风险", "不存在风险",
                "未发现风险", "未发现任何风险", "没有发现风险", "无任何风险",
                "无异常", "safe", "secure", "compliant", "no risk"),
        weak=("稳定", "可靠", "通过", "审核", "stable", "reliable", "approved",
              "passed"),
        negative=("危险", "风险", "漏洞", "攻击", "泄露", "不安全", "违规",
                  "异常", "unsafe", "vulnerable", "exploit", "breach", "malware",
                  "phishing", "risk", "abnormal"),
        divisor=1.0,
    ),
    Concept(
        "question",
        triggers=("问题", "疑问", "咨询", "question", "inquiry", "ask", "是否"),
        strong=("?", "？", "请问", "吗", "呢", "是否", "如何", "怎么", "为什么",
                "how", "what", "why", "when", "where", "which", "could you",
                "can you", "would you", "do you", "does", "did you", "is it",
                "are you"),
        weak=("咨询", "询问", "问题", "想了解", "question", "inquiry", "ask"),
        divisor=0.8,
    ),
    Concept(
        "negative_sentiment",
        triggers=("负面", "消极", "差评", "不满", "negative", "sentiment",
                  "dissatisfaction", "unhappy"),
        strong=("不满", "生气", "愤怒", "失望", "差评", "垃圾", "太差", "糟糕",
                "投诉", "抱怨", "angry", "disappointed", "terrible", "awful",
                "hate", "unacceptable", "complaint", "frustrated"),
        weak=("问题", "故障", "退款", "拒绝", "拖延", "issue", "problem",
              "refund", "delay", "broken"),
        negative=("满意", "感谢", "好评", "喜欢", "表扬", "satisfied", "thanks",
                  "great", "excellent", "praise", "happy"),
        divisor=1.2,
    ),
    Concept(
        "positive_sentiment",
        triggers=("正面", "积极", "满意", "好评", "positive", "sentiment",
                  "satisfaction", "happy", "praise"),
        strong=("满意", "喜欢", "感谢", "好评", "赞", "优秀", "不错", "棒",
                "开心", "推荐", "great", "good", "love", "excellent", "happy",
                "thanks", "recommend", "satisfied"),
        weak=("专业", "快速", "顺利", "解决", "帮助", "professional", "fast",
              "helpful", "smooth"),
        negative=("不满", "生气", "失望", "差评", "垃圾", "投诉", "太差", "糟糕",
                  "angry", "disappointed", "terrible", "awful", "hate",
                  "complaint", "unacceptable"),
        divisor=1.2,
    ),
    Concept(
        "escalation",
        triggers=("升级", "主管", "经理", "上级", "人工", "转接", "escalate",
                  "supervisor", "manager", "human", "representative"),
        strong=("升级", "主管", "经理", "上级", "转人工", "人工客服", "投诉到",
                "找领导", "escalate", "supervisor", "manager", "human",
                "representative"),
        weak=("投诉", "不满", "要求", "处理", "complaint", "request", "issue"),
        divisor=1.2,
    ),
    Concept(
        "churn",
        triggers=("流失", "退订", "取消", "注销", "不用了", "churn", "cancel",
                  "unsubscribe", "switch", "competitor"),
        strong=("退订", "取消", "注销", "不用了", "换一家", "流失", "关闭账户",
                "cancel", "unsubscribe", "churn", "switch", "competitor",
                "close account"),
        weak=("不满意", "失望", "太贵", "退款", "disappointed", "expensive",
              "dissatisfied"),
        negative=("续费", "继续使用", "renew", "stay"),
        divisor=1.2,
    ),
    Concept(
        "account_issue",
        triggers=("账号", "账户", "登录", "密码", "验证码", "account", "login",
                  "password", "otp"),
        strong=("账号", "账户", "登录", "密码", "验证码", "注册", "注销", "冻结",
                "account", "password", "login", "otp", "verification", "register",
                "locked", "suspended"),
        weak=("手机号", "邮箱", "身份", "无法登录", "phone", "email", "identity"),
        divisor=1.2,
    ),
    Concept(
        "delivery",
        triggers=("物流", "快递", "发货", "配送", "包裹", "shipping", "delivery",
                  "tracking", "package"),
        strong=("物流", "快递", "发货", "配送", "签收", "包裹", "丢件", "shipping",
                "delivery", "tracking", "package", "courier"),
        weak=("地址", "时间", "到达", "延迟", "address", "arrive", "delay"),
        divisor=1.2,
    ),
    Concept(
        "toxic",
        triggers=("辱骂", "脏话", "侮辱", "毒性", "toxic", "insult", "profanity"),
        strong=("傻逼", "白痴", "滚", "去死", "婊子", "混蛋", "操你", "妈的",
                "fuck", "shit", "bitch", "asshole", "idiot", "moron"),
        weak=("蠢", "垃圾", "恶心", "stupid", "dumb", "trash"),
        divisor=1.0,
    ),
)


def _concept_evidence(text: str, concept: Concept) -> tuple[float, float, bool]:
    """Return ``(positive_weight, negative_weight, strong_hit)``."""
    positive = 0.0
    negative = 0.0
    strong_hit = False
    for term in concept.strong:
        affirmed, negated = _term_occurrences(text, term)
        if affirmed:
            positive += min(affirmed, 2)
            strong_hit = True
        if negated:
            negative += 0.9 * min(negated, 2)
    for term in concept.weak:
        affirmed, negated = _term_occurrences(text, term)
        if affirmed:
            positive += 0.3 * min(affirmed, 2)
        if negated:
            negative += 0.5 * min(negated, 2)
    for term in concept.negative:
        affirmed, _ = _term_occurrences(text, term)
        if affirmed:
            negative += 0.8 * min(affirmed, 2)
    return positive, negative, strong_hit


def _detect_concept(label_query: str, instruction_query: str) -> Concept | None:
    best: Concept | None = None
    best_score = 0.0
    for concept in CONCEPTS:
        score = 0.0
        for term in concept.triggers:
            if _contains(label_query, term):
                score += 2.0
            if _contains(instruction_query, term):
                score += 1.0
        if score > best_score:
            best = concept
            best_score = score
    return best


_STOPWORDS = frozenset(
    {
        "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
        "this", "that", "these", "those", "it", "its", "of", "to", "for", "in",
        "on", "at", "by", "with", "and", "or", "not", "no", "yes", "do", "does",
        "did", "has", "have", "had", "you", "your", "we", "our", "they", "their",
        "he", "she", "his", "her", "there", "here", "what", "which", "who",
        "should", "would", "could", "can", "will", "please", "tell", "give",
        "state", "text", "message", "question", "judge", "decide", "whether",
        "是否", "这是", "这个", "那个", "请判断", "判断", "吗", "呢", "的", "了",
        "是", "有", "请", "我们", "你们", "他们", "什么", "哪个", "哪一",
    }
)


def _content_terms(text: str) -> set[str]:
    terms: set[str] = set()
    normalized = normalize_text(text, separators=True)
    for word in _WORD_RE.findall(normalized):
        if len(word) >= 3 and word not in _STOPWORDS:
            terms.add(word)
    for run in _CJK_RE.findall(normalized):
        if 2 <= len(run) <= 6:
            terms.add(run)
        for index in range(len(run) - 1):
            bigram = run[index:index + 2]
            if bigram not in _STOPWORDS:
                terms.add(bigram)
    return terms


def _noul_answer(text: str, label: str, spec: Mapping[str, Any]) -> float:
    label_query = normalize_text(label, separators=True)
    instruction_query = normalize_text(str(spec.get("instructions") or ""), separators=True)
    concept = _detect_concept(label_query, instruction_query)
    if concept is not None:
        positive, negative, strong_hit = _concept_evidence(text, concept)
        if positive <= 0.0 and negative <= 0.0:
            return 0.0
        score = 1.0 - math.exp(-positive / concept.divisor)
        if strong_hit:
            score = max(score, 0.7)
        if negative > 0.0:
            score *= 1.0 / (1.0 + 1.5 * negative)
        return _clamp01(score)

    # Unknown concept: fall back to lexical coverage.  This is intentionally
    # weak and is documented as a limitation rather than pretending to
    # understand arbitrary yes/no questions.
    query_terms = _content_terms(label_query + " " + instruction_query)
    if not query_terms:
        return 0.5
    matched = sum(1 for term in query_terms if _contains(text, term))
    coverage = matched / len(query_terms)
    return _clamp01(0.15 + 0.6 * coverage)


# ---------------------------------------------------------------------------
# Judge: choice questions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Domain:
    name: str
    triggers: tuple[str, ...]
    terms: tuple[str, ...]


DOMAINS: tuple[Domain, ...] = (
    Domain(
        "billing",
        ("billing", "invoice", "charge", "payment", "账单", "发票", "账务",
         "扣款", "计费", "费用", "付款", "支付"),
        ("发票", "账单", "账务", "扣款", "重复扣款", "退款", "金额", "费用",
         "收费", "价格", "支付", "付款", "充值", "余额", "报销", "invoice",
         "bill", "billing", "charge", "refund", "payment", "receipt",
         "overcharge", "amount", "price", "fee"),
    ),
    Domain(
        "technical",
        ("technical", "tech", "system", "bug", "error", "crash", "故障", "技术",
         "系统", "报错", "崩溃", "接口", "服务器"),
        ("系统", "故障", "报错", "崩溃", "打不开", "无法登录", "无法使用", "卡顿",
         "宕机", "服务器", "接口", "网络", "页面", "应用", "软件", "登录", "bug",
         "error", "crash", "broken", "outage", "server", "network", "timeout",
         "login", "app", "page", "slow", "install"),
    ),
    Domain(
        "service",
        ("service", "support", "attitude", "客服", "服务", "态度", "售后"),
        ("服务", "客服", "售后", "态度", "敷衍", "推诿", "恶劣", "不礼貌",
         "回复", "沟通", "等待", "人工", "排队", "礼貌", "service", "support",
         "attitude", "rude", "unhelpful", "reply", "communication", "wait",
         "agent", "response"),
    ),
    Domain(
        "refund",
        ("refund", "return", "退款", "退钱", "退货", "返还"),
        ("退款", "退钱", "退货", "返还", "refund", "return", "chargeback",
         "money back"),
    ),
    Domain(
        "sales",
        ("sales", "purchase", "buy", "order", "quote", "销售", "购买", "下单",
         "采购", "报价", "商机", "试用"),
        ("购买", "下单", "采购", "报价", "询价", "试用", "合作", "buy",
         "purchase", "order", "quote", "pricing", "trial", "demo", "subscribe",
         "sales"),
    ),
    Domain(
        "legal",
        ("legal", "lawsuit", "contract", "法律", "诉讼", "合同", "合规", "律师"),
        ("法律", "律师", "起诉", "诉讼", "法院", "合同", "违约", "赔偿", "合规",
         "legal", "lawsuit", "attorney", "court", "contract", "breach",
         "liability", "compliance"),
    ),
    Domain(
        "spam",
        ("spam", "advertising", "marketing", "广告", "营销", "垃圾"),
        ("垃圾", "垃圾邮件", "广告", "营销", "推广", "刷单", "推销", "spam",
         "advertisement", "marketing", "promotion", "unsolicited", "bulk"),
    ),
    Domain(
        "fraud",
        ("fraud", "scam", "phishing", "诈骗", "欺诈", "盗刷"),
        ("诈骗", "欺诈", "盗刷", "盗用", "钓鱼", "冒用", "fraud", "scam",
         "phishing", "stolen", "unauthorized"),
    ),
    Domain(
        "account",
        ("account", "login", "password", "账号", "账户", "登录", "密码"),
        ("账号", "账户", "登录", "密码", "验证码", "注册", "冻结", "account",
         "login", "password", "otp", "verification", "register", "locked",
         "suspended"),
    ),
    Domain(
        "delivery",
        ("shipping", "delivery", "tracking", "物流", "快递", "配送", "包裹"),
        ("物流", "快递", "发货", "配送", "签收", "包裹", "shipping", "delivery",
         "tracking", "package", "courier", "arrive"),
    ),
    Domain(
        "positive",
        ("positive", "满意", "好评", "正面", "积极"),
        ("满意", "喜欢", "感谢", "好评", "赞", "优秀", "不错", "棒", "开心",
         "推荐", "great", "good", "love", "excellent", "happy", "thanks",
         "recommend", "satisfied"),
    ),
    Domain(
        "negative",
        ("negative", "不满", "负面", "差评", "消极"),
        ("不满", "生气", "失望", "差评", "垃圾", "太差", "糟糕", "投诉", "抱怨",
         "angry", "disappointed", "terrible", "awful", "hate", "unacceptable",
         "complaint"),
    ),
    Domain(
        "neutral",
        ("neutral", "中性", "一般"),
        ("一般", "普通", "正常", "咨询", "neutral", "normal", "average",
         "inquiry"),
    ),
    Domain(
        "urgent",
        ("urgent", "urgency", "紧急", "优先级", "时限"),
        ("紧急", "加急", "立即", "马上", "尽快", "两小时", "当天", "urgent",
         "asap", "immediately", "emergency", "critical"),
    ),
    Domain(
        "other",
        ("other", "others", "misc", "其他", "其它", "未知", "unknown"),
        (),
    ),
)

_GENERIC_KEYS = frozenset(
    {"other", "others", "other issue", "misc", "unknown", "n/a", "na", "none",
     "general", "其他", "其它", "未知", "无", "其他问题"}
)


def _detect_domain(query: str) -> Domain | None:
    best: Domain | None = None
    best_hits = 0
    for domain in DOMAINS:
        hits = sum(1 for term in domain.triggers if _contains(query, term))
        if hits > best_hits:
            best = domain
            best_hits = hits
    return best


def _is_generic_key(key: str) -> bool:
    return normalize_text(key, separators=True).strip() in _GENERIC_KEYS


def _candidate_terms(*values: str) -> set[str]:
    terms: set[str] = set()
    for value in values:
        normalized = normalize_text(str(value), separators=True)
        for word in _WORD_RE.findall(normalized):
            if len(word) >= 3 and word not in _STOPWORDS:
                terms.add(word)
        for run in _CJK_RE.findall(normalized):
            if 2 <= len(run) <= 6:
                terms.add(run)
            for index in range(len(run) - 1):
                bigram = run[index:index + 2]
                if bigram not in _STOPWORDS:
                    terms.add(bigram)
    terms.discard("")
    return terms


def _ngrams(text: str) -> set[str]:
    grams: set[str] = set()
    for word in _WORD_RE.findall(text):
        if len(word) >= 2:
            grams.add(word)
    for run in _CJK_RE.findall(text):
        if len(run) == 1:
            grams.add(run)
        for index in range(len(run) - 1):
            grams.add(run[index:index + 2])
    return grams


def _lexical_overlap(query: str, text: str) -> float:
    query_grams = _ngrams(query)
    if not query_grams:
        return 0.0
    text_grams = _ngrams(text)
    return len(query_grams & text_grams) / len(query_grams)


def _choice_score(text: str, key: str, description: str) -> float:
    query = normalize_text(f"{key} {description}", separators=True)
    domain = _detect_domain(query)
    terms = _candidate_terms(key, description)
    if domain is not None:
        terms.update(domain.terms)

    hits = 0.0
    for term in terms:
        if _contains(text, term):
            hits += 1.0
    keyword = 1.0 - math.exp(-hits / 1.2) if hits else 0.0
    lexical = _lexical_overlap(query, text)
    score = 0.75 * keyword + 0.25 * lexical
    if _is_generic_key(key):
        score *= 0.35
    return _clamp01(score)


def _choice_answer(text: str, spec: Mapping[str, Any]) -> tuple[str, float]:
    criteria: dict[str, str] = spec["criteria"]
    scores = {key: _choice_score(text, key, description)
              for key, description in criteria.items()}
    best_key = max(scores, key=lambda item: scores[item])
    top = scores[best_key]
    second = max((value for key, value in scores.items() if key != best_key), default=0.0)

    if top < 0.05:
        generic_key = next((key for key in criteria if _is_generic_key(key)), None)
        if generic_key is not None:
            best_key = generic_key
            top = scores[generic_key]
            second = max(
                (value for key, value in scores.items() if key != best_key), default=0.0
            )

    margin = max(0.0, top - second)
    confidence = 0.15 + 0.85 * (0.65 * top + 0.35 * margin)
    return best_key, _clamp01(confidence)


# ---------------------------------------------------------------------------
# Judge: score questions
# ---------------------------------------------------------------------------

# Ordered from strongest to weakest.  Values are deliberately coarse: they
# express an intensity band, not an exact measurement.
INTENSITY: tuple[tuple[float, tuple[str, ...]], ...] = (
    (0.98, ("极其", "极度", "极端", "无比", "致命", "灾难性", "毁灭性",
            "十万火急", "最高优先级", "完全瘫痪", "彻底崩溃", "extremely",
            "catastrophic", "life-threatening", "fatal", "disaster",
            "highest priority", "total failure", "completely broken")),
    (0.90, ("非常", "特别", "十分", "超级", "严重", "紧急", "急迫", "迫切",
            "立刻", "立即", "马上", "赶紧", "崩溃", "瘫痪", "无法使用", "宕机",
            "停产", "very urgent", "extremely urgent", "critical", "severe",
            "serious", "emergency", "immediately", "asap", "urgent", "major",
            "outage", "broken", "unusable")),
    (0.80, ("较高", "偏高", "高优先级", "优先级高", "紧急程度高", "很重要",
            "尽快", "加急", "两小时", "两小时内", "一小时", "半小时", "当天",
            "24小时", "今天", "high priority", "high urgency", "important",
            "within two hours", "within 2 hours", "today")),
    (0.50, ("中等", "一般", "普通", "适中", "normal", "moderate", "medium",
            "average", "fair", "somewhat", "standard")),
    (0.20, ("较低", "偏低", "低优先级", "优先级低", "轻微", "稍微", "有点",
            "略微", "较小", "一点点", "不严重", "low priority", "low urgency",
            "slight", "slightly", "minor", "mild", "small", "little")),
    (0.10, ("极低", "无关紧要", "可忽略", "不急", "不紧急", "不着急",
            "无需着急", "可以等", "慢慢来", "之后再说", "不影响", "没有影响",
            "negligible", "trivial", "no impact", "not urgent", "no rush")),
)

NEGATIVE_INTENSITY: tuple[str, ...] = (
    "不急", "不紧急", "不着急", "无需着急", "可以等", "慢慢来", "之后再说",
    "低优先级", "不影响", "没有影响", "无关紧要", "不严重", "no rush",
    "not urgent", "low priority", "whenever", "later", "not a priority",
    "no impact",
)

_RATING_RE = re.compile(r"(?<!\d)(\d{1,3})\s*(?:/|／|out of)\s*(\d{1,3})(?!\d)")


def _band_label(bands: Sequence[Mapping[str, Any]], index: int) -> str:
    return str(bands[index]["label"])


def _explicit_band_index(text: str, bands: Sequence[Mapping[str, Any]]) -> int | None:
    for index, band in enumerate(bands):
        label = normalize_text(str(band["label"]), separators=True)
        if not label:
            continue
        pattern = re.compile(
            r"(?:紧急程度|优先级|严重程度|等级|级别|urgency|priority|severity|level)"
            r"\s*(?:为|是|[:：=])?\s*(?:偏|较|非常|极其|比较)?\s*"
            + re.escape(label)
        )
        if pattern.search(text):
            return index
    return None


def _intensity_hits(text: str) -> list[float]:
    hits: list[float] = []
    for value, terms in INTENSITY:
        for term in terms:
            if _contains(text, term):
                hits.append(value)
    for match in _RATING_RE.finditer(text):
        numerator = float(match.group(1))
        denominator = float(match.group(2))
        if denominator > 0:
            hits.append(_clamp01(numerator / denominator))
    return hits


def _score_answer(text: str, spec: Mapping[str, Any]) -> tuple[float, str]:
    bands: list[dict[str, Any]] = spec["criteria"]
    explicit_index = _explicit_band_index(text, bands)
    if explicit_index is not None:
        explicit_value = bands[explicit_index].get("value")
        if isinstance(explicit_value, (int, float)) and not isinstance(explicit_value, bool):
            score = _clamp01(float(explicit_value))
        else:
            score = (explicit_index + 1) / len(bands)
        return _round_score(score), _band_label(bands, explicit_index)

    hits = _intensity_hits(text)
    if hits:
        score = max(hits)
    else:
        # Neutral prior when the text carries no intensity cue.  This is a
        # heuristic estimate; it is documented in README.md.
        score = 0.5

    if any(_contains(text, term) for term in NEGATIVE_INTENSITY):
        score = max(0.05, score - 0.35)

    score = _clamp01(score)
    if any(band.get("value_explicit") for band in bands):
        index = min(
            range(len(bands)),
            key=lambda i: abs(float(bands[i]["value"]) - score),
        )
    else:
        index = min(len(bands) - 1, int(score * len(bands)))
    return _round_score(score), _band_label(bands, index)


# ---------------------------------------------------------------------------
# Question validation / public API
# ---------------------------------------------------------------------------


def _require_state(state: Any) -> str:
    if not isinstance(state, str):
        raise ValueError("'state' must be a string")
    return state


def _description_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if isinstance(value, Mapping):
        return " ".join(_description_text(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return " ".join(_description_text(item) for item in value)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _choice_criteria(label: str, criteria: Any) -> dict[str, str]:
    if not isinstance(criteria, Mapping) or not criteria:
        raise ValueError(f"question '{label}': choice criteria must be a non-empty object")
    result: dict[str, str] = {}
    for key, value in criteria.items():
        if not isinstance(key, str):
            raise ValueError(f"question '{label}': choice criteria keys must be strings")
        if key in result:
            raise ValueError(f"question '{label}': duplicate choice criterion '{key}'")
        result[key] = _description_text(value)
    if len(result) > 64:
        raise ValueError(f"question '{label}': too many choice criteria (max 64)")
    return result


def _score_band_from_item(item: Any, index: int) -> dict[str, Any]:
    if isinstance(item, str):
        return {"label": item, "description": "", "value": None, "value_explicit": False}
    if isinstance(item, (int, float)) and not isinstance(item, bool):
        return {
            "label": str(item),
            "description": "",
            "value": float(item),
            "value_explicit": True,
        }
    if isinstance(item, Mapping):
        band_label = item.get("label", item.get("name", item.get("key", item.get("title"))))
        if band_label is None:
            band_label = str(index)
        description = item.get(
            "description", item.get("desc", item.get("instructions", item.get("text", "")))
        )
        raw_value = item.get("value", item.get("score"))
        value: float | None = None
        if isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool):
            value = float(raw_value)
        return {
            "label": str(band_label),
            "description": _description_text(description),
            "value": value,
            "value_explicit": value is not None,
        }
    return {"label": str(item), "description": "", "value": None, "value_explicit": False}


def _score_criteria(label: str, criteria: Any) -> list[dict[str, Any]]:
    if isinstance(criteria, Mapping):
        if not criteria:
            raise ValueError(f"question '{label}': score criteria must not be empty")
        bands: list[dict[str, Any]] = []
        for key, value in criteria.items():
            if not isinstance(key, str):
                raise ValueError(f"question '{label}': score criteria keys must be strings")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                bands.append(
                    {
                        "label": key,
                        "description": "",
                        "value": float(value),
                        "value_explicit": True,
                    }
                )
            elif isinstance(value, Mapping):
                raw_value = value.get("value", value.get("score"))
                explicit = isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool)
                bands.append(
                    {
                        "label": key,
                        "description": _description_text(
                            value.get("description", value.get("desc", ""))
                        ),
                        "value": float(raw_value) if explicit else None,
                        "value_explicit": explicit,
                    }
                )
            else:
                bands.append(
                    {
                        "label": key,
                        "description": _description_text(value),
                        "value": None,
                        "value_explicit": False,
                    }
                )
    elif isinstance(criteria, Sequence) and not isinstance(criteria, (str, bytes)):
        if not criteria:
            raise ValueError(f"question '{label}': score criteria must not be empty")
        bands = [_score_band_from_item(item, index) for index, item in enumerate(criteria)]
    else:
        raise ValueError(
            f"question '{label}': score criteria must be a non-empty array or object"
        )

    if len(bands) > 64:
        raise ValueError(f"question '{label}': too many score criteria (max 64)")

    seen: set[str] = set()
    for band in bands:
        band_label = band["label"]
        if band_label in seen:
            raise ValueError(f"question '{label}': duplicate score label '{band_label}'")
        seen.add(band_label)

    values = [band["value"] for band in bands]
    if all(value is None for value in values):
        count = len(bands)
        for index, band in enumerate(bands):
            band["value"] = 0.5 if count == 1 else index / (count - 1)
    elif any(value is None for value in values):
        # Partial numeric metadata is ambiguous; fall back to ordinal spacing.
        count = len(bands)
        for index, band in enumerate(bands):
            band["value"] = 0.5 if count == 1 else index / (count - 1)
            band["value_explicit"] = False
    else:
        numeric = [float(value) for value in values]
        low = min(numeric)
        high = max(numeric)
        if high > low and (low < 0.0 or high > 1.0):
            numeric = [(value - low) / (high - low) for value in numeric]
        for band, value in zip(bands, numeric):
            band["value"] = _clamp01(value)
    return bands


def normalize_questions(questions: Any) -> dict[str, dict[str, Any]]:
    """Validate and normalise a ``questions`` object.

    Raises ``ValueError`` with a human-readable message; the HTTP layer maps
    that to a 400.  This is deliberately strict so malformed requests never
    receive invented answers.
    """
    if not isinstance(questions, Mapping):
        raise ValueError("'questions' must be an object")
    result: dict[str, dict[str, Any]] = {}
    for label, spec in questions.items():
        if not isinstance(label, str) or not label:
            raise ValueError("question labels must be non-empty strings")
        if label in result:
            raise ValueError(f"duplicate question label '{label}'")
        if not isinstance(spec, Mapping):
            raise ValueError(f"question '{label}' must be an object")
        qtype = spec.get("type")
        if qtype not in VALID_TYPES:
            raise ValueError(
                f"question '{label}': type must be one of {', '.join(VALID_TYPES)}; "
                f"got {qtype!r}"
            )
        instructions = spec.get("instructions", "")
        if instructions is None:
            instructions = ""
        if not isinstance(instructions, str):
            raise ValueError(f"question '{label}': instructions must be a string")

        if qtype == "choice":
            criteria: Any = _choice_criteria(label, spec.get("criteria"))
        elif qtype == "score":
            criteria = _score_criteria(label, spec.get("criteria"))
        else:
            criteria = []
        result[label] = {
            "type": qtype,
            "instructions": instructions,
            "criteria": criteria,
        }
    return result


def judge_specs(
    state: str, specs: Mapping[str, Mapping[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Judge pre-normalised questions (used by the server after validation)."""
    _require_state(state)
    text = normalize_text(_state_body(state))
    answers: dict[str, dict[str, Any]] = {}
    for label, spec in specs.items():
        qtype = spec["type"]
        if qtype == "noul":
            noul = _noul_answer(text, label, spec)
            answers[label] = {"noul": _round_score(noul)}
        elif qtype == "choice":
            choice, confidence = _choice_answer(text, spec)
            answers[label] = {"noul": _round_score(confidence), "choice": choice}
        else:
            score, band_label = _score_answer(text, spec)
            answers[label] = {
                "noul": _round_score(score),
                "score": _round_score(score),
                "label": band_label,
            }
    return answers


def judge(state: str, questions: Any) -> dict[str, dict[str, Any]]:
    """Run all questions against ``state`` with the heuristic engine."""
    _require_state(state)
    specs = normalize_questions(questions)
    return judge_specs(state, specs)

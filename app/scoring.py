"""检索打分的唯一真源：search() 与 experiments/retrieval-bench 都调用这里。

为什么单独成模块：之前实验脚本自己复刻了一遍打分，导致"脚本说 dev 误命中 2、真实代码是 3"，
两套实现必然漂移。任何打分改动只改这里。

两段式设计（实测结论，见 experiments/retrieval-bench/select_params.py）：

1. 准入（admit）：两条独立通道，各挡各的噪声
   - 覆盖度通道：查询单元被卡片覆盖 >= cov_min，且命中的是强证据（整串/英文 token/短口语词）
     或语义不低。挡的是"命中一堆 2 字碎片"的长句噪声。
   - 语义通道：语义分 >= sem_min。挡的是覆盖率够但语义不相干的卡。
   不可答查询的覆盖度上限 0.333、语义上限 0.5538；可答查询的覆盖度下限 0.0（靠语义通道捞）、
   语义下限 0.5183（靠覆盖度通道捞）。两条通道各自有洞，合起来才没有。
2. 排序（blend）：sem 与 cov 线性混合。不用 RRF——1/51 量级的名次加分会让覆盖度高的
   干扰卡压过覆盖度低的正确卡（实测 holdout 0.8056 vs 0.7222）。
"""
from __future__ import annotations

import math
import re
from functools import lru_cache

CN_RUN = re.compile(r"[\u4e00-\u9fff]{2,}")
ALNUM = re.compile(r"[a-z0-9][a-z0-9_.+\-/]*")
TOKEN = re.compile(r"[a-z0-9]+")

# 中文长单元没整段命中时，允许用多长的碎片给部分分，以及每种碎片打几折。
# 实测（experiments/retrieval-bench/sweep_two.py，全部走真实 search()）：
# - 2 字碎片不打折时，查"撞库 代理池"里"代理池"命中"代理"，占比 0.667，
#   覆盖度 0.367 越过 0.35 门槛，把 blog-baidu-push-server-proxy 顶成 top1
#   （库里没有"代理池"这个概念）；打 0.75~0.30 任意折扣都能压掉，短查询误命中 1→0。
# - 3/4 字碎片不能砍：h13"管理端保存后，展示端还是上一次的值"就靠 2 字碎片
#   （保存 0.333、展示 0.2）撑起覆盖度 0.2582，直接删掉 2 字会让它掉出 top3
#   （holdout hit@3 0.9444→0.9167）；打折则保住 h3 并让 holdout hit@1 0.8056→0.8333。
# 取 0.5 是因为 0.75~0.30 全段指标相同，取中点不偏向任何边界。
FRAGMENT_SIZES = (4, 3, 2)
FRAGMENT_CREDIT = {4: 1.0, 3: 1.0, 2: 0.5}

# 英文 token 的部分命中折扣：前缀 0.7、词内子串 0.4。
# 实测必要性：查 `WER` 时 `wer` 是 `powershell` 的子串，纯 `in` 判断会让
# ego-browser 卡以覆盖度 1.0 抢走 top1（真正的 WER 卡只是并列）；`CDP` 同理会
# 命中 `hidden`/`background`。改成 token 边界后精确命中记 1.0、部分命中打折。
PREFIX_CREDIT = 0.7
INNER_CREDIT = 0.4
PARTIAL_MIN_LEN = 3


def query_units(query: str) -> list[str]:
    """查询的语义单元：中文连续段 + 英文/数字 token。不是滑窗碎片。"""
    low = query.lower()
    units = [run for run in CN_RUN.findall(low) if len(run) >= 2]
    units += ALNUM.findall(low)
    return list(dict.fromkeys(units))


@lru_cache(maxsize=512)
def _text_tokens(text: str) -> tuple[frozenset[str], frozenset[str]]:
    """卡片文本的 token 集合 + 相邻 token 拼接集合（处理 utf-16le 这类分隔写法）。"""
    toks = TOKEN.findall(text)
    joined = set(toks)
    for left, right in zip(toks, toks[1:]):
        joined.add(left + right)
    return frozenset(toks), frozenset(joined)


def _strip_sep(unit: str) -> str:
    return unit.replace("-", "").replace("_", "").replace(".", "").replace("/", "")


def alnum_hit(unit: str, text: str) -> float:
    """英文/数字单元在卡片里的命中强度（0~1）。按 token 边界判断，不用裸子串。"""
    toks, joined = _text_tokens(text)
    # joined 含单个 token 与相邻 token 拼接，所以 `utf16le` 能命中卡里写的 `utf-16le`。
    if unit in joined:
        return 1.0
    stripped = _strip_sep(unit)
    if stripped != unit:
        # 查询自带分隔符（utf-16 / guest-additions）时，整串字面命中就是精确命中：
        # 多段字面串不可能像 `wer` 那样蹭到 `powershell` 里。
        if unit in text or stripped in joined:
            return 1.0
        if len(stripped) >= PARTIAL_MIN_LEN:
            # 不用 startswith：`startswith` 是 `in` 的子集，多写一个判断只是多一个能写错的地方。
            if any(stripped in tok for tok in joined):
                return PREFIX_CREDIT
    if len(unit) < PARTIAL_MIN_LEN:
        return 0.0
    if any(tok.startswith(unit) for tok in toks):
        return PREFIX_CREDIT
    if any(unit in tok for tok in toks):
        return INNER_CREDIT
    # 4 字符以上的单元才在拼接集合里找前缀：卡里写 `utf-16le`，用户查 `utf16` 要认出来。
    # 门槛卡在 4 是为了不让 `wer`/`sql` 这类短词蹭到拼接串（那正是这次要修的噪声源）。
    if len(unit) >= 4 and any(item.startswith(unit) for item in joined):
        return PREFIX_CREDIT
    return 0.0


def coverage(units: list[str], text: str) -> float:
    """查询单元被卡片覆盖的比例（0~1），按单元长度开方加权。

    长单元没整段命中时按命中碎片占比给部分分；这样"命中一堆通用 2 字碎片"
    拿不到高分——那正是长句查询把噪声卡顶上去的原因。
    英文/数字单元走 alnum_hit 的 token 边界判断，避免 `wer` 命中 `powershell`。
    """
    if not units:
        return 0.0
    total = matched = 0.0
    for unit in units:
        weight = math.sqrt(len(unit))
        total += weight
        if ALNUM.fullmatch(unit):
            matched += weight * alnum_hit(unit, text)
            continue
        if unit in text:
            matched += weight
            continue
        best = 0.0
        for size in FRAGMENT_SIZES:
            if len(unit) <= size:
                continue
            for i in range(len(unit) - size + 1):
                if unit[i:i + size] in text:
                    value = size / len(unit)
                    best = max(best, value * FRAGMENT_CREDIT[size])
                    break
        matched += weight * best
    return matched / total if total else 0.0


def admit(cov: list[float], sem: list[float], strong: list[bool], cov_min: float,
          weak_min: float, sem_min: float) -> tuple[list[bool], list[bool]]:
    """两条准入通道，返回 (覆盖度通道, 语义通道) 两个布尔表。"""
    coverage_ok = []
    semantic_ok = []
    for i in range(len(cov)):
        coverage_ok.append(cov[i] >= cov_min and (strong[i] or sem[i] >= weak_min))
        semantic_ok.append(sem[i] >= sem_min)
    return coverage_ok, semantic_ok


LEXICAL_WEIGHT = 0.05


def blend(cov: list[float], sem: list[float], passed: list[bool], w_cov: float,
          lex: list[float] | None = None, w_lex: float = LEXICAL_WEIGHT) -> list[float]:
    """排序分：语义分、覆盖度、词法强度线性混合。未准入的卡给 -1，排序后由调用方过滤。

    审计 P1-2：lexical 原本只在 knowledge.py 里当门（>0）用，不进加权，于是
    `AMSI bypass powershell` 里 lexical=91.1 的 windows-powershell-utf8（0.404）被
    lexical=5.1 的 reverse-vbox-offline-iso（0.412）压到第 2：两张卡 cover 都是
    0.4154、sem 只差 0.015，blend 里没有任何一项反映"关键词命中强度"。
    这里把归一化 lexical（score/100，上限 1）以 LEXICAL_WEIGHT=0.05 并入。

    权重扫描（experiments/retrieval-bench 的 145 条 dev/test/holdout/short 基准 +
    两条探针，脚本与全表见 docs/_rank-scan.md）：
      w_lex=0     dev h1 1.000 / holdout mrr 0.878 / amsi 第 2 位
      w_lex=0.05  dev h1 1.000 / holdout mrr 0.884 / amsi 第 1 位   ← 选它
      w_lex=0.1   dev h1 0.971（回退）/ amsi 第 1 位
      w_lex=0.2   dev h1 0.971 / holdout h1 0.806（回退）
    0.05 是唯一"全部指标不降、holdout mrr 还 +0.006"的档位，再往上语义分被挤掉、
    dev 首位开始丢。lex=None 时保持旧的纯语义+覆盖度混合（测试与外部调用依赖）。
    """
    if lex is None:
        return [((1 - w_cov) * sem[i] + w_cov * cov[i]) if passed[i] else -1.0
                for i in range(len(cov))]
    return [((1 - w_cov - w_lex) * sem[i] + w_cov * cov[i] + w_lex * min(1.0, lex[i] / 100.0))
            if passed[i] else -1.0 for i in range(len(cov))]


FIELD_TITLE = 2
FIELD_ALIAS = 1
SATURATED = 0.999


def field_hit(units: list[str], title: str, aliases: str) -> int:
    """查询单元命中的字段位置：标题 2 分、别名 1 分、只在正文 0 分。

    只用来做同分裁决，不参与准入、不做全局加权。实测（experiments/retrieval-bench/
    bench_tokens.py，13 条答案唯一的单 token 查询）：纯 blend 首位对 8/13，
    加 0.02×字段分后 10/13；145 条主基准 dev/test/holdout/short 与误命中全部不变。
    单 token 查询里所有候选覆盖度都是 1.0，blend 只剩语义分，标题命中带来的差异
    被完全丢掉——PM2 因此被 delta-node-entry 抢走首位。
    """
    best = 0
    title = title.lower()
    aliases = aliases.lower()
    for unit in units:
        if ALNUM.fullmatch(unit):
            if alnum_hit(unit, title) >= PREFIX_CREDIT:
                return FIELD_TITLE
            if alnum_hit(unit, aliases) >= PREFIX_CREDIT:
                best = max(best, FIELD_ALIAS)
            continue
        if unit in title:
            return FIELD_TITLE
        if unit in aliases:
            best = max(best, FIELD_ALIAS)
    return best


CLUE_SIZE = 4
SHORT_UNIT_MAX = 3


def strong_evidence(unit: str, texts: list[str], clue_size: int = CLUE_SIZE,
                    allow_short: bool = True) -> bool:
    """单元在库里留下"够格"的字面证据：短中文整段命中、长中文连续 clue_size 字命中、
    英文/数字 token（len>=3）按 token 边界命中。1–2 字符 token 恒不构成证据。

    allow_short=False 用于查询里带了库外英文名词的情况：此时 2–3 字中文
    （"模式""用法"这类在任何中文库里都必然撞上的通用词）不足以证明"库里有这个概念"。
    """
    if ALNUM.fullmatch(unit):
        return len(unit) >= PARTIAL_MIN_LEN and any(alnum_hit(unit, text) > 0 for text in texts)
    if len(unit) <= SHORT_UNIT_MAX:
        return allow_short and any(unit in text for text in texts)
    return any(unit[i:i + clue_size] in text
               for text in texts for i in range(len(unit) - clue_size + 1))


def unknown_alnum(units: list[str], texts: list[str]) -> list[str]:
    """查询里库里完全没有的英文/数字名词（len>=3 且 0 hit）。"""
    return [unit for unit in units
            if ALNUM.fullmatch(unit) and len(unit) >= PARTIAL_MIN_LEN
            and not any(alnum_hit(unit, text) > 0 for text in texts)]


def out_of_scope(units: list[str], texts: list[str], max_semantic: float = 0.0,
                 semantic_min: float | None = None, clue_size: int = CLUE_SIZE) -> bool:
    """整条查询是否超出库的词汇范围：库里根本没有这个概念。

    判据（审计 P0-1：替换掉原来"英文 token 存在性 + 4 字中文线索"的一票否决）：
    1. 短中文单元（<=3 字）整段命中即算线索，不强求 4 字窗口（"复制""虚拟机"）；
       >=4 字的中文单元仍要求连续 clue_size 字命中，免得长句的 2 字碎片都算线索。
    2. 英文/数字 token 只在 len>=3 时按 token 边界参与判定，1–2 字符 token 只加分不否决
       （"U盘" 的 `u` 曾把整条查询一票否决）。
    3. 例外：查询里带库外英文/数字名词（len>=3、0 hit）时，2–3 字中文不算线索，
       必须 >=4 字中文窗口命中才算——"WAL 模式""hashcat 用法""docker 镜像 拉不下来"
       这三类正是靠通用 2 字词撞出来的假线索，145 条基准里它们是唯一的 fp 来源。

    语义分不参与否决：闸门只回答"库里有没有这个概念"，有结果与否交给 admit 的
    覆盖度/语义门槛（"红烧排骨怎么收汁"覆盖度/语义都低，自然返回空）。
    早期实现让"语义分 >= semantic_min"直接推翻否决，基准实测把 hashcat(.587) /
    hashcat 用法(.619) / WAL 模式(.507) 三条 noans 全部漏放（fp 0→3），故去掉。

    单元级证据沿用 alnum_hit 与整段子串，因此：
    - 英文/数字 token 只在 len>=3 时才可能产生覆盖度（alnum_hit 对 1–2 字符 token 返回 0），
      短 token 不参与否决，只参与加权；
    - 短中文单元（<=3 字）靠整段 `unit in text` 判定，不强求 4 字窗口
      （"复制""虚拟机"这类 2–3 字单元在旧实现里窗口为空，必然被当成无线索）；
    - >=4 字的中文单元仍要求 clue_size 个连续字命中，避免长句里任意 2 字碎片都算线索。

    semantic_min 参数保留只为兼容调用方，不再影响判定。
    """
    # 纯中文查询永不判域外：中文口语单元几乎从不整段出现在卡片里（"换电脑后整个库还能直接用吗"），
    # 拿它当"库里没这个概念"的证据只会误杀；这类查询是否该有结果由 admit 的覆盖度/语义门槛决定
    # （"红烧排骨怎么收汁"正是靠这一步返回空，而不是靠闸门）。
    if not any(ALNUM.fullmatch(unit) for unit in units):
        return False
    allow_short = not unknown_alnum(units, texts)
    return not any(strong_evidence(unit, texts, clue_size, allow_short) for unit in units)


def is_finite(value: float) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value)

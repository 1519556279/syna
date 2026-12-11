"""scoring.py 的单元测试：打分与准入的唯一真源，产品代码和实验脚本都走这里。

这些测试锁的是"为什么这样算"的关键性质，不是数字本身——数字由 experiments/retrieval-bench
的网格搜索给出，改了要有新数据支撑。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "app"
sys.path.insert(0, str(APP))

import scoring  # noqa: E402


class QueryUnitsTests(unittest.TestCase):
    def test_chinese_run_is_one_unit(self):
        self.assertEqual(scoring.query_units("手机电池掉电快"), ["手机电池掉电快"])

    def test_alnum_token_kept_whole(self):
        units = scoring.query_units("VirtualBox 快照")
        self.assertIn("virtualbox", units)
        self.assertIn("快照", units)

    def test_units_are_deduplicated(self):
        units = scoring.query_units("脱壳 脱壳")
        self.assertEqual(len(units), len(set(units)))

    def test_single_char_run_dropped(self):
        # 单字不构成语义单元，留着只会放大噪声
        self.assertNotIn("的", scoring.query_units("的"))


class CoverageTests(unittest.TestCase):
    def test_full_hit_is_one(self):
        units = scoring.query_units("VirtualBox")
        self.assertEqual(scoring.coverage(units, "virtualbox 快照回滚"), 1.0)

    def test_no_hit_is_zero(self):
        units = scoring.query_units("LanceDB")
        self.assertEqual(scoring.coverage(units, "完全无关的卡片正文"), 0.0)

    def test_fragment_scores_less_than_whole_unit(self):
        units = scoring.query_units("手机电池掉电快")
        whole = scoring.coverage(units, "手机电池掉电快怎么办")
        fragment = scoring.coverage(units, "电池 汇总说明")
        self.assertEqual(whole, 1.0)
        self.assertLess(fragment, whole)

    def test_empty_units_is_zero_not_error(self):
        self.assertEqual(scoring.coverage([], "任意文本"), 0.0)

    def test_two_char_fragment_is_heavily_discounted(self):
        """2 字碎片给部分分，但要打折：它是"撞库 代理池"误命中的来源。

        实测（sweep_two.py，全部走真实 search()）：不打折时"代理池"命中"代理"占 0.667，
        覆盖度 0.367 越过 0.35 门槛，把 blog-baidu-push-server-proxy 顶成 top1；
        2 字打 0.5 折后覆盖度 0.183，正常拒绝，短查询误命中 1→0。
        但不能直接砍掉 2 字：h13 就靠 2 字碎片撑住覆盖度，砍掉会让 holdout hit@3
        从 0.9444 掉到 0.9167（实测见 sweep_rule.py 的 B 方案）。
        """
        units = scoring.query_units("代理池")
        # 3 字单元命中 2 字碎片 = 2/3 再打 0.5 折
        self.assertAlmostEqual(scoring.coverage(units, "代理 服务器 转发"), (2 / 3) * 0.5, places=4)
        # 整段命中不受折扣影响
        self.assertEqual(scoring.coverage(units, "代理池 服务器"), 1.0)

    def test_three_char_fragment_still_counts(self):
        """3 字碎片仍给部分分：真实中文词多是 3–4 字，砍掉会把正常命中一起砍死。"""
        units = scoring.query_units("虚拟机文件")
        self.assertAlmostEqual(scoring.coverage(units, "虚拟机 快照回滚"), 3 / 5, places=4)


class AlnumHitTests(unittest.TestCase):
    """英文/数字 token 按边界匹配，不是裸子串。

    真实 bug：`wer` 是 `powershell` 的子串，查 `WER` 时 ego-browser 卡靠覆盖度 1.0
    抢走 top1，真正的 WER 卡反而并列。`CDP` 同理会命中 `hidden`/`background`。
    """

    def test_exact_token_is_full_credit(self):
        self.assertEqual(scoring.alnum_hit("wer", "windows wer 的 report.wer 是 utf-16le"), 1.0)

    def test_substring_of_other_word_is_not_full_credit(self):
        # "powershell" 内含 wer，只能算词内子串，不能等于精确命中
        self.assertLess(scoring.alnum_hit("wer", "powershell 读取中文乱码"), 1.0)

    def test_separator_variants_are_equal(self):
        # 卡里写 utf-16le，用户查 utf16le 必须认作同一件事
        text = "windows wer 报告是 utf-16le 编码"
        self.assertEqual(scoring.alnum_hit("utf16le", text), 1.0)
        self.assertEqual(scoring.alnum_hit("utf-16le", text), 1.0)

    def test_short_unit_gets_no_partial_credit(self):
        # 1~2 字符的英文片段（pm/ok）到处都有，部分命中会给噪声发牌
        self.assertEqual(scoring.alnum_hit("pm", "pm2 进程管理"), 0.0)

    def test_prefix_credit_ranks_below_exact(self):
        # 查 sqlite 时卡里只写了 sqlite3：给部分分，但不能等同于精确命中
        prefix = scoring.alnum_hit("sqlite", "sqlite3 索引损坏")
        self.assertGreater(prefix, 0.0)
        self.assertLess(prefix, 1.0)

    def test_query_with_separator_hits_literal_text(self):
        # 真实 bug：卡里字面写着 utf-16le，用户查 utf-16 时被判超范围、返回空。
        # 带分隔符的查询整串字面命中必须算精确命中。
        self.assertEqual(scoring.alnum_hit("utf-16", "报告按 utf-16le 解析"), 1.0)
        self.assertEqual(scoring.alnum_hit("guest-additions", "装 guest-additions 增强包"), 1.0)

    def test_short_stripped_form_cannot_freeload(self):
        # 反向保护：不能因为去掉分隔符就放短词过关，`we-r` 不能靠 `wer` 拿到精确分
        self.assertLess(scoring.alnum_hit("we-r", "powershell 乱码"), 1.0)

    def test_stripped_prefix_of_joined_token_counts(self):
        # 卡里写 utf-16le，用户查 utf16 要能认出来（4 字符起才给前缀分）
        self.assertGreater(scoring.alnum_hit("utf16", "报告是 utf-16le"), 0.0)

    def test_short_unit_does_not_freeload_on_joined_tokens(self):
        # 3 字符的 wer 不能靠拼接串拿分，否则 powershell 的噪声又回来了
        self.assertLess(scoring.alnum_hit("wer", "报告是 utf-16le"), 1.0)

    def test_partial_min_len_boundary_is_locked(self):
        # 变异测试发现：把 PARTIAL_MIN_LEN 从 3 改成 4，以及把 >= 改成 <，测试全绿——
        # 也就是"去掉分隔符后 3 字符给不给部分分"这条边界没有任何测试管住。
        # 边界本身要写死：3 字符给前缀分，2 字符不给（pm/ok 这类到处都有）。
        self.assertEqual(scoring.PARTIAL_MIN_LEN, 3)
        self.assertEqual(scoring.alnum_hit("a-bc", "abcd"), scoring.PREFIX_CREDIT)
        self.assertEqual(scoring.alnum_hit("a-b", "abc"), 0.0)


class AdmitTests(unittest.TestCase):
    def test_coverage_channel_needs_strong_or_semantic(self):
        cov_ok, sem_ok = scoring.admit([0.9], [0.10], [False], 0.35, 0.50, 0.556)
        self.assertEqual(cov_ok, [False], "弱证据且语义低：覆盖度通道不放行")
        self.assertEqual(sem_ok, [False])

    def test_coverage_channel_passes_with_strong_evidence(self):
        cov_ok, sem_ok = scoring.admit([0.9], [0.10], [True], 0.35, 0.50, 0.556)
        self.assertEqual(cov_ok, [True], "强证据只要覆盖度够就放行，不要求语义分")

    def test_semantic_channel_ignores_coverage(self):
        cov_ok, sem_ok = scoring.admit([0.0], [0.60], [False], 0.35, 0.50, 0.556)
        self.assertEqual(cov_ok, [False])
        self.assertEqual(sem_ok, [True], "覆盖度为 0 时仍可靠语义通道捞回")

    def test_low_coverage_blocks_even_with_strong_evidence(self):
        cov_ok, _ = scoring.admit([0.34], [0.60], [True], 0.35, 0.50, 0.556)
        self.assertEqual(cov_ok, [False], "覆盖度不够时强证据也不放行（防长句碎片）")


class BlendTests(unittest.TestCase):
    def test_unadmitted_is_negative(self):
        self.assertEqual(scoring.blend([1.0], [1.0], [False], 0.4), [-1.0])

    def test_blend_is_weighted_sum(self):
        self.assertAlmostEqual(scoring.blend([1.0], [0.5], [True], 0.4)[0], 0.7)

    def test_weight_zero_is_pure_semantic(self):
        self.assertAlmostEqual(scoring.blend([1.0], [0.5], [True], 0.0)[0], 0.5)

    def test_weight_one_is_pure_coverage(self):
        self.assertAlmostEqual(scoring.blend([1.0], [0.5], [True], 1.0)[0], 1.0)


class FieldHitTests(unittest.TestCase):
    # 断言写死数字而不是引用 FIELD_TITLE/FIELD_ALIAS：引用常量等于"自己跟自己比"，
    # 变异测试证明把常量从 2/1 改成 3/2 时测试全绿——字段权重被改了却没人发现。
    def test_title_hit_beats_alias_hit(self):
        self.assertEqual(scoring.field_hit(["pm2"], "node 下的 pm2 兼容清单", "pm2 常驻"), 2)
        self.assertEqual(scoring.field_hit(["pm2"], "node 常驻进程", "pm2 兼容清单"), 1)

    def test_title_and_alias_weights_are_locked(self):
        self.assertEqual(scoring.FIELD_TITLE, 2)
        self.assertEqual(scoring.FIELD_ALIAS, 1)

    def test_body_only_hit_scores_zero(self):
        self.assertEqual(scoring.field_hit(["pm2"], "node 常驻进程", "常驻清单"), 0)

    def test_token_boundary_respected(self):
        # `wer` 是 `powershell` 的子串，但 field_hit 用 alnum_hit 判边界，不能算标题命中。
        self.assertEqual(scoring.field_hit(["wer"], "powershell 编码", ""), 0)

    def test_separator_variant_counts_as_title_hit(self):
        self.assertEqual(scoring.field_hit(["utf16le"], "WER 报告 UTF-16LE", ""), 2)

    def test_chinese_unit_matches_title_substring(self):
        self.assertEqual(scoring.field_hit(["断网"], "虚拟机断网传文件", ""), 2)


class OutOfScopeTests(unittest.TestCase):
    TEXTS = ["虚拟机断网传文件", "备份恢复演练", "截图溢出测量"]

    def test_unknown_english_noun_is_out_of_scope(self):
        units = scoring.query_units("hashcat")
        self.assertTrue(scoring.out_of_scope(units, self.TEXTS))

    def test_known_english_noun_is_in_scope(self):
        units = scoring.query_units("VirtualBox")
        self.assertFalse(scoring.out_of_scope(units, self.TEXTS + ["virtualbox 快照"]))

    def test_chinese_only_query_never_out_of_scope(self):
        # 中文口语单元几乎从不字面出现在卡里；按未知判据切会把正常提问全打成空
        units = scoring.query_units("换电脑后整个库还能直接用吗")
        self.assertFalse(scoring.out_of_scope(units, self.TEXTS))

    def test_unknown_english_with_distinctive_chinese_clue_stays_in_scope(self):
        # "Excel 导出 CSV 中文乱码"：excel 未知，但"乱码"是库里有区分度的线索 → 不能整条屏蔽
        texts = self.TEXTS + ["控制台中文乱码", "csv 导出编码"]
        units = scoring.query_units("Excel 导出 CSV 中文乱码")
        self.assertFalse(scoring.out_of_scope(units, texts))

    def test_short_chinese_unit_alone_does_not_rescue_a_foreign_noun(self):
        # 审计 P0-1 的第一版把 <=3 字中文一律当线索，结果 "WAL 模式" 靠"模式"在 58 卡里
        # 必然撞上而被放行，145 条基准的 short29 直接变误命中（fp 0→1）。
        # 现在：查询带库外英文名词（len>=3、0 hit）时，只有 >=4 字中文窗口才算线索。
        texts = ["模式 a", "模式 b", "模式 c"]
        units = scoring.query_units("WAL 模式")
        self.assertTrue(scoring.out_of_scope(units, texts))
        # 库里连这个概念都没有时同样域外（WAL 与"模式"都撞不上）
        self.assertTrue(scoring.out_of_scope(units, ["回滚日志 a", "备份恢复 b"]))
        # 没有库外英文名词时，短中文整段命中就是线索（"复制""虚拟机"）
        self.assertFalse(scoring.out_of_scope(scoring.query_units("复制 虚拟机"),
                                              ["把文件复制进虚拟机"]))

    def test_two_char_token_never_vetoes(self):
        # 1–2 字符的英文/数字 token 只参与加分、不参与否决：
        # 旧实现里 "U盘 复制 不进 虚拟机" 的 `u` 永远 hit=0，整条被一票否决。
        units = scoring.query_units("U盘 复制")
        self.assertTrue(any(u == "u" for u in units))
        self.assertFalse(scoring.out_of_scope(units, ["u盘 复制 不进 虚拟机"]))

    def test_foreign_noun_needs_four_char_chinese_clue(self):
        # 语义分不再参与否决（早期实现用"语义分 >= semantic_min"推翻否决，基准实测把
        # hashcat .587 / hashcat 用法 .619 / WAL 模式 .507 三条 noans 全部漏放，fp 0→3）。
        # 闸门只剩字面证据：带库外英文名词时，2 字碎片不够，必须 >=4 字中文窗口命中。
        self.assertTrue(scoring.out_of_scope(scoring.query_units("LanceDB 向量"), ["向量检索但无关"]))
        self.assertTrue(scoring.out_of_scope(scoring.query_units("docker 镜像 拉不下来"),
                                            ["镜像站下载失败"]))
        self.assertFalse(scoring.out_of_scope(scoring.query_units("Excel 导出中文乱码"),
                                             ["控制台中文乱码"]))
        # 没有库外英文名词时，短中文整段命中就是线索
        self.assertFalse(scoring.out_of_scope(scoring.query_units("复制 虚拟机"),
                                             ["把文件复制进虚拟机"]))

    def test_short_chinese_unit_matches_without_four_char_window(self):
        # "复制""虚拟机"只有 2–3 字，旧实现 4 字窗口为空 → 必然判域外
        units = scoring.query_units("复制 虚拟机")
        self.assertFalse(scoring.out_of_scope(units, ["把文件复制进虚拟机"]))

    def test_unknown_english_noun_alone_still_rejected(self):
        # 反向保护：新判据不能把"库里根本没有的英文名词"也放进来
        units = scoring.query_units("hashcat rules")
        self.assertTrue(scoring.out_of_scope(units, self.TEXTS, 0.10, 0.556))

    def test_mixed_known_and_unknown_english_is_in_scope(self):
        units = scoring.query_units("VirtualBox WAL")
        self.assertFalse(scoring.out_of_scope(units, self.TEXTS + ["virtualbox 快照"]))

    def test_separator_variant_counts_as_known(self):
        # 卡里写 utf-16le，用户查 utf16le：真实存在的主题不能判超范围
        units = scoring.query_units("utf16le")
        self.assertFalse(scoring.out_of_scope(units, ["wer 报告是 utf-16le 编码"]))

    def test_four_char_clue_is_the_only_thing_keeping_scope(self):
        # 变异测试发现：把线索扫描改成 range(len - clue_size - 1)（少扫最后一个窗口），
        # 测试仍然全绿——因为此前的用例里都还有"已知英文词"兜底，中文线索从没被单独依赖过。
        # 这里让英文全部未知、只剩 4 字中文线索，扫描窗口少一个就必须判超范围。
        units = scoring.query_units("Excel 中文乱码")
        texts = ["控制台中文乱码", "备份恢复演练"]
        self.assertEqual([u for u in units if scoring.ALNUM.fullmatch(u)], ["excel"])
        self.assertFalse(scoring.out_of_scope(units, texts))
        # 线索不足 4 字（"乱码" 只有 2 字）时必须判超范围
        self.assertTrue(scoring.out_of_scope(units, ["乱码 a", "备份恢复演练"]))


class IsFiniteTests(unittest.TestCase):
    def test_nan_and_inf_rejected(self):
        self.assertFalse(scoring.is_finite(float("nan")))
        self.assertFalse(scoring.is_finite(float("inf")))
        self.assertFalse(scoring.is_finite("0.5"))
        self.assertTrue(scoring.is_finite(0.5))


if __name__ == "__main__":
    unittest.main()

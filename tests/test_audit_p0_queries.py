"""审计 P0-1 回归锁：真实库上的 13 条问法，锁"该中的中、该空仍空"。

只在真实索引进出口存在时运行（缺失就 skip），因为这些断言依赖 58 张真实卡片的
覆盖度/语义分，不能用手造样本替代。

背景：域外闸门曾用"英文 token 存在于库里 + 4 字中文线索"做一票否决，把
"U盘 复制 不进 虚拟机"（查询里的 `u`）这类真实问法打成 0 条。修法见
app/scoring.py::out_of_scope。库内**没有**对应卡片的问法（C盘/pdf/win10/docker/a4）
仍然返回 0 条：任何能捞回它们的做法都得降 admit 阈值，而扫描（tests/_scan_thr.py
当时的输出）显示 sem_min 0.556→0.50 会让 dev fp 0→2、holdout h1 .8333→.8060，
cov_min 0.35→0.30 只多捞回一张跑题卡（A4→windows-gui-package-smoke-test）。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "runtime" / "packages")]

from knowledge import KnowledgeBase  # noqa: E402

# 库里真有对应卡片：必须命中，且 top1 固定（锁排序不回退）。
HIT = {
    "U盘 复制 不进 虚拟机": "reverse-vbox-offline-iso",
    "u盘 拷文件 没反应": "reverse-vbox-offline-iso",
    "5个 方法 传文件": "reverse-vbox-offline-iso",
    "Excel 导出中文乱码": "windows-powershell-utf8",
}
# 混了库外英文名词/通用词，但库里有弱相关内容：必须有结果（不能因为闸门整条打死）。
NONEMPTY = ["git 提交 冲突", "npm install 卡住", "AMSI bypass powershell"]
# 必须仍然 0 条：红烧排骨 = 库外话题；其余是纯英文/通用词 noans（闸门必须拦住）。
EMPTY = ["红烧排骨怎么收汁", "hashcat", "hashcat 用法", "WAL 模式", "LanceDB", "sqlite-vec"]
# 库内确实没有这个概念（notes 里 0 处提及）：闸门放开只会给噪声，故 0 条。
# 证据（把阈值临时放到 0、闸门短路后的最近邻 top1，全部跑题）：
#   C盘 空间不足      → rate-limit-control-experiments   score .344 cov .167 sem .463
#   win10 激活失败    → virtualbox-guestcontrol-wait-session-ready  .433/.118/.642
#   PDF 合并 工具     → acceptance-evidence-grading      .431/.310/.511
#   A4 打印 缩放      → windows-gui-package-smoke-test   .400/.333/.444
#   docker 镜像 拉不下来 → blog-installer-env-report-rollback .349/.000/.581
# 五条的 sem 全部低于 semantic_min_score(0.556)，唯一"语义够"的 win10/docker 命中的是无关卡；
# 想捞回只能降阈值，而阈值扫描显示 sem .556→.52/.50 会让 dev fp 0→2、holdout h1 .8333→.8060。
NO_CARD = ["C盘 空间不足", "win10 激活失败", "PDF 合并 工具", "A4 打印 缩放",
           "docker 镜像 拉不下来"]


class AuditP0Queries(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.kb = KnowledgeBase(ROOT)
        if cls.kb.existing_vector_count() == 0:
            raise unittest.SkipTest("真实向量索引不存在，跳过真实库查询锁")

    def search(self, query):
        results, _ = self.kb.search(query, limit=3, auto_index=False)
        return results

    def test_hits_keep_top1(self):
        for query, expect in HIT.items():
            with self.subTest(query=query):
                got = self.search(query)
                self.assertTrue(got, f"{query!r} 被闸门/阈值打成空")
                self.assertEqual(got[0]["id"], expect, f"{query!r} top1 回退")

    def test_weak_but_real_topics_stay_nonempty(self):
        for query in NONEMPTY:
            with self.subTest(query=query):
                self.assertTrue(self.search(query), f"{query!r} 不该整条打死")

    def test_out_of_domain_stays_empty(self):
        for query in EMPTY + NO_CARD:
            with self.subTest(query=query):
                self.assertEqual(self.search(query), [], f"{query!r} 漏放")

    def test_short_units_are_clues(self):
        # "复制""虚拟机"只有 2–3 字，旧闸门的 4 字窗口必然为空 → 曾被整条否决
        results = self.search("复制 虚拟机")
        self.assertTrue(results)
        self.assertLessEqual(len(results), 3)


if __name__ == "__main__":
    unittest.main()
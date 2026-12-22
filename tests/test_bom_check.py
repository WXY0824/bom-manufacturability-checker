import os
import tempfile
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bom_check as bc

EX = os.path.join(os.path.dirname(__file__), "..", "examples")


def load(name):
    rows, _ = bc.sniff_rows(bc.read_text(os.path.join(EX, name)))
    return rows


def levels(issues):
    return [i.level for i in issues]


class TestBomCheck(unittest.TestCase):
    def test_normal_no_issues(self):
        stock = bc.load_table(os.path.join(EX, "stock.csv"))
        issues = bc.check(load("normal.csv"), stock, stock)
        self.assertEqual(issues, [])

    def test_out_of_stock_and_missing_part(self):
        stock = bc.load_table(os.path.join(EX, "stock.csv"))
        issues = bc.check(load("out-of-stock.csv"), stock, None)
        msgs = " ".join(i.msg for i in issues)
        self.assertIn("缺货", msgs)
        self.assertIn("数量不一致", msgs)
        self.assertIn("无供应商编号", msgs)
        self.assertEqual(levels(issues).count("阻断"), 2)

    def test_footprint_problems_tsv(self):
        issues = bc.check(load("footprint-problem.csv"))
        msgs = " ".join(i.msg for i in issues)
        self.assertIn("封装缺失", msgs)
        self.assertIn("位号重复", msgs)
        self.assertIn("R2", msgs)  # 序号空缺提示

    def test_practice_555_real_bom(self):
        # 真实样本：嘉立创EDA CLI 导出的 BOM（.csv 实为制表符分隔）
        rows = load("practice-555-bom.csv")
        self.assertEqual(len(rows), 8)
        issues = bc.check(rows)
        self.assertNotIn("阻断", levels(issues))
        self.assertTrue(any("LED1" in i.where and "无供应商编号" in i.msg for i in issues))
        # 未提供导入表时必须明确提示未检查
        self.assertTrue(any("库存状态未检查" in i.msg for i in issues))

    def test_main_exit_codes(self):
        self.assertEqual(bc.main([os.path.join(EX, "normal.csv"),
                                  "--stock", os.path.join(EX, "stock.csv"),
                                  "--smt", os.path.join(EX, "stock.csv")]), 0)
        self.assertEqual(bc.main([os.path.join(EX, "out-of-stock.csv"),
                                  "--stock", os.path.join(EX, "stock.csv")]), 1)

    def test_fix_preview_and_apply(self):
        src = os.path.join(EX, "out-of-stock.csv")
        before = open(src, encoding="utf-8").read()
        headers, rows, delim = bc.read_bom_raw(src)
        fixes = bc.propose_fixes(headers, rows)
        self.assertEqual(len(fixes), 1)
        self.assertEqual((fixes[0]["old"], fixes[0]["new"]), ("3", "2"))
        # 预览不写文件；apply 写副本且原文件不变
        self.assertEqual(bc.main([src, "--preview-fixes"]), 0)
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "fixed.csv")
            self.assertEqual(bc.main([src, "--apply-fixes", out]), 0)
            fixed_rows, _ = bc.sniff_rows(bc.read_text(out))
            msgs = " ".join(i.msg for i in bc.check(fixed_rows))
            self.assertNotIn("数量不一致", msgs)
            # 输出与原文件相同必须拒绝覆盖
            self.assertEqual(bc.main([src, "--apply-fixes", src]), 2)
        self.assertEqual(open(src, encoding="utf-8").read(), before)

    def test_no_fixable_issues(self):
        headers, rows, _ = bc.read_bom_raw(os.path.join(EX, "normal.csv"))
        self.assertEqual(bc.propose_fixes(headers, rows), [])


if __name__ == "__main__":
    unittest.main()

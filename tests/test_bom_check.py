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

    def _multi_fix_bom(self, d):
        # 两条可修：第1行数量不一致、第2行数量缺失
        src = os.path.join(d, "multi.csv")
        with open(src, "w", encoding="utf-8") as f:
            f.write("Quantity,Designator,Footprint,Value,Supplier Part\n")
            f.write('5,"R1,R2",R0603,10k,C25804\n')
            f.write(',"C1,C2,C3",C0603,100nF,C1591\n')
        return src

    def test_missing_quantity_fixable_and_warned(self):
        with tempfile.TemporaryDirectory() as d:
            src = self._multi_fix_bom(d)
            headers, rows, _ = bc.read_bom_raw(src)
            fixes = bc.propose_fixes(headers, rows)
            self.assertEqual([(f["old"], f["new"]) for f in fixes],
                             [("5", "2"), ("", "3")])
            bom_rows, _ = bc.sniff_rows(bc.read_text(src))
            msgs = " ".join(i.msg for i in bc.check(bom_rows))
            self.assertIn("数量缺失", msgs)

    def test_select_subset_apply(self):
        with tempfile.TemporaryDirectory() as d:
            src = self._multi_fix_bom(d)
            out = os.path.join(d, "fixed.csv")
            # 只勾选第2条：第1行保持原样 5，第2行补为 3
            self.assertEqual(bc.main([src, "--apply-fixes", out, "--select", "2"]), 0)
            _, rows, _ = bc.read_bom_raw(out)
            self.assertEqual([r["Quantity"] for r in rows], ["5", "3"])
            # 非法勾选（越界/重复/非数字）拒绝且不写文件
            bad = os.path.join(d, "bad.csv")
            for sel in ("3", "1,1", "a", "0"):
                self.assertEqual(
                    bc.main([src, "--apply-fixes", bad, "--select", sel]), 2)
                self.assertFalse(os.path.exists(bad))
            # --select 单独使用报错
            self.assertEqual(bc.main([src, "--select", "1"]), 2)

    def test_parse_selection(self):
        self.assertEqual(bc.parse_selection("1,3", 3), [0, 2])
        self.assertEqual(bc.parse_selection("2", 3), [1])
        with self.assertRaises(ValueError):
            bc.parse_selection("", 3)


if __name__ == "__main__":
    unittest.main()

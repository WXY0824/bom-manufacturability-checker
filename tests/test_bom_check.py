import json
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
            # 输出与原文件相同必须拒绝覆盖，换个路径写法或用软链接也不行
            self.assertEqual(bc.main([src, "--apply-fixes", src]), 2)
            copy = os.path.join(d, "bom.csv")
            with open(copy, "w", encoding="utf-8") as f:
                f.write(before)
            self.assertEqual(
                bc.main([copy, "--apply-fixes", os.path.join(d, ".", "bom.csv")]), 2)
            link = os.path.join(d, "link.csv")
            os.symlink(copy, link)
            self.assertEqual(bc.main([copy, "--apply-fixes", link]), 2)
            self.assertEqual(open(copy, encoding="utf-8").read(), before)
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

    def test_apply_then_rollback_restores_original(self):
        with tempfile.TemporaryDirectory() as d:
            src = self._multi_fix_bom(d)
            before = open(src, encoding="utf-8").read()
            out = os.path.join(d, "fixed.csv")
            self.assertEqual(bc.main([src, "--apply-fixes", out]), 0)
            self.assertTrue(os.path.exists(out + bc.ROLLBACK_SUFFIX))
            # 原文件删掉也能还原：回滚只依赖记录，不依赖原文件
            os.remove(src)
            restored = os.path.join(d, "restored.csv")
            self.assertEqual(bc.main([out, "--rollback", restored]), 0)
            _, rows, _ = bc.read_bom_raw(restored)
            self.assertEqual([r["Quantity"] for r in rows], ["5", ""])
            self.assertEqual(open(restored, encoding="utf-8").read()
                             .replace("\r\n", "\n"), before)
            # 还原输出不能覆盖副本或回滚记录
            self.assertEqual(bc.main([out, "--rollback", out]), 2)
            self.assertEqual(
                bc.main([out, "--rollback", out + bc.ROLLBACK_SUFFIX]), 2)

    def test_rollback_without_record_errors(self):
        with tempfile.TemporaryDirectory() as d:
            plain = os.path.join(d, "plain.csv")
            with open(plain, "w", encoding="utf-8") as f:
                f.write("Quantity,Designator\n1,R1\n")
            restored = os.path.join(d, "restored.csv")
            # 没有回滚记录：报错且不写输出
            self.assertEqual(bc.main([plain, "--rollback", restored]), 2)
            self.assertFalse(os.path.exists(restored))
            # 记录损坏同样报错不写
            with open(plain + bc.ROLLBACK_SUFFIX, "w", encoding="utf-8") as f:
                f.write("{不是JSON")
            self.assertEqual(bc.main([plain, "--rollback", restored]), 2)
            self.assertFalse(os.path.exists(restored))

    def test_existing_output_refused_without_force(self):
        with tempfile.TemporaryDirectory() as d:
            src = self._multi_fix_bom(d)
            other = os.path.join(d, "stock.csv")
            with open(other, "w", encoding="utf-8") as f:
                f.write("keep me\n")
            # 修正副本、导出、还原三处输出指向已有文件都默认拒绝且不改动
            self.assertEqual(bc.main([src, "--apply-fixes", other]), 2)
            self.assertEqual(open(other, encoding="utf-8").read(), "keep me\n")
            self.assertEqual(bc.main([src, "--export-bom", other]), 2)
            self.assertEqual(open(other, encoding="utf-8").read(), "keep me\n")
            out = os.path.join(d, "fixed.csv")
            self.assertEqual(bc.main([src, "--apply-fixes", out]), 0)
            self.assertEqual(bc.main([out, "--rollback", other]), 2)
            self.assertEqual(open(other, encoding="utf-8").read(), "keep me\n")
            # 回滚记录已存在时也不先写副本再覆盖记录
            orphan = os.path.join(d, "orphan.csv")
            with open(orphan + bc.ROLLBACK_SUFFIX, "w", encoding="utf-8") as f:
                f.write("keep record\n")
            self.assertEqual(bc.main([src, "--apply-fixes", orphan]), 2)
            self.assertFalse(os.path.exists(orphan))
            # 确认覆盖时加 --force 才写
            self.assertEqual(
                bc.main([out, "--rollback", other, "--force"]), 0)
            self.assertNotEqual(open(other, encoding="utf-8").read(), "keep me\n")

    def test_messy_designator_separator_fix(self):
        # 中文逗号/分号分隔 + 数量不一致：同一行两条可修变更
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "messy.csv")
            with open(src, "w", encoding="utf-8") as f:
                f.write("Quantity,Designator,Footprint,Value,Supplier Part\n")
                f.write('5,"R1，R2; R3",R0603,10k,C25804\n')
                f.write('2,"C1, C2",C0603,100nF,C1591\n')
            bom_rows, _ = bc.sniff_rows(bc.read_text(src))
            msgs = " ".join(i.msg for i in bc.check(bom_rows))
            self.assertIn("位号分隔不规范", msgs)
            headers, rows, _ = bc.read_bom_raw(src)
            fixes = bc.propose_fixes(headers, rows)
            self.assertEqual([(f["field"], f["old"], f["new"]) for f in fixes],
                             [("Quantity", "5", "3"),
                              ("Designator", "R1，R2; R3", "R1,R2,R3")])
            # 两条都勾选：同一行两个字段都写入，原文件不变
            out = os.path.join(d, "fixed.csv")
            self.assertEqual(bc.main([src, "--apply-fixes", out]), 0)
            _, fixed, _ = bc.read_bom_raw(out)
            self.assertEqual((fixed[0]["Quantity"], fixed[0]["Designator"]),
                             ("3", "R1,R2,R3"))
            fixed_rows, _ = bc.sniff_rows(bc.read_text(out))
            msgs = " ".join(i.msg for i in bc.check(fixed_rows))
            self.assertNotIn("位号分隔不规范", msgs)
            self.assertNotIn("数量不一致", msgs)
            # 只勾选位号分隔一条：数量保持原样
            out2 = os.path.join(d, "fixed2.csv")
            self.assertEqual(
                bc.main([src, "--apply-fixes", out2, "--select", "2"]), 0)
            _, fixed2, _ = bc.read_bom_raw(out2)
            self.assertEqual((fixed2[0]["Quantity"], fixed2[0]["Designator"]),
                             ("5", "R1,R2,R3"))

    def _make_project(self, d):
        # 最小文件夹格式工程：结构与嘉立创EDA专业版 4.1.128 保存的
        # 工程一致（.eprj3 索引 + sch/<原理图>/<图页>.esch2 记录行）
        def rec(head, body):
            return json.dumps(head) + "||" + json.dumps(body) + "|"

        lines = [
            # 内嵌封装定义与器件定义（Device 的 Footprint 指向封装）
            rec({"type": "DOCHEAD"}, {"docType": "FOOTPRINT", "uuid": "fp1"}),
            rec({"type": "ATTR", "id": "a1"},
                {"key": "Footprint", "value": "R0603", "parentId": ""}),
            rec({"type": "DOCHEAD"}, {"docType": "DEVICE", "uuid": "dev1"}),
            rec({"type": "META", "id": "META"},
                {"title": "RC0603FR-0710KL", "attributes": {
                    "Footprint": "fp1",
                    "FootprintName": json.dumps(
                        {"name": "R0603", "uuid": "fp1"}),
                    "Manufacturer Part": "RC0603FR-0710KL",
                    "Manufacturer": "YAGEO", "Supplier Part": "C25804",
                    "Supplier": "LCSC"}}),
            rec({"type": "DOCHEAD"}, {"docType": "DEVICE", "uuid": "dev2"}),
            rec({"type": "META", "id": "META"},
                {"title": "LED_0603-G", "attributes": {
                    "FootprintName": json.dumps({"name": "LED_0603"})}}),
            rec({"type": "DOCHEAD"}, {"docType": "SCH_PAGE", "uuid": "p1"}),
        ]
        comps = [  # (id, 位号, Device, 附加属性)
            ("c1", "R1", "dev1", {"Value": "10k"}),
            ("c2", "R2", "dev1", {"Value": "10k"}),
            ("c3", "LED1", "dev2", {}),  # 无供应商编号，应被查出
            ("c4", "TP1", "dev1", {"Add into BOM": "no"}),  # 不计入 BOM
            ("c5", "", "dev1", {}),  # 图框等无位号图元，不计入
        ]
        for cid, des, dev, extra in comps:
            lines.append(rec({"type": "COMPONENT", "id": cid},
                             {"partId": "x.1"}))
            attrs = {"Designator": des, "Device": dev,
                     "Add into BOM": "yes", **extra}
            for k, v in attrs.items():
                lines.append(rec({"type": "ATTR", "id": cid + k},
                                 {"key": k, "value": v, "parentId": cid}))
        sch_dir = os.path.join(d, "sch", "Schematic1")
        os.makedirs(sch_dir)
        with open(os.path.join(sch_dir, "P1.esch2"), "w",
                  encoding="utf-8") as f:
            f.write("\n".join(lines))
        proj = os.path.join(d, "demo.eprj3")
        with open(proj, "w", encoding="utf-8") as f:
            json.dump({"name": "demo", "format": "folder", "profile": {
                "schematics": {"s1": {"uuid": "s1", "name": "Schematic1"}}}},
                f)
        return proj

    def test_read_project_and_export_bom(self):
        with tempfile.TemporaryDirectory() as d:
            proj = self._make_project(d)
            rows = bc.load_project_bom(proj)
            # R1/R2 同料号聚合为一行；TP1 与无位号图元不计入
            self.assertEqual(len(rows), 2)
            r = next(x for x in rows if x["designator"] == "R1,R2")
            self.assertEqual((r["quantity"], r["footprint"],
                              r["supplier part"]), ("2", "R0603", "C25804"))
            issues = bc.check(rows)
            self.assertNotIn("阻断", levels(issues))
            self.assertTrue(any("LED1" in i.where
                                and "无供应商编号" in i.msg for i in issues))
            # 目录形式同样可读；导出 BOM 可被本工具重新解析
            self.assertEqual(len(bc.load_project_bom(d)), 2)
            out = os.path.join(d, "bom.csv")
            self.assertEqual(bc.main([proj, "--export-bom", out]), 0)
            exported, _ = bc.sniff_rows(bc.read_text(out))
            self.assertEqual(len(exported), 2)
            # 工程不能直接做变更预览（先导出 BOM）
            self.assertEqual(bc.main([proj, "--preview-fixes"]), 2)

    def test_project_duplicate_schematic_entry_not_double_counted(self):
        # 复制板子后索引里会出现同名原理图条目，指向同一批图页文件，
        # 直读时不能把每个器件重复计入（真实练习工程出现过此情况）
        with tempfile.TemporaryDirectory() as d:
            proj = self._make_project(d)
            with open(proj, encoding="utf-8") as f:
                data = json.load(f)
            data["profile"]["schematics"]["s2"] = {
                "uuid": "s2", "name": "Schematic1"}
            with open(proj, "w", encoding="utf-8") as f:
                json.dump(data, f)
            rows = bc.load_project_bom(proj)
            self.assertEqual(len(rows), 2)
            r = next(x for x in rows if x["footprint"] == "R0603")
            self.assertEqual((r["designator"], r["quantity"]),
                             ("R1,R2", "2"))

    def test_project_without_schematic_errors(self):
        with tempfile.TemporaryDirectory() as d:
            proj = os.path.join(d, "empty.eprj3")
            with open(proj, "w", encoding="utf-8") as f:
                json.dump({"name": "empty", "profile": {}}, f)
            with self.assertRaises(ValueError):
                bc.load_project_bom(proj)
            self.assertEqual(bc.main([proj]), 2)

    def test_missing_input_files_error_cleanly(self):
        # 路径写错应干净报错退出 2（与「有阻断」的退出码 1 区分），
        # 不抛 traceback，也不写出任何文件
        missing = os.path.join(tempfile.gettempdir(), "no-such-bom-xyz.csv")
        self.assertEqual(bc.main([missing, "--preview-fixes"]), 2)
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "fixed.csv")
            self.assertEqual(
                bc.main([missing, "--apply-fixes", out]), 2)
            self.assertFalse(os.path.exists(out))
            empty = os.path.join(d, "empty.csv")
            open(empty, "w").close()
            self.assertEqual(bc.main([empty, "--preview-fixes"]), 2)
            normal = os.path.join(EX, "normal.csv")
            self.assertEqual(
                bc.main([normal, "--stock", missing]), 2)
            self.assertEqual(
                bc.main([normal, "--smt", missing]), 2)

    def test_stock_need_aggregated_across_rows(self):
        # 同一编号拆成两行：逐行需求 2 都不超过库存 3，
        # 汇总需求 4 超过库存，必须阻断且只报一条
        rows = [
            {"designator": "R1,R2", "quantity": "2", "footprint": "R0603",
             "value": "10k", "supplier part": "C1"},
            {"designator": "R3,R4", "quantity": "2", "footprint": "R0603",
             "value": "10k", "supplier part": "C1"},
        ]
        stock = {"C1": {"stock": 3, "smt": True}}
        issues = bc.check(rows, stock, stock)
        blocks = [i for i in issues if i.level == "阻断"]
        self.assertEqual(len(blocks), 1)
        self.assertIn("需求 4", blocks[0].msg)
        # 库存刚好够汇总需求时不报
        stock["C1"]["stock"] = 4
        self.assertEqual(bc.check(rows, stock, stock), [])

    def test_fractional_quantity_warned_and_fixable(self):
        # 数量 2.5 不能截断成 2 静默通过；检查要警告，
        # 变更预览按位号个数给出整数修正
        rows = [{"designator": "R1,R2", "quantity": "2.5",
                 "footprint": "R0603", "value": "10k",
                 "supplier part": "C1"}]
        stock = {"C1": {"stock": 10, "smt": True}}
        issues = bc.check(rows, stock, stock)
        self.assertTrue(any("数量不是整数" in i.msg for i in issues))
        headers = ["Quantity", "Designator"]
        fixes = bc.propose_fixes(
            headers, [{"Quantity": "2.5", "Designator": "R1,R2"}])
        self.assertEqual(len(fixes), 1)
        self.assertEqual((fixes[0]["old"], fixes[0]["new"]), ("2.5", "2"))

    def test_unknown_stock_and_smt_not_silent(self):
        # 导入表里查不到/写不清的状态不能静默放行：
        # 编号不在贴片表、库存写 abc、贴片写"待确认"都要警告，
        # 且"待确认"不能被当成不可贴阻断
        rows = [
            {"designator": "R1", "quantity": "1", "footprint": "R0603",
             "value": "10k", "supplier part": "C1"},
            {"designator": "C1", "quantity": "1", "footprint": "C0603",
             "value": "100nF", "supplier part": "C2"},
            {"designator": "U1", "quantity": "1", "footprint": "SOP-8",
             "value": "NE555", "supplier part": "C3"},
        ]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "table.csv")
            with open(path, "w", encoding="utf-8") as f:
                f.write("Supplier Part,库存,贴片\n"
                        "C1,abc,是\nC3,100,待确认\n")
            table = bc.load_table(path)
        issues = bc.check(rows, table, table)
        msgs = [i.msg for i in issues]
        self.assertTrue(any("C1" in m and "库存未知" in m for m in msgs))
        self.assertTrue(any("C2" in m and "不在导入的贴片表" in m
                            for m in msgs))
        self.assertTrue(any("C3" in m and "贴片状态未知" in m
                            for m in msgs))
        self.assertFalse(any(i.level == "阻断" for i in issues))
        # 明确写"否"仍是阻断
        table["C3"]["smt"] = False
        issues = bc.check(rows, table, table)
        self.assertTrue(any(i.level == "阻断" and "不可贴片" in i.msg
                            for i in issues))

    def test_dual_column_prefers_standard_part(self):
        # 同时有 Supplier Part 和泛称「编号」列时固定取标准列，
        # 不能在两个值之间随机变；只有泛称列时仍能识别
        row = {"designator": "R1", "quantity": "1", "footprint": "R0603",
               "value": "10k", "supplier part": "C25804", "编号": "999"}
        for _ in range(10):
            self.assertEqual(bc.pick(row, "supplier_part"), "C25804")
        self.assertEqual(
            bc._header_for(["编号", "Supplier Part"], "supplier_part"),
            "Supplier Part")
        only_generic = {"designator": "R1", "quantity": "1",
                        "footprint": "R0603", "value": "10k", "编号": "C25804"}
        self.assertEqual(bc.pick(only_generic, "supplier_part"), "C25804")
        self.assertEqual(bc._header_for(["编号"], "supplier_part"), "编号")

    def test_preview_apply_reject_ignored_options(self):
        # 预览/写入不做导入表比对也不导出：带上 --stock/--smt/
        # --export-bom 不能静默忽略假装成功，应报错退出 2 且不写文件
        bom = os.path.join(EX, "out-of-stock.csv")
        stock = os.path.join(EX, "stock.csv")
        with tempfile.TemporaryDirectory() as d:
            exported = os.path.join(d, "exported.csv")
            fixed = os.path.join(d, "fixed.csv")
            self.assertEqual(
                bc.main([bom, "--preview-fixes", "--stock", stock]), 2)
            self.assertEqual(
                bc.main([bom, "--preview-fixes", "--smt", stock]), 2)
            self.assertEqual(
                bc.main([bom, "--apply-fixes", fixed,
                         "--export-bom", exported]), 2)
            self.assertFalse(os.path.exists(exported))
            self.assertFalse(os.path.exists(fixed))
            # 单独预览仍正常
            self.assertEqual(bc.main([bom, "--preview-fixes"]), 0)

    def test_duplicate_import_rows_conflict_not_silent(self):
        # 导入表同一编号重复且库存/贴片状态冲突时，后一行不能静默
        # 盖掉前一行（缺货被盖成有货）；一致或互补的重复可以合并
        with tempfile.TemporaryDirectory() as d:
            conflict = os.path.join(d, "conflict.csv")
            with open(conflict, "w", encoding="utf-8") as f:
                f.write("Supplier Part,库存,贴片\nC1,0,是\nC1,100,是\n")
            with self.assertRaises(ValueError):
                bc.load_table(conflict)
            bom = os.path.join(EX, "normal.csv")
            self.assertEqual(bc.main([bom, "--stock", conflict]), 2)

            smt_conflict = os.path.join(d, "smt.csv")
            with open(smt_conflict, "w", encoding="utf-8") as f:
                f.write("Supplier Part,贴片\nC1,否\nC1,是\n")
            with self.assertRaises(ValueError):
                bc.load_table(smt_conflict)

            merged = os.path.join(d, "merged.csv")
            with open(merged, "w", encoding="utf-8") as f:
                f.write("Supplier Part,库存,贴片\n"
                         "C1,100,\nC1,,是\nC2,5,否\nC2,5,否\n")
            table = bc.load_table(merged)
            self.assertEqual(table["C1"]["stock"], 100)
            self.assertIs(table["C1"]["smt"], True)
            self.assertEqual(table["C2"]["stock"], 5)
            self.assertIs(table["C2"]["smt"], False)

    def test_wrong_or_empty_import_table_errors(self):
        # 传错/传空导入表不能逐个报「不在表中」警告假装比对过：
        # 缺编号列、--stock 缺库存列、--smt 缺贴片列、只有表头，
        # 都应报错退出 2，且带 --export-bom 时不写导出文件
        bom = os.path.join(EX, "normal.csv")
        cases = [
            ("no_part.csv", "器件,库存\nR1,100\n", "--stock"),
            ("smt_only.csv", "Supplier Part,贴片\nC25804,是\n", "--stock"),
            ("stock_only.csv", "Supplier Part,库存\nC25804,100\n", "--smt"),
            ("header_only.csv", "Supplier Part,库存,贴片\n", "--stock"),
            ("blank_part.csv", "Supplier Part,库存\n,100\n", "--stock"),
        ]
        with tempfile.TemporaryDirectory() as d:
            for name, content, flag in cases:
                path = os.path.join(d, name)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(content)
                self.assertEqual(bc.main([bom, flag, path]), 2, name)
            exported = os.path.join(d, "exported.csv")
            wrong = os.path.join(d, "smt_only.csv")
            self.assertEqual(
                bc.main([bom, "--stock", wrong,
                         "--export-bom", exported]), 2)
            self.assertFalse(os.path.exists(exported))
            # 列齐全的合并表仍可同时当库存表和贴片表用
            good = os.path.join(EX, "stock.csv")
            self.assertEqual(
                bc.main([bom, "--stock", good, "--smt", good]), 0)

    def test_designator_case_and_leading_zero_variants_are_duplicates(self):
        # r1/R1、R02/R2 写法不同但指向同一位置，只按原文比对会漏检
        rows, _ = bc.sniff_rows(
            "Designator,Quantity,Footprint,Supplier Part,Value,Manufacturer Part\n"
            "r1,1,R0805,C1,10k,RC1\n"
            "R1,1,R0805,C2,10k,RC2\n"
            "R02,1,R0805,C3,10k,RC3\n"
            "R2,1,R0805,C4,10k,RC4\n")
        issues = bc.check(rows)
        dup = [i for i in issues if i.level == "阻断" and "同一位置" in i.msg]
        self.assertEqual(len(dup), 2)
        self.assertTrue(any("r1" in i.where and "R1" in i.where for i in dup))
        self.assertTrue(any("R02" in i.where and "R2" in i.where for i in dup))

    def test_wrong_file_as_bom_errors(self):
        # 把库存表误传成 BOM（没有位号列）不能刷一屏假阻断，
        # 预览也不能回「没有可自动修复」装作查过：都应报错退出 2，
        # 且不写修正副本/导出文件；有位号列但值为空仍是逐行阻断
        stock = os.path.join(EX, "stock.csv")
        with tempfile.TemporaryDirectory() as d:
            fixed = os.path.join(d, "fixed.csv")
            exported = os.path.join(d, "exported.csv")
            self.assertEqual(bc.main([stock]), 2)
            self.assertEqual(bc.main([stock, "--preview-fixes"]), 2)
            self.assertEqual(
                bc.main([stock, "--apply-fixes", fixed]), 2)
            self.assertEqual(
                bc.main([stock, "--export-bom", exported]), 2)
            self.assertFalse(os.path.exists(fixed))
            self.assertFalse(os.path.exists(exported))

            blank_des = os.path.join(d, "blank.csv")
            with open(blank_des, "w", encoding="utf-8") as f:
                f.write("Designator,Quantity,Footprint,Supplier Part\n"
                        ",1,R0805,C1\n")
            self.assertEqual(bc.main([blank_des]), 1)
            cn = os.path.join(d, "cn.csv")
            with open(cn, "w", encoding="utf-8") as f:
                f.write("位号,数量,封装,供应商编号,值\n"
                        "R1,1,R0805,C1,10k\n")
            self.assertEqual(bc.main([cn]), 0)

    def test_row_with_extra_columns_errors_cleanly(self):
        # 位号格写 R1,R2 没加引号时整行列错位：不能崩溃、不能按错位
        # 数据检查、预览也不能回「没有可自动修复」；检查/预览/写入/
        # 导出/导入表都应报错退出 2 且不写文件。行尾多一个分隔符
        # （多出字段为空）无害，照常检查。
        with tempfile.TemporaryDirectory() as d:
            bad = os.path.join(d, "bad.csv")
            with open(bad, "w", encoding="utf-8") as f:
                f.write("Designator,Quantity,Footprint,Supplier Part,Value\n"
                         "R1,R2,2,R0805,C1,10k\n")
            fixed = os.path.join(d, "fixed.csv")
            exported = os.path.join(d, "exported.csv")
            self.assertEqual(bc.main([bad]), 2)
            self.assertEqual(bc.main([bad, "--preview-fixes"]), 2)
            self.assertEqual(bc.main([bad, "--apply-fixes", fixed]), 2)
            self.assertEqual(bc.main([bad, "--export-bom", exported]), 2)
            self.assertFalse(os.path.exists(fixed))
            self.assertFalse(os.path.exists(exported))

            good = os.path.join(d, "good.csv")
            with open(good, "w", encoding="utf-8") as f:
                f.write("Designator,Quantity,Footprint,Supplier Part,Value\n"
                         "R1,1,R0805,C1,10k,\n")
            self.assertEqual(bc.main([good]), 0)

            bad_stock = os.path.join(d, "bad_stock.csv")
            with open(bad_stock, "w", encoding="utf-8") as f:
                f.write("Supplier Part,Stock\nC1,100,多余列\n")
            self.assertEqual(bc.main([good, "--stock", bad_stock]), 2)

    def test_parse_selection(self):
        self.assertEqual(bc.parse_selection("1,3", 3), [0, 2])
        self.assertEqual(bc.parse_selection("2", 3), [1])
        with self.assertRaises(ValueError):
            bc.parse_selection("", 3)


if __name__ == "__main__":
    unittest.main()

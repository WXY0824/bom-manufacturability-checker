#!/usr/bin/env python3
"""BOM 可制造性体检仪 v0.1

解析嘉立创EDA导出的 BOM（扩展名常为 .csv，内容实际多为制表符分隔，
本工具自动识别制表符/逗号/分号），做下单前可制造性检查，输出分级报告。

库存与 SMT 可贴性基于用户导入的库存/贴片表比对，不查实时库存，
不编造数据；未提供导入表时明确提示该项未检查。

仅用 Python 标准库，零依赖。
"""
import argparse
import csv
import io
import re
import sys
from collections import Counter, defaultdict

LEVELS = ("阻断", "警告", "提示")

# 列名别名：英文（嘉立创EDA导出）+ 常见中文
ALIASES = {
    "quantity": {"quantity", "qty", "数量", "用量"},
    "designator": {"designator", "designators", "位号", "位号/标号", "标号"},
    "footprint": {"footprint", "封装", "封装名称"},
    "value": {"value", "值", "参数值"},
    "comment": {"comment", "注释", "器件名称", "名称", "型号"},
    "manufacturer_part": {"manufacturer part", "manufacturer_part", "制造商料号", "厂家料号"},
    "supplier_part": {"supplier part", "supplier_part", "供应商编号", "立创编号", "料号", "编号"},
}

DESIGNATOR_RE = re.compile(r"^([A-Za-z]+)(\d+)$")
PLACEHOLDERS = {"", "?", "unknown", "tbd", "none", "null", "n/a", "na", "-", "未知", "待定"}


def read_text(path):
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def sniff_rows(text):
    """自动识别分隔符并返回 list[dict]（键为小写去空格列名）。"""
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    delim = max(("\t", ",", ";"), key=first.count)
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    if not reader.fieldnames:
        return [], delim
    rows = []
    for r in reader:
        if r is None or all(not (v or "").strip() for v in r.values()):
            continue
        rows.append({(k or "").strip().lower(): (v or "").strip() for k, v in r.items()})
    return rows, delim


def pick(row, field):
    for alias in ALIASES[field]:
        if alias in row and row[alias]:
            return row[alias]
    return ""


def split_designators(s):
    return [d for d in re.split(r"[,;，；\s]+", s.strip()) if d]


class Issue:
    def __init__(self, level, where, msg, fix=""):
        self.level, self.where, self.msg, self.fix = level, where, msg, fix

    def __str__(self):
        s = f"[{self.level}] {self.where}：{self.msg}"
        return s + (f"；建议：{self.fix}" if self.fix else "")


def load_table(path):
    """导入库存/贴片表 -> {供应商编号: {'stock': int|None, 'smt': bool|None}}"""
    rows, _ = sniff_rows(read_text(path))
    table = {}
    for r in rows:
        part = pick(r, "supplier_part") or r.get("part", "") or r.get("code", "")
        if not part:
            continue
        stock = None
        for k in ("stock", "库存", "库存数量", "数量"):
            if r.get(k):
                try:
                    stock = int(float(r[k].replace(",", "")))
                except ValueError:
                    stock = None
                break
        smt = None
        for k in ("smt", "贴片", "可贴片", "smt可贴", "是否可贴"):
            if r.get(k):
                smt = r[k].strip().lower() in ("是", "yes", "y", "true", "1", "可贴", "支持")
                break
        table[part] = {"stock": stock, "smt": smt}
    return table


def check(bom_rows, stock_table=None, smt_table=None):
    issues = []
    all_designators = []
    by_prefix = defaultdict(set)
    footprint_by_part = {}

    for i, row in enumerate(bom_rows, start=1):
        des_raw = pick(row, "designator")
        des = split_designators(des_raw)
        where = des_raw or f"第{i}行"
        part = pick(row, "supplier_part")
        footprint = pick(row, "footprint")
        qty_raw = pick(row, "quantity")

        # 位号：缺失/格式/重复收集
        if not des:
            issues.append(Issue("阻断", where, "位号缺失", "在原理图中给器件分配位号后重新导出 BOM"))
        for d in des:
            m = DESIGNATOR_RE.match(d)
            if not m:
                issues.append(Issue("警告", d, "位号格式异常（应为字母前缀+数字，如 R1、LED1）"))
            else:
                by_prefix[m.group(1).upper()].add(int(m.group(2)))
            all_designators.append(d)

        # 数量一致性
        try:
            qty = int(float(qty_raw)) if qty_raw else None
        except ValueError:
            qty = None
            issues.append(Issue("警告", where, f"数量无法解析：{qty_raw!r}"))
        if not qty_raw and des:
            issues.append(Issue("警告", where,
                                f"数量缺失（位号有 {len(des)} 个）",
                                "按位号个数补数量，或在原理图中核对后重新导出"))
        if qty is not None and des and qty != len(des):
            issues.append(Issue("阻断", where,
                                f"数量不一致：Quantity={qty}，但位号有 {len(des)} 个",
                                "核对原理图器件数量后重新导出 BOM"))
        if qty is not None and qty <= 0:
            issues.append(Issue("警告", where, f"数量为 {qty}，请确认是否应保留此行"))

        # 关键参数缺失
        if not part:
            issues.append(Issue("警告", where, "无供应商编号（立创编号），下单时无法直接采购/贴片",
                                "在嘉立创EDA中为器件绑定立创商城器件，或手动补编号"))
        if not footprint or footprint.lower() in PLACEHOLDERS:
            issues.append(Issue("阻断", where, "封装缺失", "为器件指定封装后重新导出"))
        elif " " in footprint or not re.search(r"[A-Za-z0-9]", footprint):
            issues.append(Issue("警告", where, f"封装名称异常：{footprint!r}", "核对封装名与焊盘是否匹配"))
        if not (pick(row, "value") or pick(row, "comment") or pick(row, "manufacturer_part")):
            issues.append(Issue("警告", where, "关键参数缺失：值/名称/制造商料号全为空"))

        # 同料号封装不一致
        if part and footprint:
            if part in footprint_by_part and footprint_by_part[part] != footprint:
                issues.append(Issue("警告", where,
                                    f"同一供应商编号 {part} 出现不同封装：{footprint_by_part[part]} / {footprint}"))
            footprint_by_part.setdefault(part, footprint)

        # 库存 / SMT（基于导入表）
        if stock_table is not None and part:
            rec = stock_table.get(part)
            if rec is None:
                issues.append(Issue("警告", where, f"供应商编号 {part} 不在导入的库存表中",
                                    "确认编号是否正确，或更新库存表"))
            elif rec["stock"] is not None:
                need = qty or len(des) or 1
                if rec["stock"] <= 0:
                    issues.append(Issue("阻断", where, f"{part} 导入表库存为 0（缺货）",
                                        "换替代料或等补货后再下单"))
                elif rec["stock"] < need:
                    issues.append(Issue("阻断", where,
                                        f"{part} 导入表库存 {rec['stock']} < 需求 {need}"))
        if smt_table is not None and part:
            rec = smt_table.get(part)
            if rec is not None and rec["smt"] is False:
                issues.append(Issue("阻断", where, f"{part} 在导入的贴片表中标记为不可贴片",
                                    "换可贴器件或改为手工焊接"))

    # 位号重复
    for d, n in Counter(all_designators).items():
        if n > 1:
            issues.append(Issue("阻断", d, f"位号重复出现 {n} 次", "重新编号（Annotate）后导出"))
    # 位号序号遗漏（如 R1、R3 缺 R2）
    for prefix, nums in sorted(by_prefix.items()):
        missing = [n for n in range(1, max(nums) + 1) if n not in nums]
        if missing:
            issues.append(Issue("提示", prefix,
                                "位号序号有空缺：" + "、".join(f"{prefix}{n}" for n in missing),
                                "如为删器件留下的空缺可忽略，否则核对是否漏器件"))

    if stock_table is None:
        issues.append(Issue("提示", "库存检查", "未提供库存表（--stock），库存状态未检查"))
    if smt_table is None:
        issues.append(Issue("提示", "SMT检查", "未提供贴片表（--smt），SMT可贴性未检查"))
    return issues


def report(issues, bom_name, row_count):
    lines = [f"BOM 可制造性体检报告：{bom_name}（共 {row_count} 行器件）", "=" * 60]
    for level in LEVELS:
        group = [i for i in issues if i.level == level]
        lines.append(f"\n{level}（{len(group)}）")
        lines += [f"  {i}" for i in group] or ["  无"]
    counts = Counter(i.level for i in issues)
    lines.append("\n" + "=" * 60)
    lines.append(f"汇总：阻断 {counts['阻断']} / 警告 {counts['警告']} / 提示 {counts['提示']}")
    lines.append("结论：" + ("存在阻断问题，不建议直接下单" if counts["阻断"]
                             else "无阻断问题，可结合警告项确认后下单"))
    return "\n".join(lines)


def read_bom_raw(path):
    """读取 BOM 并保留原始列名/顺序/分隔符，供变更预览与写出修正副本。"""
    text = read_text(path)
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    delim = max(("\t", ",", ";"), key=first.count)
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    headers = reader.fieldnames or []
    rows = [r for r in reader
            if r and any((v or "").strip() for v in r.values())]
    return headers, rows, delim


def _header_for(headers, field):
    for h in headers:
        if (h or "").strip().lower() in ALIASES[field]:
            return h
    return None


def propose_fixes(headers, rows):
    """生成可自动修复的变更预览（数量与位号个数不一致、数量缺失）。

    只生成清单、不写文件；每条含行号、位号、字段、旧值、新值与原因，
    供用户勾选确认。无法确定正确值的问题（缺封装、缺编号、数量无法
    解析等）不自动修。
    """
    qty_h = _header_for(headers, "quantity")
    des_h = _header_for(headers, "designator")
    fixes = []
    if not qty_h or not des_h:
        return fixes
    for i, row in enumerate(rows, start=1):
        des = split_designators(row.get(des_h) or "")
        raw = (row.get(qty_h) or "").strip()
        try:
            qty = int(float(raw)) if raw else None
        except ValueError:
            continue  # 数量无法解析时不猜测正确值
        if not des:
            continue
        if qty is None:
            reason = f"数量缺失，位号有 {len(des)} 个"
        elif qty != len(des):
            reason = f"数量不一致：Quantity={qty}，但位号有 {len(des)} 个"
        else:
            continue
        fixes.append({
            "row": i,
            "designator": row.get(des_h) or "",
            "field": qty_h,
            "old": raw,
            "new": str(len(des)),
            "reason": reason,
        })
    return fixes


def parse_selection(text, total):
    """解析勾选编号（如 "1,3"）为 0 起下标列表；非法输入抛 ValueError。

    编号对应变更预览里的 [n]，从 1 起；重复、越界、非数字均拒绝，
    避免误勾选导致写入非预期变更。
    """
    if text is None or not str(text).strip():
        raise ValueError("勾选编号为空")
    picked = []
    for part in re.split(r"[,，\s]+", str(text).strip()):
        if not part:
            continue
        if not part.isdigit():
            raise ValueError(f"勾选编号不是数字：{part!r}")
        n = int(part)
        if n < 1 or n > total:
            raise ValueError(f"勾选编号 {n} 超出预览范围（共 {total} 条）")
        if n - 1 in picked:
            raise ValueError(f"勾选编号重复：{n}")
        picked.append(n - 1)
    if not picked:
        raise ValueError("勾选编号为空")
    return picked


def format_fix_preview(fixes):
    if not fixes:
        return "变更预览：没有可自动修复的问题（其余问题需在嘉立创EDA中手动修改）"
    lines = [f"变更预览：共 {len(fixes)} 条可自动修复（尚未写入任何文件）"]
    for n, f in enumerate(fixes, start=1):
        lines.append(f"  [{n}] 第{f['row']}行 {f['designator']}："
                     f"{f['field']} {f['old']} -> {f['new']}（{f['reason']}）")
    lines.append("确认无误后加 --apply-fixes <输出文件> 写出修正副本（全部写入）；"
                 "只写勾选的几条加 --select 1,3。原文件不修改。")
    return "\n".join(lines)


def apply_fixes(headers, rows, delim, fixes, out_path):
    """把已确认的变更写到新文件（原文件不动，回滚即弃用副本）。返回写入条数。"""
    by_row = {f["row"]: f for f in fixes}
    with open(out_path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=headers, delimiter=delim)
        writer.writeheader()
        for i, row in enumerate(rows, start=1):
            out = {h: (row.get(h) or "") for h in headers}
            if i in by_row:
                out[by_row[i]["field"]] = by_row[i]["new"]
            writer.writerow(out)
    return len(fixes)



def main(argv=None):
    ap = argparse.ArgumentParser(description="BOM 可制造性体检仪：下单前一键检查")
    ap.add_argument("bom", help="嘉立创EDA导出的 BOM 文件（.csv/.tsv，自动识别分隔符）")
    ap.add_argument("--stock", help="导入的库存表 CSV（含供应商编号、库存列）")
    ap.add_argument("--smt", help="导入的贴片表 CSV（含供应商编号、贴片列）")
    ap.add_argument("--preview-fixes", action="store_true",
                    help="只预览可自动修复的变更清单，不写入任何文件")
    ap.add_argument("--apply-fixes", metavar="输出文件",
                    help="把预览中的变更写到指定新文件（原文件不修改）")
    ap.add_argument("--select", metavar="编号",
                    help="与 --apply-fixes 同用：只写入勾选的预览编号，如 1,3"
                         "（不加则全部写入）")
    args = ap.parse_args(argv)

    if args.select and not args.apply_fixes:
        print("错误：--select 需与 --apply-fixes 同用；只看清单请用 --preview-fixes",
              file=sys.stderr)
        return 2
    if args.preview_fixes or args.apply_fixes:
        headers, raw_rows, delim = read_bom_raw(args.bom)
        fixes = propose_fixes(headers, raw_rows)
        print(format_fix_preview(fixes))
        if args.apply_fixes:
            if args.apply_fixes == args.bom:
                print("错误：输出文件不能与原 BOM 相同，原文件不会被覆盖", file=sys.stderr)
                return 2
            chosen = fixes
            if args.select:
                try:
                    chosen = [fixes[i] for i in parse_selection(args.select, len(fixes))]
                except ValueError as e:
                    print(f"错误：{e}，未写入任何文件", file=sys.stderr)
                    return 2
            n = apply_fixes(headers, raw_rows, delim, chosen, args.apply_fixes)
            print(f"已写入 {n} 条变更到 {args.apply_fixes}（原文件未修改；"
                  "回滚：弃用该副本、继续用原文件即可）")
        return 0
    rows, _ = sniff_rows(read_text(args.bom))
    if not rows:
        print(f"错误：{args.bom} 未解析出器件行，请确认是嘉立创EDA导出的 BOM", file=sys.stderr)
        return 2
    stock = load_table(args.stock) if args.stock else None
    smt = load_table(args.smt) if args.smt else None
    issues = check(rows, stock, smt)
    print(report(issues, args.bom, len(rows)))
    return 1 if any(i.level == "阻断" for i in issues) else 0


if __name__ == "__main__":
    sys.exit(main())

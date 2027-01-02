#!/usr/bin/env python3
"""BOM 可制造性体检仪 v0.1

解析嘉立创EDA导出的 BOM（扩展名常为 .csv，内容实际多为制表符分隔，
本工具自动识别制表符/逗号/分号），也可直读文件夹格式 .eprj3 工程的
原理图生成 BOM，做下单前可制造性检查，输出分级报告。

库存与 SMT 可贴性基于用户导入的库存/贴片表比对，不查实时库存，
不编造数据；未提供导入表时明确提示该项未检查。

仅用 Python 标准库，零依赖。
"""
import argparse
import csv
import glob
import io
import json
import os
import re
import sys
from collections import Counter, defaultdict

LEVELS = ("阻断", "警告", "提示")

# 列名别名：英文（嘉立创EDA导出）+ 常见中文
# 别名按优先级排（元组顺序即优先级）：同一文件同时有标准列名和
# 「编号」「料号」这类泛称列时，固定取标准列，避免每次运行结果不一致。
ALIASES = {
    "quantity": ("quantity", "qty", "数量", "用量"),
    "designator": ("designator", "designators", "位号", "位号/标号", "标号"),
    "footprint": ("footprint", "封装", "封装名称"),
    "value": ("value", "值", "参数值"),
    "comment": ("comment", "注释", "器件名称", "名称", "型号"),
    "manufacturer_part": ("manufacturer part", "manufacturer_part", "制造商料号", "厂家料号"),
    "supplier_part": ("supplier part", "supplier_part", "立创编号", "供应商编号", "料号", "编号"),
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
        _reject_extra_fields(r, reader.line_num)
        if r is None or all(not (v or "").strip() for v in r.values()
                            if not isinstance(v, list)):
            continue
        rows.append({(k or "").strip().lower(): (v or "").strip()
                     for k, v in r.items() if k is not None})
    return rows, delim


def _reject_extra_fields(row, line_num):
    """行列数比表头多且多出的字段非空时报错，不按错位后的列继续查。

    手工改过的 BOM 常见位号格写 R1,R2 却没加引号，逗号分隔下整行
    列错位：数量列读到 R2、封装列读到数量……按错位数据检查只会
    给出假结论，预览还会回「没有可自动修复」。行尾多一个分隔符
    （多出字段全为空）无害，放行。
    """
    extra = row.get(None) if isinstance(row, dict) else None
    if extra and any((v or "").strip() for v in extra):
        raise ValueError(
            f"第{line_num}行列数比表头多（多出 {'、'.join(extra)!r}），"
            "多半是位号等字段里的分隔符没加引号导致整行列错位，"
            "请给该字段加引号或改用制表符分隔后重新检查")


def pick(row, field):
    for alias in ALIASES[field]:
        if alias in row and row[alias]:
            return row[alias]
    return ""


def split_designators(s):
    return [d for d in re.split(r"[,;，；\s]+", s.strip()) if d]


def messy_designators(raw):
    """位号格分隔不规范时返回规范化写法（英文逗号连接），否则返回 None。

    手工改过的 BOM 常见中文逗号/分号/空格分隔、连续或尾随逗号，下游
    贴片导入按英文逗号拆分时会把整格当成一个位号。"R1,R2" 与
    "R1, R2" 视为规范，不报。只改分隔符，不增删位号，重复位号仍由
    重复检查阻断，不在这里悄悄去掉。
    """
    des = split_designators(raw or "")
    if not des:
        return None
    if re.fullmatch(r"[A-Za-z0-9_\-]+(?:, ?[A-Za-z0-9_\-]+)*", (raw or "").strip()):
        return None
    return ",".join(des)


class Issue:
    def __init__(self, level, where, msg, fix=""):
        self.level, self.where, self.msg, self.fix = level, where, msg, fix

    def __str__(self):
        s = f"[{self.level}] {self.where}：{self.msg}"
        return s + (f"；建议：{self.fix}" if self.fix else "")


STOCK_KEYS = ("stock", "库存", "库存数量", "数量")
SMT_KEYS = ("smt", "贴片", "可贴片", "smt可贴", "是否可贴")


def load_table(path, require=None):
    """导入库存/贴片表 -> {供应商编号: {'stock': int|None, 'smt': bool|None}}

    require 为 "stock"/"smt" 时校验对应列存在：传错文件（把贴片表
    当库存表、传了空表、列名对不上）直接报错，而不是逐个编号报
    「不在表中」警告，让人误以为已经比对过。
    """
    text = read_text(path)
    rows, delim = sniff_rows(text)
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    headers = {(h or "").strip().lower()
               for h in next(csv.reader(io.StringIO(first), delimiter=delim), [])}
    part_keys = ALIASES["supplier_part"] + ("part", "code")
    if not any(k in headers for k in part_keys):
        raise ValueError(
            f"导入表 {path} 未找到供应商编号列"
            "（Supplier Part/立创编号/供应商编号/编号等），请确认传对了文件")
    if require == "stock" and not any(k in headers for k in STOCK_KEYS):
        raise ValueError(
            f"导入表 {path} 未找到库存列（库存/库存数量/Stock 等），"
            "--stock 需要带库存数量的表，请确认没有传错文件")
    if require == "smt" and not any(k in headers for k in SMT_KEYS):
        raise ValueError(
            f"导入表 {path} 未找到贴片列（贴片/可贴片/SMT 等），"
            "--smt 需要带贴片状态的表，请确认没有传错文件")
    if require is None and not (any(k in headers for k in STOCK_KEYS)
                                or any(k in headers for k in SMT_KEYS)):
        raise ValueError(
            f"导入表 {path} 既没有库存列也没有贴片列，无法用于比对，"
            "请确认传对了文件")
    table = {}
    for r in rows:
        part = pick(r, "supplier_part") or r.get("part", "") or r.get("code", "")
        if not part:
            continue
        stock = None
        stock_raw = None
        for k in STOCK_KEYS:
            if k in r:
                stock_raw = r[k]
                if stock_raw:
                    try:
                        stock = int(float(stock_raw.replace(",", "")))
                    except ValueError:
                        stock = None
                break
        # 贴片状态只认明确的是/否；"待确认"这类写法是未知，不能当成
        # 不可贴阻断，也不能当成可贴放行，检查时按未知警告。
        smt = None
        smt_raw = None
        for k in SMT_KEYS:
            if k in r:
                smt_raw = r[k]
                v = smt_raw.strip().lower()
                if v in ("是", "yes", "y", "true", "1", "可贴", "支持"):
                    smt = True
                elif v in ("否", "no", "n", "false", "0", "不可贴",
                           "不支持", "手工焊接"):
                    smt = False
                break
        rec = {"stock": stock, "stock_raw": stock_raw,
               "smt": smt, "smt_raw": smt_raw}
        if part not in table:
            table[part] = rec
            continue
        # 同一编号在导入表里出现多次：内容一致或互补（一个只写库存、
        # 一个只写贴片）可以合并；库存/贴片状态互相冲突时不能让后一行
        # 静默盖掉前一行——缺货可能被盖成有货、不可贴被盖成可贴。
        old = table[part]
        for key, raw_key, label in (("stock", "stock_raw", "库存"),
                                    ("smt", "smt_raw", "贴片状态")):
            old_raw = (old[raw_key] or "").strip()
            new_raw = (rec[raw_key] or "").strip()
            if old_raw and new_raw and old[key] != rec[key]:
                raise ValueError(
                    f"导入表 {path} 中编号 {part} 重复出现且{label}冲突"
                    f"（{old_raw!r} 与 {new_raw!r}），请合并成一行后重新检查")
            if not old_raw and new_raw:
                old[key], old[raw_key] = rec[key], rec[raw_key]
    if not table:
        raise ValueError(
            f"导入表 {path} 未解析出任何编号行（只有表头或编号列全为空），"
            "请确认表里有数据后再检查")
    return table


def check(bom_rows, stock_table=None, smt_table=None):
    issues = []
    all_designators = []
    by_prefix = defaultdict(set)
    footprint_by_part = {}
    need_by_part = {}
    rows_by_part = {}
    where_by_part = {}
    smt_reported = set()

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

        normalized = messy_designators(des_raw)
        if normalized:
            issues.append(Issue("警告", where,
                                f"位号分隔不规范：{des_raw!r}，贴片导入可能拆不开",
                                f"改为英文逗号分隔：{normalized}（可用 --preview-fixes 预览后写入）"))

        # 数量一致性
        qty = None
        if qty_raw:
            try:
                qty_float = float(qty_raw)
            except ValueError:
                issues.append(Issue("警告", where, f"数量无法解析：{qty_raw!r}"))
            else:
                if qty_float.is_integer():
                    qty = int(qty_float)
                else:
                    # 2.5 这类写法不能截断成 2 静默通过，下单数量必须是整数
                    issues.append(Issue("警告", where,
                                        f"数量不是整数：{qty_raw!r}",
                                        "按位号个数改成整数，或核对后重新导出"))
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

        # 库存需求先按编号汇总：同一编号拆成多行时（手工改 BOM 常见），
        # 逐行比对会漏报总需求超过库存。实际贴片个数以位号个数为准，
        # 无位号时才用 Quantity。
        if part:
            need = len(des) or (qty if qty and qty > 0 else 1)
            need_by_part[part] = need_by_part.get(part, 0) + need
            rows_by_part[part] = rows_by_part.get(part, 0) + 1
            where_by_part.setdefault(part, where)
        # SMT（基于导入表），同一编号只报一次
        if smt_table is not None and part and part not in smt_reported:
            rec = smt_table.get(part)
            if rec is None:
                smt_reported.add(part)
                issues.append(Issue("警告", where,
                                    f"供应商编号 {part} 不在导入的贴片表中，"
                                    "SMT可贴性未知",
                                    "确认编号是否正确，或更新贴片表"))
            elif rec.get("smt") is False:
                smt_reported.add(part)
                issues.append(Issue("阻断", where, f"{part} 在导入的贴片表中标记为不可贴片",
                                    "换可贴器件或改为手工焊接"))
            elif rec.get("smt") is None:
                smt_reported.add(part)
                raw = rec.get("smt_raw")
                detail = f"（贴片列为 {raw!r}）" if raw else "（贴片列为空）"
                issues.append(Issue("警告", where,
                                    f"{part} 在导入表中的贴片状态未知{detail}",
                                    "在贴片表中明确标记是/否后重新检查"))

    # 库存（基于导入表，按编号汇总需求后比对）
    if stock_table is not None:
        for part, need in need_by_part.items():
            where = where_by_part[part]
            rec = stock_table.get(part)
            if rec is None:
                issues.append(Issue("警告", where, f"供应商编号 {part} 不在导入的库存表中",
                                    "确认编号是否正确，或更新库存表"))
            elif rec.get("stock") is None:
                raw = rec.get("stock_raw")
                detail = f"（库存列为 {raw!r}）" if raw else "（库存列为空）"
                issues.append(Issue("警告", where,
                                    f"{part} 在导入表中的库存未知{detail}，"
                                    "无法判断是否缺货",
                                    "在库存表中填入库存数量后重新检查"))
            else:
                if rec["stock"] <= 0:
                    issues.append(Issue("阻断", where, f"{part} 导入表库存为 0（缺货）",
                                        "换替代料或等补货后再下单"))
                elif rec["stock"] < need:
                    issues.append(Issue("阻断", where,
                                        f"{part} 导入表库存 {rec['stock']} < 需求 {need}"
                                        + ("（同编号多行已汇总）"
                                           if rows_by_part[part] > 1 else "")))

    # 位号重复：r1/R1、R01/R1 这类写法不同但指向同一位置的也要算重复，
    # 只按原文比对会漏检，贴片导入时两个器件会抢同一个位号。
    by_normalized = defaultdict(list)
    for d in all_designators:
        m = DESIGNATOR_RE.match(d)
        key = (m.group(1).upper(), int(m.group(2))) if m else (d, None)
        by_normalized[key].append(d)
    for (prefix, num), originals in by_normalized.items():
        if len(originals) <= 1:
            continue
        variants = sorted(set(originals))
        if len(variants) == 1:
            issues.append(Issue("阻断", variants[0],
                                f"位号重复出现 {len(originals)} 次",
                                "重新编号（Annotate）后导出"))
        else:
            issues.append(Issue("阻断", "、".join(variants),
                                f"位号写法不同但指向同一位置（{'、'.join(variants)}"
                                f" 共 {len(originals)} 次），贴片导入会冲突",
                                "统一位号写法并重新编号（Annotate）后导出"))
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
    rows = []
    for r in reader:
        _reject_extra_fields(r, reader.line_num)
        if r and any((v or "").strip() for v in r.values()
                     if not isinstance(v, list)):
            rows.append(r)
    return headers, rows, delim


def _header_for(headers, field):
    # 按别名优先级找列，与 pick() 取值顺序一致，避免预览改错列
    by_lower = {(h or "").strip().lower(): h for h in headers}
    for alias in ALIASES[field]:
        if alias in by_lower:
            return by_lower[alias]
    return None


def propose_fixes(headers, rows):
    """生成可自动修复的变更预览（数量不一致/缺失、位号分隔不规范）。

    只生成清单、不写文件；每条含行号、位号、字段、旧值、新值与原因，
    供用户勾选确认。同一行可有多条（如数量与位号分隔各一条），勾选
    哪条写哪条。无法确定正确值的问题（缺封装、缺编号、数量无法
    解析等）不自动修。
    """
    qty_h = _header_for(headers, "quantity")
    des_h = _header_for(headers, "designator")
    fixes = []
    if not des_h:
        return fixes
    for i, row in enumerate(rows, start=1):
        des_raw = row.get(des_h) or ""
        des = split_designators(des_raw)
        if not des:
            continue
        if qty_h:
            raw = (row.get(qty_h) or "").strip()
            qty = None
            if raw:
                try:
                    qty_float = float(raw)
                except ValueError:
                    qty = "unparsable"  # 数量无法解析时不猜测正确值
                else:
                    qty = int(qty_float) if qty_float.is_integer() else "fractional"
            if qty != "unparsable" and qty != len(des):
                if qty is None:
                    reason = f"数量缺失，位号有 {len(des)} 个"
                elif qty == "fractional":
                    reason = f"数量不是整数（{raw}），按位号个数改为 {len(des)}"
                else:
                    reason = f"数量不一致：Quantity={qty}，但位号有 {len(des)} 个"
                fixes.append({
                    "row": i, "designator": des_raw, "field": qty_h,
                    "old": raw, "new": str(len(des)), "reason": reason,
                })
        normalized = messy_designators(des_raw)
        if normalized:
            fixes.append({
                "row": i, "designator": des_raw, "field": des_h,
                "old": des_raw, "new": normalized,
                "reason": "位号分隔不规范，改为英文逗号分隔（位号本身不变）",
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


ROLLBACK_SUFFIX = ".rollback.json"


def apply_fixes(headers, rows, delim, fixes, out_path):
    """把已确认的变更写到新文件（原文件不动）。返回写入条数。

    同时在副本旁写回滚记录 <副本>.rollback.json，保存修改前的完整
    行数据与本次变更；之后可用 --rollback 还原，即使原文件已被
    移动或改动也不依赖它。
    """
    by_row = defaultdict(list)
    for f in fixes:
        by_row[f["row"]].append(f)
    with open(out_path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=headers, delimiter=delim,
                           lineterminator="\n")
        writer.writeheader()
        for i, row in enumerate(rows, start=1):
            out = {h: (row.get(h) or "") for h in headers}
            for f in by_row.get(i, []):
                out[f["field"]] = f["new"]
            writer.writerow(out)
    record = {
        "version": 1,
        "headers": headers,
        "delimiter": delim,
        "original_rows": [{h: (row.get(h) or "") for h in headers}
                          for row in rows],
        "applied_fixes": fixes,
    }
    with open(out_path + ROLLBACK_SUFFIX, "w", encoding="utf-8") as fh:
        json.dump(record, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return len(fixes)



def rollback(copy_path, restored_path):
    """按修正副本旁的回滚记录写出修改前的 BOM。返回还原行数。

    记录缺失或内容对不上时抛 ValueError 且不写输出文件，避免还原出
    一份似是而非的 BOM。
    """
    record_path = copy_path + ROLLBACK_SUFFIX
    try:
        with open(record_path, encoding="utf-8") as fh:
            record = json.load(fh)
    except FileNotFoundError:
        raise ValueError(f"找不到回滚记录 {record_path}，无法还原；"
                         "该副本可能不是用 --apply-fixes 写出的")
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"回滚记录 {record_path} 读取失败：{e}")
    headers = record.get("headers") if isinstance(record, dict) else None
    delim = record.get("delimiter") if isinstance(record, dict) else None
    rows = record.get("original_rows") if isinstance(record, dict) else None
    if (not isinstance(headers, list) or not headers
            or not all(isinstance(h, str) for h in headers)
            or delim not in ("\t", ",", ";")
            or not isinstance(rows, list)
            or not all(isinstance(r, dict) for r in rows)):
        raise ValueError(f"回滚记录 {record_path} 内容不完整，无法还原")
    with open(restored_path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=headers, delimiter=delim,
                           lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({h: (row.get(h) or "") for h in headers})
    return len(rows)



# ---- 直读嘉立创EDA工程（文件夹格式 .eprj3）----
# 已在嘉立创EDA专业版 4.1.128 保存的练习工程上核对过此格式：
# .eprj3 是工程索引（JSON，profile 里列原理图/图页），器件数据在
# 同目录 sch/<原理图名>/<图页>.esch2 里。每行一条记录，形如
# {"type":...}||{...}| ；原理图页里的 COMPONENT 是放置的器件，
# 其 ATTR 记录带位号/料号等属性，ATTR 的 Device 指向内嵌 DEVICE
# 定义，DEVICE 的 attributes 里有封装引用与 FootprintName。
# 其他格式（如未保存、单文件打包）解析不到原理图时会明确报错，
# 不猜测、不编造器件数据。

def is_project_path(path):
    return os.path.isdir(path) or path.lower().endswith(".eprj3")


def _find_project_file(path):
    if os.path.isdir(path):
        found = sorted(glob.glob(os.path.join(path, "*.eprj3")))
        if not found:
            raise ValueError(f"{path} 目录里没有 .eprj3 工程文件")
        if len(found) > 1:
            raise ValueError(f"{path} 目录里有多个 .eprj3 工程文件，"
                             "请直接指定要检查的那一个")
        return found[0]
    return path


def _schematic_files(project_file):
    base = os.path.dirname(os.path.abspath(project_file))
    try:
        with open(project_file, encoding="utf-8") as f:
            profile = (json.load(f) or {}).get("profile") or {}
    except (OSError, ValueError) as e:
        raise ValueError(f"无法解析工程文件 {project_file}：{e}")
    files = []
    for sch in (profile.get("schematics") or {}).values():
        name = (sch or {}).get("name") or ""
        if name:
            files += sorted(glob.glob(
                os.path.join(base, "sch", name, "*.esch2")))
    if not files:  # 索引与目录对不上时退回扫描 sch 目录
        files = sorted(glob.glob(os.path.join(base, "sch", "**", "*.esch2"),
                                 recursive=True))
    # 索引里可能有同名原理图条目（复制板子时出现），指向同一批图页
    # 文件；去重后再解析，否则每个器件会被重复计入 BOM。
    files = list(dict.fromkeys(os.path.realpath(f) for f in files))
    if not files:
        raise ValueError(
            "工程目录里找不到原理图文件（sch/**/*.esch2）。"
            "目前只支持文件夹格式工程；请在嘉立创EDA中打开工程、"
            "确认已保存后再试，或先导出 BOM 文件再检查")
    return files


def _parse_esch2(path, components, attrs_by_parent, devices, footprints):
    doc = (None, None)
    for line in read_text(path).splitlines():
        parts = line.strip().rstrip("|").split("||")
        if len(parts) != 2:
            continue
        try:
            head, body = json.loads(parts[0]), json.loads(parts[1])
        except ValueError:
            continue
        rtype = head.get("type")
        if rtype == "DOCHEAD":
            doc = (body.get("docType"), body.get("uuid"))
        elif rtype == "META" and doc[0] == "DEVICE":
            devices[doc[1]] = {"title": body.get("title") or "",
                               "attributes": body.get("attributes") or {}}
        elif rtype == "COMPONENT" and head.get("id"):
            components.append(head["id"])
        elif rtype == "ATTR":
            key, value = body.get("key"), body.get("value")
            if doc[0] == "FOOTPRINT" and key == "Footprint" and value:
                footprints[doc[1]] = value
            elif body.get("parentId") and key:
                attrs_by_parent[body["parentId"]][key] = value


def _footprint_name(attrs, dev_attrs, footprints):
    fp = attrs.get("Footprint")
    if fp:
        return footprints.get(fp, fp)
    raw = dev_attrs.get("FootprintName")
    if raw:
        try:
            name = (json.loads(raw) or {}).get("name")
        except ValueError:
            name = None
        if name:
            return name
    return footprints.get(dev_attrs.get("Footprint") or "", "")


def _designator_key(d):
    m = DESIGNATOR_RE.match(d)
    return (m.group(1), int(m.group(2))) if m else (d, 0)


def load_project_bom(path):
    """直读文件夹格式 .eprj3 工程，返回与 BOM 文件解析一致的行列表。

    同料号器件按嘉立创EDA导出 BOM 的方式聚合：Quantity 为个数，
    Designator 为逗号连接的位号。Add into BOM 为 no 的器件和无位号
    的图框等非器件图元不计入。
    """
    project_file = _find_project_file(path)
    components, devices, footprints = [], {}, {}
    attrs_by_parent = defaultdict(dict)
    for esch in _schematic_files(project_file):
        _parse_esch2(esch, components, attrs_by_parent, devices, footprints)

    grouped = {}
    for comp_id in components:
        attrs = attrs_by_parent.get(comp_id) or {}
        designator = (attrs.get("Designator") or "").strip()
        if not designator or designator.endswith("?"):
            continue
        if str(attrs.get("Add into BOM") or "").strip().lower() in (
                "no", "false", "0"):
            continue
        device = devices.get(attrs.get("Device") or "") or {}
        dev_attrs = device.get("attributes") or {}

        def val(key):
            return (attrs.get(key) or dev_attrs.get(key) or "").strip() \
                if isinstance(attrs.get(key) or dev_attrs.get(key), str) \
                else ""

        value = val("Value")
        mfr_part = val("Manufacturer Part")
        row = {
            "comment": value or mfr_part or device.get("title") or "",
            "footprint": _footprint_name(attrs, dev_attrs, footprints),
            "value": value,
            "manufacturer part": mfr_part,
            "manufacturer": val("Manufacturer"),
            "supplier part": val("Supplier Part"),
            "supplier": val("Supplier"),
        }
        key = tuple(row[k] for k in sorted(row))
        grouped.setdefault(key, {"row": row, "designators": []})
        grouped[key]["designators"].append(designator)

    rows = []
    for item in grouped.values():
        des = sorted(item["designators"], key=_designator_key)
        rows.append({"quantity": str(len(des)),
                     "designator": ",".join(des), **item["row"]})
    rows.sort(key=lambda r: _designator_key(r["designator"].split(",")[0]))
    if not rows:
        raise ValueError("工程原理图里没有解析到计入 BOM 的器件，"
                         "请确认工程已保存且器件已分配位号")
    return rows


EXPORT_HEADERS = ["No.", "Quantity", "Comment", "Designator", "Footprint",
                  "Value", "Manufacturer Part", "Manufacturer",
                  "Supplier Part", "Supplier"]


def export_bom(rows, out_path):
    """把解析出的 BOM 写成嘉立创EDA导出样式（制表符分隔）。"""
    with open(out_path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, delimiter="\t")
        writer.writerow(EXPORT_HEADERS)
        for n, r in enumerate(rows, start=1):
            writer.writerow([n, r.get("quantity", ""), r.get("comment", ""),
                             r.get("designator", ""), r.get("footprint", ""),
                             r.get("value", ""),
                             r.get("manufacturer part", ""),
                             r.get("manufacturer", ""),
                             r.get("supplier part", ""),
                             r.get("supplier", "")])
    return len(rows)


def _refuse_existing_output(path, force):
    """输出路径已存在且未加 --force 时返回错误信息，否则返回 None。

    避免把修正副本/导出/还原结果误写到库存表等其他已有文件上。
    """
    if os.path.lexists(path) and not force:
        return (f"错误：输出文件 {path} 已存在，未覆盖；"
                "换个文件名，或确认要覆盖时加 --force")
    return None


def main(argv=None):
    ap = argparse.ArgumentParser(description="BOM 可制造性体检仪：下单前一键检查")
    ap.add_argument("bom", help="嘉立创EDA导出的 BOM 文件（.csv/.tsv，自动识别分隔符），"
                                "或文件夹格式工程的 .eprj3 文件/工程目录（直读原理图）")
    ap.add_argument("--export-bom", metavar="输出文件",
                    help="把解析出的 BOM 写到指定文件（制表符分隔，同嘉立创EDA导出样式）")
    ap.add_argument("--stock", help="导入的库存表 CSV（含供应商编号、库存列）")
    ap.add_argument("--smt", help="导入的贴片表 CSV（含供应商编号、贴片列）")
    ap.add_argument("--preview-fixes", action="store_true",
                    help="只预览可自动修复的变更清单，不写入任何文件")
    ap.add_argument("--apply-fixes", metavar="输出文件",
                    help="把预览中的变更写到指定新文件（原文件不修改）")
    ap.add_argument("--select", metavar="编号",
                    help="与 --apply-fixes 同用：只写入勾选的预览编号，如 1,3"
                         "（不加则全部写入）")
    ap.add_argument("--rollback", metavar="输出文件",
                    help="把 --apply-fixes 写出的修正副本按其 .rollback.json "
                         "记录还原为修改前的 BOM，写到指定文件")
    ap.add_argument("--force", action="store_true",
                    help="输出文件已存在时仍覆盖（默认拒绝，避免误覆盖其他文件；"
                         "原文件/修正副本/回滚记录仍不可覆盖）")
    args = ap.parse_args(argv)

    if args.rollback:
        if (args.preview_fixes or args.apply_fixes or args.select
                or args.export_bom or args.stock or args.smt):
            print("错误：--rollback 单独使用，不能与预览/写入/导出/比对参数同用",
                  file=sys.stderr)
            return 2
        if os.path.realpath(args.rollback) in (
                os.path.realpath(args.bom),
                os.path.realpath(args.bom + ROLLBACK_SUFFIX)):
            print("错误：还原输出不能覆盖修正副本或其回滚记录", file=sys.stderr)
            return 2
        err = _refuse_existing_output(args.rollback, args.force)
        if err:
            print(err, file=sys.stderr)
            return 2
        try:
            n = rollback(args.bom, args.rollback)
        except (OSError, ValueError) as e:
            print(f"错误：{e}", file=sys.stderr)
            return 2
        print(f"已还原 {n} 行到 {args.rollback}（修改前的内容，"
              "修正副本与回滚记录未改动）")
        return 0
    if args.select and not args.apply_fixes:
        print("错误：--select 需与 --apply-fixes 同用；只看清单请用 --preview-fixes",
              file=sys.stderr)
        return 2
    if (args.preview_fixes or args.apply_fixes) and (
            args.stock or args.smt or args.export_bom):
        # 预览/写入分支不做导入表比对也不导出，带上这些参数只会被
        # 静默忽略，用户容易误以为已经比对/导出过，明确报错分开跑
        print("错误：--preview-fixes/--apply-fixes 不能与 --stock/--smt/"
              "--export-bom 同用；先预览确认写入，再单独运行检查或导出",
              file=sys.stderr)
        return 2
    if (args.preview_fixes or args.apply_fixes) and is_project_path(args.bom):
        print("错误：变更预览/写入针对 BOM 文件；工程请先用 --export-bom "
              "导出 BOM，再对导出的文件预览和勾选", file=sys.stderr)
        return 2
    if args.preview_fixes or args.apply_fixes:
        try:
            headers, raw_rows, delim = read_bom_raw(args.bom)
        except OSError as e:
            print(f"错误：读不到 BOM 文件 {args.bom}：{e}", file=sys.stderr)
            return 2
        except ValueError as e:
            print(f"错误：{args.bom} {e}", file=sys.stderr)
            return 2
        if not headers or not raw_rows:
            print(f"错误：{args.bom} 未解析出器件行，请确认是嘉立创EDA导出的 BOM",
                  file=sys.stderr)
            return 2
        if _header_for(headers, "designator") is None:
            # 没有位号列多半是把库存表等其他文件误传成 BOM：不能回
            # 「没有可自动修复」装作查过，明确报错且不写任何文件
            print(f"错误：{args.bom} 未找到位号列（Designator/位号等），"
                  "请确认传的是嘉立创EDA导出的 BOM，不是库存表等其他文件",
                  file=sys.stderr)
            return 2
        fixes = propose_fixes(headers, raw_rows)
        print(format_fix_preview(fixes))
        if args.apply_fixes:
            if os.path.realpath(args.apply_fixes) == os.path.realpath(args.bom):
                print("错误：输出文件不能与原 BOM 相同，原文件不会被覆盖", file=sys.stderr)
                return 2
            for target in (args.apply_fixes,
                           args.apply_fixes + ROLLBACK_SUFFIX):
                err = _refuse_existing_output(target, args.force)
                if err:
                    print(err, file=sys.stderr)
                    return 2
            chosen = fixes
            if args.select:
                try:
                    chosen = [fixes[i] for i in parse_selection(args.select, len(fixes))]
                except ValueError as e:
                    print(f"错误：{e}，未写入任何文件", file=sys.stderr)
                    return 2
            try:
                n = apply_fixes(headers, raw_rows, delim, chosen,
                                args.apply_fixes)
            except OSError as e:
                print(f"错误：写入修正副本或回滚记录失败：{e}", file=sys.stderr)
                return 2
            print(f"已写入 {n} 条变更到 {args.apply_fixes}（原文件未修改；"
                  f"回滚记录在 {args.apply_fixes}{ROLLBACK_SUFFIX}，"
                  "还原：python3 bom_check.py "
                  f"{args.apply_fixes} --rollback 还原后BOM.csv）")
        return 0
    try:
        if is_project_path(args.bom):
            rows = load_project_bom(args.bom)
        else:
            rows, _ = sniff_rows(read_text(args.bom))
    except (OSError, ValueError) as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2
    if not rows:
        print(f"错误：{args.bom} 未解析出器件行，请确认是嘉立创EDA导出的 BOM", file=sys.stderr)
        return 2
    if not is_project_path(args.bom) and not any(
            alias in rows[0] for alias in ALIASES["designator"]):
        # 没有位号列多半是把库存表等其他文件误传成 BOM：逐行报
        # 「位号缺失/封装缺失」只会刷一屏假阻断，明确报错退出 2，
        # 带 --export-bom 时也不写导出文件
        print(f"错误：{args.bom} 未找到位号列（Designator/位号等），"
              "请确认传的是嘉立创EDA导出的 BOM，不是库存表等其他文件",
              file=sys.stderr)
        return 2
    try:
        stock = load_table(args.stock, require="stock") if args.stock else None
        smt = load_table(args.smt, require="smt") if args.smt else None
    except OSError as e:
        print(f"错误：读不到导入表：{e}", file=sys.stderr)
        return 2
    except ValueError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2
    if args.export_bom:
        if os.path.realpath(args.export_bom) == os.path.realpath(args.bom):
            print("错误：导出文件不能与输入相同，输入不会被覆盖", file=sys.stderr)
            return 2
        err = _refuse_existing_output(args.export_bom, args.force)
        if err:
            print(err, file=sys.stderr)
            return 2
        try:
            n = export_bom(rows, args.export_bom)
        except OSError as e:
            print(f"错误：导出 BOM 失败：{e}", file=sys.stderr)
            return 2
        print(f"已导出 BOM {n} 行到 {args.export_bom}")
    issues = check(rows, stock, smt)
    print(report(issues, args.bom, len(rows)))
    return 1 if any(i.level == "阻断" for i in issues) else 0


if __name__ == "__main__":
    sys.exit(main())

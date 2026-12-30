# BOM 可制造性体检仪：下单前一键检查，问题先预览再改

嘉立创EDA「AI驱动硬件开发工具生态热身赛」工具生态赛道参赛作品。

硬件工程师在嘉立创EDA完成设计、下单 PCB/SMT 前，BOM 经常出现器件缺货、
封装与焊盘不匹配、SMT 贴片库无此器件、位号重复或遗漏、数量与贴片清单
不一致等问题，往往到下单或生产环节才发现，导致退单、改版和延期。

本工具解析嘉立创EDA导出的 BOM，也可直读文件夹格式 .eprj3 工程的原理图
生成 BOM，逐项检查并生成分级（阻断/警告/提示）报告，
每条问题给出位号定位与修复建议。库存与 SMT 可贴性基于用户导入的立创
库存/贴片表比对（EDA 客户端无实时库存接口），未提供导入表时明确提示
该项未检查，不编造数据。

#嘉立创EDA AI生态热身赛

演示视频（约 91 秒，检查报告、预览勾选、回滚与直读工程实跑）：
https://v.kuaishou.com/nqG214WI

## 安装

零依赖，仅需 Python 3.8+ 标准库：

```bash
git clone https://github.com/WXY0824/bom-manufacturability-checker.git
cd bom-manufacturability-checker
```

## 运行

```bash
# 基本检查（库存/SMT 未提供导入表时会提示未检查）
python3 bom_check.py 你的BOM.csv

# 直读工程：传 .eprj3 文件或工程目录，自动从原理图生成 BOM 后检查
python3 bom_check.py 你的工程.eprj3
python3 bom_check.py 工程目录/

# 直读工程并把生成的 BOM 写出来（制表符分隔，同嘉立创EDA导出样式）
python3 bom_check.py 你的工程.eprj3 --export-bom bom.csv

# 带导入库存表与贴片表比对（CSV，含供应商编号、库存、贴片列）
python3 bom_check.py 你的BOM.csv --stock stock.csv --smt smt.csv

# 变更预览：只列出可自动修复的变更（数量与位号个数不一致、数量缺失/不是整数、
# 位号用中文逗号/分号/空格分隔），不写文件
python3 bom_check.py 你的BOM.csv --preview-fixes

# 确认预览后写出修正副本（原文件不修改，副本旁同时生成回滚记录
# 修正后BOM.csv.rollback.json，保存修改前的完整行数据）
python3 bom_check.py 你的BOM.csv --apply-fixes 修正后BOM.csv

# 回滚：按回滚记录把修正副本还原为修改前的 BOM（不依赖原文件还在不在；
# 记录缺失或损坏时报错且不写文件）
python3 bom_check.py 修正后BOM.csv --rollback 还原后BOM.csv

# 只写入勾选的几条变更（编号对应预览清单里的 [n]；越界/重复编号会报错且不写文件）
python3 bom_check.py 你的BOM.csv --apply-fixes 修正后BOM.csv --select 1,3
```

说明：嘉立创EDA导出的 BOM 扩展名常为 `.csv`，内容实际多为制表符分隔，
工具自动识别制表符/逗号/分号与中英文列名；同一文件同时有标准列名
（如 Supplier Part）和「编号」「料号」这类泛称列时，固定取标准列，
不会在两个值之间随机变。存在「阻断」问题时退出码为 1，
无阻断为 0，可接入 CI；文件路径写错、参数用错等输入错误退出码为 2，
与检查结果区分。变更预览/写入与导入表比对、导出是分开的步骤，
同一次运行带上 `--stock`/`--smt`/`--export-bom` 会直接报错（退出码 2），
不会静默忽略让你误以为已经比对或导出过。修正副本、导出、还原的输出文件已存在时默认拒绝覆盖
（回滚记录也一并先检查），避免误写到库存表等其他文件上；确认就是要
覆盖时加 `--force`，原文件、修正副本与回滚记录本身仍不可覆盖。

直读工程目前支持文件夹格式（`.eprj3` 索引 + `sch/` 原理图目录），已在
嘉立创EDA专业版 4.1.128 保存的工程上核对：直读生成的 BOM 与客户端
导出的 BOM 逐行一致。同料号器件自动聚合数量与位号，`Add into BOM`
为 no 的器件和无位号图元不计入。索引里有同名原理图条目（复制板子时出现）时同一图页只解析一次，不会重复计入器件。找不到原理图文件时会明确报错，
这时请先在客户端确认工程已保存，或导出 BOM 文件再检查。变更预览/
勾选写入针对 BOM 文件：工程先用 `--export-bom` 导出，再对导出文件操作。

## 检查项（v0.1）

1. 位号重复（阻断）、位号格式异常/分隔不规范（警告）、位号序号空缺（提示）
2. 数量一致性：Quantity 与位号个数不一致（阻断）、数量缺失/不是整数（警告）
3. 关键参数缺失：无供应商编号/值/制造商料号（警告）
4. 封装缺失（阻断）、封装名称异常、同料号封装不一致（警告）
5. 库存状态：基于导入库存表，缺货/库存不足（阻断；同一编号拆成多行时
   按位号个数汇总需求再比对）、编号不在表中或库存写不清（警告）
6. SMT 可贴性：基于导入贴片表标记不可贴（阻断）；编号不在表中或贴片
   状态写不清（如"待确认"）按未知警告，不静默放行

## 测试案例

```bash
python3 -m unittest discover -s tests -v
```

| 案例 | 命令 | 预期结果 |
|---|---|---|
| 正常工程 | `python3 bom_check.py examples/normal.csv --stock examples/stock.csv --smt examples/stock.csv` | 阻断/警告/提示均为 0，退出码 0 |
| 缺货与无编号 | `python3 bom_check.py examples/out-of-stock.csv --stock examples/stock.csv` | 阻断 2（缺货、数量不一致），警告 2（LED1 无供应商编号、关键参数缺失），退出码 1 |
| 封装问题 | `python3 bom_check.py examples/footprint-problem.csv` | 阻断 2（封装缺失、位号重复），警告 2，提示含 R2 序号空缺，退出码 1 |
| 真实样本 | `python3 bom_check.py examples/practice-555-bom.csv` | 嘉立创EDA CLI 真实导出的 555 呼吸灯练习 BOM（8 行），无阻断，警告 1（LED1 无供应商编号），退出码 0 |

## 路线图

- [x] v0.1 BOM 解析与 6 类检查、分级报告、导入表比对
- [x] 直读文件夹格式 .eprj3 工程（原理图）生成并导出 BOM 后检查；
  其他工程格式待核对，解析不到时明确报错
- [x] 可自动修复问题先生成变更预览清单，可勾选子集（--select）确认后写出修正副本（原文件不动，
  同一行多条变更可分别勾选）；写入时在副本旁留回滚记录，--rollback 可还原为修改前内容；
  可修类型含数量不一致/缺失、位号分隔规范化
- [x] 目标验收表（[docs/验收表.md](docs/验收表.md)：立项目标逐项对应实现、
  验证命令与实跑结果，含已知边界）
- [x] 演示视频（约 91 秒，已发布：https://v.kuaishou.com/nqG214WI ）

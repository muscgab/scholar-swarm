# 自动评测与对照实验（evals/）

对「著名学者引用影响力调研」多智能体系统做**独立于核心流水线的自动评测与对照实验**，
量化「结论可回查、证据忠实、表述克制」等验收标准，产出可直接贴进课程报告的数字与表格。

## 子模块

| 文件 | 作用 | 依赖 | 环境 |
|---|---|---|---|
| `faithfulness.py` | **档一**：证据回查忠实度（离线自洽性） | 纯标准库 | 任意 |
| `deep_verify.py` | **档二**：深度回查原文（独立下载全文逐字核验短引） | httpx | 联网 |
| `intent_bench.py` | 引用意图分类评测（人工 gold 集 vs 系统标签） | 纯标准库 | 任意 |
| `ablation.py` | 消融实验（红队/核验/选择策略的边际贡献，离线回溯） | 纯标准库 | 任意 |
| `baseline.py` | 单轮 LLM 基线对照（无工具/无全文 vs 多智能体） | httpx + LLM Key | 联网 + `.env` |

## 运行

```bash
# 在项目根目录（scholar-swarm-main）下：

python evals/faithfulness.py                 # 档一：离线自洽性
python evals/deep_verify.py                  # 档二：深度回查原文（需联网）
python evals/intent_bench.py prepare [--n 40]  # 生成待标注模板
python evals/intent_bench.py score evals/reports/intent_gold_<run_id>.json
python evals/ablation.py                     # 消融（离线回溯）
python evals/baseline.py                     # 单轮 LLM 基线（需 .env + 联网）
```

所有结果写入 `evals/reports/`（`.json` 供复算，`.md` 供贴进报告）。

## 口径说明（重要）

- **档一 ≠ 档二**：档一只校验「短引 vs 分析员自己填的段落」（自洽性），档二才校验
  「短引 vs 真实论文全文」（真实性）。报告里两者必须分开表述，避免用自洽冒充真实。
- **消融是离线回溯**：基于一次运行落盘的 `blackboard.json` 原始分析员草稿，不重新烧钱
  跑 LLM；结论保持克制（例如红队本轮 0 拦截就写 0 拦截，不夸大机制作用）。
- **基线对比**：单轮 LLM 无全文/工具，可回查短引率通常为 0——这正是「为何需要多智能体
  全文核查」的对照组证据。

# Scholar Swarm（著名学者引用影响力调研多智能体系统）

面向学术影响力核查的多智能体调研系统：自动定位目标学者与代表作，跨数据源检索施引文献并深入正文核查引用语境，经独立红队审计与权威头衔核验后，产出可逐句回查的中文调研报告、结构化证据表及实时交互式 Console 网图。

---

## 快速上手

### 1. 环境准备（Python >= 3.10）

```bash
pip install -r requirements.txt
```

> 第三方依赖共 6 个：`httpx`、`fastapi`、`uvicorn`、`pydantic`、`pymupdf`、`pypinyin`。跨平台支持 macOS / Linux / Windows。

### 2. 免 Key 直接预览已打包的 3 篇代表作完整运行产物

仓库已附带最新端到端完整运行产物 `runs/chenlu3-1216-115102/`（陈露 3 篇代表作：`ACT-SQL`、`META-GUI`、`GMN`，合并 356 篇施引、深读 130 篇、签发 7 条正向证据与 2 处红队核实的官方开源生态仓）：

```bash
python3 -m swarm.server        # 默认监听 http://127.0.0.1:8765/（Windows 如无 python3 命令可改用 python）
```

浏览器打开 `http://127.0.0.1:8765/` 即可：
- 查看完整多智能体拓扑回放、逐节点对话窗口与模型原始思考/工具调用记录（`transcripts/`）；
- 查看右侧实时报告栏，或直接打开 `runs/chenlu3-1216-115102/report.html`（亦支持离线双击查看）。

### 3. 配置 API Key 发起新的调研

复制配置模板并填写密钥（`.env` 已在 `.gitignore` 中排除，**切勿提交到 Git**）：

```bash
cp .env.example .env           # Windows PowerShell: Copy-Item .env.example .env
```

在 `.env` 中填入对应字段（读取优先级：**系统环境变量 > `.env` > macOS 钥匙串回退**；在非 macOS 系统上或未存钥匙串时只读环境变量与 `.env`，修改 `.env` 后新请求自动热加载）：

| 变量名 | 必填 | 说明 |
|---|---|---|
| `LLM_API_KEY` | 必填 | 大语言模型 API Key（兼容别名 `OPENCODE_API_KEY` / `DEEPSEEK_API_KEY` / `OPENAI_API_KEY`） |
| `LLM_BASE_URL` | 选填 | OpenAI 兼容接口地址，默认 OpenCode Go；也支持 DeepSeek 官方（`https://api.deepseek.com/v1`）、阿里云百炼、致远一号等 |
| `LLM_MODEL` | 选填 | 模型名称，默认 `deepseek-v4.1-flash`；切换服务商时改为对应模型名（如 `deepseek-chat`） |
| `LLM_THINKING_PARAM` | 选填 | 非思考阶段是否发送 `thinking={"type":"disabled"}`：`auto`（默认）/ `on` / `off`（第三方端点拒收时会自动降级） |
| `OPENALEX_API_KEY` | 选填 | 放宽 OpenAlex 元数据检索速率 |
| `SEMANTIC_SCHOLAR_API_KEY` | 选填 | 放宽 Semantic Scholar 施引与原句接口限流（兼容别名 `S2_API_KEY`） |
| `TINYFISH_API_KEY` | 选填 | 启用 `Verifier` / `EcoAnalyst` 联网网页搜索；未配置时仍使用本地 12 份官方头衔名单 + GitHub/HF 检索 |
| `GITHUB_TOKEN` | 选填 | 提高 GitHub 开源生态仓库检索配额 |

---

## 运行方式

### 模式 A：Console 标准对话模式（推荐）
```bash
python3 -m swarm.server        # 监听 127.0.0.1:8765
```
打开 `http://127.0.0.1:8765/`，在右侧「对话」框输入指令，例如：`帮我查一下上海交通大学的俞凯老师`。
- Commander 自动完成学者定位、代表作选择（默认最多 3 篇，上限 5 篇；候选取被引前 `select_pool` 篇，默认 80）与分析员派发。
- 仅在同名者跨多方向且指令未限定方向/ORCID 时弹窗向用户确认；超时 `ask_timeout`（默认 600 s）按默认继续并写入人工干预记录。
- 每个调研任务拥有独立的 Commander 对话窗口，记录在 `runs/<run_id>/chat.jsonl`。
- 运行中发送「停止 / 取消」可立即安全终止并保存已签发证据。

### 模式 B：配置文件复现模式（指定代表作）
```bash
python3 -m swarm.run configs/chenlu_three.json
# 其他预设：configs/two_papers_demo.json、configs/lgesql_demo.json、configs/smoke.json
```

### 模式 C：命令行一句话模式
```bash
python3 -m swarm.run "帮我查一下上海交通大学的俞凯老师"
```
命令行启动的新运行会被正在运行的 Console 每 3 秒自动发现并切换跟随。

### 其他工具命令
- 从已有运行目录重新渲染报告（只写 `report_v2.html`，不覆盖原始 `report.html`）：
  ```bash
  python3 -m swarm.report runs/<run_id>
  ```
- 输出产物位于 `runs/<run_id>/`：`report.html`（中文报告）、`evidence.csv` / `evidence.json`（结构化证据表）、`triage.jsonl`（分诊记录）、`events.jsonl`（事件过程记录）、`coverage.json`、`blackboard.json`、`transcripts/<节点>.jsonl`（逐节点完整对话与推理）。

---

## 网络与下载路由

- **默认全部走本机**：不需要任何远程服务器或 SSH 配置。运行新调研时请确保本机网络可访问 LLM 接口、OpenAlex、Semantic Scholar、GCS 公开桶（`storage.googleapis.com`）、`export.arxiv.org` 与 GitHub。
- **全文获取顺序**：
  1. 有 arXiv 编号的论文优先从官方 GCS 公开桶 `gs://arxiv-dataset` 下载 PDF（4 路并发）；
  2. 桶中缺失的论文及深读阶段的 HTML 从 `export.arxiv.org` 获取（全局单连接，严格 ≥3.2 s 间隔）；
  3. 非 arXiv 论文走开放获取 PDF 链接（按主机单连接、≥1 s 间隔，拒绝任何跨站跳转至 arXiv）。
  4. PDF 仅在内存解析，仅缓存压缩文本到 `cache/docs/`，本地缓存位于 `cache/http/` 与 `cache/docs/`。
- **可选远程分流**：如需将全文下载分流至具备 SSH 免密登录的辅助主机，可在 Console 右上角「网络」面板配置（写入本地 `configs/network.json`，不提交到 Git）；API Key 始终只留在本机。

---

## 调研流程

1. **施引合并**：Semantic Scholar + OpenAlex（仅元数据）按规范化标题去重合并；排除学者自引，与代表作作者重合的施引论文标注「非独立认可」。
2. **全文获取与精准引用定位**：合并后先补 arXiv 编号，没有任何全文来源（无 arXiv 编号、无开放 PDF）的直接排除，不查作者、不分诊、不深读；下载失败的在分诊前排除。取得全文后进行引用定位：PDF 参考文献不再按 600 字截断（按条 1,500 字 / 按块 8,000 字，PDF 解析缓存独立版本 `PDF_PARSER_V=2`），参考文献条目须同时对上标题及作者姓氏或年份（排除同组他文误配），支持多年份并列及 `X and Y` / `X & Y` 作者年份写法，并自动排除混入正文的参考文献条目（含跨块续行）；定位后仍找不到任何引用处且无 S2 引用原句的论文同样归入「不在分析范围」（不分诊、不深读，只计数）；有 S2 原句者保留分诊。
3. **分诊（`Triage`）**：对进入分析范围的施引论文不抽样（`triage_cap: null`，默认并发 `concurrency: 20`），每篇执行一次非思考快速筛选（`thinking=False`），输入 S2 原句与全文定位段落（注明匹配方式，如「按作者与年份匹配」）。
4. **深读派发（初判正向必读 + 大牛保底 + 随机抽查）**：分诊初判为采用、扩展、正面评价、复用数据或对比基准的论文**一律深读且不占名额**；Commander 在 `quota_bounds`（默认 12–40）内定其余按优先级深读的名额；额外叠加「大牛保底」（头衔名单同名或 h 指数 ≥ 50 / 被引 ≥ 1 万，且分诊优先级 ≥ `insurance_min_priority` 默认 35，上限 `insurance_cap` 默认 12 篇）与 10% 随机抽查。
5. **深读分析员（`Analyst`）与对比基准口径**：每篇深读论文独立智能体，支持前后扩段、读章节、全文搜索、请求人物核验，最终提交结论与原文逐字短引。在实验中将目标论文作为对比基线计入 credit（标签 `baseline`），报告中单独归类为「作为对比基准」，不混作正面评价；若引用主旨为明确指出目标论文的缺陷或局限则判为 `negative` 过滤。
6. **论文红队审计（`Red Team`）**：代码调度模块对每条可签发草稿（含正向引用与对比基准）派发独立审计员（隔离推理、自带原文阅读工具）。先经代码逐字核对短引与位置；审计员仅允许维持、降级或驳回（降级/驳回须给原文依据并过代码核对），最多往返 2 轮，分歧交 Commander 裁决。
7. **身份核验（`Verifier`）**：内置 12 份公开/官方头衔名单（`data/lists/`，共 3,199 条：ACL / AAAI / ACM / ISCA Fellow、图灵奖、CCF 会士、中科院与工程院信息学部院士、美国 NAE / NAS 院士 CS、IJCAI 卓越研究奖、SIGIR Academy，支持中文姓名拼音双键防误撞）；名单外高被引学者可触发多轮受控网页核验（每人最多 `verifier_search_cap_per_person=3` 次搜索 + 受控 `web_fetch` 禁私网与 arXiv，头衔须在页内逐字核对并附来源链接）。
8. **生态核查与生态红队（`EcoScout` / `EcoAnalyst` / `Eco Red Team`）**：检索 GitHub / Hugging Face，高星仓库（≥10 星，最多前 4 个）各派独立 `EcoAnalyst` 读 README 核真伪（全撞车时自动补派综合检索），所有有效生态结论均由上方 `Eco Red Team` 派发独立生态审计员复核拦截同名撞车与拔高。
9. **动态追加与停止**：Commander 根据各代表作覆盖统计与高优先级剩余未读数决定停止或追加深读（上限 `extra_round_fuse=3` 轮）。
10. **报告撰写与文风检查**：正文框架与统计表由 `swarm/report.py` 直接按结构化数据生成；模型仅撰写每条证据的简述句（`swarm/writer.py`），须通过数字一致性核对与十余条去 AI 套话规则检查，未通过则重写一次，仍未通过自动回退代码模板。

---

## 超时与失控保险（`configs/defaults.json`）

| 范围 | 配置项与默认值 | 触发后行为 |
|---|---|---|
| 单次模型调用 | `llm_timeout_s` 300 | 退避重试，最终失败走调用点兜底 |
| 网页搜索 | `web_search_timeout_s` 30；全局上限 `web_search_cap` 500 | 失败单独记为「未能核验」，不混入无结果 |
| 网页读取 | `web_fetch_timeout_s` 15，`web_fetch_max_bytes` 512 KB | 单页失败，继续其余链接 |
| 身份核验 | `verifier_fuse_steps` 20，`verifier_wallclock_s` 180 | 记为未能核验，不采信头衔 |
| 分析员 | `analyst_fuse_steps` 40，`analyst_wallclock_s` 900 | 记为无法判断并注明 |
| 审计员 | `auditor_fuse_steps` 40，`auditor_wallclock_s` 600 | 记为证据不足，交 Commander |
| 生态分析 | `eco_fuse_steps` 20，`eco_wallclock_s` 240 | 该仓库记为无法确认 |
| 重复调用检测 | `tool_repeat_hint` 3 次提示，`tool_repeat_fuse` 5 次强制提交 | 强制收敛防死循环 |
| 单篇代表作 / 整次运行 | `paper_wallclock_s` 5400，`run_wallclock_s` 14400，宽限 `fuse_grace_s` 60 | 停止新派发，在途收尾后照常出报告 |

---

## 目录结构

```text
.
├── swarm/
│   ├── env.py          # .env / 环境变量加载与 OpenAI 兼容 URL 规范化
│   ├── llm.py          # OpenAI 兼容 LLM 客户端、并发闸门与预算账本
│   ├── server.py       # FastAPI 本地服务（Console、任务隔离对话、动态 /runs/index.json、网络配置）
│   ├── commander.py    # 指令解析、学者消歧、代表作选择与人机交互通道
│   ├── run.py          # 主运行编排、派发规则、追加深读与收尾
│   ├── agents.py       # Triage、Analyst、Verifier、Auditor、EcoAnalyst、EcoAuditor、Commander 决策点
│   ├── writer.py       # 报告单句撰写与去 AI 味规则检查
│   ├── report.py       # 结构化中文 HTML 报告渲染
│   ├── prestige.py     # 12 份官方头衔名单清洗、拼音双键与比对
│   ├── locate.py       # arXiv HTML / PDF 解析与引用上下文定位
│   ├── gateway.py      # 独立数据网关与默认本机/可选远程路由
│   ├── fulltext.py     # 全文缓存与可选 SSH 远程下载通道
│   ├── sources.py      # OpenAlex、S2、GitHub、HF、TinySearch 与安全受控网页读取
│   ├── net.py          # 按主机限速、流式低速熔断、退避重试与防跳转拦截
│   └── board.py        # 共享黑板与事件流 / 逐节点 transcripts 写入
├── console/
│   ├── index.html      # 单文件 D3 可视化 Console（○ 智能体 / □ 模块 / ◇ Triage 筛选、四向方位布局与实时报告栏）
│   └── citer-graph.html # 浅色极简引用影响力关系图谱（支持独立打开与 Console 内嵌）
├── configs/            # defaults.json 与示例任务配置（chenlu_three.json 等）
├── data/lists/         # 12 份公开/官方学术头衔名单（共 3,199 条）
├── runs/
│   └── chenlu3-1216-115102/   # 已打包的 3 篇代表作完整验收运行产物
├── .env.example        # API Key 配置模板
├── requirements.txt    # Python 第三方依赖
└── .gitignore
```

---

## 说明

本项目源自上海交通大学自然语言处理课程项目；仓库中附带的运行产物仅用于系统流程演示，不构成对任何学者或论文的权威学术评价。

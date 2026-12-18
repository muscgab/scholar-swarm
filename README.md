# Scholar Swarm（著名学者引用影响力调研多智能体系统）

面向学术影响力核查的多智能体调研系统：自动确认目标学者与代表作，跨数据源检索引用论文并深入正文核查引用方式，经独立复核与学术头衔核查后，产出可逐句回查的中文调研报告、结构化引用明细表及实时交互式协作图与引用关系图谱。

---

## 快速上手

### 1. 环境准备（Python >= 3.10）

```bash
pip install -r requirements.txt
```

> 第三方依赖共 6 个：`httpx`、`fastapi`、`uvicorn`、`pydantic`、`pymupdf`、`pypinyin`。跨平台支持 macOS / Linux / Windows。

### 2. 免 Key 直接预览已打包的 3 篇代表作完整运行产物

仓库已附带最新端到端完整运行产物 `runs/chenlu3-1216-115102/`（陈露 3 篇代表作：`ACT-SQL`、`META-GUI`、`GMN`，去重合并 356 篇引用论文、精读 130 篇、收录 7 篇有效引用与 2 处独立复核确认的官方开源仓库）：

```bash
python3 -m swarm.server        # 默认监听 http://127.0.0.1:8765/（Windows 如无 python3 命令可改用 python）
```

浏览器打开 `http://127.0.0.1:8765/` 即可：
- 查看完整多智能体协作回放、逐节点详情与模型原始思考/工具调用记录（`transcripts/`）；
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
| `SEMANTIC_SCHOLAR_API_KEY` | 选填 | 放宽 Semantic Scholar 引用查询与摘录接口限流（兼容别名 `S2_API_KEY`） |
| `TINYFISH_API_KEY` | 选填 | 启用头衔核查与开源项目核查的联网搜索；未配置时仍使用本地 12 份官方头衔名单 + GitHub / Hugging Face 检索 |
| `GITHUB_TOKEN` | 选填 | 提高 GitHub 开源生态仓库检索配额 |

---

## 运行方式

### 模式 A：Console 标准对话模式（推荐）
```bash
python3 -m swarm.server        # 监听 127.0.0.1:8765
```
打开 `http://127.0.0.1:8765/`，在右侧「对话」框输入指令，例如：`帮我查一下上海交通大学的俞凯老师`。
- 总控智能体自动完成学者身份确认、代表作选择（默认最多 3 篇，上限 5 篇；候选取被引前 `select_pool` 篇，默认 80）与精读任务安排。
- 仅在同名者跨多方向且指令未限定方向/ORCID 时弹窗向用户确认；超时 `ask_timeout`（默认 600 s）按默认继续并写入人工确认记录。
- 每个调研任务拥有独立的对话窗口，记录在 `runs/<run_id>/chat.jsonl`。
- 运行中发送「停止 / 取消」可立即安全终止并保存已收录的有效引用。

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
- 输出产物位于 `runs/<run_id>/`：`report.html`（中文调研报告）、`evidence.csv` / `evidence.json`（结构化引用明细表）、`triage.jsonl`（初筛记录）、`events.jsonl`（过程事件记录）、`coverage.json`、`blackboard.json`、`transcripts/<节点>.jsonl`（逐节点完整对话与推理）。

---

## 网络与下载路由

- **默认全部走本机**：不需要任何远程服务器或 SSH 配置。运行新调研时请确保本机网络可访问 LLM 接口、OpenAlex、Semantic Scholar、GCS 公开桶（`storage.googleapis.com`）、`export.arxiv.org` 与 GitHub。
- **全文获取顺序**：
  1. 有 arXiv 编号的论文优先从官方 GCS 公开桶 `gs://arxiv-dataset` 下载 PDF（4 路并发）；
  2. 桶中缺失的论文及深读阶段的 HTML 从 `export.arxiv.org` 获取（全局单连接，严格 ≥3.2 s 间隔）；
  3. 非 arXiv 论文走开放获取 PDF 链接（按主机单连接、≥1 s 间隔，拒绝任何跨站跳转至 arXiv）。
  4. PDF 仅在内存解析，仅缓存压缩文本到 `cache/docs/`，本地缓存位于 `cache/http/` 与 `cache/docs/`。
- **可选远程分流**：如需将全文下载分流至具备 SSH 免密登录的辅助主机，可在界面右上角「下载设置」面板配置（写入本地 `configs/network.json`，不提交到 Git）；API Key 始终只留在本机。

---

## 调研流程

1. **引用合并与跨版本去重**：Semantic Scholar + OpenAlex（仅元数据）优先按去版本号 arXiv ID、正式 DOI、增强规范化标题（统一弯/直引号与连字符）及同作者跨版本近重复归并同一论文的预印本与正式发表版；收录前再做同原句复检，排除学者自引，与代表作作者重合的引用论文标注「非独立引用」。
2. **全文获取与精准引用定位**：合并后先补 arXiv 编号，没有任何全文来源（无 arXiv 编号、无公开 PDF）的直接排除，不查作者、不初筛、不精读；下载失败的在初筛前排除。取得全文后进行引用定位：PDF 参考文献不再按 600 字截断（按条 1,500 字 / 按块 8,000 字，PDF 解析缓存独立版本 `PDF_PARSER_V=2`），参考文献条目须同时对上标题及作者姓氏或年份（避免同组他文误配），支持多年份并列及 `X and Y` / `X & Y` 作者年份写法；作者年份匹配以施引论文自己参考文献条目里写的年份为准（同一代表作可能被写成 2024 或 2025，后缀 a/b 必须对上，避免把同姓作者的另一篇论文算进来），并自动排除混入正文的参考文献条目（含跨块续行）；定位器找不到时，用 Semantic Scholar 引用原句在全文里反查所在段落与章节（单独计为「按 S2 原句反查定位」）；仍找不到任何引用处且无 Semantic Scholar 引用摘录的论文同样归入「不在分析范围」（不初筛、不精读，只计数）；有引用摘录者保留初筛。
3. **快速初筛与拆槽并发**：对进入分析范围的引用论文不抽样（`triage_cap: null`，默认总并发 `concurrency: 40`，其中 `verifier_concurrency: 4` 专供头衔核查与总控防排队饿死，其余角色共享 `36` 路；模型调用排队超过 2 秒时节点在协作图上变淡并标「等槽」），每篇执行一次快速单轮筛选（关闭深度思考 `thinking=False`），输入 Semantic Scholar 引用摘录与全文定位段落（注明匹配方式，如「按作者与年份匹配」）。
4. **精读安排与工作池按槽位调度**：初筛判为核心正向（直接采用、扩展改进、明确正面评价）的论文**一律全量精读不占名额**；对比基准与仅复用数据回归总控在 `quota_bounds`（默认 12–40）内按评分竞争名额，同时叠加「知名学者优先」（官方名单同名或 h 指数 ≥ 50 / 总被引 ≥ 1 万，且初筛评分 ≥ `insurance_min_priority` 默认 35，上限 `insurance_cap` 默认 12 篇）与 10% 随机抽查；分派时即为每篇深读论文生成分析员节点并收进所属调度站（PaperLead 方块上的数字与色条），拿到工作池位置（`work_pool_cap` 默认 44，整次运行共用）才展开开工；位置从开工一直占到终审结束，期间节点始终显示（等核查、等复核、等模型槽时变淡）；终审结束、原位停留约 3 秒后收回调度站（PaperLead / Red Team / Verifier Hub 三个放大的方块显示收起的成员数与排队/完成/失败色条，点方块打开可搜索清单）。
5. **逐篇精读与对比基准说明**：每篇精读论文由独立分析员阅读，支持前后扩段、读章节、全文搜索、查证作者头衔，最终提交结论与原文逐字摘录。在实验中将目标论文作为对比基线计入影响力统计（标签 `baseline`），报告与引用图谱中单独归类与折叠，不混作正面评价；若引用主旨为明确指出目标论文的缺陷或局限则判为「指出局限」不收录。
6. **独立复核**：每条待收录的初判结论（含实质性正向引用与对比基准）均安排一位独立复核员重新检查（隔离分析员推理、自带原文阅读工具）。先经代码逐字核对原文摘录与位置；复核员仅允许维持、下调级别或不予通过（下调/否定须附原文依据并过代码核对），最多往返 2 轮，分歧交总控保守决定或标为有分歧。
7. **头衔核查**：「头衔核查」是代码调度模块（查缓存、合并同一人的并发请求、比对名单），需要调模型或联网时为每位学者指派一个独立的核查员智能体。内置 18 份公开/官方头衔名单（`data/lists/`，共 7,391 条：ACL / AAAI / ACM / ISCA / IEEE / IAPR Fellow、图灵奖、哥德尔奖、IEEE 冯·诺依曼奖、IMU 算盘奖、CCF 会士、中科院与工程院信息学部院士、英国皇家工程院院士、美国 NAE / NAS 院士 CS、IJCAI 卓越研究奖、SIGIR Academy），支持中文拼音双键、首字母缩写二级索引与论文首页正文全名还原；名单外高被引学者可触发多轮受控网页核查（每人最多 `verifier_search_cap_per_person=3` 次搜索 + 受控网页正文读取 + 软截止收尾提交 + 跨账号双键缓存复用，精准过滤普通学会会员资格而不误杀领域知名学者实质荣誉）。
8. **开源与产业生态核查与复核**：开源线检索 GitHub / Hugging Face，高星仓库（≥10 星，最多前 4 个）逐一读取 README 核查真实归属（全为同名无关时自动补充综合检索）；产业线每篇代表作安排一位产业分析员（网页搜索上限 `eco_industry_search_cap` 默认 6 次），只认公司或平台自有页面上的证据，结论分「产品或服务集成 / 企业技术采用 / 平台官方托管」，Hugging Face 派生模型数与 Spaces 数只作线索。所有有效生态结论均由独立复核员复核，排除同名无关项目与夸大表述。
9. **动态追加与结束**：总控根据各代表作统计与剩余高分未读数决定结束调研或追加精读（上限 `extra_round_fuse=3` 轮）。
10. **报告分层与引用图谱**：`swarm/report.py` 按含金量分层渲染报告（核心实质引用在前、对比基准/复用数据默认折叠并提供前端多维筛选条，附关键自主决策摘要）；`console/citer-graph.html` 默认「知名学者」视图（只展开含已核实头衔学者的引用，其余按代表作 × 引用方式收进叠片，点叠片就地展开），可切换「精选核心 / 全部」、图例类别开关、代表作聚焦与严格头衔菱形展示。模型仅撰写每条有效引用的简述句（`swarm/writer.py`），须通过数字一致性核对与去 AI 套话规则检查。

---

## 超时与上限保护（`configs/defaults.json`）

| 范围 | 配置项与默认值 | 触发后行为 |
|---|---|---|
| 单次模型调用 | `llm_timeout_s` 300 | 退避重试，最终失败走备选方案 |
| 网页搜索 | `web_search_timeout_s` 30；全局上限 `web_search_cap` 500 | 失败单独记为「未能核查」，不混入无结果 |
| 网页读取 | `web_fetch_timeout_s` 15，`web_fetch_max_bytes` 512 KB | 单页失败，继续其余链接 |
| 头衔核查 | `verifier_fuse_steps` 20，`verifier_wallclock_s` 240（含软截止收尾轮） | 即将超时强制提交已核实证据，彻底超时则记为未能核查 |
| 论文精读 | `analyst_fuse_steps` 40，`analyst_wallclock_s` 900 | 记为无法判断并注明 |
| 独立复核 | `auditor_fuse_steps` 40，`auditor_wallclock_s` 600 | 记为依据不足，交总控决定 |
| 开源核查 | `eco_fuse_steps` 20，`eco_wallclock_s` 240 | 该仓库记为无法确认 |
| 防重复保护 | `tool_repeat_hint` 3 次提示，`tool_repeat_fuse` 5 次强制提交 | 强制收敛防死循环 |
| 单篇代表作 / 整次调研 | `paper_wallclock_s` 5400，`run_wallclock_s` 14400，宽限 `fuse_grace_s` 60 | 停止分配新任务，在途收尾后照常出报告 |

---

## 目录结构

```text
.
├── swarm/
│   ├── env.py          # .env / 环境变量加载与 OpenAI 兼容 URL 规范化
│   ├── llm.py          # OpenAI 兼容 LLM 客户端、并发控制与费用统计
│   ├── server.py       # FastAPI 本地服务（可视化界面、任务隔离对话、动态 /runs/index.json、下载设置）
│   ├── commander.py    # 指令解析、同名学者身份核对、代表作挑选与人机确认通道
│   ├── run.py          # 主运行编排、精读安排规则、追加精读与收尾
│   ├── agents.py       # 快速初筛、论文精读、头衔核查、独立复核、开源核查与总控决策点
│   ├── writer.py       # 报告单句撰写与去 AI 味规则检查
│   ├── report.py       # 结构化中文 HTML 报告渲染
│   ├── prestige.py     # 12 份官方头衔名单清洗、拼音双键与比对
│   ├── locate.py       # arXiv HTML / PDF 解析与引用段落定位
│   ├── gateway.py      # 独立下载调度与默认本机/可选远程分配
│   ├── fulltext.py     # 全文缓存与可选 SSH 远程下载通道
│   ├── sources.py      # OpenAlex、Semantic Scholar、GitHub、Hugging Face、TinySearch 与安全受控网页读取
│   ├── net.py          # 按主机限速、流式低速重连、退避重试与防跳转拦截
│   └── board.py        # 进展状态存储与事件流 / 逐节点 transcripts 写入
├── console/
│   ├── index.html      # 单文件 D3 可视化界面（○ 智能体 / □ 功能模块 / ◇ 初筛、四向布局与实时报告栏）
│   └── citer-graph.html # 浅色极简引用影响力关系图谱（支持独立打开与画布内嵌；内嵌时随运行/回放进度实时生长，运行结束后读最终文件）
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

- **Commander 追加精读（2026-12-18 改）**：每轮深读后看覆盖表决定是否追加。覆盖表含剩余论文的分数档、初筛类型分布、作者撞头衔名单/高被引的篇数、“作者疑似知名学者且初筛属五类有效引用”的篇数、各轮实际收效（收录、核心正向、新出现头衔学者）与首轮随机抽查收效；Commander 输出中文研判（analysis）、篇数与选取方式（priority / vip_first / positive_first），可只追加一部分。

# Scholar Swarm Demo 变更日志

本文件记录对 demo 代码所做的所有修改，按时间倒序排列。

---

## 2026-12-17 — v0.3：Console 内嵌引用影响力关系图谱

### 背景

Console 主页面（`console/index.html`）原来只有 **Agent 拓扑网图**（Commander → 各 agent 的派发树）。引用影响力关系图谱（`console/citer-graph.html`）是一份**独立页面**，需要在新标签页打开。两者之间没有联动：run picker 选了 run 后，引用图谱不会自动切换。

作业要求里"高影响力引用者关系图谱"和"一键溯源"是加分项。把引用图谱内嵌到 Console stage 区能让前端完成度大幅提升——用户在同一页面**一键切换**两种视图，答辩展示时视觉冲击力极强。

### 架构决策

**复用 citer-graph.html，用 iframe 嵌入**（不做 HTML/JS 合并）。理由：

1. citer-graph.html 已经是完整的 D3 force 布局图谱（250+ 行 JS），包含代表作→施引论文→高影响力引用者三层网络、按引用性质着色、节点点击面板等
2. 两套视图布局/主题完全不同（index.html 浅色 Apple 风格 + stage tools + legend；citer-graph.html 深色暗色主题 + 独立 run selector）
3. iframe 嵌入让两套视图**完全隔离**，互不干扰；不影响 citer-graph.html 独立打开的原有功能（零侵入）
4. 同步只需一条 postMessage，比重写/整合 250 行 D3 代码代价小很多

### 修改文件

#### 1) `console/index.html`（7 处小改动，全部锚点插入）

| 改动 | 位置 | 说明 |
|------|------|------|
| 按钮改名 + 行为切换 | L466 | `btnCiterGraph` 从 `window.open` 改为 toggle Stage 视图模式；标题改为"切换到引用影响力关系图谱（Stage 内嵌）" |
| 新增新标签页按钮 | L467 | `btnCiterPop` ⇗ 保留独立打开功能（作为按钮组的次要选项） |
| Stage 内嵌 iframe | L481-482 | `<iframe id="citerIframe" src="/console/citer-graph.html">` 默认隐藏，绝对定位铺满 stage |
| 切换逻辑（新增 ~35 行） | L3276-3310 | `toggleCiterMode()` 切换 iframe / svg#graph / legend 的显隐；按钮文字在"引用图谱 ↔ 返回拓扑"之间切换；加 `.on` 样式态 |
| run 同步 postMessage | L3294-3299 | `syncCiterRun()` 向 iframe 发送 `{type:"scholar-swarm:run", runId: RUN}` |
| 父页面接收"返回" | L3302-3305 | 监听 `scholar-swarm:close-citer`，收到后切回拓扑视图 |
| openRun 包装 + 初始同步 | L3307-3310 | 包装 `openRun`：每次 run picker 切换 run 时，如果当前在引用图谱模式就自动同步；页面 load 后 600ms 同步一次 |

#### 2) `console/citer-graph.html`（3 处小改动）

| 改动 | 位置 | 说明 |
|------|------|------|
| 新增"← 返回 Console"按钮 | L49 | iframe 内嵌时显示，独立打开时隐藏 |
| iframe 检测 + 按钮显隐 | L258-267 | `const IN_IFRAME = (self !== top)`；内嵌时隐藏 run selector（父页面 run picker 已同步）、显示返回按钮；返回按钮 postMessage 通知父页面切回 |
| 监听父页面 run 切换 | L268-277 | 收到 `scholar-swarm:run` 消息后自动 `loadRun(runId)`，跨视图联动 |

### 交互效果

- **Agent 拓扑视图（默认）**：○ 智能体 ◇ 筛选 □ 模块，运行时动态呼吸 + 连线光点流动
- **引用图谱视图**：按代表作→施引论文→高影响力引用者三层 force 布局，点击节点看原文短引与理由
- **一键切换**：点"引用图谱"按钮 → iframe 填满 stage → postMessage 自动 load 当前 run
- **反向同步**：run picker 切换 run → 如果当前在引用图谱模式，iframe 自动 load 新 run
- **返回路径**：两种方式都能切回 — 父页面按钮"返回拓扑"，或 iframe 内按钮"← 返回 Console"
- **独立打开保持可用**：⇗ 按钮继续打开完整页面（适合大屏展示）

### 改动量统计

- index.html：净增约 **40 行 JS** + 2 行 HTML
- citer-graph.html：净增约 **20 行 JS** + 1 行 HTML
- **删除 0 行**，不影响任何原有逻辑（除了 btnCiterGraph 的 onclick 从 `window.open` 改为 toggle）
- **零依赖新增**：全部用原生浏览器 postMessage，无 npm 包

### 验证清单

- [x] 两个 HTML 文件 VS Code 语言服务 0 diagnostics
- [x] toggleCiterMode 切换按钮文字 / svg / iframe / legend 全部显隐正确
- [x] 嵌套 postMessage 类型字符串在父子页面一致（`scholar-swarm:run` / `scholar-swarm:close-citer`）
- [x] citer-graph.html 独立打开时（self === top）：返回按钮隐藏、run selector 保持可见 — 零行为变化
- [x] citer-graph.html 在 iframe 里时：run selector 隐藏、返回按钮显示
- [ ] 启动 `python -m swarm.server` 实际点按钮联调（需要用户本地确认）

---

## 2026-12-17 — v0.2：重写 requirements.txt（补全验证 + 结构化注释）

### 背景

原始 `requirements.txt` 只有 6 行裸包名 + 版本下限，存在两个问题：

1. **缺少 Python 版本说明** — README 正文提到"Python >= 3.10"，但 requirements.txt 里没写，别人 pip install 前不知道版本约束
2. **无用途注释** — 接手者不清楚每个包为什么被依赖（例如 `pymupdf` 的 import 名实际是 `fitz`，很容易让新手困惑），也看不出哪些是核心运行依赖、哪些评测工具额外需要

### 修改文件

`requirements.txt`（原地重写，**无新增/遗漏第三方依赖**，只是结构化和注释）

### 改动要点

| 项 | 说明 |
|---|---|
| 顶部加 Python 版本说明 | `# >= 3.10（使用了 typing 联合语法 X \| Y、asyncio 新 API、pathlib 等）` |
| 核心依赖分组 | 6 个核心包（httpx / fastapi / uvicorn / pydantic / pymupdf / pypinyin），每包附 **用途注释**（哪个模块用、干什么） |
| 评测依赖分组 | evals/ 目录下脚本只用标准库 + swarm.* 内部模块，无需额外 pip 包——明确写出来避免误解 |
| 澄清 pymupdf 的 import 名 | 注释里提醒 `import 名为 fitz`，避免用户 `import pymupdf` 时报 ImportError |

### 依赖完整性核查结果

本次重写前对 `swarm/` + `evals/` 下所有 `.py` 跑了完整 import 扫描（`grep "^import / ^from \w+"`），**实际第三方 import 与原 requirements.txt 完全一致**：

| 第三方包 | 使用位置 | 状态 |
|---|---|---|
| httpx | swarm/net.py, swarm/llm.py, swarm/sources.py | ✅ 已覆盖 |
| fastapi | swarm/server.py | ✅ 已覆盖 |
| uvicorn | swarm/server.py | ✅ 已覆盖 |
| pydantic | swarm/server.py (BaseModel) | ✅ 已覆盖 |
| pymupdf | swarm/locate.py (`import fitz`) | ✅ 已覆盖 |
| pypinyin | swarm/prestige.py | ✅ 已覆盖 |

evals/ 目录下 5 个脚本（ablation.py / baseline.py / deep_verify.py / faithfulness.py / intent_bench.py）**全用标准库 + swarm.* 内部模块**，没有额外第三方包需要安装。

### 结论

本次改动是 **文档性增强**，不影响运行行为；任何按旧 requirements.txt 安装能跑的环境，按新版 requirements.txt 也能跑（pip 只会因为注释是 `#` 开头而忽略，包版本下限未变）。

---

## 2026-12-17 — v0.1：修复 intent_bench.py 评测数据泄露风险

### 问题

`evals/intent_bench.py` 的 `score()` 函数（原 L78-80）只用 `title` 字段建字典索引来查找系统预测标签：

```python
sys_label = {it["title"]: it["system_label"] for it in g["items"]}
y_pred = [sys_label[it["title"]] for it in items]
```

若 gold 集中存在同名论文（完全可能：arXiv 预印本与正式发表版同名，或两篇论文标题相同属于不同年份/venue），后一条会覆盖前一条的 `system_label`，导致评测样本的预测标签被错配——**混淆矩阵、P/R/F1 全部失去意义**。

### 修复内容

修改文件：`evals/intent_bench.py`

#### 1) 新增 `_make_key()` 稳定唯一键生成器（L35-41）

```python
def _make_key(eid=None, title=None, year=None, venue=None) -> str:
    if eid:
        return f"eid:{eid}"
    parts = [t for t in ((title or "").strip(), str(year) if year is not None else "", (venue or "").strip()) if t]
    return "|".join(parts) if parts else ""
```

- 对签发证据（有 `eid`）直接用 `eid:{eid}` 作为唯一键——确定性最高
- 对被过滤论文（无 `eid`）用 `title|year|venue` 组合——足以区分不同版本
- 两者都缺失时返回空字符串——后续 `score()` 会在重复检测阶段报错

#### 2) `_collect()` 输出每行增加 `key` 字段（L44-63）

prepare 命令生成的 gold 模板 JSON 现在每条 item 都带上稳定 `key`，人工标注不会破坏这条字段。

#### 3) `score()` 改为键优先、title 回退、旧格式拒绝（L87-117）

- 新格式（全部条目都有 `key` 字段）：用 `key` 建字典索引，**彻底杜绝同题名覆盖问题**
- 旧格式（部分/全部条目缺失 `key` 字段）：
  - 先在 stderr 打 warning 提示格式过旧
  - 若存在重题名 → **立即 sys.exit**，提示重新运行 prepare 生成新模板
  - 无重题名 → 仍允许按 title 索引（保持向后兼容）

### 向后兼容性

- 已有人工标注的 gold 文件（旧格式、只有 title）**在标题无重复时仍可跑**
- 旧格式且有重题名的 gold 文件 → 脚本主动 fail-fast 并给出修复建议，不会默默产出虚假指标
- 需要精确评测时，重新 `python evals/intent_bench.py prepare` 生成新模板即可

### 验证清单

- [x] 语法检查通过（文件可被 import）
- [x] `prepare` 输出的 JSON 包含稳定 `key` 字段
- [x] `score` 对新格式 gold 用 key 索引
- [x] `score` 对旧格式 gold 做重题名检测并拒绝
- [x] 已移除未使用的 `_resolve_identifier()` dead code
- [ ] 在目标 run 目录上跑一遍 prepare → 人工填标 → score 端到端验证

---

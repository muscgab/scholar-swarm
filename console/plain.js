// 角色配置、状态文案、术语通俗化清洗规则与纯展示辅助函数（由 console/index.html 拆出）
const ROLE = {
  user:{name:"你", r:10, kind:"human", desc:"给总控下指令、确认同名学者并回答关键问题"},
  commander:{name:"Commander", r:16, kind:"agent", desc:"总控：理解指令、确认学者身份、选代表作、定精读数量、处理复核分歧与决定何时结束"},
  blackboard:{name:"Blackboard", r:0, kind:"service", desc:"汇总整次调研的精读数、有效引用、学者头衔核查与关键决策"},
  gateway:{name:"Gateway", r:9, kind:"service", desc:"独立管理所有联网下载，按设置分配给本机或远程机器，自动限速、重试与缓存"},
  machine:{name:"Machine", r:8, kind:"service", desc:"实际执行论文下载的机器"},
  disambiguator:{name:"Disambiguator", r:10, kind:"agent", desc:"比对机构、研究方向与代表作，区分同名学者并合并拆分档案"},
  paperlead:{name:"PaperLead", r:15, kind:"service", station:true, desc:"单篇代表作的 Hub（代码）：收集引用论文、去重、排除自引并派发精读；排队中与已做完的 Analyst 收在这里（方块上的数字与色条），点开看清单"},
  triage:{name:"Triage", r:9.5, kind:"filter", desc:"初筛：单轮快判，逐篇给出引用方式和优先级"},
  verifier_hub:{name:"Verifier Hub", r:15, kind:"service", station:true, desc:"头衔核查的 Hub（代码）：查缓存、合并重复请求、比对官方名单；需要调模型或联网时为每位学者指派一个 Verifier，做完的 Verifier 收在这里，点开看清单"},
  verifier:{name:"Verifier", r:7, kind:"agent", variant:"verifier", desc:"只核查一位学者，比对官方名单，必要时联网搜索并核实主页正文"},
  verifier_solo:{name:"Verifier", r:11, kind:"agent", variant:"verifier", desc:"头衔核查（旧版运行：一个节点核查全部学者）"},
  redteam:{name:"Red Team", r:15, kind:"service", station:true, desc:"独立复核的 Hub（代码）：为每条待收录的引用结论指派独立的 Auditor；做完的 Auditor 收在这里，点开看清单"},
  eco_redteam:{name:"Eco Red Team", r:15, kind:"service", station:true, desc:"生态复核的 Hub（代码）：为每个生态结论指派独立的 Eco Auditor，排除同名无关项目与夸大描述；做完的 Eco Auditor 收在这里，点开看清单"},
  auditor:{name:"Auditor", r:10, kind:"agent", desc:"独立复核：先逐字核对原文摘录，再独立审阅结论"},
  auditor_case:{name:"Auditor", r:7, kind:"agent", desc:"独立复核员：看不到分析员的推理过程，自己翻原文核实结论是否成立"},
  arbiter:{name:"Arbiter", r:9, kind:"agent", variant:"arbiter", desc:"仲裁员：Analyst 与 Auditor 质询后仍有分歧时，读原文和双方理由做终裁（支持一方或标为存疑）"},
  eco_auditor_case:{name:"Eco Auditor", r:7, kind:"agent", desc:"独立开源复核员：核查仓库 README 与网页内容，排除同名无关项目和夸大表述"},
  ecoscout:{name:"EcoScout", r:15, kind:"service", station:true, desc:"生态调查的 Hub（代码）：开源线检索 GitHub / Hugging Face，产业线查公司产品、技术博客与平台托管；做完的 EcoAnalyst 收在这里，点开看清单"},
  eco_analyst:{name:"EcoAnalyst", r:7, kind:"agent", desc:"生态核查：开源线读仓库 README，产业线查公司或平台自有页面，确认是否与代表作真正相关"},
  reporter:{name:"Reporter", r:11, kind:"agent", variant:"reporter", desc:"写报告：严格按已收录的有效引用生成中文调研报告"},
  analyst:{name:"Analyst", r:7, kind:"agent", desc:"精读一篇引用论文，可调取原文段落与章节"},
};
const KIND_LABEL = {agent:"Agent", filter:"Triage", service:"Hub", human:"用户"};
const ST = {idle:"空闲", working:"处理中", thinking:"思考中", waiting:"等待", queued:"排队", done:"完成", filtered:"未入选", failed:"失败"};
const ST_COLOR = s => ({working:"var(--blue)",thinking:"var(--blue)",waiting:"var(--amber)",done:"var(--green)",failed:"var(--red)"}[s]||"var(--gray)");
const MSG_COLOR = k => ({challenge:"#d70015",escalate:"#d70015",rebuttal:"#b25000",verdict:"#248a3d",decision:"#1d1d1f"}[k]||"#0071e3");
const MSG_ZH = {dispatch:"分配任务",request:"请求",reply:"回复",report:"汇报",decision:"决定",submit:"提交复核",challenge:"提出质疑",rebuttal:"回应说明",verdict:"复核结论",escalate:"上报分歧",ask:"提问",answer:"回答",instruct:"指令"};
const AUDIT_VERDICT_ZH = {pass:"通过", downgrade:"下调级别", reject:"未通过", need_more:"需补充原文"};
const CIT_LABEL_ZH = {
  adoption:"直接采用", extension:"扩展改进", positive_eval:"正面评价", data_reuse:"复用数据/资源",
  baseline:"作为对比基准", background:"背景提及", negative:"指出局限", unclear:"信息不足，无法判断",
};
function plainLabelZh(e){
  if(!e) return "";
  if(e.label && CIT_LABEL_ZH[e.label]) return CIT_LABEL_ZH[e.label];
  const s = String(e.label_zh || "");
  if(s === "证据不足、无法判断") return "信息不足，无法判断";
  return s;
}
function plainVerdict(v){ return AUDIT_VERDICT_ZH[v] || String(v || ""); }
// 展示层通俗化清洗：把历史运行日志/事件里的内部术语转换成易懂的日常中文，不修改原始论文标题和原文摘录
const PLAIN_RULES = [
  [/分诊证据/g, "初筛材料"],
  [/施引分诊/g, "快速初筛"],
  [/分诊初判为正向（必读）/g, "初筛看好（直接精读）"],
  [/初判正向必读/g, "初筛看好必读"],
  [/分诊优先级/g, "初筛评分"],
  [/进入分诊/g, "进入初筛"],
  [/分诊完成/g, "初筛完成"],
  [/分诊/g, "初筛"],
  [/已签发正向证据|正式正向证据|签发证据|正向证据|正式证据/g, "有效引用"],
  [/条证据/g, "篇有效引用"],
  [/未签发/g, "未收录"],
  [/签发/g, "收录"],
  [/证据不足、无法判断/g, "信息不足，无法判断"],
  [/证据不足/g, "依据不足"],
  [/证据表/g, "引用明细表"],
  [/中间证据/g, "调研进展"],
  [/大牛保底/g, "知名学者优先"],
  [/墙钟保险/g, "超时保护"],
  [/失控保险/g, "上限保护"],
  [/保险触发（墙钟）/g, "触发超时保护"],
  [/保险触发（步数）/g, "触发轮数上限保护"],
  [/保险触发（重复调用）/g, "触发防重复保护"],
  [/保险触发（次数）/g, "触发次数上限保护"],
  [/保险触发（超时）/g, "触发超时保护"],
  [/保险触发/g, "触发保护机制"],
  [/论文红队/g, "引用复核"],
  [/生态红队/g, "开源复核"],
  [/红队审计/g, "独立复核"],
  [/红队质询/g, "复核质疑"],
  [/红队/g, "独立复核"],
  [/生态审计/g, "开源复核"],
  [/审计后过滤/g, "复核后未收录"],
  [/审计员/g, "复核员"],
  [/提交审计/g, "提交复核"],
  [/审计/g, "复核"],
  [/在审\s*(\d+)\s*案/g, "正在复核 $1 篇"],
  [/已审\s*(\d+)\s*案/g, "已复核 $1 篇"],
  [/审\s+(analyst-\d+|eco-[\w-]+)\s*的结论/g, "复核 $1 的结论"],
  [/审\s+(eco-[\w-]+)[：:]/g, "复核 $1："],
  [/消歧/g, "身份核对"],
  [/施引论文/g, "引用论文"],
  [/施引作者/g, "论文作者"],
  [/施引列表/g, "引用列表"],
  [/合并施引/g, "去重后引用"],
  [/施引/g, "引用"],
  [/黑板/g, "进展看板"],
  [/告示板/g, "进展看板"],
  [/深读草稿/g, "已精读"],
  [/存疑/g, "有分歧"],
  [/同名撞车/g, "同名无关"],
  [/撞车/g, "重名无关"],
  [/规则兜底/g, "备选规则"],
  [/兜底/g, "备选方案"],
  [/原文短引/g, "原文摘录"],
  [/短引/g, "原文摘录"],
  [/派发依据|派发理由/g, "入选原因"],
  [/派发/g, "分配"],
  [/深读/g, "精读"],
  [/S2\s*原句/g, "Semantic Scholar 引用摘录"],
  [/S2\s*引用接口/g, "Semantic Scholar 引用查询"],
  [/S2\s*限流/g, "Semantic Scholar 限流"],
  [/S2\s*查不到/g, "Semantic Scholar 查不到"],
  [/\bS2\b/g, "Semantic Scholar"],
  [/web_fetch/g, "网页正文读取"],
  [/\bnot_confirmed\b/g, "未确认"],
  [/\bsearch_failed\b/g, "搜索失败"],
  [/\bno_title\b/g, "无头衔"],
  [/GCS\s*PDF/g, "arXiv 镜像 PDF"],
  [/头衔核验/g, "头衔核查"],
  [/身份核验/g, "学者身份核查"],
  [/人物核验/g, "学者核查"],
  [/核验/g, "核查"],
  [/质询/g, "质疑"],
  [/驳回/g, "未通过"],
  [/降级为/g, "下调为"],
  [/降级/g, "下调级别"],
  [/裁决/g, "决定"],
  [/静默名单/g, "内置头衔名单"],
];
const _plainCache = new Map();
function plainText(raw){
  if(raw == null) return "";
  const key = String(raw);
  if(!key) return "";
  const hit = _plainCache.get(key);
  if(hit !== undefined) return hit;
  let s = key;
  for(const [re, rep] of PLAIN_RULES) s = s.replace(re, rep);
  if(_plainCache.size >= 2048) _plainCache.clear();
  _plainCache.set(key, s);
  return s;
}
function plainNodeLabel(n){
  if(!n) return "";
  if(n.role === "user") return "你";
  if(n.role === "commander") return "Commander";
  if(n.role === "blackboard") return "Blackboard";
  if(n.role === "gateway") return "Gateway";
  if(n.role === "disambiguator") return "Disambiguator";
  if(n.role === "verifier_hub") return "Verifier Hub";
  if(n.role === "verifier_solo") return "Verifier";
  if(n.role === "verifier") return n.info?.person ? `Verifier · ${n.info.person}` : plainText(n.label || n.id);
  if(n.role === "redteam") return "Red Team";
  if(n.role === "eco_redteam") return "Eco Red Team";
  if(n.role === "reporter") return "Reporter";
  if(n.role === "triage"){
    const tail = String(n.label || "").split("·").pop().trim();
    return tail && !/^(triage|分诊|初筛)$/i.test(tail) ? `Triage · ${tail}` : "Triage";
  }
  if(n.role === "paperlead"){
    const tail = String(n.label || "").split("·").pop().trim();
    return tail ? `PaperLead · ${tail}` : (n.label || n.id);
  }
  if(n.role === "ecoscout"){
    const tail = String(n.label || "").split("·").pop().trim();
    return tail && !/^(eco|开源生态|生态|生态调查)$/i.test(tail) ? `EcoScout · ${tail}` : "EcoScout";
  }
  if(n.role === "auditor_case"){
    const num = (n.id || "").split("-")[1] || "";
    return num ? `Auditor · #${num}` : plainText(n.label || n.id);
  }
  if(n.role === "arbiter"){
    const num = (n.id || "").split("-")[1] || "";
    return num ? `Arbiter · #${num}` : plainText(n.label || n.id);
  }
  if(n.role === "eco_auditor_case"){
    const tail = (n.id || "").split("-").slice(2).join("-") || (n.id || "").split("-").pop();
    return tail ? `Eco Auditor · #${tail}` : plainText(n.label || n.id);
  }
  if(n.role === "analyst"){
    const num = (n.id || "").split("-")[1] || "";
    return num ? `Analyst · #${num}` : plainText(n.label || n.id);
  }
  if(n.role === "eco_analyst"){
    const tail = (n.id || "").split("-").slice(1).join("-");
    return tail ? `EcoAnalyst · #${tail}` : plainText(n.label || n.id);
  }
  return plainText(n.label || n.id);
}
const fmtT = t => `${Math.floor(t/60)}:${String(Math.floor(t%60)).padStart(2,"0")}`;
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const linkKey = l => (typeof l.source==="object"?l.source.id:l.source) + ">" + (typeof l.target==="object"?l.target.id:l.target);

function cleanDesc(raw){
  if(!raw) return "";
  let s = String(raw);
  // 去掉历史运行记录里类似“（不是智能体）”“（代码服务，不是智能体）”的冗余标注
  s = s.replace(/[（(][^）)]*(?:不是\s*(?:智能体|agent)|非\s*(?:智能体|agent))[^）)]*[）)]/gi, "");
  s = s.replace(/^(?:代码派发器|代码服务|代码分配|共享存储)\s*[：:]\s*/g, "");
  return plainText(s.replace(/\s+/g, " ").trim());
}
function nodeDesc(n){
  const base = ROLE[n.role]?.desc || "";
  const extra = cleanDesc(n.info?.desc || "");
  if(!extra) return base;
  if(!base) return extra;
  if(base.includes(extra) || extra.includes(base)) return extra.length >= base.length ? extra : base;
  if(ROLE[n.role]?.kind === "service" || ROLE[n.role]?.kind === "filter") return base;
  return base;
}


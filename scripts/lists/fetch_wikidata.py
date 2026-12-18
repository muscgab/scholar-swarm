"""从 Wikidata 按头衔逐个取数（获奖 P166 ∪ 成员 P463，人，在世或 1990 年后去世）。

来源与 QID 见名单调研报告（2026-12-18）。每个头衔一次查询，间隔 3 秒；500/502/503/429 退避重试；
带别名的查询超时就退回不带别名的轻量查询。原始结果存 data/lists_raw/wikidata/<key>.json，已存在则跳过（可断点续跑）。
用法：python3 scripts/lists/fetch_wikidata.py
"""
from __future__ import annotations

import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "lists_raw" / "wikidata"
UA = "scholar-swarm-course-project/0.1 (academic course demo; low-rate)"
ENDPOINT = "https://query.wikidata.org/sparql"

# (保存键, 中文头衔名, [QID...])
TITLES: list[tuple[str, str, list[str]]] = [
    # 科学院 / 工程院
    ("royal_society", "英国皇家学会院士", ["Q15631401", "Q14906020", "Q123885"]),
    ("us_nas", "美国 NAS 院士", ["Q270794", "Q63315195"]),
    ("us_nae", "美国 NAE 院士", ["Q1493021", "Q84606034"]),
    ("us_nam", "美国国家医学院院士", ["Q4352382"]),
    ("amacad", "美国艺术与科学院院士", ["Q463303", "Q52382875"]),
    ("aps_philo", "美国哲学学会会员", ["Q466089"]),
    ("cas", "中国科学院院士", ["Q530471", "Q9384263"]),
    ("cae", "中国工程院院士", ["Q689633"]),
    ("sinica", "中央研究院院士", ["Q337266", "Q10875102"]),
    ("raeng", "英国皇家工程院院士", ["Q1478095", "Q18342538"]),
    ("fr_academy", "法国科学院院士", ["Q188771"]),
    ("leopoldina", "德国 Leopoldina 院士", ["Q543804"]),
    ("acad_europaea", "欧洲科学院（Academia Europaea）院士", ["Q337234"]),
    ("kva", "瑞典皇家科学院院士", ["Q191583"]),
    ("iva", "瑞典皇家工程科学院院士", ["Q3394637"]),
    ("japan_academy", "日本学士院院士", ["Q1683229"]),
    ("rsc_canada", "加拿大皇家学会院士", ["Q94301", "Q3305342"]),
    ("cae_canada", "加拿大工程院院士", ["Q2822264"]),
    ("aas", "澳大利亚科学院院士", ["Q514105", "Q59260322"]),
    ("atse", "澳大利亚技术科学与工程院院士", ["Q4823783"]),
    ("insa", "印度国家科学院院士", ["Q2095524"]),
    ("iasc", "印度科学院院士", ["Q2095533"]),
    ("inae", "印度工程院院士", ["Q6021009"]),
    ("israel_acad", "以色列科学院院士", ["Q209184"]),
    ("kast", "韩国科学技术翰林院院士", ["Q6431765"]),
    ("eurasc", "欧洲科学院（EurASc）院士", ["Q881206"]),
    ("easa", "欧洲科学与艺术院院士", ["Q46703"]),
    ("twas", "TWAS 院士", ["Q337352"]),
    ("knaw", "荷兰皇家艺术与科学院院士", ["Q253439"]),
    ("satw", "瑞士工程科学院院士", ["Q2256437"]),
    ("acatech", "德国工程院（acatech）院士", ["Q1202021"]),
    ("ras", "俄罗斯科学院院士", ["Q83172"]),
    ("rse", "爱丁堡皇家学会院士", ["Q117467", "Q5438598"]),
    ("lincei", "意大利猞猁之眼国家科学院院士", ["Q338432"]),
    ("rsnz", "新西兰皇家学会 Fellow", ["Q30456287"]),
    ("learned_wales", "威尔士学会 Fellow", ["Q371160"]),
    # 学会 Fellow
    ("ieee_fellow", "IEEE Fellow", ["Q111734"]),
    ("acm_fellow", "ACM Fellow", ["Q18748039"]),
    ("aaas_fellow", "AAAS Fellow", ["Q5442484"]),
    ("aps_fellow", "APS Fellow", ["Q41955909"]),
    ("siam_fellow", "SIAM Fellow", ["Q30636749"]),
    ("ams_fellow", "AMS Fellow", ["Q61744980"]),
    ("ims_fellow", "IMS Fellow", ["Q59767712"]),
    ("asa_fellow", "ASA Fellow", ["Q61744587"]),
    ("aaai_fellow", "AAAI Fellow", ["Q18748042"]),
    ("acl_fellow", "ACL Fellow", ["Q59765913", "Q110454352"]),
    ("optica_fellow", "Optica Fellow", ["Q7072982"]),
    ("iscb_fellow", "ISCB Fellow", ["Q23807736"]),
    ("rsc_fellow", "英国皇家化学会 Fellow", ["Q5442487"]),
    ("iop_fellow", "英国物理学会 Fellow", ["Q24081884"]),
    ("acs_fellow", "美国化学会 Fellow", ["Q61744405"]),
    ("asme_fellow", "ASME Fellow", ["Q61745006"]),
    ("iet_fellow", "IET Fellow", ["Q28030869"]),
    ("aimbe_fellow", "AIMBE Fellow", ["Q59767813"]),
    ("bmes_fellow", "BMES Fellow", ["Q59767038"]),
    ("econometric_fellow", "计量经济学会 Fellow", ["Q59766840"]),
    ("agu_fellow", "AGU Fellow", ["Q61663688"]),
    ("acmedsci_fellow", "英国医学科学院 Fellow", ["Q24081923"]),
    ("asa_acoustics_fellow", "美国声学学会 Fellow", ["Q59766010"]),
    ("cogsci_fellow", "认知科学学会 Fellow", ["Q59766571"]),
    ("aiche_fellow", "AIChE Fellow", ["Q61745623"]),
    ("asce_fellow", "ASCE Fellow", ["Q63467049"]),
    ("nai_fellow", "美国国家发明家科学院 Fellow", ["Q83480498"]),
    ("rss_fellow", "英国皇家统计学会 Fellow", ["Q59712349"]),
    # 综合大奖
    ("nobel_physics", "诺贝尔物理学奖", ["Q38104"]),
    ("nobel_chem", "诺贝尔化学奖", ["Q44585"]),
    ("nobel_med", "诺贝尔生理学或医学奖", ["Q80061"]),
    ("nobel_econ", "诺贝尔经济学奖", ["Q47170"]),
    ("fields", "菲尔兹奖", ["Q28835"]),
    ("abel", "阿贝尔奖", ["Q188184"]),
    ("wolf", "沃尔夫奖", ["Q915604", "Q845333", "Q540561", "Q968876", "Q519055"]),
    ("kyoto", "京都奖", ["Q658444", "Q6452191", "Q18344281"]),
    ("shaw", "邵逸夫奖", ["Q584250"]),
    ("breakthrough", "科学突破奖", ["Q1314470", "Q17278380", "Q5019489"]),
    ("turing", "图灵奖", ["Q185667"]),
    ("japan_prize", "日本国际奖", ["Q908745"]),
    ("millennium_tech", "千禧技术奖", ["Q1853663"]),
    ("bbva", "BBVA 前沿知识奖", ["Q6085042"]),
    ("ieee_medal_honor", "IEEE 荣誉勋章", ["Q678414"]),
    ("lasker", "拉斯克奖", ["Q921415"]),
    ("crafoord", "克拉福德奖", ["Q583069"]),
    ("qeprize", "伊丽莎白女王工程奖", ["Q4273323"]),
    ("draper", "Draper 奖", ["Q1063447"]),
    ("natl_medal_science", "美国国家科学奖章", ["Q737051"]),
    ("kavli", "Kavli 奖", ["Q1094530", "Q18889781", "Q18889778", "Q18889779"]),
    ("copley", "Copley 奖章", ["Q28003"]),
    ("royal_medal", "Royal Medal", ["Q746756"]),
    ("israel_prize", "以色列奖", ["Q616568"]),
    ("pecase", "美国青年科学家与工程师总统奖（PECASE）", ["Q7241433"]),
    ("packard", "Packard Fellowship", ["Q113469875"]),
    # CS / AI / 信号处理奖项
    ("godel", "哥德尔奖", ["Q1417143"]),
    ("knuth", "Knuth 奖", ["Q1165991"]),
    ("abacus", "IMU 算盘奖", ["Q902556"]),
    ("ijcai_ct", "IJCAI Computers and Thought 奖", ["Q5971529"]),
    ("von_neumann", "IEEE 冯·诺依曼奖", ["Q727274"]),
    ("acm_prize", "ACM Prize in Computing", ["Q29836618"]),
    ("hopper", "Grace Murray Hopper 奖", ["Q1541081"]),
    ("dijkstra", "Dijkstra 奖", ["Q1225254"]),
    ("eatcs", "EATCS 奖", ["Q1273865"]),
    ("kilby", "IEEE Kilby 信号处理奖章", ["Q5970391"]),
    ("rosenblatt", "IEEE Rosenblatt 奖", ["Q5970364"]),
    ("nn_pioneer", "IEEE 神经网络先驱奖", ["Q14565187"]),
    ("hamming", "IEEE Hamming 奖章", ["Q1640531"]),
    ("shannon", "香农奖", ["Q977835"]),
    ("acm_software", "ACM 软件系统奖", ["Q986509"]),
    ("kanellakis", "Kanellakis 奖", ["Q1164390"]),
    ("rumelhart", "Rumelhart 奖", ["Q2175611"]),
    ("flanagan", "IEEE Flanagan 语音与音频处理奖", ["Q5970395"]),
    ("marr", "Marr Prize", ["Q6772765"]),
    ("rosenfeld", "Azriel Rosenfeld 奖", ["Q4832915"]),
    ("helmholtz", "Helmholtz Prize", ["Q1603240"]),
    # 亚洲 / 中国奖项与其他（B5 包）
    ("cn_top_sci", "国家最高科学技术奖", ["Q841695"]),
    ("future_prize", "未来科学大奖", ["Q28413310"]),
    ("tan_kah_kee", "陈嘉庚科学奖", ["Q15908310"]),
    ("bhatnagar", "印度 Bhatnagar 奖", ["Q372007"]),
    ("hoam", "韩国湖岩奖", ["Q5873865", "Q15845552"]),
    ("japan_acad_prize", "日本学士院奖", ["Q3276057"]),
    ("order_culture", "日本文化勋章", ["Q530124"]),
    ("leibniz", "莱布尼茨奖", ["Q703205"]),
    ("cnrs_gold", "CNRS 金奖", ["Q1957671"]),
    ("balzan", "巴尔赞奖", ["Q628457"]),
    ("welch", "Welch 化学奖", ["Q1632244"]),
    ("asturias_sci", "阿斯图里亚斯公主奖（科技）", ["Q3320352"]),
    ("humboldt", "洪堡研究奖", ["Q873412"]),
]

Q_FULL = """SELECT ?p (SAMPLE(?en) AS ?nameEn) (SAMPLE(?zh) AS ?nameZh)
 (GROUP_CONCAT(DISTINCT ?alias; separator="|") AS ?aliases)
 (SAMPLE(?orcid) AS ?ORCID) (SAMPLE(?dblp) AS ?DBLP) (SAMPLE(?dy) AS ?deathYear) WHERE {
  VALUES ?title { %s }
  { ?p wdt:P166 ?title } UNION { ?p wdt:P463 ?title }
  ?p wdt:P31 wd:Q5 .
  OPTIONAL { ?p wdt:P570 ?d . BIND(YEAR(?d) AS ?dy) }
  FILTER(!BOUND(?dy) || ?dy >= 1990)
  OPTIONAL { ?p rdfs:label ?en FILTER(LANG(?en) = "en") }
  OPTIONAL { ?p rdfs:label ?zh FILTER(LANG(?zh) IN ("zh", "zh-hans", "zh-cn")) }
  OPTIONAL { ?p skos:altLabel ?alias FILTER(LANG(?alias) = "en") }
  OPTIONAL { ?p wdt:P496 ?orcid }
  OPTIONAL { ?p wdt:P2456 ?dblp }
} GROUP BY ?p"""

Q_LITE = """SELECT ?p (SAMPLE(?en) AS ?nameEn) (SAMPLE(?zh) AS ?nameZh)
 (SAMPLE(?orcid) AS ?ORCID) (SAMPLE(?dblp) AS ?DBLP) (SAMPLE(?dy) AS ?deathYear) WHERE {
  VALUES ?title { %s }
  { ?p wdt:P166 ?title } UNION { ?p wdt:P463 ?title }
  ?p wdt:P31 wd:Q5 .
  OPTIONAL { ?p wdt:P570 ?d . BIND(YEAR(?d) AS ?dy) }
  FILTER(!BOUND(?dy) || ?dy >= 1990)
  OPTIONAL { ?p rdfs:label ?en FILTER(LANG(?en) = "en") }
  OPTIONAL { ?p rdfs:label ?zh FILTER(LANG(?zh) IN ("zh", "zh-hans", "zh-cn")) }
  OPTIONAL { ?p wdt:P496 ?orcid }
  OPTIONAL { ?p wdt:P2456 ?dblp }
} GROUP BY ?p"""


def run_query(q: str, timeout: float = 75.0) -> dict:
    body = urllib.parse.urlencode({"query": q}).encode()
    req = urllib.request.Request(ENDPOINT, data=body, headers={
        "User-Agent": UA, "Accept": "application/sparql-results+json",
        "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch(key: str, qids: list[str]) -> tuple[str, int]:
    values = " ".join("wd:" + q for q in qids)
    for mode, tmpl in (("full", Q_FULL), ("lite", Q_LITE)):
        for attempt, backoff in enumerate((0, 15, 30, 60)):
            if backoff:
                time.sleep(backoff)
            try:
                d = run_query(tmpl % values)
                rows = d["results"]["bindings"]
                return mode, rows
            except urllib.error.HTTPError as e:
                print(f"  {key} {mode} HTTP {e.code} (try {attempt + 1})", flush=True)
                if e.code not in (429, 500, 502, 503, 504):
                    break
            except Exception as e:  # 超时、连接重置
                print(f"  {key} {mode} {type(e).__name__}: {str(e)[:80]} (try {attempt + 1})", flush=True)
            if mode == "full" and attempt >= 1:
                break  # 带别名的查询两次失败就换轻量查询
    return "fail", []


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    ok = fail = 0
    for key, title, qids in TITLES:
        f = OUT / f"{key}.json"
        if f.exists():
            ok += 1
            continue
        t0 = time.time()
        mode, rows = fetch(key, qids)
        if mode == "fail":
            fail += 1
            print(f"[FAIL] {key} {title}", flush=True)
        else:
            ok += 1
            f.write_text(json.dumps({"key": key, "title": title, "qids": qids, "mode": mode,
                                     "fetched": time.strftime("%Y-%m-%d %H:%M"), "rows": rows},
                                    ensure_ascii=False), encoding="utf-8")
            print(f"[ok] {key} {title}: {len(rows)} 人 ({mode}, {time.time() - t0:.1f}s)", flush=True)
        time.sleep(3)
    print(f"DONE ok={ok} fail={fail}", flush=True)
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

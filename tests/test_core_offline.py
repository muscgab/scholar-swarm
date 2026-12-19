"""核心模块离线单元测试（零 LLM 调用、零网络访问，支持 unittest 与 pytest）。

运行：python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 离线测试环境下若未安装 httpx，提供轻量桩以便测试纯确定性模块
if "httpx" not in sys.modules:
    _httpx = types.ModuleType("httpx")
    _httpx.AsyncClient = object
    _httpx.Timeout = object
    _httpx.Limits = object
    _httpx.TimeoutException = TimeoutError
    _httpx.HTTPError = Exception
    sys.modules["httpx"] = _httpx

from swarm import agents as A
from swarm.board import Board
from swarm.checkpoint import RunCheckpoint
from swarm.locate import Doc, locate, relocate_by_sentences, split_sentences
from swarm.prestige import PrestigeIndex, expand_abbrev_from_block, norm_name
from swarm.run import _find_duplicate_evidence, parse_extra, select_extra
from swarm.sources import dedupe_citations, norm_arxiv_id, norm_doi_id, norm_title


class TestPrestige(unittest.TestCase):
    def test_norm_name_diacritics_and_punctuation(self):
        self.assertEqual(norm_name("Yoshua Bengio"), "yoshua bengio")
        self.assertEqual(norm_name("  Jürgen   Schmidhuber "), "jurgen schmidhuber")
        self.assertEqual(norm_name("Hinton, Geoffrey E."), "hinton geoffrey e")

    def test_prestige_index_match(self):
        idx = PrestigeIndex({
            "图灵奖": {"source": "https://amturing.acm.org", "entries": [{"name": "Geoffrey Hinton", "year": "2018"}]},
            "ACL Fellow": {"source": "https://aclweb.org", "entries": [{"name": "Christopher Manning", "year": "2015"}]},
        })
        hits = idx.match("Geoffrey Hinton")
        self.assertTrue(any(h["list"] == "图灵奖" for h in hits))
        self.assertEqual(idx.match("Unknown Researcher"), [])

    def test_expand_abbrev_from_block(self):
        block = "Authors: Y. Bengio, Christopher D. Manning, and Wei Zhang (MIT)"
        self.assertEqual(expand_abbrev_from_block("C. D. Manning", block), "Christopher D. Manning")
        self.assertEqual(expand_abbrev_from_block("W. Zhang", block), "Wei Zhang")


class TestSources(unittest.TestCase):
    def test_id_normalization(self):
        self.assertEqual(norm_arxiv_id("2305.12345v2", None), "2305.12345")
        self.assertEqual(norm_arxiv_id(None, "10.48550/arXiv.2305.12345"), "2305.12345")
        self.assertEqual(norm_doi_id("https://doi.org/10.18653/v1/2023.acl-long.1"), "10.18653/v1/2023.acl-long.1")
        self.assertEqual(norm_title("LGESQL: Line Graph Enhanced Text-to-SQL!"), "lgesql line graph enhanced text to sql")

    def test_dedupe_citations_merges_arxiv_and_venue(self):
        items = [
            {
                "citingPaper": {
                    "paperId": "p1",
                    "title": "Graph Reasoning for Text-to-SQL",
                    "year": 2023,
                    "venue": "arXiv",
                    "externalIds": {"ArXiv": "2301.00001v1"},
                    "authors": [{"name": "Alice Smith"}],
                },
                "contexts": ["We follow LGESQL [1]."],
            },
            {
                "citingPaper": {
                    "paperId": "p2",
                    "title": "Graph Reasoning for Text-to-SQL",
                    "year": 2024,
                    "venue": "ACL",
                    "externalIds": {"ArXiv": "2301.00001v2", "DOI": "10.18653/v1/2024.acl-long.10"},
                    "authors": [{"name": "Alice Smith"}],
                },
                "contexts": ["We extend LGESQL [1] in our encoder."],
            },
            {
                "citingPaper": {
                    "paperId": "p3",
                    "title": "Completely Different Paper",
                    "year": 2024,
                    "venue": "EMNLP",
                    "externalIds": {"DOI": "10.18653/v1/2024.emnlp.2"},
                    "authors": [{"name": "Bob Lee"}],
                },
                "contexts": [],
            },
        ]
        deduped, n_merged = dedupe_citations(items)
        self.assertEqual(len(deduped), 2)
        self.assertEqual(n_merged, 1)
        merged = next(x for x in deduped if "Graph Reasoning" in x["citingPaper"]["title"])
        self.assertEqual(len(merged.get("contexts") or []), 2)


class TestLocate(unittest.TestCase):
    def test_split_sentences_and_locate(self):
        sents = split_sentences("We adopt LGESQL (Cao et al., 2021) directly. It improves accuracy by 3.2%.")
        self.assertEqual(len(sents), 2)

        doc = Doc(
            kind="html",
            url="https://example.org/paper",
            version="test",
            paras=[
                {"i": 0, "section": "1 Introduction", "text": "Text-to-SQL has seen rapid progress in recent years."},
                {"i": 1, "section": "3 Method", "text": "We directly adopt LGESQL (Cao et al., 2021) as our schema-linking backbone and extend its line graph."},
            ],
            refs={"1": "Ruisheng Cao, Lu Chen, et al. LGESQL: Line Graph Enhanced Text-to-SQL Model. ACL 2021."},
            authors_block="Alice Smith, Bob Lee",
        )
        res = locate(doc, ["LGESQL"], "Ruisheng Cao", 2021, "LGESQL", authors=["Ruisheng Cao", "Lu Chen"])
        occs = res.get("occurrences") or []
        self.assertTrue(len(occs) >= 1)
        self.assertEqual(occs[0]["para"], 1)

        added = relocate_by_sentences(doc, {"occurrences": [], "ref_num": None, "method": "none"},
                                      ["We directly adopt LGESQL (Cao et al., 2021) as our schema-linking backbone."])
        self.assertGreaterEqual(added, 1)


class TestBoard(unittest.TestCase):
    def test_board_emit_persists_and_isolates_listener_errors(self):
        with tempfile.TemporaryDirectory() as td:
            b = Board(Path(td))
            seen = []
            b.listeners.append(lambda ev: (_ for _ in ()).throw(RuntimeError("boom")))
            b.listeners.append(lambda ev: seen.append(ev["type"]))
            b.spawn("redteam", "redteam", "Red Team", parent="commander")
            b.status("redteam", "working", "复核中")
            b.close()

            self.assertEqual(seen, ["spawn", "status"])
            lines = (Path(td) / "events.jsonl").read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 2)
            ev0 = json.loads(lines[0])
            self.assertEqual(ev0["type"], "spawn")
            self.assertEqual(ev0["agent"], "redteam")


class TestCheckpoint(unittest.TestCase):
    def test_save_and_resume_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            run1 = Path(td) / "run1"
            run2 = Path(td) / "run2"
            c1 = RunCheckpoint(run1)
            c1.save_triage("LGESQL", "p1", {"guess": "adoption", "priority": 9, "_text": "ignored"})
            c1.save_case("LGESQL", "p1", "issued", {"title": "Paper A"}, {"title": "Paper A", "label": "adoption"})
            c1.flush()
            self.assertTrue((run1 / "checkpoint.json").exists())

            c2 = RunCheckpoint(run2, resume_from=run1)
            tri = c2.get_triage("LGESQL", "p1")
            self.assertIsNotNone(tri)
            self.assertEqual(tri["guess"], "adoption")
            self.assertNotIn("_text", tri)

            case = c2.get_case("LGESQL", "p1")
            self.assertIsNotNone(case)
            self.assertEqual(case["outcome"], "issued")
            self.assertEqual(c2.stats()["case_hits"], 1)

    def test_corrupt_checkpoint_is_safe(self):
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad"
            bad.mkdir()
            (bad / "checkpoint.json").write_text("{not valid json", encoding="utf-8")
            c = RunCheckpoint(Path(td) / "new", resume_from=bad)
            self.assertIsNone(c.get_case("LGESQL", "p1"))


class TestAgentsPackage(unittest.TestCase):
    def test_reexports_and_pure_helpers(self):
        self.assertEqual(A.weaker("adoption", "extension"), "adoption")
        self.assertEqual(A.eco_weaker("third_party_extension", "third_party_adoption"), "third_party_adoption")
        self.assertTrue(A.quote_in_text("We directly adopt LGESQL as backbone.", "In Sec 3, we directly adopt LGESQL as backbone in all experiments."))
        self.assertFalse(A.quote_in_text("completely fabricated sentence here", "real paper text only"))
        self.assertTrue(A.is_plain_membership_title("IEEE Member"))
        self.assertFalse(A.is_plain_membership_title("IEEE Fellow"))
        self.assertEqual(len(A.DOC_TOOLS), 3)
        self.assertGreaterEqual(len(A.ANALYST_TOOLS), 5)


class TestRunHelpers(unittest.TestCase):
    def test_find_duplicate_evidence(self):
        issued = [
            {
                "eid": "E01",
                "target": "LGESQL",
                "title": "Graph Reasoning v1",
                "arxiv": "2301.00001v1",
                "doi": None,
                "authors": ["Alice Smith", "Bob Lee"],
                "quote": "We directly adopt LGESQL as our graph encoder backbone in all benchmarks.",
            }
        ]
        # Same arXiv ID (different version) -> duplicate
        dup = _find_duplicate_evidence(issued, "LGESQL", {
            "title": "Graph Reasoning (ACL)",
            "arxiv": "2301.00001v2",
            "doi": "10.18653/v1/2024.acl.1",
            "authors": ["Alice Smith"],
            "finding": {"quote": "Another sentence."},
        })
        self.assertIsNotNone(dup)
        self.assertEqual(dup["eid"], "E01")
        self.assertEqual(len(issued[0]["merged_versions"]), 1)

        # Different paper -> not duplicate
        other = _find_duplicate_evidence(issued, "LGESQL", {
            "title": "Unrelated Paper",
            "arxiv": "2402.99999",
            "doi": None,
            "authors": ["Carol Wu"],
            "finding": {"quote": "This paper studies a different problem altogether."},
        })
        self.assertIsNone(other)

    def test_parse_and_select_extra(self):
        self.assertEqual(parse_extra({"n": 5, "focus": "vip_first"}), (5, "vip_first"))
        self.assertEqual(parse_extra({"n": -3, "focus": "invalid"}), (0, "priority"))
        pool = [
            {"_tri": {"priority": 5, "guess": "background"}, "_vip": False, "_list_hits": [], "_flags": []},
            {"_tri": {"priority": 9, "guess": "adoption"}, "_vip": True, "_list_hits": ["A"], "_flags": []},
        ]
        picked = select_extra(pool, 1, "priority")
        self.assertEqual(picked[0]["_tri"]["priority"], 9)


class TestCleanupScript(unittest.TestCase):
    def test_plan_cleanup_respects_protected_and_thresholds(self):
        from scripts.cleanup import plan_cleanup

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now = 1_800_000_000.0
            # Create old and fresh cache files
            old_f = root / "cache" / "http" / "old.json"
            new_f = root / "cache" / "http" / "new.json"
            old_f.parent.mkdir(parents=True)
            old_f.write_text("old", encoding="utf-8")
            new_f.write_text("new", encoding="utf-8")
            os.utime(old_f, (now - 40 * 86400, now - 40 * 86400))
            os.utime(new_f, (now - 2 * 86400, now - 2 * 86400))

            # Create protected + 3 normal runs
            for name, age_d in (("chenlu3-1216-115102", 100), ("r_old", 20), ("r_mid", 10), ("r_new", 1)):
                rd = root / "runs" / name
                rd.mkdir(parents=True)
                (rd / "events.jsonl").write_text("{}\n", encoding="utf-8")
                os.utime(rd, (now - age_d * 86400, now - age_d * 86400))

            plan = plan_cleanup(root=root, cache_days=30, keep_runs=2, now=now)
            self.assertEqual([p.name for p, _ in plan["cache_files"]], ["old.json"])
            self.assertEqual([p.name for p, _ in plan["runs"]], ["r_old"])


class TestStaticUndefinedNames(unittest.TestCase):
    def test_no_undefined_names_in_swarm(self):
        import ast
        import builtins

        builtin_names = set(dir(builtins)) | {"__name__", "__file__", "__doc__", "__package__", "__spec__"}
        problems = []
        for path in sorted((ROOT / "swarm").rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            defined = set(builtin_names)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    defined.add(node.name)
                    for arg in (node.args.posonlyargs + node.args.args + node.args.kwonlyargs):
                        defined.add(arg.arg)
                    if node.args.vararg:
                        defined.add(node.args.vararg.arg)
                    if node.args.kwarg:
                        defined.add(node.args.kwarg.arg)
                elif isinstance(node, ast.ClassDef):
                    defined.add(node.name)
                elif isinstance(node, ast.Import):
                    for a in node.names:
                        defined.add(a.asname or a.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom):
                    for a in node.names:
                        if a.name != "*":
                            defined.add(a.asname or a.name)
                elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    defined.add(node.id)
                elif isinstance(node, ast.ExceptHandler) and node.name:
                    defined.add(node.name)
                elif isinstance(node, ast.Lambda):
                    for arg in (node.args.posonlyargs + node.args.args + node.args.kwonlyargs):
                        defined.add(arg.arg)
                    if node.args.vararg:
                        defined.add(node.args.vararg.arg)
                    if node.args.kwarg:
                        defined.add(node.args.kwarg.arg)
                elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                    for gen in node.generators:
                        for n in ast.walk(gen.target):
                            if isinstance(n, ast.Name):
                                defined.add(n.id)
                elif isinstance(node, ast.NamedExpr):
                    defined.add(node.target.id)
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id not in defined:
                    problems.append(f"{path.relative_to(ROOT)}:{node.lineno} undefined '{node.id}'")
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()

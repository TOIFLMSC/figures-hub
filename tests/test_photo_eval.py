from copy import deepcopy
from decimal import Decimal
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch
import json

from nsfw_visual_learning import ENCODERS
from photo_eval import evaluate, main
from photo_eval_external import cost
from photo_eval_inputs import validate_cases
from photo_eval_local import UNSURE, predict, read_cache


def frame(key, **extra):
    return dict(id=key, cache=key + ".jpg", copy=key, **extra)


def album(key, split="blind", **extra):
    result = dict(id=key, split=split, group="group-" + key, api=True,
                  candidates=[dict(id="a", release=key + "1", name="Ada", versions=["v1", "v2"],
                                   version_articles={"v1": ["SKU-1"]}),
                              dict(id="b", release=key + "2", name="Bea")],
                  frames=[frame(key + "x"), frame(key + "y")])
    result.update(extra)
    return result


def reference(key, character, split="blind"):
    return frame(key + character, character=character, split=split, api=True,
                 release=key + ("1" if character == "a" else "2"))


def model(name, rows, **extra):
    return dict(name=name, status="ok", version="v", mode="medium",
                rates=dict(input="2", output="8", cached_input="0.50"), results=rows, **extra)


def reply(key, **extra):
    row = dict(album=key, status="ok", seconds=1.5, usage=dict(input=100, cached_input=20, output=10),
               frames={key + "x": {"character": "a"}, key + "y": {"kind": "joint"}})
    row.update(extra)
    return row


class BlindInputs(TestCase):
    def test_no_related_group_release_or_copy_crosses_split(self):
        cases = dict(albums=[album("A"), album("B", "tune")], references=[reference("A", "a")])
        validate_cases(cases)
        for field in ("group", "release", "copy", "cache", "fingerprint"):
            with self.subTest(field=field):
                other = deepcopy(cases)
                a, b = other["albums"]
                if field == "group":
                    b[field] = a[field]
                elif field == "release":
                    b["candidates"][0][field] = a["candidates"][0][field]
                elif field == "fingerprint":
                    b["frames"][0][field] = [1000, "00" * 192]
                    other["references"][0][field] = [1001, "01" * 192]
                else:
                    b["frames"][0][field] = other["references"][0][field]
                with self.assertRaises(ValueError):
                    validate_cases(other)

    def test_unknown_labels_and_nonpublic_api_calls_are_rejected(self):
        cases = dict(albums=[album("A", api=False)], references=[])
        with self.assertRaises(ValueError):
            evaluate(cases, {"Ax": {"character": "z"}})
        with self.assertRaises(ValueError):
            evaluate(cases, {}, external={"models": [model("Luna", [reply("A")])]})
        cases["albums"][0]["api"] = True
        cases["albums"][0]["frames"][0]["api"] = False
        with self.assertRaises(ValueError):
            validate_cases(cases)

    def test_explicit_evidence_copies_and_order(self):
        a = album("A", frames=[frame("x", caption="Ada, арт. SKU-1"), frame("y"),
                               frame("z", caption="Ada и Bea"), frame("q")])
        refs = [reference("A", "b")]
        a["frames"][1]["copy"] = refs[0]["copy"]
        votes, conflicts = predict(a, refs, {}, "baseline")
        self.assertEqual(votes, {"x": {"character": "a", "version": "v1"}, "y": {"character": "b"},
                                 "z": UNSURE, "q": UNSURE})
        self.assertEqual(conflicts, ["z"])
        a["frames"].reverse()
        self.assertEqual(predict(a, refs * 5, {}, "baseline")[0], votes)
        a["frames"][2]["caption"] = "Ada"
        self.assertEqual(predict(a, refs, {}, "baseline")[0]["y"], UNSURE)

    def test_unknown_truth_is_not_a_negative_and_references_respect_api(self):
        a = album("A")
        ref = reference("A", "a")
        ref["api"] = False
        a["frames"][0]["copy"] = ref["copy"]
        a["frames"][1]["caption"] = "Bea"
        cases = dict(albums=[a], references=[ref])
        result = evaluate(cases, {})["splits"]["blind"]["methods"]["baseline"]
        self.assertEqual(result["albums"]["A"]["frames"]["Ax"], UNSURE)
        metrics = result["metrics"]["all"]
        self.assertEqual(metrics["foreign"], 0)
        self.assertEqual(metrics["unverified_frames"], 2)
        self.assertIsNone(metrics["correct"]["fraction"])
        self.assertEqual(result["metrics"]["no_reference"]["albums"], 1)

    def test_cli_new_report_only(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            cases, truth, out = [root / name for name in ("cases.json", "truth.json", "report.json")]
            cases.write_text(json.dumps(dict(albums=[album("A")], references=[])), encoding="utf-8")
            truth.write_text("{}", encoding="utf-8")
            argv = ["photo_eval", "--cases", str(cases), "--truth", str(truth), "--out", str(out)]
            with patch("sys.argv", argv):
                main()
                self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["pilot"], "FH-PHOTO-01")
                with self.assertRaises(FileExistsError):
                    main()


class SavedReplies(TestCase):
    def test_failed_attempts_incomplete_answers_and_unknown_spend(self):
        cases = dict(albums=[album("A"), album("B", difficult=True), album("C", api=False)], references=[])
        truth = {"Ax": {"character": "a"}, "Ay": {"kind": "joint"},
                 "Bx": {"character": "a"}, "By": {"kind": "joint"}}
        trial = dict(status="error", usage=dict(input=20, output=0), reserved_usd="0.5")
        responses = [reply("A", frames={"Ay": {"character": "b"}}), reply("B", status="refused", usage=None)]
        external = dict(models=[model("Luna", responses, attempts=[trial]),
                                dict(name="Sol", status="unavailable"), dict(name="Terra", status="incompatible")])
        result = evaluate(cases, truth, external=external)
        spend = result["models"]["Luna"]["spend"]
        self.assertEqual(spend["known_usd"], Decimal("0.00029"))
        self.assertEqual(spend["unknown_cost"], 1)
        self.assertIsNone(spend["total_usd"])
        self.assertIsNone(result["models"]["Sol"]["spend"]["total_usd"])
        blind = result["splits"]["blind"]
        metrics = blind["methods"]["Luna"]["metrics"]["common_api"]
        self.assertEqual(metrics["joint_as_individual"], 1)
        self.assertEqual(metrics["manual_per_100"], 100)
        self.assertEqual(metrics["incomplete"], 2)
        self.assertEqual(metrics["statuses"]["refused"], 1)
        self.assertEqual(metrics["timing"]["p95_seconds"], 1.5)
        self.assertEqual(blind["methods"]["baseline"]["metrics"]["excluded"]["albums"], 1)
        self.assertEqual(blind["methods"]["Luna"]["metrics"]["difficult"]["albums"], 1)

    def test_no_winner_from_blind_and_no_missing_tariff_assumption(self):
        cases = dict(albums=[album("A")], references=[])
        truth = reply("A")["frames"]
        result = evaluate(cases, truth, external={"models": [model("Luna", [reply("A")])]})
        self.assertIsNone(result["selected_external"])
        self.assertIsNone(cost(dict(input=5, output=5), {"input": "1"}))
        with self.assertRaises(ValueError):
            cost(dict(input=1, output=0, cached_input=2), {"input": "1"})

    def test_selection_only_on_tune_and_matching_albums(self):
        cases = dict(albums=[album("A", "tune"), album("B"), album("C")], references=[])
        truth = {**reply("A")["frames"], **reply("B")["frames"]}
        bad = reply("A", frames={"Ax": {"character": "b"}, "Ay": {"kind": "joint"}})
        external = dict(models=[model("Luna", [reply("A"), reply("B")]),
                                model("Sol", [bad, reply("B"), reply("C")])])
        result = evaluate(cases, truth, external=external)
        self.assertEqual(result["selected_external"], "Luna")
        self.assertEqual(result["splits"]["blind"]["cohorts"]["common_api"], ["B"])
        truth["Bx"] = {"character": "b"}
        self.assertEqual(evaluate(cases, truth, external=external)["selected_external"], "Luna")

    def test_invalid_partial_and_saved_group_questions(self):
        a, b = album("A"), album("B")
        b["group"] = a["group"]
        cases = dict(albums=[a, b], references=[])
        truth = {**reply("A")["frames"], **reply("B")["frames"]}
        truth["Ax"]["version"] = "v1"
        rows = [reply("A", frames={"Ax": truth["Ax"], "Ay": truth["Ay"]}),
                reply("B", frames={"Bx": {"character": "invalid"}, "By": truth["By"]})]
        result = evaluate(cases, truth, external={"models": [model("Luna", rows)]})
        report = result["splits"]["blind"]["methods"]["Luna"]
        self.assertEqual(report["albums"]["B"]["invalid"], ["Bx"])
        self.assertEqual(report["metrics"]["all"]["manual_questions"], 1)
        self.assertEqual(report["metrics"]["all"]["saved_questions"], 0)
        rows[1] = reply("B", frames={"Bx": {"character": "a", "version": "v2"}, "By": truth["By"]})
        report = evaluate(cases, truth, external={"models": [model("Luna", rows)]})
        self.assertEqual(report["splits"]["blind"]["methods"]["Luna"]["metrics"]["all"]["unverified_version"], 1)

    def test_partial_group_does_not_claim_a_saved_question(self):
        a, b = album("A"), album("B", api=False)
        b["group"] = a["group"]
        truth = {"Ax": {"character": "a", "version": "v1"}, "Ay": {"kind": "joint"}}
        external = {"models": [model("Sol", [reply("A", frames=truth)])]}
        result = evaluate(dict(albums=[a, b], references=[]), truth, external=external)
        metrics = result["splits"]["blind"]["methods"]["Sol"]["metrics"]["common_api"]
        self.assertEqual(metrics["fully_resolved"]["n"], 1)
        self.assertEqual(metrics["saved_questions"], 0)
        self.assertIsNone(metrics["cost_per_saved_question"])

    def test_unverified_version_cannot_win_or_resolve_a_question(self):
        cases = dict(albums=[album("A", "tune")], references=[])
        truth = reply("A")["frames"]
        guess = reply("A", frames={"Ax": {"character": "a", "version": "v1"}, "Ay": truth["Ay"]})
        external = {"models": [model("Luna", [guess]), model("Sol", [reply("A")])]}
        result = evaluate(cases, truth, external=external)
        self.assertEqual(result["selected_external"], "Sol")
        methods = result["splits"]["tune"]["methods"]
        for name in ("Luna", "Sol"):
            with self.subTest(name=name):
                row = methods[name]["albums"]["A"]
                self.assertTrue(row["manual"])
                self.assertFalse(row["complete"])
                self.assertEqual(methods[name]["metrics"]["all"]["fully_resolved"]["n"], 0)
        self.assertFalse(methods["Luna"]["albums"]["A"]["verified"])
        self.assertTrue(methods["Sol"]["albums"]["A"]["verified"])

    def test_unallocated_probe_cost_excludes_unknown_total_from_selection(self):
        cases = dict(albums=[album("A", "tune")], references=[])
        truth = {"Ax": {"character": "a", "version": "v1"}, "Ay": {"kind": "joint"}}
        probe = dict(status="error", reserved_usd="0.1")
        external = {"models": [model("Luna", [reply("A", frames=truth)], attempts=[probe])]}
        result = evaluate(cases, truth, external=external)
        self.assertIsNone(result["selected_external"])
        metrics = result["splits"]["tune"]["methods"]["Luna"]["metrics"]["all"]
        self.assertIsNone(metrics["cost_per_saved_question"])
        self.assertEqual(metrics["run_cost_per_saved_question"], Decimal("0.00025"))
        self.assertEqual(result["models"]["Luna"]["unallocated"]["unknown_cost"], 1)
        probe["usage"] = dict(input=50, output=0)
        result = evaluate(cases, truth, external=external)
        self.assertEqual(result["selected_external"], "Luna")
        self.assertEqual(result["models"]["Luna"]["spend"]["total_usd"], Decimal("0.00035"))
        self.assertEqual(result["models"]["Luna"]["unallocated"]["total_usd"], Decimal("0.00010"))

    def test_same_release_does_not_expose_another_albums_versions(self):
        a, b = album("A"), album("B")
        a["candidates"][0].update(versions=["v1"])
        b["candidates"][0].update(release="A1", versions=["v2"], version_articles={})
        ref = reference("A", "a")
        ref["version"] = "v2"
        for item in (a, b):
            item["frames"][0]["copy"] = ref["copy"]
        result = evaluate(dict(albums=[a, b], references=[ref]), {})
        rows = result["splits"]["blind"]["methods"]["baseline"]["albums"]
        self.assertEqual(rows["A"]["frames"]["Ax"], UNSURE)
        self.assertEqual(rows["B"]["frames"]["Bx"], {"character": "a", "version": "v2"})

    def test_joint_reference_and_distinct_release_no_guessing(self):
        a = album("A")
        joint = frame("joint", kind="joint", release="A1", api=True, split="blind")
        a["frames"][0]["copy"] = joint["copy"]
        a["frames"][1]["caption"] = "Арт. SKU-1"
        cases = dict(albums=[a], references=[joint])
        truth = {"Ax": {"kind": "joint"}, "Ay": {"character": "a", "version": "v1"}}
        result = evaluate(cases, truth)["splits"]["blind"]["methods"]["baseline"]
        self.assertEqual(result["albums"]["A"]["frames"], truth)
        self.assertEqual(result["metrics"]["all"]["manual_questions"], 0)
        joint["release"] = "X"
        result = evaluate(cases, truth)["splits"]["blind"]["methods"]["baseline"]
        self.assertEqual(result["albums"]["A"]["frames"]["Ax"], UNSURE)


@skipUnless(find_spec("numpy"), "Synthetic npz checks use the vision environment")
class CachedComparison(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cases = dict(albums=[album("A"), album("B")],
                          references=[reference("A", "a"), reference("A", "b")])
        self.cases["albums"][0]["frames"][0]["caption"] = "SKU-1"
        self.cases["albums"][0]["frames"][1]["caption"] = "Bea"
        self.truth = {"Ax": {"character": "a", "version": "v1"}, "Ay": {"character": "b"},
                      "Bx": {"character": "a", "version": "v1"}, "By": {"kind": "joint"}}

    def cache(self, encoder, query=(1, 0), **changes):
        import numpy as np
        path = self.root / (encoder + "-embeddings.npz")
        data = dict(model=ENCODERS[encoder]["sha"], names=["Aa.jpg", "Ab.jpg", "Ax.jpg", "Ay.jpg"],
                    vectors=np.array([[1, 0], [0, 1], query, [0, 1]], dtype="f"))
        data.update(changes)
        np.savez_compressed(path, **data)
        return path

    def test_cache_version_and_norm_index_checks(self):
        for changed in (dict(model="old"), dict(names=["a"] * 4), dict(query=(0, 0)),
                        dict(query=(float("nan"), 0))):
            path = self.cache("clip", **changed)
            with self.assertRaises(ValueError):
                read_cache(path, "clip", {"Ax.jpg"})

    def test_hybrid_only_pays_for_disputed_album(self):
        for encoder in ENCODERS:
            self.cache(encoder)
        rows = [reply("A"), reply("B", frames={"Bx": self.truth["Bx"], "By": self.truth["By"]})]
        result = evaluate(self.cases, self.truth, self.root, {"models": [model("Luna", rows)]}, "Luna")
        methods = result["splits"]["blind"]["methods"]
        self.assertEqual(methods["hybrid"]["albums"]["A"]["calls"], 0)
        self.assertEqual(methods["hybrid"]["albums"]["B"]["calls"], 1)
        metrics = methods["hybrid"]["metrics"]["all"]
        self.assertEqual(metrics["saved_questions"], 1)
        self.assertEqual(metrics["cost_per_saved_question"], Decimal("0.00025"))
        self.assertEqual(metrics["cost_per_100_albums"], Decimal("0.0125"))
        self.assertEqual(result["resources"]["clip"]["hits"], 4)
        self.assertEqual(result["resources"]["clip"]["requested"], 6)
        self.assertEqual(result["models"]["Luna"]["spend"]["total_usd"], Decimal("0.00050"))

    def test_similarity_without_version_and_disagreement(self):
        a = self.cases["albums"][0]
        a["frames"][0].pop("caption")
        self.cache("clip")
        self.cache("dinov2", query=(0, 1))
        result = evaluate(self.cases, self.truth, self.root)
        methods = result["splits"]["blind"]["methods"]
        self.assertEqual(methods["clip"]["albums"]["A"]["frames"]["Ax"], {"character": "a"})
        self.assertEqual(methods["dinov2"]["albums"]["A"]["frames"]["Ax"], {"character": "b"})
        self.assertEqual(methods["combined"]["albums"]["A"]["frames"]["Ax"], UNSURE)
        self.assertEqual(methods["combined"]["albums"]["B"]["frames"]["Bx"], UNSURE)
        self.assertEqual(methods["clip"]["metrics"]["all"]["foreign"], 0)
        self.assertEqual(methods["dinov2"]["metrics"]["all"]["foreign"], 1)
        self.assertEqual(methods["clip"]["metrics"]["all"]["correct_identity"]["n"], 2)
        self.assertEqual(methods["clip"]["metrics"]["all"]["correct"]["n"], 1)

    def test_hybrid_keeps_conflicting_direct_evidence_for_manual_review(self):
        for encoder in ENCODERS:
            self.cache(encoder)
        a = self.cases["albums"][0]
        a["frames"][0]["caption"] = "Ada и Bea"
        external = {"models": [model("Luna", [reply("A", frames={"Ax": self.truth["Ax"]})])]}
        result = evaluate(self.cases, self.truth, self.root, external, "Luna")
        report = result["splits"]["blind"]["methods"]["hybrid"]
        self.assertEqual(report["albums"]["A"]["frames"]["Ax"], UNSURE)
        self.assertTrue(report["albums"]["A"]["manual"])
        self.assertEqual(report["albums"]["B"]["status"], "missing")
        self.assertIsNone(report["metrics"]["all"]["cost_usd"])
        self.assertEqual(report["metrics"]["all"]["saved_questions"], 0)

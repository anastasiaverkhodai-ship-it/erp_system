"""Run with python3 -B test_export.py from the package stored in ERP."""
from contextlib import contextmanager
import csv
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile
import sys

import export_decisions as conv

ROOT = next(p for p in Path(__file__).resolve().parents
            if (p / "scripts/check_phase13_review_return.py").is_file())
sys.path.insert(0, str(ROOT))
from scripts.check_phase13_review_return import inspect_return, ReturnError


@contextmanager
def exported(records):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        for key, raw in conv.convert(records).items():
            (path / key).write_bytes(raw)
        yield path


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.xlsx = conv.HERE / "review.xlsx"
        self.data = conv.read_book(self.xlsx)

    def test_roundtrip(self):
        with exported(self.data) as kit:
            for name in ("review_manifest.json", "field_review.csv", "evidence_receipt.csv"):
                self.assertEqual((kit/name).read_bytes(), (conv.BASE/name).read_bytes())
            result = inspect_return(ROOT, kit)
        self.assertEqual(result["fields"]["declared"], {"pending": 205})
        self.assertEqual(result["evidence"]["declared"], {"pending": 7})
        self.assertEqual(result["official_generation"], "BLOCKED")
        self.assertFalse(result["approval_written"])
        self.assertFalse(result["signed_identity_verified"])

    def test_fixed_source(self):
        for sheet, address in (("Огляд", "C17"), ("Огляд", "C18"), ("Поля", "J9"),
                               ("Поля", "C212"), ("R12-H", "C11"), ("Поля", "K38")):
            data = conv.read_book(self.xlsx)
            data[sheet][address] = "changed"
            with self.assertRaises(ValueError):
                conv.convert(data)

    def test_duplicate(self):
        self.data["Поля"]["B14"] = self.data["Поля"]["B13"]
        with self.assertRaises(ValueError):
            conv.convert(self.data)

    def test_authority_cannot_be_substituted(self):
        self.data["R12-H"]["B8"] = "ISSUER_ID"
        with self.assertRaises(ValueError):
            conv.convert(self.data)

    def test_unknown_decision(self):
        self.data["Поля"]["D10"] = "closed"
        with self.assertRaises(ValueError):
            conv.convert(self.data)

    def test_date_order(self):
        self.data["Поля"].update(E10="2026-07-17", F10="2026-07-16")
        with self.assertRaises(ValueError):
            conv.convert(self.data)

    def test_dates_are_iso(self):
        self.data["Поля"]["E10"] = "2026-02-29"
        with self.assertRaises(ValueError):
            conv.convert(self.data)

    def test_invalid_fingerprint(self):
        self.data["R12-H"]["H9"] = "abc"
        with self.assertRaises(ValueError):
            conv.convert(self.data)

    def test_formula_text(self):
        self.data["Поля"]["G10"] = "=1+1"
        with self.assertRaises(ValueError):
            conv.convert(self.data)

    def test_unsigned_decision_does_not_count_as_verified(self):
        self.data["Поля"]["D8"] = "approve"
        self.data["R12-H"]["D9"] = "approve"
        with exported(self.data) as kit:
            result = inspect_return(ROOT, kit)
        self.assertIn("signed_decision_sha256", result["fields"]["needs_correction"]["d1:header:HZ"])
        self.assertIn("document_sha256", result["evidence"]["needs_correction"]["ISSUER_ID"])
        self.assertFalse(result["approval_written"])

    def test_edited_immutable_csv_fails_standard_checker(self):
        with exported(self.data) as kit:
            path = kit / "field_review.csv"
            path.write_bytes(path.read_bytes().replace(b"J0510111", b"J0510611", 1))
            with self.assertRaises(ReturnError):
                inspect_return(ROOT, kit)

    def test_notes_preserved_by_id_after_sort(self):
        first = self.data["Поля"]
        first["G8"] = "Потрібне уточнення редакції"
        for col in "BCDEFGHIJK":
            a, b = col + "8", col + "212"
            first[a], first[b] = first.get(b, ""), first.get(a, "")
        csv_data = conv.convert(self.data)["field_review.csv"]
        rows = list(csv.DictReader(StringIO(csv_data.decode("utf-8-sig"))))
        self.assertEqual(rows[0]["legal_reason_and_exceptions"], "Потрібне уточнення редакції")
        self.assertFalse(rows[-1]["legal_reason_and_exceptions"])

    def test_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileExistsError):
                conv.export(self.xlsx, Path(tmp))

    def test_formula_in_workbook_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "changed.xlsx"
            with ZipFile(self.xlsx) as src, ZipFile(target, "w") as dst:
                found = False
                for item in src.namelist():
                    raw = src.read(item)
                    if item.startswith("xl/worksheets/") and item.endswith(".xml"):
                        root = conv.ET.fromstring(raw)
                        cell = root.find(".//{*}c[@r='D8']")
                        if cell is not None:
                            conv.ET.SubElement(cell, "f").text = "1+1"
                            raw = conv.ET.tostring(root, encoding="utf-8")
                            found = True
                    dst.writestr(item, raw)
            self.assertTrue(found)
            with self.assertRaises(ValueError):
                conv.read_book(target)


    def test_signed_scope_template_is_unassigned_and_complete(self):
        template = conv.json.loads((conv.HERE / "review_decision_template.json").read_bytes())
        self.assertTrue(template["template_only"])
        self.assertFalse(template["approval"])
        self.assertFalse(template["decisions"])
        self.assertFalse(any(template["reviewer"].values()))
        scope = template["scope"]
        self.assertEqual(scope["reviewed_code_commit"], conv.RELEASE)
        self.assertEqual(scope["source_manifest_sha256"], conv.MANIFEST)
        self.assertFalse(scope["company_id"])
        self.assertFalse(scope["income_months"])
        self.assertEqual(set(scope["mapping_review_ids"]),
                         {self.data["Поля"][f"B{i}"] for i in range(8, 213)})
        self.assertEqual({self.data["R12-H"][f"B{i}"] for i in range(8, 15)},
                         set(scope["r12h_evidence_ids"]))
        decision = (conv.HERE / "decision.html").read_text(encoding="utf-8")
        self.assertIn(conv.RELEASE, decision)
        self.assertIn(conv.MANIFEST, decision)

    def test_guide_covers_every_id_and_flags_only_known_exceptions(self):
        guide = (conv.HERE / "fields.html").read_text(encoding="utf-8")
        entries = conv.re.findall(r'<details class="field" id="([^"]*)" data-form="([^"]*)" data-tags="([^"]*)"', guide)
        self.assertEqual(len(entries), 205)
        self.assertEqual({i for i, _, _ in entries}, {self.data["Поля"][f"B{n}"] for n in range(8, 213)})
        for i, form, _ in entries:
            self.assertTrue(i.startswith(form + ":"))
        tagged = lambda flag: {i for i, _, tags in entries if flag in tags.split()}
        self.assertEqual(tagged("omitted"), {"d1:rows:T1RXXXXG19", "d1:totals:R01G19", "d5:rows:T1RXXXXG19S"})
        self.assertEqual(tagged("r12"), {"4df:rows:T1RXXXXG03", "4df:rows:T1RXXXXG04",
                                         "4df:rows:T1RXXXXG5", "4df:totals:R01G03"})
        self.assertEqual(len(tagged("conditional")), 34)
        self.assertEqual(len(tagged("historic")), 12)
        self.assertEqual(tagged("review"), set(conv.json.loads((conv.HERE / "source_notes.json").read_bytes())))
        self.assertEqual(len(tagged("review")), 14)
        with (conv.HERE / "evidence_guide.csv").open(encoding="utf-8-sig") as file:
            proof = list(csv.DictReader(file))
        self.assertEqual(len(proof), 7)
        self.assertEqual({r["id"]: r["title"] for r in proof},
                         {self.data["R12-H"][f"B{i}"]: self.data["R12-H"][f"C{i}"] for i in range(8, 15)})
        self.assertTrue(all(all(r.values()) for r in proof))

    def test_pg_links_match_tested_candidate(self):
        final = conv.HERE.parent / "final_candidate"
        with (final / "field_replay.csv").open(encoding="utf-8-sig") as file:
            replay = {r["review_id"]: r for r in csv.DictReader(file)}
        with (final / "cases.csv").open(encoding="utf-8-sig") as file:
            passed = {r["junit_id_sha256"] for r in csv.DictReader(file) if r["status"] == "PASS"}
        self.assertEqual(len(passed), 5934)
        self.assertEqual(len(replay), 205)
        extra = conv.json.loads((final / "retained_4df.json").read_bytes())
        self.assertTrue(extra["isolated"])
        self.assertFalse(extra["production_accessed"])
        self.assertEqual(extra["tested_commit"], conv.RELEASE)
        self.assertEqual(len(extra["cases"]), 40)
        retained = {}
        for case in extra["cases"]:
            self.assertFalse(case["saved"])
            retained.setdefault(case["review_id"], set()).add(case["action"] + " " + case["sqlstate"])
        self.assertEqual(len(retained), 34)
        fields = conv.convert(self.data)["field_review.csv"]
        rows = list(csv.DictReader(StringIO(fields.decode("utf-8-sig"))))
        self.assertEqual(set(replay), {r["review_id"] for r in rows})
        for row in rows:
            key = row["review_id"]
            record = replay[key]
            self.assertEqual(row["candidate_sha256"], record["candidate_sha256"])
            self.assertEqual(record["result"], "PASS")
            junit = set(record["exact_junit_ids_sha256"].split())
            self.assertTrue(junit and junit <= passed, key)
            positive, negative = row["positive_pg_ref"], row["negative_pg_ref"]
            self.assertTrue(positive.startswith("field_replay.csv#" + key + " | "))
            self.assertEqual(record["value_observed"] == "no", "applicable omission only" in positive)
            self.assertIn(record["test"], positive)
            self.assertIn(record["runs"], positive)
            if key in retained:
                self.assertTrue(negative.startswith("retained_4df.json#" + key + " | "))
                self.assertEqual(set(negative.split(" | ")[1].split(", ")), retained[key])
            else:
                self.assertTrue(negative.startswith("field_replay.csv#" + key + " | "))


if __name__ == "__main__":
    unittest.main()

"""Reconcile unsigned ERP field evidence offline. No app, Git or DB imports."""
import argparse
import ast
from collections import Counter, defaultdict
import csv
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import xml.etree.ElementTree as ET


BASE = "docs/normative_evidence/2026_12_08_completion/"
CURRENT = "docs/normative_evidence/2026_12_13_completion/"
TARGET = CURRENT + "independent_review/"
CANDIDATES = BASE + "field_mapping_candidates/"
LEGAL = BASE + "reviewer_legal_boundary/"
EARLIER = BASE + "existing_form_binding/205_existing_implementation_evidence.json"
INTEGRATION = BASE + "reporting_source_integration/"
NATIVE = INTEGRATION + "205_psp_projection_overlay.json"
FORM_COUNTS = {"d1": 46, "4df": 93, "d5": 35, "d6": 31}
ROLES = ("REVIEWER", "ISSUER_ID", "PAYROLL_SOURCE", "CASH_SETTLEMENT", "RECONCILIATION", "MAPPING205", "OPS")
REGISTRY = "app/services/payroll_regulatory_mapping_registry.py"
PERSONNEL = "app/services/payroll_regulatory_personnel_projection.py"
D6_NOTE = "docs/phase13_d6_workplace_evidence_20261212.md"
D6_SEASON = "d6:rows:T1RXXXXG16"
PERSONNEL_KEYS = {
    "d1": {"citizenship", "insured_identity", "first_name", "middle_name", "last_name", "new_workplace",
           "nonfixed_work_time", "primary_employment", "part_time", "income_month", "income_year",
           "gross_accrued", "usc_base", "usc_accrued"},
    "d5": {"citizenship", "person_category", "insured_identity", "first_name", "middle_name", "last_name",
           "event_start", "event_end", "internal_secondary", "transfer", "professional_name", "profession_code",
           "position_name", "event_document", "termination_ground", "workplace_created_on"},
}
REQUIRED = (
    "app/services/payroll_regulatory_report_service.py",
    PERSONNEL,
    D6_NOTE,
    "app/schemas/payroll_d6_evidence.py",
    "app/services/payroll_d6_evidence_service.py",
    "tests/hr/test_payroll_d6_workplace_evidence.py",
    "tests/hr/test_payroll_d6_workplace_evidence_postgresql.py",
    "tests/hr/test_payroll_regulatory_personnel_projection.py",
    "tests/hr/test_payroll_regulatory_personnel_projection_postgresql.py",
)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(content):
    return sha256(content).hexdigest()


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def walk(node):
    if isinstance(node, dict):
        yield node
        for child in node.values():
            yield from walk(child)
    elif isinstance(node, list):
        for child in node:
            yield from walk(child)


def csv_bytes(rows):
    sink = StringIO(newline="")
    writer = csv.DictWriter(sink, fieldnames=list(rows[0]), lineterminator="\n")
    writer.writeheader()
    for row in rows:
        require(not any(str(x).lstrip().startswith(("=", "+", "-", "@")) for x in row.values()),
                "Unsafe spreadsheet prefix in review inputs")
        writer.writerow(row)
    return sink.getvalue().encode("utf-8-sig")


class Sources:
    def __init__(self, root):
        self.root = root.resolve()
        self.current = {}
        self.histories = defaultdict(set)
        self.names = {}

    def path(self, rel):
        require(not Path(rel).is_absolute() and ".." not in Path(rel).parts, f"Non-project path {rel}")
        file = (self.root / rel).resolve()
        require(file.is_relative_to(self.root) and file.is_file(), f"Missing project dependency {rel}")
        return file

    def read(self, rel):
        data = self.path(rel).read_bytes()
        if rel == LEGAL + "source_manifest.json":
            # Never access the original local attachment. Permit redaction of its
            # private workstation path while checking all other metadata.
            obj = json.loads(data)
            obj["user_acceptance_source"]["path"] = "[private attachment omitted]"
            data = canonical(obj)
        self.current[rel] = digest(data)
        return data

    def json(self, rel):
        return json.loads(self.read(rel))

    def pin(self, rel, expected):
        if rel not in self.current:
            self.read(rel)
        if expected != self.current[rel]:
            require(rel.endswith(".py"), f"Document hash mismatch {rel}")
            self.histories[rel].add(expected)

    def locate(self, rel, symbol):
        if rel not in self.names:
            tree = ast.parse(self.read(rel), filename=rel)
            found = defaultdict(list)
            for item in ast.walk(tree):
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    found[item.name].append(item.lineno)
            self.names[rel] = found
        lines = self.names[rel][symbol]
        require(len(lines) == 1, f"Missing or ambiguous source symbol {rel} {symbol}")
        return lines[0]


def verify_public_sources(src, manifest, boundary, normative):
    retained = manifest["retained_primary_source"]
    provisions = {}
    official = {}
    for item in (retained, *manifest["version_sources"]):
        original = item.get("source_html") or item["original"]
        extracted = src.json(item["extraction"]["path"])
        require(extracted["source_sha256"] == original["sha256"], "Detached Order 4 extract")
        by_id = {p["anchor"]: p["text"] for p in extracted["paragraphs"] if p["anchor"]}
        if item is retained:
            for anchor, text in item["paragraphs"].items():
                require(1653 <= int(anchor[1:]) < 1980 and by_id.get(anchor) == text,
                        f"Unverified legal-entity paragraph {anchor}")
            by_id = item["paragraphs"]
        provisions[item["source_id"]] = (item["url"], by_id)
        official[item["source_id"]] = dict(url=item["url"], **original)
    for item in boundary["originals_retained"] + boundary["new_official_sources"]:
        official[item["source_id"]] = dict(url=item.get("url") or item["final_url"],
                                          path=item["path"], sha256=item["sha256"])
    for item in normative:
        src.pin(item["extraction_path"], item["extraction_sha256"])
        data = src.json(item["extraction_path"])
        require(data["source_sha256"] == item["official_original_sha256"] ==
                official[item["source_id"]]["sha256"], "Detached reviewer extract")
        lookup = {p["anchor"]: p["text"] for p in data["paragraphs"] if p["anchor"]}
        for paragraph in item["paragraphs"]:
            require(lookup.get(paragraph["anchor"]) == paragraph["text"], "Reviewer paragraph changed")
    return provisions, official


def verify_forms(src, rows, manifest):
    prov = manifest["official_form_provenance"]
    dps = prov["dps_recorded_metadata"]
    require(src.json(prov["dps_manifest"]["path"]) == dps, "DPS source index changed")
    files = {f["code"]: f for f in dps["files"]}
    workbooks = {f["kind"]: f for f in prov["mof_recorded_metadata"]}
    base = "app/data/payroll_forms/2026_11/"
    schema_sources = src.json(base + "provenance.json")
    for item in schema_sources["files"]:
        src.pin(base + item["file"], item["sha256"])
    common = ET.fromstring(src.read(base + "common_types.xsd").decode("cp1251"))
    ns = "{http://www.w3.org/2001/XMLSchema}"
    season = common.find(f"{ns}complexType[@name='SeazonColumn']/{ns}simpleContent/{ns}extension")
    require(season is not None and season.get("base") == "DGSEAZON", "Changed season type")
    choices = common.findall(f"{ns}simpleType[@name='DGSEAZON']/{ns}restriction/{ns}enumeration")
    require(sorted(c.get("value") for c in choices) == ["1", "2", "3"], "Unverified D6 season codes")
    forms = {}
    for form, count in FORM_COUNTS.items():
        subset = [row for row in rows if row["form"] == form]
        require(len(subset) == count, f"Missing fields for {form}")
        code = subset[0]["form_code"]
        info = subset[0]["physical_contract"]
        xsd, pdf = info["xsd"], info["official_labelled_pdf"]
        require(files[code]["xsd_sha256"] == xsd["sha256"] and files[code]["pdf_sha256"] == pdf["sha256"],
                f"PDF/XSD provenance mismatch {code}")
        root = ET.fromstring(src.read(xsd["path"]).decode("cp1251"))
        bodies = root.findall("{http://www.w3.org/2001/XMLSchema}complexType[@name='DBody']")
        require(len(bodies) == 1, "Expected exactly one DBody")
        elements = list(bodies[0].iter("{http://www.w3.org/2001/XMLSchema}element"))
        attributes = {el.get("name"): el.attrib for el in elements}
        require(len(elements) == len(attributes) == count and set(attributes) == {x["xml_tag"] for x in subset},
                f"Physical XML fields changed {code}")
        if form == "d6":
            require(attributes["T1RXXXXG16"]["type"] == "SeazonColumn", "Changed D6 G16 type")
        contract = src.json(info["path"])["forms"][form]["fields"]
        require(len(contract) == count, f"Physical contract changed {code}")
        book = workbooks[form]
        book_path = str(Path(prov["mof_manifest"]["path"]).parent / book["file"])
        src.pin(book_path, book["sha256"])
        forms[form] = dict(code=code, count=count, xsd=xsd["path"], pdf=pdf["path"],
                           workbook=book_path, workbook_url=book["url"], archive_url=dps["archive_url"])
        for index, row in enumerate(subset):
            ref = row["physical_contract"]
            require(row["form_code"] == code and ref["path"] == info["path"] and
                    ref["official_labelled_pdf"] == pdf and ref["xsd"]["path"] == xsd["path"] and
                    ref["xsd"]["element"] == row["xml_tag"] and
                    ref["xsd"]["attributes"] == attributes[row["xml_tag"]] and
                    ref["json_pointer"] == f"/forms/{form}/fields/{index}" and
                    all(row[key] == value for key, value in contract[index].items()), row["review_id"])
            for cell in row["primary_form_cells"]:
                facts = src.json(cell["source"]["path"])
                require(any(f["cell"] == cell["cell"] and f["text"] == cell["text"] for f in facts),
                        f"Workbook label mismatch {row['review_id']}")
    return forms


def audit_rows(src, baseline, first, second, flat, provisions, r12):
    rows = []
    moved = {}
    for i, (row, old, native, csv_row) in enumerate(zip(baseline, first, second, flat, strict=True)):
        key = row["review_id"]
        require(key == f"{row['form']}:{row['section']}:{row['xml_tag']}", "Inconsistent field identity")
        require(all(row[k] == old[k] == native[k] == csv_row[k]
                    for k in ("review_id", "section", "xml_tag", "key")), f"Misaligned evidence {key}")
        require(row["form"] == old["form"] == native["form"] and
                row["candidate_status"] == old["candidate_status"] == native["baseline_status"] ==
                csv_row["candidate_status"] and row["form_code"] == csv_row["form_code"] and
                row["label"] == csv_row["label"], f"Different candidate {key}")
        status = row["independent_review"]
        require(row["approved_mapping"] is old["approved"] is native["approved"] is status["approved"] is False
                and csv_row["approved_mapping"] == "false" and row["official_generation"] == "BLOCKED"
                and status["status"] == old["independent_review_status"] == native["independent_review"] ==
                csv_row["independent_review"] == "PENDING_APPROVAL" and
                all(status[k] is None for k in ("decided_on", "reviewer", "decision_reference")),
                f"Unexpected independent decision {key}")
        require(row["normative_anchors"] or row["primary_form_cells"], f"No normative locator for {key}")
        require(row["correction"]["anchors"], f"Missing correction reference {key}")
        locators = set()
        for item in walk([row, old]):
            if "anchor" in item and "source_id" in item:
                url, texts = provisions[item["source_id"]]
                require(item["anchor"] in texts and item["url"] == url + "#" + item["anchor"],
                        f"Invalid provision {key}")
            if "path" not in item or "line" not in item:
                continue
            path = item["path"]
            symbol = item.get("symbol") or item["testcase"]
            line = src.locate(path, symbol)
            if line != item["line"] or src.current[path] != item["sha256"]:
                moved[path, symbol] = dict(path=path, symbol=symbol, prior_line=item["line"], current_line=line)
            if path in src.histories:
                locators.add(f"{path}:{line}#{symbol}")
        if native["implementation"]:
            path, symbol = native["implementation"].split(":", 1)
            locators.add(f"{path}:{src.locate(path, symbol)}#{symbol}")
        personnel_scope = ""
        if row["section"] == "rows":
            if row["key"] in PERSONNEL_KEYS.get(row["form"], ()):
                personnel_scope = "CONDITIONAL_CANDIDATE"
            if row["form"] == "d1" and row["key"] == "gender":
                personnel_scope = "SEMANTIC_ONLY_NO_ELECTRONIC_CODE"
            if row["form"] == "d6" and row["key"] != "correction_marker":
                personnel_scope = "NATIVE_ROW_RECONCILIATION"
        if key == D6_SEASON:
            flow = "app/services/payroll_regulatory_d5_d6_workflow.py"
            for name in ("d6_interval_physical_fields", "project_reviewed_d6_physical_candidates"):
                locators.add(f"{flow}:{src.locate(flow, name)}#{name}")
        if personnel_scope:
            symbol = "_" + row["form"]
            locators.add(f"{PERSONNEL}:{src.locate(PERSONNEL, symbol)}#{symbol}")
        dates = row["effective_dates"]
        matrix = dict(review_id=key, form_code=row["form_code"], label=row["label"],
            baseline_pointer=f"/fields/{i}", existing_evidence_pointer=f"/fields/{i}",
            integration_pointer=f"/rows/{i}", candidate_sha256=digest(canonical(row)),
            form_effective_from=dates["form_effective_from"], original_from=dates["first_original_reporting_month"],
            candidate_status=row["candidate_status"], prior_binding=row["erp_binding"]["status"],
            integration_status=native["new_scratch_status"], rule_status=row["governing_rule_status"],
            personnel_scope=personnel_scope,
            baseline_rule_superseded_by=D6_NOTE if key == D6_SEASON else "",
            r12h="DIRECT" if key in r12["affected_fields"] else "RELATED" if key in r12["related_fields"] else "",
            current_code_locators=" | ".join(sorted(locators)), independent_review="PENDING_APPROVAL",
            decision="", applicable_from="", applicable_through="", legal_reason_and_exceptions="",
            positive_pg_ref="", negative_pg_ref="", reviewer_ref="", signed_decision_sha256="")
        rows.append(matrix)
    require(len(rows) == len({x["review_id"] for x in rows}) == 205, "Expected exactly 205 different fields")
    require(Counter(x["r12h"] for x in rows) == {"": 201, "DIRECT": 1, "RELATED": 3},
            "R12-H field scope no longer matches")
    return rows, [moved[key] for key in sorted(moved)]


def compile_bundle(root):
    src = Sources(root)
    m = src.json(CANDIDATES + "source_manifest.json")
    c = src.json(CANDIDATES + "field_candidates.json")
    flat = list(csv.DictReader(StringIO(src.read(CANDIDATES + "field_candidates.csv").decode("utf-8-sig"))))
    scope = src.json(CANDIDATES + "coverage.json")
    r12 = src.json(CANDIDATES + "r12h_review_package.json")
    first = src.json(EARLIER)
    second = src.json(NATIVE)
    validation = src.json(INTEGRATION + "validation.json")
    boundary = src.json(LEGAL + "source_manifest.json")
    evidence = src.json(LEGAL + "r12h_evidence_register.json")
    template = src.json(LEGAL + "review_decision_template.json")
    checks = src.json(LEGAL + "acceptance_checks.json")
    normative = src.json(LEGAL + "normative_paragraphs.json")
    for path in (CANDIDATES + "README.md", LEGAL + "README.md", LEGAL + "acquisition.json",
                 LEGAL + "accounting_law_article8_official_quote.json", LEGAL + "available_channels.json", *REQUIRED):
        src.read(path)
    require(all(x["approved_mapping_count"] == 0 and x["official_generation"] == "BLOCKED"
                for x in (c, first, second)), "New approval or status needs a separate review cycle")
    require(first["baseline_sha256"] == second["baseline_sha256"] == src.current[CANDIDATES + "field_candidates.json"]
            and second["baseline_path"] == CANDIDATES + "field_candidates.json", "Overlay points to another revision")
    require(template["template_only"] and not template["approval"] and not template["decisions"] and
            not template["signed_original_reference"] and not any(template["reviewer"].values()),
            "Use a fresh, unsigned decision template")
    require(evidence["R12_H"] == r12["status"] == "OPEN" and
            evidence["independent_approval"] is r12["independent_approval"] is boundary["independent_approval"] is False,
            "Private evidence or status requires independent reassessment")
    require(tuple(x["id"] for x in evidence["items"]) == ROLES, "Unexpected evidence register")
    for fact in evidence["items"]:
        require(fact["approval"] is False and fact["owner_role"] and fact["requested_evidence"] and
                all(fact[k] is None for k in ("document_id", "document_sha256", "named_owner", "independent_reviewer")),
                "A signed record cannot be turned into an unsigned request")
    for item in walk([c, m, first, r12, checks, boundary]):
        if "path" in item and "sha256" in item:
            if item.get("path") == "[private attachment omitted]":
                continue
            src.pin(item["path"], item["sha256"])
            for case in item.get("testcases", []):
                require(src.locate(item["path"], case["name"]) == case["line"] or item["path"] in src.histories,
                        "Historical test definition changed")
    for path, value in validation["current_source_sha256"].items():
        src.pin(path, value)
    ast_registry = ast.parse(src.read(REGISTRY))
    approvals = [n for n in ast_registry.body if isinstance(n, ast.AnnAssign)
                 and isinstance(n.target, ast.Name) and n.target.id == "APPROVED_MAPPINGS"]
    require(len(approvals) == 1 and ast.literal_eval(approvals[0].value) == (),
            "Mapping registry changed. Reassess, never auto-approve")
    # Keep the prior unsigned packet intact. Bind the new packet to the
    # published source files and the current, still-unapproved code catalog.
    annex_path = CURRENT + "order4_annexes/"
    annex = src.json(annex_path + "manifest.json")
    catalog = src.json("app/data/payroll_forms/2026_11/order4_v11_codes.json")
    require(annex["approved"] is False and len(annex["books"]) == 3 and
            {b["annex"] for b in annex["books"]} == {1, 2, 3} and
            {b["file"]: b["sha256"] for b in annex["books"]} == catalog["source_sha256"] and
            annex["index_sha256"] == catalog["reference_index_sha256"],
            "Unverified Order 4 reference catalog")
    for book in annex["books"]:
        src.pin(annex_path + book["file"], book["sha256"])
    src.pin(annex_path + "rows.csv", annex["index_sha256"])
    for item in ("extended_fields/coverage.csv", "legacy_4df/fields.csv",
                 "conditional_fields/conditional_fields.csv", "r12h_handoff/README.md"):
        src.read(CURRENT + item)
    for service in ("draft_replacement", "legacy_4df"):
        src.read("app/services/payroll_regulatory_" + service + ".py")
    provisions, official = verify_public_sources(src, m, boundary, normative)
    forms = verify_forms(src, c["fields"], m)
    matrix, moves = audit_rows(src, c["fields"], first["fields"], second["rows"], flat, provisions, r12)
    require(scope["forms"] == FORM_COUNTS and scope["candidate_status_counts"] ==
            Counter(row["candidate_status"] for row in matrix), "Stale coverage")
    require(scope["primary_form_label_only_rows"] ==
            [row["review_id"] for row in c["fields"] if not row["normative_anchors"]], "Unverified labels")
    require(sum(bool(r["baseline_rule_superseded_by"]) for r in matrix) == 1, "Missing season correction")
    require(sum(r["personnel_scope"] == "CONDITIONAL_CANDIDATE" for r in matrix) == 30,
            "Candidate personnel fields changed")
    receipts = [dict(id=item["id"], evidence_pointer=f"/items/{index}", owner_role=item["owner_role"],
                     baseline_status=item["status"], assigned_owner_ref="", issuer_authority_ref="",
                     private_archive_ref="", document_sha256="", scope_and_dates="", verification_ref="",
                     reviewer_ref="", decision="", signed_decision_sha256="")
                for index, item in enumerate(evidence["items"])]
    outputs = {"field_review.csv": csv_bytes(matrix), "evidence_receipt.csv": csv_bytes(receipts)}
    index = dict(historical_rule_exceptions={D6_SEASON: D6_NOTE}, schema="ERP_UNSIGNED_REVIEW_V1", baseline_date="2026-12-08", office_scope=c["scope"],
        prepared_for="2026-12-13", forms=forms, field_count=len(matrix), pending_independent_review=len(matrix),
        primary_form_label_only=len(scope["primary_form_label_only_rows"]), approval_count=0, official_generation="BLOCKED",
        r12h="OPEN", r12h_requirements=len(receipts), postgres_executed_by_this_check=False,
        originals=official, normalized_source=LEGAL + "source_manifest.json",
        baseline=CANDIDATES + "field_candidates.json", existing_evidence=EARLIER, integration=NATIVE,
        receipt_register=LEGAL + "r12h_evidence_register.json",
        signed_decision_template=LEGAL + "review_decision_template.json",
        current_sha256=src.current, historical_sha256={k: sorted(v) for k, v in src.histories.items()},
        symbols_to_review=moves, unsigned_templates_sha256={k: digest(v) for k, v in outputs.items()})
    outputs["review_manifest.json"] = (json.dumps(index, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    return outputs


def verify(root):
    candidate = compile_bundle(root)
    for name, content in candidate.items():
        require((root / TARGET / name).read_bytes() == content, f"Review candidate differs for {name}")
    return digest(candidate["review_manifest.json"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--new-candidate", type=Path,
                        help="Render unsigned copies into a fresh directory. Existing files are never replaced.")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    if args.new_candidate is None:
        print("205 outstanding field decisions, 7 evidence items. Manifest SHA-256", verify(root))
    else:
        generated = compile_bundle(root)
        args.new_candidate.mkdir(exist_ok=False)
        for name, content in generated.items():
            with (args.new_candidate / name).open("xb") as target:
                target.write(content)
        print("Unsigned candidate only. Manifest SHA-256", digest(generated["review_manifest.json"]))


if __name__ == "__main__":
    main()

"""Approved prevention keeps label provenance and survives the real KGX build."""

from __future__ import annotations

import json
from pathlib import Path

import polars as pl
import pytest

from dakp_pipeline import tablassert, translator
from dakp_pipeline.approval_reconciliation import approved_resolved_pairs
from dakp_pipeline.assertions import approved_treats
from dakp_pipeline.assertions.approved_treats import (
    ApprovedTreatsShaper,
    build_approved_treats_rows,
    build_epar_treats_rows,
    build_smpc_treats_rows,
)
from dakp_pipeline.assertions.evidence import DailyMedEvidence, cached_shape_outputs
from dakp_pipeline.assertions.indication_predicates import PREVENTATIVE, TREATS
from dakp_pipeline.assertions.observed_uses import ObservedUsesShaper
from dakp_pipeline.io import schemas
from dakp_pipeline.io.contracts import ArtifactRef, TaskContext
from dakp_pipeline.ner.ner import DiseaseNER, Mention

SET_PREVENTION = "f0000000-0000-4000-8000-000000000001"
SET_TREATMENT = "f0000000-0000-4000-8000-000000000002"
SET_DISCLAIMER = "f0000000-0000-4000-8000-000000000003"
TABLE = "approved_prevention_assertions"


def _evidence() -> DailyMedEvidence:
    return DailyMedEvidence(
        approval_sets={
            "12345": {SET_PREVENTION},
            "12346": {SET_TREATMENT},
            "12347": {SET_DISCLAIMER},
        },
        approval_display={n: f"NDA0{n}" for n in ("12345", "12346", "12347")},
        active_ingredients_by_set={
            s: [("Examplestatin", "UNII:X")]
            for s in (SET_PREVENTION, SET_TREATMENT, SET_DISCLAIMER)
        },
        indication_docs={
            SET_PREVENTION: [
                (f"{SET_PREVENTION}#34067-9", "Indicated for the prevention of stroke.")
            ],
            SET_TREATMENT: [(f"{SET_TREATMENT}#34067-9", "Indicated for treatment of stroke.")],
            SET_DISCLAIMER: [
                (f"{SET_DISCLAIMER}#34067-9", "We do not recommend it to prevent stroke.")
            ],
        },
    )


def _cases() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "nda": ["12345", "12346", "12347"],
            "indication": ["stroke"] * 3,
            "drugname": ["Examplestatin"] * 3,
        }
    )


def _ingredients() -> dict[str, set[str]]:
    return {n: {"Examplestatin"} for n in ("12345", "12346", "12347")}


def test_daily_med_evidence_does_not_fold_across_predicates() -> None:
    """A prevention-only label moves off treats; qualifiers and approval IDs stay scoped."""
    rows = build_approved_treats_rows(_cases(), _evidence(), _ingredients(), {})
    assert len(rows) == 2
    by_predicate = {row["predicate"]: row for row in rows}
    assert by_predicate[PREVENTATIVE]["FDA_regulatory_approvals"] == "NDA012345"
    assert by_predicate[PREVENTATIVE]["supporting_spl_evidence"] == f"dailymed:{SET_PREVENTION}"
    assert by_predicate[TREATS]["FDA_regulatory_approvals"] == "NDA012346"
    assert by_predicate[TREATS]["supporting_spl_evidence"] == f"dailymed:{SET_TREATMENT}"


def test_epar_prevention_does_not_reappear_as_registry_treatment() -> None:
    """MeSH names the area, not a second use; explicit label prose wins for the same product."""
    registry = pl.DataFrame(
        [
            {
                "active_substance": "Examplestatin",
                "therapeutic_area_mesh": "Stroke;Asthma",
                "ema_product_number": "EMEA/H/C/000123",
                "medicine_url": "https://www.ema.europa.eu/en/medicines/human/EPAR/example",
                "therapeutic_indication": "Examplestatin is indicated for prevention of stroke.",
            },
            {
                "active_substance": "Examplestatin",
                "therapeutic_area_mesh": "Stroke",
                "ema_product_number": "EMEA/H/C/000456",
                "medicine_url": "https://www.ema.europa.eu/en/medicines/human/EPAR/other",
                "therapeutic_indication": "",
            },
        ]
    )
    rows = build_approved_treats_rows(
        None,
        DailyMedEvidence(),
        {},
        {},
        ema_registry=registry,
        ner=DiseaseNER(offline=True, gazetteer={"stroke": "disease"}),
    )
    assert {
        (r["object_text"].lower(), r["predicate"], r["FDA_regulatory_approvals"]) for r in rows
    } == {
        ("stroke", PREVENTATIVE, "EMEA/H/C/000123"),
        ("stroke", TREATS, "EMEA/H/C/000456"),
        ("asthma", TREATS, "EMEA/H/C/000123"),
    }


def test_mixed_and_smpc_labels_keep_their_own_predicates() -> None:
    """Shared treatment/prevention targets and SmPC prose produce correctly labeled rows."""
    disease_map = {"migraine": {"curie": "MONDO:M", "name": "migraine", "category": "Disease"}}
    text = "KemSu is indicated for treatment and prevention of migraine."
    frame = pl.DataFrame(
        [
            {
                "active_substance": "Ketamine",
                "therapeutic_area_mesh": "",
                "ema_product_number": "P",
                "medicine_url": "https://example.test/ep",
                "therapeutic_indication": text,
            }
        ]
    )
    mined = {
        "migraine": Mention(
            text="migraine",
            start=text.index("migraine"),
            end=len(text) - 1,
            type="Disease",
            score=0.9,
        )
    }
    rows = build_epar_treats_rows(
        frame, {("ema:P", "indication"): [mined["migraine"]]}, disease_map
    )
    assert {row["predicate"] for row in rows} == {PREVENTATIVE, TREATS}

    section = pl.DataFrame(
        [
            {
                "section_kind": "indications",
                "section_text": text,
                "ema_product_number": "P",
                "document_url": "https://example.test/smpc",
            }
        ]
    )
    rows = build_smpc_treats_rows(
        section, frame, {("smpc:0", "indication"): [mined["migraine"]]}, disease_map
    )
    assert {row["predicate"] for row in rows} == {PREVENTATIVE, TREATS}
    assert all(row["FDA_regulatory_approvals"] == "P" for row in rows)
    assert all(row["supporting_spl_documents"] == "https://example.test/smpc" for row in rows)


def test_prevention_reaches_valid_kgx(
    tmp_path: Path, ctx: TaskContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the shaper, warm-cache refs, real Tablassert builder, and FDA evidence gate."""
    pytest.importorskip("tablassert")
    from tablassert import rs
    from tablassert.biolink import validate_record
    from tablassert.cli import build_pipeline
    from tablassert.progress import PipelineProgress

    monkeypatch.setattr(approved_treats, "load_or_build_dailymed_evidence", lambda *_: _evidence())
    monkeypatch.setattr(approved_treats, "build_drugsfda_ingredient_map", lambda *_: _ingredients())
    monkeypatch.setattr(approved_treats, "find_faers_cases", lambda *_, **__: _cases())
    monkeypatch.chdir(ctx.workdir)
    refs = ApprovedTreatsShaper().transform([], ctx)
    by_table = {ref.uri.stem: ref for ref in refs}
    assert set(by_table) == {"approved_treats_assertions", TABLE}
    assert cached_shape_outputs("shape_approved_treats", [], ctx) == refs
    prevention = schemas.read_table(by_table[TABLE].uri)
    assert prevention["predicate"].to_list() == [PREVENTATIVE]

    (ctx.workdir / ".tablassert" / "store").mkdir(parents=True)
    synonyms = tmp_path / "synonyms.ndjson"
    synonyms.write_text(
        "".join(
            json.dumps(
                {
                    "curie": curie,
                    "preferred_name": name,
                    "names": [name, curie],
                    "types": [category],
                    "taxa": ["NCBITaxon:9606"],
                }
            )
            + "\n"
            for curie, name, category in [
                ("CHEBI:29936", "Examplestatin", "SmallMolecule"),
                ("MONDO:0005098", "stroke", "Disease"),
                ("NCBITaxon:9606", "Homo sapiens", "OrganismTaxon"),
            ]
        ),
        encoding="utf-8",
    )
    fullmap = tmp_path / "fullmap.redb"
    rs.build_fullmap_db(fullmap, [], [synonyms])
    tables = ctx.workdir / "tables"
    tables.mkdir()
    (tables / "approved_treats.yaml").write_text(
        tablassert.table_yaml("approved_treats_assertions")
    )
    (tables / "approved_prevention.yaml").write_text(tablassert.table_yaml(TABLE))
    graph = tmp_path / "graph.yaml"
    graph.write_text(
        tablassert.graph_yaml(
            tables=["tables/approved_treats.yaml", "tables/approved_prevention.yaml"],
            version="prevention",
            fullmap=str(fullmap),
        )
    )
    build_pipeline(graph, PipelineProgress(total_stages=6))
    stem = ctx.workdir / "kgx" / "DRUG_APPROVALS_KP_prevention"
    nodes = translator.read_kgx_jsonl(stem.with_suffix(".nodes.ndjson"))
    edges = translator.read_kgx_jsonl(stem.with_suffix(".edges.ndjson"))
    assert len(edges) == 2
    assert len({edge["id"] for edge in edges}) == 2
    assert {edge["predicate"]: edge["publications"] for edge in edges} == {
        PREVENTATIVE: [f"dailymed:{SET_PREVENTION}"],
        TREATS: [f"dailymed:{SET_TREATMENT}"],
    }
    assert all(validate_record(edge, edge=True) == [] for edge in edges)
    assert translator.validate_kgx(nodes, edges).ok
    preventative = next(edge for edge in edges if edge["predicate"] == PREVENTATIVE)
    assert approved_resolved_pairs([preventative]) == {
        (preventative["subject"], preventative["object"])
    }
    del preventative["publications"]
    assert any(
        problem.code == translator.MISSING_DAILYMED_TREATS_PUBLICATION
        for problem in translator.validate_kgx(nodes, edges).kgx_problems
    )


def test_observed_use_keeps_approval_backed_only_by_prevention(ctx: TaskContext) -> None:
    """Moving a label-backed pair must not change the FAERS predicate or lose its approval."""
    source = ctx.workdir / "cases.parquet"
    _cases().head(1).write_parquet(source)
    approval = ctx.workdir / f"{TABLE}.tsv"
    pl.DataFrame(
        {
            "subject_text": ["Examplestatin"],
            "object_text": ["stroke"],
            "FDA_regulatory_approvals": ["NDA012345"],
        }
    ).write_csv(approval, separator="\t")
    inputs = [
        ArtifactRef(uri=p, blake3=f"b3:{i}", media_type="text/tab-separated-values")
        for i, p in enumerate((source, approval))
    ]
    [ref] = ObservedUsesShaper().transform(inputs, ctx)
    [row] = schemas.read_table(ref.uri).to_dicts()
    assert row["predicate"] == "biolink:applied_to_treat"
    assert row["clinical_approval_status"] == "approved_for_condition"

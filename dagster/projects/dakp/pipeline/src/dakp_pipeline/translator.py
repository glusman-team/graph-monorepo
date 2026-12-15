"""Translator-readiness layer: KGX/Translator contract + legacy-informed regression guardrails.

Flattened from the former ``translator/contract.py`` + ``translator/regression.py`` (US-004);
import-safe and monkeypatchable. Three public entry points:

* :func:`validate` — the lightweight assertion-table contract used by the runner/DAG:
  every public assertion table exists with its declared column contract.
* :func:`validate_kgx` — full KGX/Translator contract validation over the
  node/edge JSONL that Tablassert emits. Since Tablassert is not run in tests, callers
  validate small fixture KGX that mirrors its output. Checks, in order per entity:

  1. **node coverage** — every edge ``subject``/``object`` id exists in the node set;
  2. **required Biolink node fields** — ``id``, ``name``, and a ``category`` list whose
     entries all carry the ``biolink:`` prefix;
  3. **required edge fields** — ``id``, ``subject``, ``predicate``, ``object``, ``category``,
     ``knowledge_level``, ``agent_type``, and provenance (``primary_knowledge_source`` and/or
     ``sources``);
  4. **category/predicate compatibility** — the three DAKP edge families (``treats`` /
     ``applied_to_treat`` / ``contraindicated_in``) with chemical/drug subject categories and
     Disease/PhenotypicFeature object categories, matching ``../DINGO`` ``dakp_rig.yaml``
     ``edge_type_info``, plus the pinned association classes
     (:data:`PINNED_EDGE_CATEGORIES`) every family edge must carry — bare
     ``biolink:Association`` is the signature of a row that escaped the category pin;
  5. **source provenance** — the ``infores:drugapprovals-kp`` chain plus the upstream
     infores required per family (dailymed/faers, or the ``infores:ema`` / ``infores:epar``
     alternative chains for treats, which unions FDA- and EMA-derived rows). A treats edge
     with a numbered U.S. NDA, ANDA, or BLA must also carry a DailyMed publication.

  Problems are returned both as structured :class:`ContractProblem` records (``kgx_problems``)
  and as rendered strings (``problems``) for human-readable reports.
* :func:`check_rows` / :func:`check_assertion_tables` — regression guardrails asserting the
  produced assertion/edge set preserves the three DAKP edge families and their Translator
  provenance semantics — without requiring edge-for-edge equality with the legacy build
  (allowing improved coverage and improved mappings). The invariants are the
  family/provenance/label contracts the legacy DAKP established and the rebuild locks in:

  * ``biolink:preventative_for_condition``: explicit prevention in an approved indication,
    with the same approval, provenance and DailyMed evidence requirements as treatment.
  * ``biolink:treats`` — FDA/EMA-approved condition assertions: ``clinical_approval_status`` is
    ``approved_for_condition`` with DailyMed **and** FAERS upstream (FDA-derived rows),
    ``infores:ema`` upstream (EMA MeSH therapeutic-area registry rows), or ``infores:epar``
    upstream (EPAR indication-mined rows).
  * ``biolink:applied_to_treat`` — FAERS-observed use cross-referenced with the approved-treats
    table: ``clinical_approval_status`` is ``approved_for_condition`` when the pair has an
    approved treatment or prevention counterpart, else ``off_label_use`` (``not_provided`` only in the degraded no-approved-table
    mode) — all biolink-valid ``ClinicalApprovalStatusEnum`` members (the legacy ``observed_use``
    label is not one) — with FAERS as the primary upstream source.
  * ``biolink:contraindicated_in`` — contraindication assertions text-mined from DailyMed SPL
    contraindication sections, with DailyMed upstream.

  Every family aggregates under the DAKP knowledge provider (``infores:drugapprovals-kp``)
  as ``primary_knowledge_source``. Every ``FDA_regulatory_approvals`` token on an FDA-sourced row
  must also be a real FDA drug application number (the EMA/EPAR treats rows carry EMA product
  numbers in the same column and are exempt, exactly as they are from the FDA upstream chain):
  the shapers gate that already, and this is the guardrail that keeps a new writer from
  republishing a FAERS reporter placeholder. A family being *absent* is a coverage concern, not a
  regression violation; :attr:`RegressionReport.families_seen` records which families appeared.
"""

from __future__ import annotations

import gzip
import json
import re
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

import polars as pl
from pydantic import BaseModel, ConfigDict, Field

from dakp_pipeline.assertions.evidence import is_fda_application_number
from dakp_pipeline.assertions.indication_predicates import (
    APPROVED_INDICATION_PREDICATES,
    PREVENTATIVE,
    TREATS,
)
from dakp_pipeline.io import schemas
from dakp_pipeline.io.contracts import ArtifactRef
from dakp_pipeline.logging_setup import logger, stats

# --- Translator provenance constants (match dakp_pipeline.assertions + ../DINGO) ----

INFORES_DAKP = "infores:drugapprovals-kp"
INFORES_DAILYMED = "infores:dailymed"
INFORES_EMA = "infores:ema"
INFORES_EPAR = "infores:epar"
INFORES_FAERS = "infores:faers"
INFORES_CANADA_VIGILANCE = "infores:canada-vigilance"
INFORES_DRUGS_AT_FDA = "infores:drugs-at-fda"
# CDC/NCHS ICD-10-CM Table of Drugs and Chemicals: the non-therapeutic subject screen that gates
# which observed-use edges exist at all (a supporting source, never an upstream of a claim).
INFORES_ICD10CM = "infores:icd10cm"

BIOLINK_PREFIX = "biolink:"

# --- DAKP edge-family + category contract (matches ../DINGO dakp_rig.yaml) ----------

# Ordered tuples (stable emission order for RIG/messages); frozensets for membership.
CHEMICAL_DRUG_CATEGORIES: tuple[str, ...] = (
    "biolink:ChemicalEntity",
    "biolink:SmallMolecule",
    "biolink:MolecularMixture",
    "biolink:ComplexMolecularMixture",
    "biolink:Drug",
)
DISEASE_PHENOTYPE_CATEGORIES: tuple[str, ...] = (
    "biolink:Disease",
    "biolink:PhenotypicFeature",
    "biolink:DiseaseOrPhenotypicFeature",
)
_CHEMICAL_SET = frozenset(CHEMICAL_DRUG_CATEGORIES)
_DISEASE_SET = frozenset(DISEASE_PHENOTYPE_CATEGORIES)

#: The only association classes DAKP edges may carry: exactly the classes
#: :data:`dakp_pipeline.tablassert.OBJECT_CATEGORY_OVERRIDE` pins per object category. A
#: DAKP-family edge on any other class (most damningly bare ``biolink:Association``) means a
#: row escaped the pin — the shape the v1.11.2 35-edge ``GenomicEntity``-object leak shipped
#: with, whose ``prune_to_class`` then nulled every evidence slot into the inlined
#: ``has_supporting_studies`` junk drawer.
PINNED_EDGE_CATEGORIES: tuple[str, ...] = (
    "biolink:EntityToDiseaseAssociation",
    "biolink:EntityToPhenotypicFeatureAssociation",
    "biolink:ChemicalEntityToChemicalEntityAssociation",
)
_PINNED_SET = frozenset(PINNED_EDGE_CATEGORIES)

PREDICATE_TREATS = TREATS
PREDICATE_APPLIED_TO_TREAT = "biolink:applied_to_treat"
PREDICATE_CONTRAINDICATED_IN = "biolink:contraindicated_in"
PREDICATE_HAS_ACTIVE_INGREDIENT = "biolink:has_active_ingredient"


class EdgeFamily(BaseModel):
    """One DAKP edge family: its predicate and the upstream infores it must carry.

    ``alternative_upstream`` lists acceptable UPSTREAM chains beyond canonical
    ``required_upstream``. It never replaces DAKP's own primary provenance: a valid treats edge
    always carries ``infores:drugapprovals-kp`` plus either the FDA
    ``dailymed|faers`` chain, the ``infores:ema`` chain (MeSH therapeutic-area rows), or the
    ``infores:epar`` chain (EPAR indication-mined rows). The Tablassert table-level override
    stamps the union of all upstreams on emitted KGX edges.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    predicate: str
    required_upstream: frozenset[str]
    alternative_upstream: tuple[frozenset[str], ...] = ()


# Insertion order is the canonical family order (treats, applied_to_treat, contraindicated_in).
EDGE_FAMILIES: dict[str, EdgeFamily] = {
    PREDICATE_TREATS: EdgeFamily(
        predicate=PREDICATE_TREATS,
        required_upstream=frozenset({INFORES_DAILYMED, INFORES_FAERS}),
        alternative_upstream=(frozenset({INFORES_EMA}), frozenset({INFORES_EPAR})),
    ),
    PREVENTATIVE: EdgeFamily(
        predicate=PREVENTATIVE,
        required_upstream=frozenset({INFORES_DAILYMED, INFORES_FAERS}),
        alternative_upstream=(frozenset({INFORES_EPAR}),),
    ),
    PREDICATE_APPLIED_TO_TREAT: EdgeFamily(
        predicate=PREDICATE_APPLIED_TO_TREAT,
        required_upstream=frozenset({INFORES_FAERS, INFORES_DAILYMED}),
        # Canada Vigilance observed-use rows carry the Health Canada + DailyMed chain (the
        # corroboration-derived clinical_approval_status is DailyMed-backed, exactly like FAERS).
        alternative_upstream=(frozenset({INFORES_CANADA_VIGILANCE, INFORES_DAILYMED}),),
    ),
    PREDICATE_CONTRAINDICATED_IN: EdgeFamily(
        predicate=PREDICATE_CONTRAINDICATED_IN,
        required_upstream=frozenset({INFORES_DAILYMED}),
        alternative_upstream=(frozenset({INFORES_EPAR}),),
    ),
    # Product composition: every edge cites at least one FDA source -- exactly the sources
    # that contributed to the pair (the post-build provenance pass rescopes the union
    # template; see dakp_pipeline.composition_provenance). A Drugs@FDA-only pair (issue #59)
    # carries the drugs-at-fda chain alone and must not fail the gate for missing DailyMed.
    PREDICATE_HAS_ACTIVE_INGREDIENT: EdgeFamily(
        predicate=PREDICATE_HAS_ACTIVE_INGREDIENT,
        required_upstream=frozenset({INFORES_DAILYMED}),
        alternative_upstream=(
            frozenset({INFORES_DRUGS_AT_FDA}),
            frozenset({INFORES_DAILYMED, INFORES_DRUGS_AT_FDA}),
        ),
    ),
}

# --- required KGX fields -----------------------------------------------------------

REQUIRED_NODE_FIELDS: tuple[str, ...] = ("id", "name", "category")
REQUIRED_EDGE_FIELDS: tuple[str, ...] = (
    "id",
    "subject",
    "predicate",
    "object",
    "category",
    "knowledge_level",
    "agent_type",
)

# --- structured problem codes ------------------------------------------------------

MISSING_NODE_REFERENCE = "missing_node_reference"
MISSING_NODE_FIELD = "missing_node_field"
INVALID_NODE_CATEGORY = "invalid_node_category"
DUPLICATE_NODE_ID = "duplicate_node_id"
MISSING_EDGE_FIELD = "missing_edge_field"
DUPLICATE_EDGE_ID = "duplicate_edge_id"
INVALID_PREDICATE = "invalid_predicate"
INCOMPATIBLE_EDGE_CATEGORY = "incompatible_edge_category"
INCOMPATIBLE_SUBJECT_CATEGORY = "incompatible_subject_category"
INCOMPATIBLE_OBJECT_CATEGORY = "incompatible_object_category"
INVALID_SUPPORTING_STUDIES = "invalid_supporting_studies"
MISSING_PROVENANCE = "missing_provenance"
INVALID_APPROVAL_STATUS = "invalid_approval_status"
INVALID_OBSERVED_APPROVALS = "invalid_observed_approvals"
MISSING_DAILYMED_TREATS_PUBLICATION = "missing_dailymed_treats_publication"

_US_HUMAN_DRUG_APPROVAL = re.compile(r"(?:NDA|ANDA|BLA)[0-9]{6}")
_DAILYMED_PUBLICATION = re.compile(r"dailymed:[A-Za-z0-9-]+")


def _kgx_slot_values(value: Any) -> list[Any]:
    """Tablassert emits singletons as scalars and folded multi-values as lists."""
    return value if isinstance(value, list) else [value]


class ContractProblem(BaseModel):
    """One structured KGX contract violation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    entity_kind: str  # "node" | "edge"
    entity_id: str
    field: str
    message: str

    def render(self) -> str:
        """Human-readable one-liner (used for the legacy ``problems`` string list)."""
        return f"[{self.code}] {self.message}"


class ContractReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ok: bool
    tables: dict[str, dict[str, object]] = Field(default_factory=dict)
    problems: list[str] = Field(default_factory=list)
    kgx_problems: list[ContractProblem] = Field(default_factory=list)


def validate(assertion_refs: list[ArtifactRef]) -> ContractReport:
    """Check each assertion table is present with its declared column contract."""
    report = ContractReport(ok=True)
    found = {ref.uri.stem: ref for ref in assertion_refs}
    for table in schemas.ASSERTION_TABLES:
        expected = schemas.columns_for(table)
        if table not in found:
            report.ok = False
            report.problems.append(f"missing assertion table: {table}")
            continue
        ref = found[table]
        try:
            frame = schemas.read_table(ref.uri)
        except Exception as exc:
            report.ok = False
            report.problems.append(f"unreadable table {table}: {exc}")
            continue
        missing = [c for c in expected if c not in frame.columns]
        report.tables[table] = {"rows": frame.height, "missing_columns": missing}
        stats(
            logger,
            "translator_contract",
            table=table,
            rows=frame.height,
            missing_columns=",".join(missing) if missing else "-",
        )
        if missing:
            report.ok = False
            report.problems.append(f"{table} missing columns: {missing}")
    for problem in report.problems:
        logger.warning("translator_contract: problem = {}", problem)
    stats(logger, "translator_contract", ok=report.ok, problems=len(report.problems))
    return report


# --- KGX loading -------------------------------------------------------------------


def _jsonl_records(handle: Iterable[str]) -> list[dict[str, Any]]:
    """Parse non-empty JSONL lines into records."""
    return [json.loads(line) for line in handle if line.strip()]


def read_kgx_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read a KGX JSONL file (plain ``.jsonl`` or gzipped ``.jsonl.gz``) into records."""
    if path.name.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return _jsonl_records(handle)
    with path.open(encoding="utf-8") as handle:
        return _jsonl_records(handle)


# --- KGX validation ----------------------------------------------------------------


def _as_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _category_set(record: Mapping[str, Any]) -> set[str]:
    """The record's ``category`` entries as a set of strings (empty if malformed)."""
    category = record.get("category")
    if not isinstance(category, list):
        return set()
    return {entry.strip() for entry in category if isinstance(entry, str) and entry.strip()}


def _edge_infores(edge: Mapping[str, Any]) -> set[str]:
    """All infores ids referenced by an edge (primary + sources + upstream chains)."""
    found: set[str] = set()
    primary = _as_str(edge.get("primary_knowledge_source"))
    if primary:
        found.add(primary)
    sources = edge.get("sources")
    if isinstance(sources, list):
        for source in sources:
            if not isinstance(source, Mapping):
                continue
            for key in ("resource_id", "id"):
                resource = _as_str(source.get(key))
                if resource:
                    found.add(resource)
            upstream = source.get("upstream_resource_ids")
            if isinstance(upstream, list):
                found.update(_as_str(entry) for entry in upstream if _as_str(entry))
    return found


def _check_node(
    node: Mapping[str, Any], index: int, seen_ids: set[str], problems: list[ContractProblem]
) -> None:
    entity_id = _as_str(node.get("id")) or f"<node#{index}>"
    node_id = _as_str(node.get("id"))
    if not node_id:
        problems.append(
            ContractProblem(
                code=MISSING_NODE_FIELD,
                entity_kind="node",
                entity_id=entity_id,
                field="id",
                message=f"node {entity_id} missing required field: id",
            )
        )
    elif node_id in seen_ids:
        problems.append(
            ContractProblem(
                code=DUPLICATE_NODE_ID,
                entity_kind="node",
                entity_id=entity_id,
                field="id",
                message=f"duplicate node id: {node_id}",
            )
        )
    else:
        seen_ids.add(node_id)

    if not _as_str(node.get("name")):
        problems.append(
            ContractProblem(
                code=MISSING_NODE_FIELD,
                entity_kind="node",
                entity_id=entity_id,
                field="name",
                message=f"node {entity_id} missing required field: name",
            )
        )

    category = node.get("category")
    if not isinstance(category, list) or not category:
        problems.append(
            ContractProblem(
                code=INVALID_NODE_CATEGORY,
                entity_kind="node",
                entity_id=entity_id,
                field="category",
                message=f"node {entity_id} category must be a non-empty list",
            )
        )
        return
    bad = [
        entry
        for entry in category
        if not (isinstance(entry, str) and entry.startswith(BIOLINK_PREFIX))
    ]
    if bad:
        problems.append(
            ContractProblem(
                code=INVALID_NODE_CATEGORY,
                entity_kind="node",
                entity_id=entity_id,
                field="category",
                message=f"node {entity_id} category entries must use the biolink: prefix: {bad}",
            )
        )


def _check_edge(
    edge: Mapping[str, Any],
    index: int,
    node_index: Mapping[str, Mapping[str, Any]],
    seen_ids: set[str],
    problems: list[ContractProblem],
) -> None:
    entity_id = _as_str(edge.get("id")) or f"<edge#{index}>"
    edge_id = _as_str(edge.get("id"))
    if not edge_id:
        problems.append(
            ContractProblem(
                code=MISSING_EDGE_FIELD,
                entity_kind="edge",
                entity_id=entity_id,
                field="id",
                message=f"edge {entity_id} missing required field: id",
            )
        )
    elif edge_id in seen_ids:
        problems.append(
            ContractProblem(
                code=DUPLICATE_EDGE_ID,
                entity_kind="edge",
                entity_id=entity_id,
                field="id",
                message=f"duplicate edge id: {edge_id}",
            )
        )
    else:
        seen_ids.add(edge_id)

    # Required scalar fields (id already handled above).
    problems.extend(
        ContractProblem(
            code=MISSING_EDGE_FIELD,
            entity_kind="edge",
            entity_id=entity_id,
            field=field_name,
            message=f"edge {entity_id} missing required field: {field_name}",
        )
        for field_name in ("subject", "predicate", "object", "knowledge_level", "agent_type")
        if not _as_str(edge.get(field_name))
    )
    if not _category_set(edge):
        problems.append(
            ContractProblem(
                code=MISSING_EDGE_FIELD,
                entity_kind="edge",
                entity_id=entity_id,
                field="category",
                message=f"edge {entity_id} category must be a non-empty list",
            )
        )

    predicate = _as_str(edge.get("predicate"))
    family = EDGE_FAMILIES.get(predicate)
    if predicate and family is None:
        problems.append(
            ContractProblem(
                code=INVALID_PREDICATE,
                entity_kind="edge",
                entity_id=entity_id,
                field="predicate",
                message=f"edge {entity_id} predicate {predicate!r} is not a DAKP edge family",
            )
        )

    # (1) node coverage + (4) category/predicate compatibility.
    subject = _as_str(edge.get("subject"))
    obj = _as_str(edge.get("object"))
    subject_node = node_index.get(subject) if subject else None
    object_node = node_index.get(obj) if obj else None
    if subject and subject_node is None:
        problems.append(
            ContractProblem(
                code=MISSING_NODE_REFERENCE,
                entity_kind="edge",
                entity_id=entity_id,
                field="subject",
                message=f"edge {entity_id} subject {subject!r} not found in nodes",
            )
        )
    if obj and object_node is None:
        problems.append(
            ContractProblem(
                code=MISSING_NODE_REFERENCE,
                entity_kind="edge",
                entity_id=entity_id,
                field="object",
                message=f"edge {entity_id} object {obj!r} not found in nodes",
            )
        )
    if family is not None:
        if not (_category_set(edge) & _PINNED_SET):
            problems.append(
                ContractProblem(
                    code=INCOMPATIBLE_EDGE_CATEGORY,
                    entity_kind="edge",
                    entity_id=entity_id,
                    field="category",
                    message=f"edge {entity_id} category must be one of the pinned association classes {PINNED_EDGE_CATEGORIES} for {predicate}, "
                    f"not {sorted(_category_set(edge))} (bare biolink:Association means the row escaped the category pin and its evidence slots were pruned into has_supporting_studies)",
                )
            )

        # The junk-drawer half of the leak shape: evidence slots ``prune_to_class`` nulls
        # off the edge are rescued as ``"name=value"`` strings in a supporting-study result
        # ``description``. DAKP's contract is that nothing is ever relocated there — a bare
        # row-reference study is fine, any description is not (matches
        # ``tests/integration/test_kgx_end_to_end.py``).
        studies = edge.get("has_supporting_studies")
        if isinstance(studies, Mapping):
            relocated = sum(
                1
                for study in studies.values()
                if isinstance(study, Mapping)
                for result in (study.get("has_study_results") or [])
                if isinstance(result, Mapping) and str(result.get("description") or "").strip()
            )
            if relocated:
                problems.append(
                    ContractProblem(
                        code=INVALID_SUPPORTING_STUDIES,
                        entity_kind="edge",
                        entity_id=entity_id,
                        field="has_supporting_studies",
                        message=f"edge {entity_id} relocated {relocated} value(s) into has_supporting_studies descriptions — "
                        "evidence slots pruned off the edge into the study junk drawer",
                    )
                )
        if subject_node is not None and not (_category_set(subject_node) & _CHEMICAL_SET):
            problems.append(
                ContractProblem(
                    code=INCOMPATIBLE_SUBJECT_CATEGORY,
                    entity_kind="edge",
                    entity_id=entity_id,
                    field="subject",
                    message=f"edge {entity_id} subject {subject!r} categories are not chemical/drug for {predicate}",
                )
            )
        # Composition is the one family whose object is a CHEMICAL, not a disease.
        expected_object = (
            _CHEMICAL_SET if predicate == PREDICATE_HAS_ACTIVE_INGREDIENT else _DISEASE_SET
        )
        object_label = (
            "chemical/molecular"
            if predicate == PREDICATE_HAS_ACTIVE_INGREDIENT
            else "disease/phenotype"
        )
        if object_node is not None and not (_category_set(object_node) & expected_object):
            problems.append(
                ContractProblem(
                    code=INCOMPATIBLE_OBJECT_CATEGORY,
                    entity_kind="edge",
                    entity_id=entity_id,
                    field="object",
                    message=f"edge {entity_id} object {obj!r} categories are not {object_label} for {predicate}",
                )
            )

    if (
        predicate in APPROVED_INDICATION_PREDICATES
        and any(
            isinstance(value, str) and _US_HUMAN_DRUG_APPROVAL.fullmatch(value)
            for value in _kgx_slot_values(edge.get("regulatory_approvals"))
        )
        and not any(
            isinstance(value, str) and _DAILYMED_PUBLICATION.fullmatch(value)
            for value in _kgx_slot_values(edge.get("publications"))
        )
    ):
        problems.append(
            ContractProblem(
                code=MISSING_DAILYMED_TREATS_PUBLICATION,
                entity_kind="edge",
                entity_id=entity_id,
                field="publications",
                message=f"edge {entity_id} carries a U.S. approval without a DailyMed publication",
            )
        )

    # (5) source provenance: presence, then the per-family infores chain.
    has_primary = bool(_as_str(edge.get("primary_knowledge_source")))
    sources = edge.get("sources")
    has_sources = isinstance(sources, list) and bool(sources)
    if not has_primary and not has_sources:
        problems.append(
            ContractProblem(
                code=MISSING_PROVENANCE,
                entity_kind="edge",
                entity_id=entity_id,
                field="primary_knowledge_source/sources",
                message=f"edge {entity_id} has neither primary_knowledge_source nor sources",
            )
        )
    else:
        infores = _edge_infores(edge)
        if family is not None:
            # DAKP is non-negotiable primary provenance. Alternatives substitute only for the
            # FDA UPSTREAM chain; accepting EMA/EPAR alone would let a third-party edge masquerade
            # as a DAKP family edge merely because it cites an EMA source.
            missing_primary = INFORES_DAKP not in infores
            missing_upstream = family.required_upstream - infores
            has_alternative_upstream = any(
                alternative <= infores for alternative in family.alternative_upstream
            )
            if missing_primary or (missing_upstream and not has_alternative_upstream):
                missing = sorted(
                    ({INFORES_DAKP} if missing_primary else set())
                    | (set(missing_upstream) if not has_alternative_upstream else set())
                )
                problems.append(
                    ContractProblem(
                        code=MISSING_PROVENANCE,
                        entity_kind="edge",
                        entity_id=entity_id,
                        field="sources",
                        message=f"edge {entity_id} missing provenance infores for {predicate}: {missing}",
                    )
                )
        elif INFORES_DAKP not in infores:
            problems.append(
                ContractProblem(
                    code=MISSING_PROVENANCE,
                    entity_kind="edge",
                    entity_id=entity_id,
                    field="primary_knowledge_source",
                    message=f"edge {entity_id} missing DAKP infores {INFORES_DAKP}",
                )
            )


def validate_kgx(
    nodes: Iterable[Mapping[str, Any]], edges: Iterable[Mapping[str, Any]]
) -> ContractReport:
    """Validate KGX node/edge records against the DAKP Translator contract.

    Returns a :class:`ContractReport` whose ``kgx_problems`` carries structured
    :class:`ContractProblem` records and whose ``problems`` carries rendered one-liners.
    """
    node_list = list(nodes)
    edge_list = list(edges)
    problems: list[ContractProblem] = []

    node_index: dict[str, Mapping[str, Any]] = {}
    seen_node_ids: set[str] = set()
    for index, node in enumerate(node_list):
        _check_node(node, index, seen_node_ids, problems)
        node_id = _as_str(node.get("id"))
        if node_id:
            node_index.setdefault(node_id, node)

    from dakp_pipeline.approval_reconciliation import (
        APPROVED,
        OBSERVED,
        approved_resolved_pairs,
        resolved_pair,
    )

    approved_pairs = approved_resolved_pairs(edge_list)
    seen_edge_ids: set[str] = set()
    for index, edge in enumerate(edge_list):
        _check_edge(edge, index, node_index, seen_edge_ids, problems)
        if _as_str(edge.get("predicate")) == OBSERVED:
            for field in (
                "regulatory_approvals",
                "FDA_regulatory_approvals",
                "approval_ids",
                "approvals",
            ):
                if field in edge:
                    entity_id = _as_str(edge.get("id")) or f"<edge#{index}>"
                    problems.append(
                        ContractProblem(
                            code=INVALID_OBSERVED_APPROVALS,
                            entity_kind="edge",
                            entity_id=entity_id,
                            field=field,
                            message=f"edge {entity_id} carries {field} on an observed-use edge",
                        )
                    )
        if (
            edge.get("predicate") == OBSERVED
            and resolved_pair(edge) in approved_pairs
            and edge.get("clinical_approval_status") != APPROVED
        ):
            entity_id = _as_str(edge.get("id")) or f"<edge#{index}>"
            problems.append(
                ContractProblem(
                    code=INVALID_APPROVAL_STATUS,
                    entity_kind="edge",
                    entity_id=entity_id,
                    field="clinical_approval_status",
                    message=f"edge {entity_id} has a resolved treats counterpart but is not {APPROVED}",
                )
            )

    report = ContractReport(
        ok=not problems, kgx_problems=problems, problems=[problem.render() for problem in problems]
    )
    stats(
        logger,
        "kgx_contract",
        level="DEBUG",
        nodes=len(node_list),
        edges=len(edge_list),
        problems=len(problems),
        ok=report.ok,
    )
    return report


# --- legacy-informed regression guardrails -----------------------------------------


class FamilyInvariant(BaseModel):
    """The legacy provenance/label contract one edge family must preserve.

    ``alternative_upstream`` lists acceptable per-row upstream chains BEYOND the canonical
    ``required_upstream``: the treats family unions EMA centrally-authorised rows, which carry
    ``infores:ema`` (MeSH-area rows) or ``infores:epar`` (EPAR indication-mined rows) instead of
    the FDA ``dailymed|faers`` chain; the contraindicated-in family unions EU SmPC rows, which
    carry ``infores:epar`` (SmPC section-mined rows) instead of the DailyMed chain.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    predicate: str
    required_upstream: frozenset[str]
    clinical_approval_status: frozenset[str] | None  # allowed values, or None when unconstrained
    knowledge_level: str | None
    alternative_upstream: tuple[frozenset[str], ...] = ()


# Insertion order is the canonical family order.
FAMILY_INVARIANTS: dict[str, FamilyInvariant] = {
    PREDICATE_TREATS: FamilyInvariant(
        predicate=PREDICATE_TREATS,
        required_upstream=frozenset({INFORES_DAILYMED, INFORES_FAERS}),
        clinical_approval_status=frozenset({"approved_for_condition"}),
        knowledge_level="knowledge_assertion",
        alternative_upstream=(frozenset({INFORES_EMA}), frozenset({INFORES_EPAR})),
    ),
    PREVENTATIVE: FamilyInvariant(
        predicate=PREVENTATIVE,
        required_upstream=frozenset({INFORES_DAILYMED, INFORES_FAERS}),
        clinical_approval_status=frozenset({"approved_for_condition"}),
        knowledge_level="knowledge_assertion",
        alternative_upstream=(frozenset({INFORES_EPAR}),),
    ),
    # applied_to_treat: approved_for_condition (approved indication counterpart) / off_label_use (none) /
    # not_provided (no approved-treats table to check against — degraded mode).
    PREDICATE_APPLIED_TO_TREAT: FamilyInvariant(
        predicate=PREDICATE_APPLIED_TO_TREAT,
        required_upstream=frozenset({INFORES_FAERS}),
        clinical_approval_status=frozenset(
            {"approved_for_condition", "off_label_use", "not_provided"}
        ),
        knowledge_level="statistical_association",
        alternative_upstream=(frozenset({INFORES_CANADA_VIGILANCE, INFORES_DAILYMED}),),
    ),
    PREDICATE_CONTRAINDICATED_IN: FamilyInvariant(
        predicate=PREDICATE_CONTRAINDICATED_IN,
        required_upstream=frozenset({INFORES_DAILYMED}),
        clinical_approval_status=None,
        knowledge_level="knowledge_assertion",
        # EU SmPC rows carry the infores:epar chain (approved_treats' EMA conventions).
        alternative_upstream=(frozenset({INFORES_EPAR}),),
    ),
    # No clinical_approval_status: composition is a property of the product, not of an indication.
    # Rows name exactly their contributing FDA source(s) since the shaper tracks contributors,
    # so any non-empty subset is valid; an edge with no FDA source at all still fails.
    PREDICATE_HAS_ACTIVE_INGREDIENT: FamilyInvariant(
        predicate=PREDICATE_HAS_ACTIVE_INGREDIENT,
        required_upstream=frozenset({INFORES_DAILYMED}),
        clinical_approval_status=None,
        knowledge_level="knowledge_assertion",
        alternative_upstream=(
            frozenset({INFORES_DRUGS_AT_FDA}),
            frozenset({INFORES_DAILYMED, INFORES_DRUGS_AT_FDA}),
        ),
    ),
}

EXPECTED_FAMILIES: tuple[str, ...] = (
    PREDICATE_TREATS,
    PREVENTATIVE,
    PREDICATE_APPLIED_TO_TREAT,
    PREDICATE_CONTRAINDICATED_IN,
    PREDICATE_HAS_ACTIVE_INGREDIENT,
)


class RegressionViolation(BaseModel):
    """One invariant broken by one or more rows of a family."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    family: str
    invariant: str
    message: str


class RegressionReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ok: bool
    families_seen: list[str] = Field(default_factory=list)
    row_count: int = 0
    violations: list[RegressionViolation] = Field(default_factory=list)


class _Offender(BaseModel):
    """Mutable per-(family, invariant) aggregation bucket."""

    model_config = ConfigDict(extra="forbid")

    count: int
    example: str


def _record(
    offenders: dict[tuple[str, str], _Offender], family: str, invariant: str, message: str
) -> None:
    """Aggregate one offending row into a per-(family, invariant) count + first example."""
    key = (family, invariant)
    bucket = offenders.get(key)
    if bucket is None:
        offenders[key] = _Offender(count=1, example=message)
    else:
        bucket.count += 1


def check_rows(rows: Iterable[Mapping[str, object]]) -> RegressionReport:
    """Check family/provenance/label invariants over normalized assertion rows (pure).

    Rows whose predicate is not a DAKP family are ignored (out of scope). Violations are
    aggregated per ``(family, invariant)`` with an offending-row count and one example.
    """
    families_seen: set[str] = set()
    offenders: dict[tuple[str, str], _Offender] = {}
    row_count = 0

    for row in rows:
        row_count += 1
        predicate = str(row.get("predicate") or "").strip()
        invariant = FAMILY_INVARIANTS.get(predicate)
        if invariant is None:
            continue
        families_seen.add(predicate)

        primary = str(row.get("primary_knowledge_source") or "").strip()
        if primary != INFORES_DAKP:
            _record(
                offenders,
                predicate,
                "primary_knowledge_source",
                f"expected {INFORES_DAKP!r}, got {primary!r}",
            )

        upstream = {
            token for token in str(row.get("upstream_resource_ids") or "").split("|") if token
        }
        alternative = any(chain <= upstream for chain in invariant.alternative_upstream)
        missing = sorted(invariant.required_upstream - upstream)
        if missing and not alternative:
            _record(
                offenders, predicate, "upstream_provenance", f"missing upstream infores {missing}"
            )

        # Real FDA application numbers only. The EMA/EPAR treats rows put EMA product numbers
        # (``EMEA/H/C/000123``) in the same column by design, so they are exempt exactly as they are
        # from the FDA upstream chain above. An EMPTY cell is not a violation: a FAERS ``nda_num``
        # no register resolves contributes nothing (see
        # :func:`~dakp_pipeline.assertions.evidence.is_fda_application_number`), and the edge keeps
        # its case count and quarter URLs.
        if not alternative:
            for token in (
                token
                for token in str(row.get("FDA_regulatory_approvals") or "").split("|")
                if token
            ):
                if not is_fda_application_number(token):
                    _record(
                        offenders,
                        predicate,
                        "regulatory_approvals",
                        f"{token!r} is not an FDA drug application number",
                    )
                    break

        if invariant.clinical_approval_status is not None:
            status = str(row.get("clinical_approval_status") or "").strip()
            if status not in invariant.clinical_approval_status:
                _record(
                    offenders,
                    predicate,
                    "clinical_approval_status",
                    f"expected one of {sorted(invariant.clinical_approval_status)}, got {status!r}",
                )

        if invariant.knowledge_level is not None:
            knowledge_level = str(row.get("knowledge_level") or "").strip()
            if knowledge_level != invariant.knowledge_level:
                _record(
                    offenders,
                    predicate,
                    "knowledge_level",
                    f"expected {invariant.knowledge_level!r}, got {knowledge_level!r}",
                )

    violations = [
        RegressionViolation(
            family=family, invariant=invariant, message=f"{bucket.count} row(s): {bucket.example}"
        )
        for (family, invariant), bucket in sorted(offenders.items())
    ]
    return RegressionReport(
        ok=not violations,
        families_seen=sorted(families_seen),
        row_count=row_count,
        violations=violations,
    )


def _iter_assertion_rows(path: Path) -> Iterator[Mapping[str, object]]:
    """Stream one assertion table's rows as dicts in bounded memory.

    The table (TSV — the on-disk form of every DAKP assertion table — or a parquet interim) is
    scanned lazily and collected in batches via the streaming engine, so row values are
    identical to :func:`~dakp_pipeline.io.schemas.read_table` — only the materialization
    strategy differs.
    """
    scan = pl.scan_parquet(path) if path.suffix == ".parquet" else pl.scan_csv(path, separator="\t")
    for batch in scan.collect_batches():
        yield from batch.iter_rows(named=True)


def check_assertion_tables(refs: list[ArtifactRef]) -> RegressionReport:
    """Run :func:`check_rows` over every DAKP assertion table found among ``refs``.

    Tables stream one at a time (:func:`_iter_assertion_rows`) and the per-table row streams
    chain lazily into ``check_rows``, so the full row set is never materialized as one Python
    list — the production FAERS-derived tables can carry millions of rows. The checks are
    row-local (only the per-(family, invariant) offender aggregation is global state), so
    per-table streaming is semantically identical to the former whole-list read.
    """

    def rows() -> Iterator[Mapping[str, object]]:
        for ref in refs:
            if ref.uri.stem not in schemas.ASSERTION_TABLES:
                continue
            yield from _iter_assertion_rows(ref.uri)

    report = check_rows(rows())
    stats(
        logger,
        "translator_regression",
        rows_checked=report.row_count,
        families_seen=",".join(report.families_seen) if report.families_seen else "-",
        violations=len(report.violations),
        ok=report.ok,
    )
    for violation in report.violations:
        logger.warning(
            "translator_regression: violation = {} / {}", violation.family, violation.invariant
        )
    return report


__all__ = [
    "BIOLINK_PREFIX",
    "CHEMICAL_DRUG_CATEGORIES",
    "DISEASE_PHENOTYPE_CATEGORIES",
    "DUPLICATE_EDGE_ID",
    "DUPLICATE_NODE_ID",
    "EDGE_FAMILIES",
    "EXPECTED_FAMILIES",
    "FAMILY_INVARIANTS",
    "INCOMPATIBLE_EDGE_CATEGORY",
    "INCOMPATIBLE_OBJECT_CATEGORY",
    "INCOMPATIBLE_SUBJECT_CATEGORY",
    "INFORES_DAILYMED",
    "INFORES_DAKP",
    "INFORES_EMA",
    "INFORES_EPAR",
    "INFORES_FAERS",
    "INFORES_ICD10CM",
    "INVALID_NODE_CATEGORY",
    "INVALID_PREDICATE",
    "INVALID_SUPPORTING_STUDIES",
    "MISSING_EDGE_FIELD",
    "MISSING_NODE_FIELD",
    "MISSING_NODE_REFERENCE",
    "MISSING_PROVENANCE",
    "PINNED_EDGE_CATEGORIES",
    "PREDICATE_APPLIED_TO_TREAT",
    "PREDICATE_CONTRAINDICATED_IN",
    "PREDICATE_HAS_ACTIVE_INGREDIENT",
    "PREDICATE_TREATS",
    "REQUIRED_EDGE_FIELDS",
    "REQUIRED_NODE_FIELDS",
    "ContractProblem",
    "ContractReport",
    "EdgeFamily",
    "FamilyInvariant",
    "RegressionReport",
    "RegressionViolation",
    "check_assertion_tables",
    "check_rows",
    "read_kgx_jsonl",
    "validate",
    "validate_kgx",
]

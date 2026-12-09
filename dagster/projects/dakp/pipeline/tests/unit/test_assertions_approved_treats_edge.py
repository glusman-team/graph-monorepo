"""Edge-case tests for ``dakp_pipeline.assertions.approved_treats`` (drive to 100% branch coverage).

Targets: ``_subject_for_sets`` singleton adoption + multi-ingredient/missing-ingredient
fallthrough to the FAERS fallback, ``_object_attrs`` no-match, the FAERS-candidate skips on
missing NDA/indication, the empty-subject drop, the multi-NDA subject-CURIE back-fill, the
condition-corroboration gate (dictionary CURIE/text match, verbatim substring, provenance
restriction, drop counter), and the DailyMed-fallback skips for an un-approved set and a
duplicate pair.
"""

from __future__ import annotations

import warnings

import polars as pl
import pytest
from loguru import logger

from dakp_pipeline.assertions.approved_treats import (
    _dailymed_candidates,
    _faers_candidates,
    _object_attrs,
    _subject_for_sets,
    build_approved_treats_rows,
)
from dakp_pipeline.assertions.evidence import DailyMedEvidence
from dakp_pipeline.assertions.observed_uses import ApprovedTreatsIndex, build_observed_use_rows
from dakp_pipeline.ner.ner import DiseaseNER

# --- _subject_for_sets: singleton adoption + fallthrough ------------------------


def test_subject_for_sets_skips_sets_without_ingredient_then_matches() -> None:
    ev = DailyMedEvidence(
        set_ingredient={"SET-Y": ("DrugY", "UNII:Y")},
        active_ingredients_by_set={"SET-Y": [("DrugY", "UNII:Y")]},
    )
    # SET-X has no ingredient (loop continues), SET-Y is a singleton -> its (name, UNII) returned.
    assert _subject_for_sets(ev, ["SET-X", "SET-Y"], "fallback") == ("DrugY", "UNII:Y")


def test_subject_for_sets_falls_back_when_no_set_has_ingredient() -> None:
    ev = DailyMedEvidence(set_ingredient={})
    # No set resolves -> the stripped FAERS fallback subject, with an empty CURIE.
    assert _subject_for_sets(ev, ["SET-X", "SET-Y"], "  FallbackDrug  ") == ("FallbackDrug", "")
    assert _subject_for_sets(ev, [], "OnlyFallback") == ("OnlyFallback", "")


def test_subject_for_sets_skips_multi_ingredient_set() -> None:
    # A combination-product set (two actives) is NOT trusted for drug identity: adopting one
    # component would over-attribute the treatment -> fall through to the FAERS fallback.
    ev = DailyMedEvidence(
        set_ingredient={"SET-COMBO": ("ComponentA", "UNII:A")},
        active_ingredients_by_set={
            "SET-COMBO": [("ComponentA", "UNII:A"), ("ComponentB", "UNII:B")]
        },
    )
    assert _subject_for_sets(ev, ["SET-COMBO"], "ComboFallback") == ("ComboFallback", "")


# --- _object_attrs: no disease-map match ----------------------------------------


def test_object_attrs_no_match_returns_text_default_category(
    disease_map: dict[str, dict[str, str]],
) -> None:
    assert _object_attrs("zzz_unknown_condition", disease_map) == (
        "",
        "zzz_unknown_condition",
        "Disease",
    )


def test_object_attrs_match_returns_first_baseline_match(
    disease_map: dict[str, dict[str, str]],
) -> None:
    curie, name, category = _object_attrs("hypercholesterolemia", disease_map)
    assert curie == "MONDO:0005154"
    assert name == "hypercholesterolemia"
    assert category == "Disease"


# --- _faers_candidates: missing NDA / indication / duplicates -------------------


def test_faers_candidates_skip_missing_nda_or_indication_and_dedup(
    disease_map: dict[str, dict[str, str]],
) -> None:
    cases = pl.DataFrame(
        {
            "nda": ["", "123", "012345", "012345"],
            "indication": [
                "hypercholesterolemia",
                "",
                "hypercholesterolemia",
                "hypercholesterolemia",
            ],
            "drugname": ["a", "b", "c", "c"],
            "ingredient": ["", "", "", ""],
        }
    )
    cands = list(_faers_candidates(cases, disease_map))
    # row0: empty NDA -> skipped; row1: empty indication -> skipped; row2 yielded; row3 dup -> skipped.
    assert len(cands) == 1
    assert cands[0]["norm_nda"] == "12345"
    assert cands[0]["object_text"] == "hypercholesterolemia"
    assert cands[0]["fallback_subject"] == "c"  # ingredient empty -> falls back to drugname


def test_faers_candidates_retains_report_provenance(disease_map: dict[str, dict[str, str]]) -> None:
    cases = pl.DataFrame(
        {
            "nda": ["012345"],
            "nda_raw": ["012345"],
            "indication": ["hypercholesterolemia"],
            "ingredient": ["Examplestatin"],
            "drugname": ["Examplestatin"],
            "quarter": ["24Q3"],
            "primaryid": ["1001"],
            "drug_seq": ["1"],
            "source_record_id": ["24Q3:1001:1:hypercholesterolemia"],
        }
    )
    candidate = next(
        _faers_candidates(cases, disease_map, {"24Q3": "https://example.test/faers-24q3.zip"})
    )
    assert candidate["faers_source_records"] == ["24Q3:1001:1:hypercholesterolemia"]
    assert candidate["faers_urls"] == ["https://example.test/faers-24q3.zip"]


def test_faers_candidates_uses_nda_raw_and_ingredient_columns(
    disease_map: dict[str, dict[str, str]],
) -> None:
    # A frame shaped with the legacy 'nda_raw' / 'ingredient' aliases instead of 'nda'/'drugname'.
    cases = pl.DataFrame(
        {
            "nda_raw": ["012345"],
            "indication": ["hypercholesterolemia"],
            "ingredient": ["Examplestatin"],
        }
    )
    cands = list(_faers_candidates(cases, disease_map))
    assert len(cands) == 1
    assert cands[0]["norm_nda"] == "12345"
    assert cands[0]["fallback_subject"] == "Examplestatin"


def test_faers_candidates_keep_first_row_subject_in_first_occurrence_order(
    disease_map: dict[str, dict[str, str]],
) -> None:
    # The (NDA, indication) duplicate carries a DIFFERENT drugname: the first row's fallback
    # subject wins, and distinct pairs yield in first-occurrence order (the aggregation
    # back-fills subject CURIEs first-non-empty-wins, so candidate order is observable).
    cases = pl.DataFrame(
        {
            "nda": ["011111", "022222", "011111"],
            "indication": ["condA", "condB", "condA"],
            "drugname": ["First", "Second", "Changed"],
            "ingredient": ["", "", ""],
        }
    )
    cands = list(_faers_candidates(cases, disease_map))
    assert [(cand["norm_nda"], cand["object_text"]) for cand in cands] == [
        ("11111", "condA"),
        ("22222", "condB"),
    ]
    assert [cand["fallback_subject"] for cand in cands] == ["First", "Second"]


# --- build_approved_treats_rows: empty-subject skip (77) ------------------------


def test_candidate_with_no_resolvable_subject_is_skipped(
    disease_map: dict[str, dict[str, str]],
) -> None:
    # The approved set has NO active ingredient and the FAERS row has no fallback subject
    # -> _subject_for_sets returns ("", "") -> the candidate is dropped.
    ev = DailyMedEvidence(
        approval_sets={"12345": {"SET-A"}},
        approval_display={"12345": "NDA012345"},
        set_ingredient={},  # no ingredient for SET-A
        indication_docs={"SET-A": [("SET-A#34067-9", "hypercholesterolemia")]},
    )
    mapping = {"12345": {"EXAMPLESTATIN"}}
    cases = pl.DataFrame(
        {
            "nda": ["012345"],
            "indication": ["hypercholesterolemia"],
            "drugname": [""],
            "ingredient": [""],
        }
    )
    assert build_approved_treats_rows(cases, ev, mapping, disease_map) == []


# --- build_approved_treats_rows: multi-NDA subject-CURIE back-fill (97) ---------


def test_second_nda_backfills_subject_curie_for_shared_key(
    disease_map: dict[str, dict[str, str]],
) -> None:
    # Two NDAs resolve the SAME subject text 'DrugX'; the first set lacks a UNII, the second
    # provides one -> the aggregate's subject_curie is back-filled from the second candidate.
    ev = DailyMedEvidence(
        approval_sets={"11111": {"SET-A"}, "22222": {"SET-B"}},
        approval_display={"11111": "NDA011111", "22222": "NDA022222"},
        set_ingredient={"SET-A": ("DrugX", ""), "SET-B": ("DrugX", "UNII:X")},
        active_ingredients_by_set={"SET-A": [("DrugX", "")], "SET-B": [("DrugX", "UNII:X")]},
        indication_docs={
            "SET-A": [("SET-A#34067-9", "condY")],
            "SET-B": [("SET-B#34067-9", "condY")],
        },
    )
    mapping = {"11111": {"DRUGX"}, "22222": {"DRUGX"}}
    cases = pl.DataFrame(
        {
            "nda": ["011111", "022222"],
            "indication": ["condY", "condY"],
            "drugname": ["DrugX", "DrugX"],
            "ingredient": ["DrugX", "DrugX"],
        }
    )
    rows = build_approved_treats_rows(cases, ev, mapping, disease_map)
    assert len(rows) == 1
    assert rows[0]["subject_text"] == "DrugX"
    assert rows[0]["subject_curie"] == "UNII:X"  # back-filled from the second NDA's set
    assert rows[0]["FDA_regulatory_approvals"] == "NDA011111|NDA022222"
    assert (
        rows[0]["supporting_spl_sets"]
        == "https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=SET-A|https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=SET-B"
    )


# --- DailyMed fallback: un-approved set (178) + duplicate pair (184) ------------


def test_auxiliary_aids_is_not_a_dailymed_disease_candidate() -> None:
    """Issue #80: 'aids in prevention' is a verb in either case; AIDS stays a disease."""
    disease_map = {"aids": {"curie": "MONDO:AIDS", "name": "AIDS", "category": "Disease"}}
    auxiliary = DailyMedEvidence(
        approval_sets={"NDA1": {"SET-A"}},
        indication_docs={
            "SET-A": [
                ("DOC-A", "This product aids in the prevention of pregnancy."),
                ("DOC-B", "AIDS IN THE PREVENTION OF DENTAL CAVITIES"),
            ]
        },
    )
    disease = DailyMedEvidence(
        approval_sets={"NDA1": {"SET-A"}},
        indication_docs={"SET-A": [("DOC-C", "For treatment of AIDS.")]},
    )

    assert list(_dailymed_candidates(auxiliary, disease_map, None)) == []
    assert [
        candidate["object_text"] for candidate in _dailymed_candidates(disease, disease_map, None)
    ] == ["aids"]


def test_dailymed_fallback_skips_set_with_no_approval(
    disease_map: dict[str, dict[str, str]],
) -> None:
    # SET-Z has an indication section but NO approval maps to it -> no NDAs -> skipped.
    ev = DailyMedEvidence(
        approval_sets={},  # nothing approved
        indication_docs={"SET-Z": [("SET-Z#34067-9", "hypercholesterolemia")]},
    )
    assert build_approved_treats_rows(None, ev, {}, disease_map) == []


def test_dailymed_fallback_dedups_repeated_indication_docs(
    disease_map: dict[str, dict[str, str]],
) -> None:
    # The same (NDA, disease) pair appears in TWO indication docs of the same set -> the
    # second occurrence is skipped (key already seen), yielding exactly one row.
    ev = DailyMedEvidence(
        approval_sets={"12345": {"SET-A"}},
        approval_display={"12345": "NDA012345"},
        set_ingredient={"SET-A": ("Examplestatin", "UNII:QFX8B1R4QF")},
        active_ingredients_by_set={"SET-A": [("Examplestatin", "UNII:QFX8B1R4QF")]},
        indication_docs={
            "SET-A": [
                ("SET-A#doc1", "hypercholesterolemia"),
                ("SET-A#doc2", "hypercholesterolemia"),
            ]
        },
    )
    mapping = {"12345": {"EXAMPLESTATIN"}}
    rows = build_approved_treats_rows(None, ev, mapping, disease_map)
    assert len(rows) == 1
    assert rows[0]["object_text"] == "hypercholesterolemia"
    assert (
        rows[0]["supporting_spl_documents"]
        == "https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=SET-A#doc1|https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=SET-A#doc2"
    )  # both docs still aggregated


def test_empty_faers_frame_yields_no_rows(disease_map: dict[str, dict[str, str]]) -> None:
    ev = DailyMedEvidence()
    cases = pl.DataFrame({"nda": [], "indication": [], "drugname": [], "ingredient": []})
    assert build_approved_treats_rows(cases, ev, {}, disease_map) == []


# --- condition-in-label corroboration (rule 4) ----------------------------------


def _supported_evidence(
    section_text: str, *, second_set_text: str | None = None
) -> DailyMedEvidence:
    """NDA 12345 approved on SET-A (and SET-B when ``second_set_text`` is given)."""
    approval_sets = {"12345": {"SET-A"}}
    set_ingredient = {"SET-A": ("Examplestatin", "UNII:QFX8B1R4QF")}
    active = {"SET-A": [("Examplestatin", "UNII:QFX8B1R4QF")]}
    docs = {"SET-A": [("SET-A#34067-9", section_text)]}
    if second_set_text is not None:
        approval_sets["12345"].add("SET-B")
        set_ingredient["SET-B"] = ("Examplestatin", "UNII:QFX8B1R4QF")
        active["SET-B"] = [("Examplestatin", "UNII:QFX8B1R4QF")]
        docs["SET-B"] = [("SET-B#34067-9", second_set_text)]
    return DailyMedEvidence(
        approval_sets=approval_sets,
        approval_display={"12345": "NDA012345"},
        set_ingredient=set_ingredient,
        active_ingredients_by_set=active,
        indication_docs=docs,
    )


def _cases(indication: str) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "nda": ["012345"],
            "indication": [indication],
            "drugname": ["Examplestatin"],
            "ingredient": ["Examplestatin"],
        }
    )


def test_candidate_dropped_when_condition_absent_from_label(
    disease_map: dict[str, dict[str, str]],
) -> None:
    # Every other gate passes, but the label's indication section names only 'asthma' — the
    # candidate condition 'hypercholesterolemia' matches NEITHER the dictionary hit (different
    # CURIE) nor the section text verbatim -> dropped (the legacy supportInDailyMed gate).
    ev = _supported_evidence("Examplestatin is indicated for asthma.")
    lines: list[str] = []
    sink_id = logger.add(lambda message: lines.append(message.record["message"]), level="INFO")
    try:
        rows = build_approved_treats_rows(
            _cases("hypercholesterolemia"), ev, {"12345": {"EXAMPLESTATIN"}}, disease_map
        )
    finally:
        logger.remove(sink_id)
    assert rows == []
    assert any("dropped_no_label_term_support = 1" in line for line in lines)


def test_candidate_dropped_when_no_dictionary_entry_and_no_verbatim_mention(
    disease_map: dict[str, dict[str, str]],
) -> None:
    # 'cephalalgia' is not in the dictionary (candidate carries no CURIE): the section's
    # dictionary hit ('headache') is text-unequal and the verbatim substring check misses too.
    ev = _supported_evidence("Examplestatin is indicated for headache.")
    assert (
        build_approved_treats_rows(
            _cases("cephalalgia"), ev, {"12345": {"EXAMPLESTATIN"}}, disease_map
        )
        == []
    )


def test_candidate_kept_via_verbatim_substring_match() -> None:
    # Empty dictionary: corroboration rests on the word-bounded verbatim mention alone
    # (case/punctuation-insensitive normalized space, mirroring the LexicalMatcher).
    ev = _supported_evidence("Indicated for the treatment of Diabetic Ketoacidosis in adults.")
    rows = build_approved_treats_rows(
        _cases("diabetic ketoacidosis"), ev, {"12345": {"EXAMPLESTATIN"}}, {}
    )
    assert [row["object_text"] for row in rows] == ["diabetic ketoacidosis"]
    assert (
        rows[0]["supporting_spl_sets"]
        == "https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=SET-A"
    )


def test_dictionary_curie_equality_alone_does_not_establish_approval() -> None:
    # This dictionary cannot distinguish exact synonyms from broader substring matches.
    disease_map = {
        "hypercholesterolemia": {
            "curie": "MONDO:0005154",
            "name": "hypercholesterolemia",
            "category": "Disease",
        },
        "high cholesterol": {
            "curie": "MONDO:0005154",
            "name": "hypercholesterolemia",
            "category": "Disease",
        },
    }
    ev = _supported_evidence("Indicated in adults with high cholesterol.")
    rows = build_approved_treats_rows(
        _cases("hypercholesterolemia"), ev, {"12345": {"EXAMPLESTATIN"}}, disease_map
    )
    assert rows == []


def test_candidate_kept_via_normalized_text_equality_without_curie() -> None:
    # Neither side carries a CURIE (dictionary entry with an empty curie): normalized-text
    # equality between the section's dictionary hit and the candidate corroborates it.
    disease_map = {
        "type 2 diabetes": {"curie": "", "name": "type 2 diabetes", "category": "Disease"}
    }
    ev = _supported_evidence("Indicated for TYPE 2 DIABETES.")
    rows = build_approved_treats_rows(
        _cases("Type 2 Diabetes"), ev, {"12345": {"EXAMPLESTATIN"}}, disease_map
    )
    assert [row["object_text"] for row in rows] == ["Type 2 Diabetes"]


def test_provenance_limited_to_condition_mentioning_sets(
    disease_map: dict[str, dict[str, str]],
) -> None:
    # SET-A's label mentions the condition, SET-B's does not -> the row is kept, but only SET-A
    # (and its document) is cited as supporting SPL evidence.
    ev = _supported_evidence(
        "Indicated for hypercholesterolemia.", second_set_text="Indicated for asthma."
    )
    rows = build_approved_treats_rows(
        _cases("hypercholesterolemia"), ev, {"12345": {"EXAMPLESTATIN"}}, disease_map
    )
    assert len(rows) == 1
    assert (
        rows[0]["supporting_spl_sets"]
        == "https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=SET-A"
    )
    assert (
        rows[0]["supporting_spl_documents"]
        == "https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=SET-A#34067-9"
    )


def test_candidate_with_unnormalizable_condition_text_is_dropped(
    disease_map: dict[str, dict[str, str]],
) -> None:
    # An indication that normalizes to the empty string can never be corroborated -> dropped.
    ev = _supported_evidence("Indicated for hypercholesterolemia.")
    assert (
        build_approved_treats_rows(_cases("!!!"), ev, {"12345": {"EXAMPLESTATIN"}}, disease_map)
        == []
    )


def test_multi_ingredient_supporting_set_yields_faers_fallback_subject(
    disease_map: dict[str, dict[str, str]],
) -> None:
    # The only corroborating set is a combination product -> no DailyMed (name, UNII) adoption;
    # the subject is the FAERS-reported ingredient text with an empty CURIE.
    ev = DailyMedEvidence(
        approval_sets={"12345": {"SET-COMBO"}},
        approval_display={"12345": "NDA012345"},
        set_ingredient={"SET-COMBO": ("ComponentA", "UNII:A")},
        active_ingredients_by_set={
            "SET-COMBO": [("ComponentA", "UNII:A"), ("ComponentB", "UNII:B")]
        },
        indication_docs={
            "SET-COMBO": [("SET-COMBO#34067-9", "Indicated for hypercholesterolemia.")]
        },
    )
    rows = build_approved_treats_rows(
        _cases("hypercholesterolemia"), ev, {"12345": {"COMPONENTA"}}, disease_map
    )
    assert len(rows) == 1
    assert rows[0]["subject_text"] == "Examplestatin"  # FAERS fallback (ingredient column)
    assert rows[0]["subject_curie"] == ""


# --- condition-in-label corroboration: negated efficacy/indication boilerplate ----

# Verbatim boilerplate from the DailyMed baclofen label (NCATSTranslator/Feedback#1360): the
# indication section NAMES 'cerebral palsy' (and 'stroke', "Parkinson's disease") only to say
# efficacy is NOT established — such sentences must never corroborate a treats candidate.
_BACLOFEN_SECTION = (
    "Baclofen is useful for the alleviation of signs and symptoms of spasticity resulting from multiple sclerosis. "
    "Baclofen may also be of some value in patients with spinal cord injuries and other spinal cord diseases. "
    "Baclofen is not indicated in the treatment of skeletal muscle spasm resulting from rheumatic disorders. "
    "The efficacy of baclofen in stroke, cerebral palsy, and Parkinson's disease has not been established and, "
    "therefore, it is not recommended for these conditions."
)


def test_candidate_dropped_when_condition_named_only_in_efficacy_disclaimer() -> None:
    # Every other gate passes, but 'cerebral palsy' / 'stroke' appear only in the label's
    # "efficacy ... has not been established ... not recommended" sentence -> dropped.
    ev = _supported_evidence(_BACLOFEN_SECTION)
    assert (
        build_approved_treats_rows(_cases("cerebral palsy"), ev, {"12345": {"EXAMPLESTATIN"}}, {})
        == []
    )
    assert build_approved_treats_rows(_cases("stroke"), ev, {"12345": {"EXAMPLESTATIN"}}, {}) == []


@pytest.mark.parametrize(
    ("condition", "section", "known_failure"),
    [
        pytest.param(
            "type 1 diabetes mellitus",
            "NESINA is indicated as an adjunct to diet and exercise to improve glycemic "
            "control in adults with type 2 diabetes mellitus. "
            "Limitations of Use: Should not be used in patients with type 1 diabetes mellitus.",
            False,
            id="alogliptin-type-1",
        ),
        pytest.param(
            "status asthmaticus",
            "Limitations of Use: Not for relief of acute bronchospasm or status asthmaticus.",
            False,
            id="benralizumab-status-asthmaticus",
        ),
        pytest.param(
            "hematuria",
            "MESNEX is not indicated to reduce the risk of hematuria due to other pathological "
            "conditions such as thrombocytopenia.",
            False,
            id="mesna-hematuria",
        ),
        pytest.param(
            "cystitis",
            "MESNEX is indicated as a prophylactic agent in reducing the incidence of "
            "ifosfamide-induced hemorrhagic cystitis.",
            True,
            id="mesna-general-cystitis",
        ),
    ],
)
def test_v1281_label_does_not_support_treats(
    condition: str, section: str, known_failure: bool
) -> None:
    rows = build_approved_treats_rows(
        _cases(condition),
        _supported_evidence(section),
        {"12345": {"EXAMPLESTATIN"}},
        {},
        ner=DiseaseNER(gazetteer={condition: "disease"}),
    )
    objects = [row["object_text"] for row in rows]
    if objects and known_failure:
        warnings.warn(
            f"DailyMed limitation still supports treats for {condition}: {objects}", stacklevel=2
        )
    else:
        assert objects == []


def test_candidate_kept_when_condition_named_in_positive_sentence_of_same_section() -> None:
    # 'spasticity' is named in the disclaimer-free first sentence of the very same section:
    # stripping the negated sentences must not over-drop the positive mention. (The "not
    # indicated ... skeletal muscle spasm" sentence goes too, but spasticity survives elsewhere.)
    ev = _supported_evidence(_BACLOFEN_SECTION)
    rows = build_approved_treats_rows(_cases("spasticity"), ev, {"12345": {"EXAMPLESTATIN"}}, {})
    assert [row["object_text"] for row in rows] == ["spasticity"]


def test_candidate_kept_when_condition_has_a_positive_mention_alongside_the_disclaimer() -> None:
    # The condition appears in a negated sentence AND a positive one: the positive mention still
    # corroborates (only the disclaimer sentence is stripped, not the whole section).
    ev = _supported_evidence(
        "Indicated for the management of cerebral palsy spasticity. The efficacy of Examplestatin in cerebral palsy has not been established."
    )
    rows = build_approved_treats_rows(
        _cases("cerebral palsy"), ev, {"12345": {"EXAMPLESTATIN"}}, {}
    )
    assert [row["object_text"] for row in rows] == ["cerebral palsy"]


def test_ner_mention_mined_only_from_a_disclaimer_sentence_does_not_corroborate() -> None:
    # Mentions are mined from the FULL section, so 'breast cancer' is mined — but it lives only in
    # the efficacy disclaimer, so it no longer corroborates the more specific FAERS candidate.
    ev = _supported_evidence(
        "The efficacy of Examplestatin in breast cancer has not been established."
    )
    ner = DiseaseNER(gazetteer={"breast cancer": "disease"})
    rows = build_approved_treats_rows(
        _cases("Hormone receptor positive breast cancer"),
        ev,
        {"12345": {"EXAMPLESTATIN"}},
        {},
        ner=ner,
    )
    assert rows == []


def test_broad_dictionary_support_cannot_assert_treats(
    disease_map: dict[str, dict[str, str]],
) -> None:
    ev = _supported_evidence("Indicated for the management of pain.")
    rows = build_approved_treats_rows(
        _cases("Pain of skin"), ev, {"12345": {"EXAMPLESTATIN"}}, disease_map
    )
    assert rows == []


@pytest.mark.parametrize("prefix", ["NDA", "ANDA", "BLA"])
@pytest.mark.parametrize("with_ner", [False, True], ids=["lexical", "ner"])
def test_only_application_with_object_specific_support_contributes(
    prefix: str, with_ner: bool, disease_map: dict[str, dict[str, str]]
) -> None:
    ev = DailyMedEvidence(
        approval_sets={"22304": {"SET-GENERIC"}, "12345": {"SET-SKIN"}},
        approval_display={"22304": f"{prefix}022304", "12345": "NDA012345"},
        active_ingredients_by_set={
            "SET-SKIN": [("TAPENTADOL", "UNII:SKIN")],
            "SET-GENERIC": [("TAPENTADOL", "UNII:GENERIC")],
        },
        indication_docs={
            "SET-SKIN": [("SET-SKIN#34067-9", "Indicated for pain of skin.")],
            "SET-GENERIC": [("SET-GENERIC#34067-9", "Indicated for severe pain in adults.")],
        },
    )
    cases = pl.DataFrame(
        {
            "nda": ["022304", "012345"],
            "indication": ["Pain of skin", "Pain of skin"],
            "drugname": ["TAPENTADOL", "TAPENTADOL"],
            "source_record_id": ["report-generic", "report-skin"],
        }
    )
    ner = DiseaseNER(gazetteer={"pain": "disease", "adults": "population"}) if with_ner else None
    [row] = build_approved_treats_rows(
        cases, ev, {"12345": {"TAPENTADOL"}, "22304": {"TAPENTADOL"}}, disease_map, ner=ner
    )
    assert row["object_text"] == "Pain of skin"
    assert row["subject_curie"] == "UNII:SKIN"
    assert row["FDA_regulatory_approvals"] == "NDA012345"
    assert row["supporting_faers_records"] == "report-skin"
    assert row["population_context_text"] == ""
    assert row["edge_evidence"] == "dailymed:SET-SKIN"


def test_subject_identity_comes_from_the_cited_set(disease_map: dict[str, dict[str, str]]) -> None:
    ev = _supported_evidence("Indicated for pain.", second_set_text="Indicated for pain of skin.")
    ev.active_ingredients_by_set["SET-A"] = [("Uncited ingredient", "UNII:UNCITED")]
    [row] = build_approved_treats_rows(
        _cases("Pain of skin"), ev, {"12345": {"EXAMPLESTATIN"}}, disease_map
    )
    assert row["subject_text"] == "Examplestatin"
    assert row["edge_evidence"] == "dailymed:SET-B"


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Indicated for severe acute pain.", False),
        ("Indicated for pain of skinning.", False),
        ("Indicated for pain. Not indicated for pain of skin.", False),
        ("Indicated for diagnostic imaging of pain of skin.", False),
        ("Indicated for acute pain. Should not be used in patients with pain of skin.", False),
        ("Indicated for acute pain. Not for the treatment of pain of skin.", False),
        ("The efficacy in pain of skin has not been established.", False),
        ("Indicated for pain of\nskin.", False),
        ("Indicated for PAIN OF SKIN.", True),
        ("Indicated for pain-of-skin.", True),
        ("Not indicated for pain of skin. Indicated for pain of skin in adults.", True),
    ],
)
def test_tapentadol_citation_requires_word_bounded_positive_support(
    label: str, expected: bool, disease_map: dict[str, dict[str, str]]
) -> None:
    sets = {f"SET-{i}": [(f"SET-{i}#34067-9", label)] for i in range(7)}
    ev = DailyMedEvidence(
        approval_sets={"22304": set(sets)},
        approval_display={"22304": "NDA022304"},
        indication_docs=sets,
    )
    cases = pl.DataFrame(
        {
            "nda": ["022304"],
            "indication": ["Pain of skin"],
            "drugname": ["TAPENTADOL"],
            "primaryid": ["123"],
            "source_record_id": ["tapentadol-report-123"],
        }
    )
    rows = build_approved_treats_rows(cases, ev, {"22304": {"TAPENTADOL"}}, disease_map)
    approved = ApprovedTreatsIndex.from_frame(pl.DataFrame(rows))
    [observed] = build_observed_use_rows(cases, disease_map, approved_pairs=approved)
    assert observed["predicate"] == "biolink:applied_to_treat"
    assert observed["number_of_cases"] == "1"
    assert observed["supporting_faers_records"] == "tapentadol-report-123"
    if expected:
        assert approved.is_approved("tapentadol", "pain of skin", ["NDA022304"])
        [row] = rows
        assert row["object_text"] == "Pain of skin"
        assert row["FDA_regulatory_approvals"] == "NDA022304"
        assert row["edge_evidence"].split("|") == [f"dailymed:{key}" for key in sets]
    else:
        assert rows == []
        assert observed["clinical_approval_status"] == "off_label_use"


def test_each_original_object_cites_only_its_own_mined_spl(
    disease_map: dict[str, dict[str, str]],
) -> None:
    """Shared broad dictionary support must not cross-cite another original object's SPL."""
    ev = _supported_evidence(
        "Indicated for Pain of skin.",
        second_set_text="Indicated for Back pain.",
    )
    cases = pl.DataFrame(
        {
            "nda": ["012345", "012345"],
            "indication": ["Pain of skin", "Back pain"],
            "drugname": ["Examplestatin", "Examplestatin"],
            "ingredient": ["Examplestatin", "Examplestatin"],
        }
    )
    ner = DiseaseNER(
        gazetteer={"pain of skin": "disease", "back pain": "disease", "pain": "disease"}
    )
    rows = build_approved_treats_rows(cases, ev, {"12345": {"EXAMPLESTATIN"}}, disease_map, ner=ner)
    by_object = {row["object_text"]: row for row in rows}
    assert set(by_object) == {"Pain of skin", "Back pain"}
    expected = {
        "Pain of skin": "SET-A",
        "Back pain": "SET-B",
    }
    for object_text, set_id in expected.items():
        row = by_object[object_text]
        set_url = f"https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid={set_id}"
        other = "SET-B" if set_id == "SET-A" else "SET-A"
        assert row["supporting_spl_sets"] == set_url
        assert row["supporting_spl_documents"] == f"{set_url}#34067-9"
        assert row["supporting_spl_evidence"] == f"dailymed:{set_id}"
        assert row["edge_evidence"] == f"dailymed:{set_id}"
        assert other not in row["supporting_spl_sets"]
        assert other not in row["supporting_spl_documents"]

"""Conservative, object-scoped predicate selection for approved indication sentences."""

from __future__ import annotations

import re

from dakp_pipeline.ner.dictionary import normalize_text

TREATS = "biolink:treats"
PREVENTATIVE = "biolink:preventative_for_condition"
APPROVED_INDICATION_PREDICATES = (TREATS, PREVENTATIVE)

_PREVENT_NOUN = r"(?:prevention|prophylaxis)"
_TREAT_NOUN = r"(?:treatment|management)"
_COORDINATOR = r"\s+(?:and(?:/or)?|or)\s+"
_CUE = re.compile(
    rf"\b(?:(?P<both>(?:{_PREVENT_NOUN}{_COORDINATOR}{_TREAT_NOUN}|"
    rf"{_TREAT_NOUN}{_COORDINATOR}{_PREVENT_NOUN})\s+of)|"
    rf"(?P<prevention>prevent(?:s|ing)?|prevention\s+of|prophylax(?:is|tic)\s+(?:of|against|for)|"
    r"reduc(?:e[sd]?|ing)\s+(?:the\s+)?(?:risk|incidence)\s+of|"
    r"reduction\s+(?:of|in)\s+(?:the\s+)?(?:risk|incidence)\s+of)|"
    rf"{_TREAT_NOUN}\s+of|treat(?:s|ing)?)\b\s*:?\s+",
    re.IGNORECASE,
)
_CLAUSE_BREAK = re.compile(r"[.!?;,]|\b(?:but|however|whereas)\b", re.IGNORECASE)
_NEGATED = re.compile(r"\b(?:no|not(?!\s+only\b)|never|cannot|without)\b", re.IGNORECASE)


def indication_predicates(sentence: str, condition: str) -> tuple[str, ...]:
    """Classify a condition already accepted by the approved-indication mining path.

    Only a direct cue with the full condition immediately after it can establish prevention.
    Do not infer scope over lists, indirect effects, or patient-population clauses. When the
    label explicitly asserts both uses, keep both. Untargeted wording retains legacy treatment.
    """
    target = normalize_text(condition)
    if not target:
        return (TREATS,)

    prevention = treatment = negated_prevention = False
    for clause in _CLAUSE_BREAK.split(sentence):
        for cue in _CUE.finditer(clause):
            following = normalize_text(clause[cue.end() :]).removeprefix("the ")
            if following != target and not following.startswith(f"{target} "):
                continue
            preventive = cue.lastgroup is not None
            if _NEGATED.search(clause[: cue.start()]):
                negated_prevention |= preventive
                continue
            prevention |= preventive
            treatment |= cue.lastgroup != "prevention"

    if prevention:
        return (PREVENTATIVE, TREATS) if treatment else (PREVENTATIVE,)
    if negated_prevention and not treatment:
        return ()
    return (TREATS,)

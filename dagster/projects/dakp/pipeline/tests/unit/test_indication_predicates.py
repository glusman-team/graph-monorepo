"""Pin object-level prevention semantics to explicit approved-indication wording."""

import pytest

from dakp_pipeline.assertions.indication_predicates import (
    PREVENTATIVE,
    TREATS,
    indication_predicates,
)


@pytest.mark.parametrize(
    ("sentence", "condition", "expected"),
    [
        ("AIDS IN THE PREVENTION OF DENTAL CAVITIES", "dental cavities", (PREVENTATIVE,)),
        (
            "Indicated for prophylaxis of migraine headaches in adults.",
            "migraine headaches",
            (PREVENTATIVE,),
        ),
        ("Indicated for adults to prevent migraine.", "migraine", (PREVENTATIVE,)),
        ("Indicated to reduce the risk of stroke.", "stroke", (PREVENTATIVE,)),
        ("Indicated for reduction in the risk of stroke.", "stroke", (PREVENTATIVE,)),
        (
            "Indicated for the prevention and treatment of secondary hyperparathyroidism "
            "associated with chronic kidney disease.",
            "secondary hyperparathyroidism",
            (PREVENTATIVE, TREATS),
        ),
        (
            "MESNEX is indicated as a prophylactic agent in reducing the incidence of "
            "ifosfamide-induced hemorrhagic cystitis.",
            "ifosfamide-induced hemorrhagic cystitis",
            (PREVENTATIVE,),
        ),
        ("For treatment or prevention of migraine.", "migraine", (PREVENTATIVE, TREATS)),
        ("Treats stroke and prevents stroke.", "stroke", (PREVENTATIVE, TREATS)),
        ("For treatment of asthma and prevention of stroke.", "asthma", (TREATS,)),
        ("For treatment of asthma and prevention of stroke.", "stroke", (PREVENTATIVE,)),
        (
            "Prevention of stroke in patients with atrial fibrillation.",
            "atrial fibrillation",
            (TREATS,),
        ),
        ("Prevention of strokes in adults.", "stroke", (TREATS,)),
        ("For treatment of hepatitis B.", "hepatitis b", (TREATS,)),
        ("To prevent worsening of heart failure.", "heart failure", (TREATS,)),
        ("To reduce the severity of stroke.", "stroke", (TREATS,)),
        ("It does not prevent stroke.", "stroke", ()),
        ("Not indicated for the prevention of stroke.", "stroke", ()),
        ("It does not prevent stroke, but treats stroke.", "stroke", (TREATS,)),
        ("Prevention of: stroke.", "stroke", (PREVENTATIVE,)),
        ("The prevention program provided counseling for asthma.", "asthma", (TREATS,)),
    ],
)
def test_indication_predicates(sentence: str, condition: str, expected: tuple[str, ...]) -> None:
    """Only cues that directly govern the candidate may move it off the treatment path."""
    assert indication_predicates(sentence, condition) == expected

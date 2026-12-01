"""Graph-quality metrics of a build (build.md "Graph quality") offline."""

from __future__ import annotations

from graph.build.models import ChangeSet, EvidenceLines, FragmentRec, PlanArtifact, TargetEdge, TargetGraph, TargetNode
from graph.build.quality import graph_quality
from graph_support import shipped_ontology

RULES = (
    "## 4. Refunds",
    "PAY-040 A refund never exceeds the capture.",
    "PAY-041 A refund follows ORD-010 and PAY-099.",
    "Refunds are logged.",
)
CRITERIA = ("## 9. Acceptance criteria", "- PAY-AC-01 A refund of 5 on a capture of 3 fails.")


def fragment(fragment_id: str, heading: str, lines: tuple[str, ...], start: int) -> FragmentRec:
    return FragmentRec(
        fragment_id=fragment_id,
        document_id="06-payments.md",
        heading_path=("Payments", heading),
        ordinal=start,
        line_start=start,
        line_end=start + len(lines) - 1,
        text="\n".join(lines),
        content_hash=fragment_id,
        tokens=20,
    )


def node(key: str, label: str, fragment_id: str, start: int, end: int | None = None) -> TargetNode:
    evidence = (EvidenceLines(fragment_id=fragment_id, line_start=start, line_end=end or start),)
    return TargetNode(identity_key=key, label=label, name=key, evidence=evidence)


def test_graph_quality_measures_coverage_rules_criteria_and_data_links() -> None:
    plan = PlanArtifact(
        mode="first",
        change_set=ChangeSet(),
        documents=(),
        fragments=(fragment("f1", "4. Refunds", RULES, 1), fragment("f2", "9. Acceptance criteria", CRITERIA, 10)),
        local_id_families=("PAY",),
    )
    target = TargetGraph(
        nodes=(
            node("r1", "BusinessRule", "f1", 2),
            node("r2", "FunctionalRequirement", "f1", 3),
            node("refund", "DataEntity", "f1", 4),
        ),
        edges=(
            TargetEdge(
                edge_key="e1",
                relation="RELATES_TO",
                source_key="r1",
                target_key="refund",
                basis="stated",
                fragment_ids=("f1",),
            ),
        ),
    )

    quality = graph_quality(target, plan, shipped_ontology())

    assert quality["evidence_coverage"] == 0.75  # 3 of 4 content lines; headings never count
    assert quality["rule_lines_with_node"] == 0.6667  # PAY-040, PAY-041 covered; PAY-AC-01 not
    assert quality["rule_mentions_resolved"] == 0.0  # PAY-099 is declared nowhere (ORD is no family)
    assert quality["criteria_coverage"] == 0.0
    assert quality["requirements_linked_to:DataEntity"] == 0.5 and quality["requirements_linked_to:Module"] == 0.0

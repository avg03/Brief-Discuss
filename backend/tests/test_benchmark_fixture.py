import json
from pathlib import Path


def test_benchmark_has_grounded_variety() -> None:
    fixture = Path(__file__).resolve().parents[2] / "benchmarks" / "requests.json"
    cases = json.loads(fixture.read_text(encoding="utf-8"))
    assert 20 <= len(cases) <= 40
    assert len({case["id"] for case in cases}) == len(cases)
    assert any(case["expected"]["unclear"] for case in cases)
    assert any(case["id"] == "contradictory_payments" for case in cases)
    assert any(not case["expected"]["unclear"] for case in cases)
    for case in cases:
        assert case["expected"]["missing"]
        for status in ("confirmed", "unclear"):
            for span in case["expected"][status]:
                assert span in case["request"], case["id"]


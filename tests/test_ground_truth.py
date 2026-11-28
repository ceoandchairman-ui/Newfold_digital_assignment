"""The evaluation ground truth must stay in step with the documents, the data and the chunker."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "ground_truth_build", ROOT / "eval" / "ground_truth" / "build.py"
)
assert _spec and _spec.loader
ground_truth = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ground_truth)  # stops here if a chunk label or an amount no longer holds


def test_the_committed_ground_truth_matches_the_documents_and_data() -> None:
    assert ground_truth.main(["--check"]) == 0

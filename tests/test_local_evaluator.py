from resume_assistant.detail_screening import CandidateDetail, DetailScreeningConfig
from resume_assistant.local_evaluator import evaluate_detail_locally


def test_explicit_python_is_enough_without_project_evidence():
    config = DetailScreeningConfig(required_signals=("明确的 Python 证据",))
    result = evaluate_detail_locally(CandidateDetail(skills="Python"), config)
    assert result.decision == "PASS"
    assert "明确的 Python 证据" in result.evidence


def test_missing_python_stays_review():
    config = DetailScreeningConfig(required_signals=("明确的 Python 证据",))
    result = evaluate_detail_locally(CandidateDetail(skills="Java"), config)
    assert result.decision == "REVIEW"
    assert "明确的 Python 证据" in result.missing

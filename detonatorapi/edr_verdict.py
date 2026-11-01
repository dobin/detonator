"""Monotonic detection updates shared by local and cloud collectors."""
from detonatorapi.database import Submission


POSITIVE_VERDICTS = ("file_detected", "detected")


def set_edr_verdict(db, submission, verdict: str, expected_created_at=None):
    """Do not let a stale collector overwrite another collector's detection.

    The predicate is evaluated by the database, not against a cached ORM object.
    Callers own the transaction; the targeted refresh keeps their object current
    without discarding unrelated pending submission changes.
    """
    db.flush()
    query = db.query(Submission).filter(Submission.id == submission.id)
    if expected_created_at is not None:
        query = query.filter(Submission.created_at == expected_created_at)
    if verdict == "detected":
        query = query.filter(Submission.edr_verdict != "file_detected")
    elif verdict != "file_detected":
        query = query.filter(Submission.edr_verdict.notin_(POSITIVE_VERDICTS))
        if verdict in ("pending", "not_detected", "monitoring_disabled"):
            query = query.filter(Submission.edr_verdict.notin_(("observation_failed", "error")))
    query.update({Submission.edr_verdict: verdict}, synchronize_session=False)
    db.refresh(submission, attribute_names=["edr_verdict"])
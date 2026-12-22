from abc import abstractmethod
import logging
import time
from datetime import datetime, timedelta
from typing import Dict, Optional, Tuple, List
from sqlalchemy.orm import Session, joinedload

from detonatorapi.database import get_db_direct, Submission, SubmissionAlert, Profile
from detonatorapi.db_interface import db_submission_add_log, db_submission_change_status_quick
from detonatorapi.edr_verdict import set_edr_verdict

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 10  # polling interval in seconds
POLLING_TIME_MINUTES = 5  # post end monitoring duration in minutes


class EdrCloud:
    def __init__(self):
        self.submission_id: int = 0
        self.polling_time = timedelta(minutes=POLLING_TIME_MINUTES)

    def polling_deadline(self, submission: Submission) -> Optional[datetime]:
        if submission.completed_at is None:
            return None
        return submission.completed_at + self.polling_time


    @staticmethod
    def is_relevant(profile_data: dict) -> bool:
        return False
    

    # initializes some kind of client for the cloud access
    # (HTTP client with authentication and REST access)
    @abstractmethod
    def InitializeClient(self, profile_data) -> bool:
        return False
    

    # Implement your polling (via API client above) here
    # Create a list of SubmissionAlert of your EDR
    # and store them via store_alerts()
    @abstractmethod
    def poll(self, db: Session, submission: Submission) -> bool:
        pass


    # implement this to finalize monitoring, e.g., auto-close alerts
    @abstractmethod
    def finish_monitoring(self, db: Session, submission: Submission) -> bool:
        return True
    

    # Main entry point for the thread
    # Will call poll() periodically until submission is done
    def monitor_loop(self, submission_id: int, expected_created_at=None):
        db = get_db_direct()
        submission = db.query(Submission).filter(Submission.id == submission_id).first()
        if not submission:
            logger.error(f"EDR Cloud monitor: submission {submission_id} not found")
            db.close()
            return
        healthy = True
        attempt_started_at = expected_created_at or submission.created_at
        try:
            if submission.created_at != attempt_started_at:
                return
            submission.absorber_status = "running"
            db.commit()
            while True:
                db.refresh(submission)
                if submission.created_at != attempt_started_at:
                    return  # A resubmission owns this row now.
                if submission.completed_at is None and submission.status in ("error", "finished", "killed", "removed", "stopped"):
                    healthy = False
                    break  # Abnormal teardown: there is no complete local window.
                # Run one last poll at/after the deadline instead of stopping
                # before it. completed_at is set only after local finalization.
                deadline = self.polling_deadline(submission)
                final_poll = deadline is not None and deadline <= datetime.utcnow()
                try:
                    healthy = self.poll(db, submission) is True and healthy
                    db.commit()
                except Exception as exc:
                    db.rollback()
                    healthy = False
                    logger.exception("EDR cloud poll failed for submission %s: %s", submission_id, exc)
                if final_poll:
                    break
                time.sleep(POLL_INTERVAL_SECONDS)

            db.refresh(submission)
            if submission.created_at != attempt_started_at:
                return
            if self.finish_monitoring(db, submission) is not True:
                healthy = False
            submission.absorber_status = "finished" if healthy else "error"
            # A failed local final read must not be hidden by healthy cloud
            # polling. The conditional writer also protects existing detections.
            set_edr_verdict(db, submission, "not_detected" if healthy else "observation_failed", expected_created_at=attempt_started_at)
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("EDR cloud monitor failed for submission %s", submission_id)
            db.refresh(submission)
            if submission.created_at != attempt_started_at:
                return
            submission.absorber_status = "error"
            set_edr_verdict(db, submission, "observation_failed", expected_created_at=attempt_started_at)
            db.commit()
        finally:
            db.close()


    def store_alerts(self, db: Session, submission: Submission, alerts: List[SubmissionAlert]) -> bool:
        existing_ids = {alert.alert_id for alert in submission.alerts}
        
        for alert in alerts:
            if alert.alert_id in existing_ids:
                continue
            existing_ids.add(alert.alert_id)
            
            alert.submission_id = submission.id
            db.add(alert)
            #submission.alerts.append(alert)  # SQLAlchemy should handle this automatically
            logger.info(f"submission {submission.id}: New alert stored: {alert.alert_id}")

        if len(alerts) > 0:
            set_edr_verdict(db, submission, "detected")
            db.commit()

        return True

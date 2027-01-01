import asyncio
import logging
from datetime import datetime, timedelta
from typing import List
from sqlalchemy.orm import Session
import time
import threading

from .database import get_db_direct, Submission
from .db_interface import db_submission_change_status_quick, db_submission_add_log
from .utils import mylog
from .settings import *

from .connectors.connector import ConnectorBase
from .connectors.connector_newazure import ConnectorNewAzure
from .connectors.connector_live import ConnectorLive
from .connectors.connectors import connectors

logger = logging.getLogger(__name__)

ING_STATES_TIMEOUT_MINUTES = 30



class VMMonitorTask:
    """Background task to monitor Submission status and lifecycle"""
    
    def __init__(self):
        self.running = False
        self.task = None
        self._wait_log_state = {}

    def _log_wait_reason(self, db: Session, submission: Submission, reason: str):
        """Log why a fresh submission is waiting, without repeating the same line every second."""
        if self._wait_log_state.get(submission.id) == reason:
            return
        self._wait_log_state[submission.id] = reason
        db_submission_add_log(db, submission, f"Waiting to start: {reason}. Will retry automatically.")


    def start_monitoring(self):
        if self.running:
            return
        self.running = True
        self.task = asyncio.create_task(self._monitor_loop())
        logger.info("VM monitoring task started")
    

    def stop_monitoring(self):
        self.running = False
        if self.task:
            self.task.cancel()
            try:
                self.task
            except asyncio.CancelledError:
                pass
        logger.info("VM monitoring task stopped")
    

    async def _monitor_loop(self):
        while self.running:
            db = None
            try:
                db = get_db_direct()
                self.check_all_submissions(db)
                db.commit()
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in VM monitoring loop: {str(e)}")
                await asyncio.sleep(1)
            finally:
                if db:
                    db.close()
    

    def check_all_submissions(self, db: Session):
        # Process lower IDs first so queued fresh submissions start in order.
        submissions = db.query(Submission).order_by(Submission.id.asc()).all()
        for submission in submissions:
            submission_id: int = submission.id
            status: str = submission.status

            # Skip finished (nothing todo)
            if status in [ 'finished', 'error' ]:
                self._wait_log_state.pop(submission_id, None)
                continue

            # Detect submissions stuck in transitional states — recover them
            if status.endswith("ing"):
                cutoff = datetime.utcnow() - timedelta(minutes=ING_STATES_TIMEOUT_MINUTES)
                if submission.updated_at < cutoff:
                    logger.error(f"Submission {submission_id} stuck in state '{status}' for >{ING_STATES_TIMEOUT_MINUTES}min, forcing to error")
                    db_submission_change_status_quick(db, submission, "error")
                    continue

            # get responsible VM manager, based on the profile->connector
            if not submission.profile.connector:
                logger.error(f"Submission {submission_id} has no profile connector")
                db_submission_change_status_quick(db, submission, "error")
                continue
            connector: ConnectorBase|None = connectors.get(submission.profile.connector)
            if not connector:
                logger.error(f"Submission {submission_id} has no valid VM manager defined for profile connector: {submission.profile.connector}")
                logger.error(f"VM Managers: {list(connectors.get_all().keys())}")
                db_submission_change_status_quick(db, submission, "error")
                continue

            # cleanup failed
            #if status == "error" and submission.vm_exist == 1:
            #    db_submission_change_status_quick(db, submission, "killing")

            # State Machine
            match status:
                case "fresh":
                    # Only transition to instantiate if the connector says the VM is available
                    available, reason = connector.availability_status(submission_id)
                    if available:
                        self._wait_log_state.pop(submission_id, None)
                        db_submission_change_status_quick(db, submission, "instantiate")
                    else:
                        reason = reason or "VM is not available (agent unreachable, locked, or busy)"
                        logger.info(f"Submission {submission_id}: VM not available: {reason}")
                        self._log_wait_reason(db, submission, reason)

                case "instantiate":
                    db_submission_change_status_quick(db, submission, "instantiating")
                    connector.instantiate(submission_id)
                case "instantiated":
                    db_submission_change_status_quick(db, submission, "connect")

                case "connect":
                    db_submission_change_status_quick(db, submission, "connecting")
                    connector.connect(submission_id)
                case "connected":
                    db_submission_change_status_quick(db, submission, "process")

                case "process":
                    db_submission_change_status_quick(db, submission, "processing")
                    connector.process(submission_id)
                case "processed":
                    db_submission_change_status_quick(db, submission, "stop")

                case "cleanup_required":
                    # Revert/delete managed VMs even if agent cleanup failed.
                    # Live VMs remain reserved for explicit operator recovery.
                    if submission.profile.connector != "Live":
                        db_submission_change_status_quick(db, submission, "stop")

                case "stop":
                    db_submission_change_status_quick(db, submission, "stopping")
                    connector.stop(submission_id)
                case "stopped":
                    db_submission_change_status_quick(db, submission, "remove")

                case "remove":
                    db_submission_change_status_quick(db, submission, "removing")
                    connector.remove(submission_id)
                case "removed":
                    db_submission_change_status_quick(db, submission, "finished")

                case "kill":
                    db_submission_change_status_quick(db, submission, "killing")
                    connector.kill(submission_id)


# Global VM monitor instance
vm_monitor = VMMonitorTask()

def start_vm_monitoring():
    """Start the global VM monitoring task"""
    vm_monitor.start_monitoring()

def stop_vm_monitoring():
    """Stop the global VM monitoring task"""
    vm_monitor.stop_monitoring()

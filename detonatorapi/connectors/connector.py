from datetime import datetime
import logging
import threading
from typing import Dict, List, Optional
import time
from sqlalchemy.orm import Session, joinedload

from detonatorapi.database import get_db_direct, Submission
from detonatorapi.db_interface import db_submission_change_status_quick, db_submission_add_log, db_submission_change_status
from detonatorapi.agent.agent_interface import absorb_agent_edr_data, connect_to_agent, submit_file_to_agent
from detonatorapi.edr_cloud.edr_cloud import EdrCloud
from detonatorapi.edr_cloud.edr_cloud_manager import get_relevant_edr_cloud_plugin
from detonatorapi.agent.agent_api import AgentApi, ExecutionFeedback, FeedbackContainer
from detonatorapi.agent.rededr_agent import RedEdrAgentApi
from detonatorapi.edr_verdict import set_edr_verdict

DO_LOCKING = True
SLEEP_TIME_REDEDR_WARMUP = 3.0
SLEEP_TIME_POST_SUBMISSION = 10.0
SLEEP_INTERVAL_PROCESSING = 3  # seconds between absorb checks during execution
SLEEP_TIME_ETW_DELIVERY = 3.0

logger = logging.getLogger(__name__)


class ConnectorBase:
    def __init__(self,):
        pass

    def init(self) -> bool:
        raise NotImplementedError("This method should be overridden by subclasses")

    def get_description(self) -> str:
        """Return a description of what this connector does"""
        return "Base connector class"
    
    def get_comment(self) -> str:
        """Return additional comments about this connector"""
        return ""
    
    def get_sample_data(self) -> Dict[str, str]:
        """Return sample data for this connector"""
        return {}

    def is_available(self, submission_id: int) -> bool:
        """Check if the VM for this submission is available (reachable and not locked).
        
        The vm_monitor will only transition a submission from 'fresh' to 'instantiate'
        when this returns True. Subclasses should override to add connector-specific checks.
        """
        return True

    def availability_status(self, submission_id: int) -> tuple[bool, Optional[str]]:
        """Return (available, user-facing reason when unavailable)."""
        return self.is_available(submission_id), None

    def instantiate(self, submission_id: int):
        raise NotImplementedError("This method should be overridden by subclasses")


    def connect(self, submission_id: int):
        def connect_thread(submission_id: int):
            try:
                if connect_to_agent(submission_id):
                    db_submission_change_status(submission_id, "connected")
                else:
                    db_submission_change_status(submission_id, "error", "Could not connect")
            except Exception as e:
                logger.error(f"connect_thread unhandled exception for submission {submission_id}: {e}")
                db_submission_change_status(submission_id, "error", str(e))

        threading.Thread(target=connect_thread, args=(submission_id, )).start()


    def process(self, submission_id: int, pre_wait: int = 0):
        def process_thread(submission_id: int):
            _process_submission(submission_id, pre_wait)

        threading.Thread(target=process_thread, args=(submission_id, )).start()


    def stop(self, submission_id: int):
        raise NotImplementedError("This method should be overridden by subclasses")

    def remove(self, submission_id: int):
        raise NotImplementedError("This method should be overridden by subclasses")

    def kill(self, submission_id: int):
        raise NotImplementedError("This method should be overridden by subclasses")


def _process_submission(submission_id: int, pre_wait: int):
    db = None
    submission = None
    agent = None
    rededr = None
    lock_acquired = False
    attempted = False
    cleaned = False
    finalized = False
    trace_requested = False
    cloud_pending = False
    failed = False
    failure_messages = []

    def step(label, action):
        """Independent recovery actions: one failure must not skip the rest."""
        try:
            result = action()
            if result is None or not result:
                detail = getattr(result, "error_message", None)
                raise RuntimeError(detail or f"{label} returned failure")
            return True
        except Exception as exc:
            logger.exception("Submission %s: %s failed: %s", submission_id, label, exc)
            failure_messages.append(f"{label}: {exc}")
            return False

    try:
        time.sleep(pre_wait)
        db = get_db_direct()
        submission = db.get(Submission, submission_id)
        if submission is None:
            logger.error("Submission %s not found", submission_id)
            return
        agent, rededr = create_agent_apis(submission, db)
        if DO_LOCKING:
            lock_result = agent.AcquireLock()
            if not lock_result:
                raise RuntimeError(f"Could not acquire agent lock: {lock_result.error_message}")
            lock_acquired = True
        if not agent.ClearAgentLogs():
            db_submission_add_log(db, submission, "Warning: could not clear agent logs")
        if rededr is not None:
            trace_requested = True  # Even partial trace setup needs a reset.
            if not step("Start RedEdr trace", lambda: rededr.StartTrace([submission.file.filename])):
                db_submission_add_log(db, submission, "Warning: RedEdr trace could not be started")

        attempted = True  # A timeout can hide an accepted upload; still clean it.
        feedback = submit_file_to_agent(db, submission, agent)
        if agent.attempt_rejected is True:
            # No collection/write belongs to this submission. The agent may
            # still expose the previous run's logs and failed cleanup state.
            attempted = False
            raise RuntimeError("Agent rejected this attempt before starting a new collection")
        if feedback == ExecutionFeedback.OK:
            set_edr_verdict(db, submission, "pending")
            submission.agent_phase = "executing"
        elif feedback in (ExecutionFeedback.FILE_DETECTED, ExecutionFeedback.LAUNCH_BLOCKED, ExecutionFeedback.VIRUS):
            set_edr_verdict(db, submission, "file_detected" if feedback == ExecutionFeedback.FILE_DETECTED else "detected")
            submission.agent_phase = "no_execution" if agent.execution_started is False else "launch_unconfirmed"
        else:
            failed = True
            submission.agent_phase = "error" if agent.execution_started is False else "launch_unconfirmed"
            set_edr_verdict(db, submission, "error")
            db_submission_add_log(db, submission, "Execution failed or its response was lost; attempting cleanup and final observation")
        db.commit()

        # An unconfirmed launch may have run despite an error/timeout response.
        if feedback != ExecutionFeedback.ERROR or agent.execution_started is not False:
            plugin = get_relevant_edr_cloud_plugin(submission.profile.data)
            if plugin is not None:
                try:
                    if not plugin.InitializeClient(submission.profile.data):
                        raise RuntimeError("Cloud initialization returned failure")
                    submission.absorber_status = "running"
                    db.commit()
                    threading.Thread(target=plugin.monitor_loop, name=f"monitor-{submission_id}", daemon=True,
                                     args=(submission_id, submission.created_at)).start()
                    cloud_pending = True
                except Exception as exc:
                    submission.absorber_status = "error"
                    set_edr_verdict(db, submission, "observation_failed")
                    db_submission_add_log(db, submission, f"EDR cloud initialization failed: {exc}")

        if feedback == ExecutionFeedback.OK:
            elapsed = 0
            while elapsed < submission.runtime:
                interval = min(SLEEP_INTERVAL_PROCESSING, submission.runtime - elapsed)
                time.sleep(interval)
                elapsed += interval
                db.refresh(submission)
                if submission.agent_phase != "executing":
                    break
                absorb_agent_edr_data(db, submission, agent)
            if submission.agent_phase == "executing":
                submission.agent_phase = "observing"
            db.commit()
            db_submission_add_log(db, submission, "Observation window ended; stopping process and collecting final EDR data")

        if rededr is not None:
            submission.rededr_events = rededr.GetEvents() or ""
            submission.rededr_logs = rededr.GetAgentLogs() or ""

        # Every accepted/possibly accepted attempt is cleanable, including AV
        # blocks, partial writes, GUI launch errors and lost HTTP responses.
        cleaned = step("Agent cleanup", lambda: agent.KillProcess(stop_collection=False))
        if not cleaned:
            cleaned = step("Retry agent cleanup", lambda: agent.KillProcess(stop_collection=False))
        failed = failed or not cleaned
        grace = SLEEP_TIME_POST_SUBMISSION if feedback == ExecutionFeedback.OK or agent.execution_started is not False else SLEEP_TIME_ETW_DELIVERY
        elapsed = 0.0
        while elapsed < grace:
            interval = min(SLEEP_INTERVAL_PROCESSING, grace - elapsed)
            time.sleep(interval)
            elapsed += interval
            absorb_agent_edr_data(db, submission, agent)
        finalized = absorb_agent_edr_data(db, submission, agent, finalize=True, cloud_pending=cloud_pending)
        if submission.agent_phase == "observing":
            submission.agent_phase = "finished"
        process_output = agent.GetProcessOutput()
        if process_output is None:
            db_submission_add_log(db, submission,
                f"Could not retrieve process output from agent: {getattr(agent, 'last_error', None) or 'no response'}")
        submission.process_output = process_output or ""
        agent_logs = agent.GetAgentLogs()
        if agent_logs is None:
            db_submission_add_log(db, submission,
                f"Could not retrieve agent logs: {getattr(agent, 'last_error', None) or 'no response'}")
        submission.agent_logs = agent_logs or ""
        db.commit()
    except Exception as exc:
        failed = True
        failure_messages.append(str(exc))
        logger.exception("Processing submission %s failed", submission_id)
        if db is not None:
            try:
                db.rollback()
            except Exception:
                logger.exception("Rollback failed for submission %s", submission_id)
    finally:
        # Do not depend on a healthy database to release remote resources.
        if attempted and agent is not None:
            if not cleaned and not finalized:
                cleaned = step("Recovery agent cleanup", lambda: agent.KillProcess(stop_collection=False))
                failed = failed or not cleaned
            if not finalized:
                # Recovery termination can itself trigger delayed alerts.
                step("Recovery alert delivery grace", lambda: (time.sleep(SLEEP_TIME_ETW_DELIVERY), True)[1])
                if db is not None and submission is not None:
                    finalized = step("Final EDR collection", lambda: absorb_agent_edr_data(
                        db, submission, agent, finalize=True, cloud_pending=cloud_pending))
                if not finalized:
                    # If database ingestion failed, stop the remote collection
                    # anyway. Do not manufacture a successful final verdict.
                    def remote_stop():
                        response = agent.GetEdrAlertsResponse(finalize=True)
                        return response is not None and response.success
                    step("Remote EDR stop", remote_stop)
                if not finalized:
                    failed = True
        if trace_requested and rededr is not None:
            failed = not step("Stop RedEdr trace", rededr.StopTrace) or failed
        released = not DO_LOCKING
        if lock_acquired and agent is not None:
            released = step("Release agent lock", agent.ReleaseLock)
            failed = not released or failed
        if db is not None:
            try:
                db.rollback()
                if submission is not None:
                    db.refresh(submission)
                    submission.completed_at = datetime.utcnow()
                    if failed:
                        submission.agent_phase = "error"
                        set_edr_verdict(db, submission, "observation_failed" if attempted else "error")
                    db_submission_add_log(db, submission, "; ".join(failure_messages) if failure_messages else "Agent processing and cleanup completed")
                    # Managed VMs must still stop/revert after a failed run.
                    # Live VMs with unresolved remote resources stay reserved
                    # instead of being silently reused by the scheduler.
                    if attempted:
                        submission.status = "processed" if cleaned and finalized and released else "cleanup_required"
                    else:
                        submission.status = "error"
                    db.commit()
            except Exception:
                logger.exception("Could not persist final state for submission %s", submission_id)
                try:
                    db_submission_change_status(submission_id, "error", "Worker failure; see server logs")
                except Exception:
                    logger.exception("Fallback status update failed for submission %s", submission_id)
            finally:
                db.close()


def create_agent_apis(db_submission: Submission, thread_db: Session) -> tuple[AgentApi, RedEdrAgentApi|None]:
    """Factory function to initialize AgentApi and RedEdrAgentApi from a submission."""
    agent_ip = db_submission.profile.vm_ip
    agent_port = db_submission.profile.port
    rededr_port = db_submission.profile.rededr_port
    agentApi = AgentApi(agent_ip, agent_port)
    rededrApi: RedEdrAgentApi|None = None
    if rededr_port is not None:
        rededrApi = RedEdrAgentApi(agent_ip, rededr_port)
        if not rededrApi.IsReachable():
            db_submission_add_log(thread_db, db_submission, f"Warning: RedEdr Agent at {agent_ip}:{rededr_port} is not reachable")
            rededrApi = None  # disable
    return agentApi, rededrApi


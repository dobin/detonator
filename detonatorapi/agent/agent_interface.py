import logging
import requests
from typing import Optional, Dict, List, Type
import os
from datetime import datetime
from sqlalchemy.orm import Session, joinedload

from detonatorapi.schemas import EdrAlertsResponse
from detonatorapi.settings import UPLOAD_DIR
from detonatorapi.database import Submission, SubmissionAlert, get_db_direct
from detonatorapi.db_interface import db_submission_change_status_quick, db_submission_add_log
from detonatorapi.agent.agent_api import AgentApi, ExecutionFeedback, FeedbackContainer
from detonatorapi.edr_verdict import set_edr_verdict


logger = logging.getLogger(__name__)


# Attempt to connect to the agent port to see if its up and running
def connect_to_agent(submission_id) -> bool:
    agent_ip: Optional[str] = None
    thread_db = get_db_direct()
    db_submission: Submission = thread_db.get(Submission, submission_id)
    if not db_submission:
        logger.error(f"Submission {submission_id} not found")
        thread_db.close()
        return False
    # IP in template?
    agent_ip = db_submission.profile.vm_ip
    if not agent_ip:
        logger.error(f"Submission {db_submission.id} has no VM IP address defined")
        thread_db.close()
        return False
    agent_port = db_submission.profile.port
    
    url = "http://" + agent_ip + ":" + str(agent_port)

    try:
        response = requests.get(url + "/api/lock/status", timeout=(3, 10))
        data = response.json()
        if response.status_code != 200 or not isinstance(data, dict) or not isinstance(data.get("in_use"), bool):
            raise ValueError("Endpoint did not return a valid DetonatorAgent lock status")
        db_submission_add_log(thread_db, db_submission, f"Connected to agent at {url}")
        thread_db.close()
        return True
    except (requests.RequestException, ValueError) as e:
        db_submission_add_log(thread_db, db_submission, f"Could not connect to agent at {url}: {e}")
        thread_db.close()
        return False
 

def submit_file_to_agent(thread_db: Session, db_submission: Submission, agentApi: AgentApi) -> ExecutionFeedback:
    """Submit file to agent for execution. Returns ExecutionFeedback on success, or None on failure."""
    
    db_submission.agent_phase = "transmit"
    thread_db.commit()

    # get all required data into local variables
    filename = db_submission.file.filename
    exec_arguments = db_submission.file.exec_arguments
    runtime = db_submission.runtime
    drop_path = db_submission.drop_path
    execution_mode = db_submission.execution_mode
    
    # Read file content from disk
    file_path = os.path.join(UPLOAD_DIR, filename)
    if not os.path.isfile(file_path):
        # Hard error, as we cant scan anything
        db_submission_add_log(thread_db, db_submission, f"Error: File {filename} not found on disk")
        return ExecutionFeedback.ERROR
    with open(file_path, 'rb') as f:
        file_content = f.read()

    if len(file_content) == 0:
        db_submission_add_log(thread_db, db_submission, f"Error: File {filename} is empty (0 bytes), nothing to execute")
        return ExecutionFeedback.ERROR

    # Execute file on DetonatorAgent
    if not drop_path or drop_path == "":
        drop_path = "C:\\Users\\Public\\Downloads\\"
    if not exec_arguments:
        exec_arguments = ""
    db_submission_add_log(thread_db, db_submission, f"Executing file {filename} on DetonatorAgent at {db_submission.profile.vm_ip}")
    db_submission_add_log(thread_db, db_submission, f"Executing with for {runtime}s and path {drop_path}")
    exec_result = agentApi.ExecFile(filename, file_content, drop_path, exec_arguments, execution_mode)
    if not exec_result.success:
        db_submission_add_log(thread_db, db_submission, f"ExecFile failed: {exec_result.error_message}")
        return ExecutionFeedback.ERROR
    executionFeedback: ExecutionFeedback = exec_result.unwrap()
    return executionFeedback


def absorb_agent_edr_data(db, db_submission: Submission, agentApi: AgentApi,
                          finalize: bool = False, cloud_pending: bool = False) -> bool:
    submission_id = db_submission.id

    def agent_failure_reason(default: str) -> str:
        reason = getattr(agentApi, "last_error", None)
        return reason if isinstance(reason, str) and reason else default

    # Gather logs from Agent
    edrAlertsResponse: Optional[EdrAlertsResponse] = agentApi.GetEdrAlertsResponse(finalize=finalize)
    if edrAlertsResponse is None:
        reason = agent_failure_reason("agent returned no valid EDR response")
        logger.warning(f"Submission {submission_id}: could not get EDR logs from Agent: {reason}")
        if finalize:
            db_submission_add_log(
                db, db_submission,
                f"Final EDR collection failed: {reason}. Detection status cannot be confirmed by the local collector.")
            set_edr_verdict(db, db_submission, "observation_failed")
            db.commit()
        else:
            db_submission_add_log(
                db, db_submission,
                f"EDR poll failed: {reason}; will retry during the observation window")
        return False
    else:
        logger.info(f"Submission {submission_id}: got {len(edrAlertsResponse.alerts)} EDR alerts from Agent")
        if not edrAlertsResponse.success and not finalize:
            reason = agent_failure_reason("agent reported an unsuccessful EDR collection")
            db_submission_add_log(
                db, db_submission,
                f"EDR poll failed: {reason}; will retry during the observation window")

    for alert in edrAlertsResponse.alerts:
        exists = False
        for existing_alert in db_submission.alerts:
            if existing_alert.alert_id == alert.alertId:
                exists = True
                break
        if exists:
            continue

        # Convert Pydantic schema to SQLAlchemy model
        db_alert = SubmissionAlert(
            alert_id=alert.alertId,
            source=alert.source, 
            title=alert.title,
            severity=alert.severity,
            category=alert.category,
            detection_source=alert.detectionSource,
            detected_at=alert.detectedAt or datetime.utcnow(),
            raw=alert.raw,
            submission_id=db_submission.id
        )
        db_submission.alerts.append(db_alert)

    if edrAlertsResponse.detected or edrAlertsResponse.alerts:
        set_edr_verdict(db, db_submission, "detected")
    elif finalize:
        if not edrAlertsResponse.success:
            reason = agent_failure_reason("agent reported an unsuccessful EDR collection")
            db_submission_add_log(
                db, db_submission,
                f"Final EDR collection failed: {reason}. Detection status cannot be confirmed by the local collector.")
            verdict = "observation_failed"
        elif cloud_pending:
            verdict = "pending"
        elif not edrAlertsResponse.monitoringEnabled:
            verdict = "monitoring_disabled"
        else:
            verdict = "not_detected"
        set_edr_verdict(db, db_submission, verdict)
    # Empty/failed live polls are not final verdicts. In particular, they must
    # not erase a cloud alert or make the UI green while scanning continues.
    db.commit()
    return edrAlertsResponse.success
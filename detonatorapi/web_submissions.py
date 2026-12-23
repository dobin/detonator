from fastapi import APIRouter, Depends, HTTPException, Query, Request, Form
from sqlalchemy.orm import Session, joinedload, selectinload
from sqlalchemy import or_
from typing import List, Optional
from datetime import datetime, timezone
from copy import deepcopy
import logging

from detonatorapi.db_interface import db_submission_change_status_quick
from .database import get_db, File, Submission, SubmissionAlert
from .schemas import SubmissionResponse, SubmissionUpdate, FileCreateSubmission
from .connectors.azure_manager import get_azure_manager
from .db_interface import db_create_submission, db_get_profile_by_name, db_submission_add_log
from .utils import sanitize_runtime_seconds
from .token_auth import require_auth, get_user_from_request
from .edr_cloud.mde_cloud_plugin import CloudMdePlugin, format_mde_observation
from .edr_verdict import set_edr_verdict
from .censoring import submission_to_response

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/submissions", response_model=List[SubmissionResponse])
async def get_submissions(
    request: Request,
    skip: int = Query(0, description="Number of records to skip"),
    limit: int = Query(100, description="Maximum number of records to return"),
    status: Optional[str] = Query(None, description="Filter by submission status"),
    project: Optional[str] = Query(None, description="Filter by project name (case-insensitive partial match)"),
    edr_verdict: Optional[str] = Query(None, description="Filter by submission edr_verdict"),
    search: Optional[str] = Query(None, description="Search in project, submission comment, file comment, or filename"),
    user_filter: Optional[str] = Query(None, description="Filter by user (guest/admin/all)", alias="user"),
    db: Session = Depends(get_db)
):
    """Get submissions with filtering capabilities"""
    query = db.query(Submission).options(joinedload(Submission.file), joinedload(Submission.profile), joinedload(Submission.alerts))
    
    # Filter by user if guest
    user = get_user_from_request(request)
    if user == "guest":
        query = query.filter(Submission.user == "guest")

    if user_filter and user_filter != "all":
        query = query.filter(Submission.user == user_filter)
    
    # Apply filters
    if status:
        query = query.filter(Submission.status == status)
    
    if project:
        query = query.filter(Submission.project.ilike(f"%{project}%"))
    
    if edr_verdict:
        query = query.filter(Submission.edr_verdict.ilike(f"%{edr_verdict}%"))
    
    if search:
        # Search across multiple fields
        search_filter = or_(
            Submission.project.ilike(f"%{search}%"),
            Submission.comment.ilike(f"%{search}%"),
            Submission.file.has(File.filename.ilike(f"%{search}%")),
            Submission.file.has(File.comment.ilike(f"%{search}%"))
        )
        query = query.filter(search_filter)
    
    # Order by ID descending (newest first) and apply pagination
    submissions = query.order_by(Submission.id.desc()).offset(skip).limit(limit).all()
    is_admin = user == "admin"
    return [submission_to_response(submission, is_admin) for submission in submissions]


@router.get("/submissions/{submission_id}", response_model=SubmissionResponse)
async def get_submission(submission_id: int, request: Request, db: Session = Depends(get_db)):
    """Get a specific submission with file information"""
    db_submission = db.query(Submission).options(joinedload(Submission.file), joinedload(Submission.profile)).filter(Submission.id == submission_id).first()
    if db_submission is None:
        raise HTTPException(status_code=404, detail="Submission not found")
    
    # Check if user has access to this submission
    # Lets allow all for now
    #user = get_user_from_request(request)
    #if user == "guest" and db_submission.user != "guest":
    #    raise HTTPException(status_code=401, detail="Unauthorized access")
    is_admin = get_user_from_request(request) == "admin"
    return submission_to_response(db_submission, is_admin)


@router.put("/submissions/{submission_id}", response_model=SubmissionResponse)
async def update_submission(
    submission_id: int,
    submission_update: SubmissionUpdate,
    db: Session = Depends(get_db),
    _: None = Depends(require_auth),
):
    """Update a submission"""
    db_submission = db.query(Submission).filter(Submission.id == submission_id).first()
    if db_submission is None:
        raise HTTPException(status_code=404, detail="Submission not found")
    
    # Update fields
    update_data = submission_update.dict(exclude_unset=True)
    # Status transitions are controlled by the state machine; reject caller-supplied status changes
    update_data.pop("status", None)
    if "runtime" in update_data:
        try:
            update_data["runtime"] = sanitize_runtime_seconds(update_data["runtime"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    for field, value in update_data.items():
        setattr(db_submission, field, value)
    
    db_submission.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(db_submission)
    return db_submission


@router.post("/files/{file_id}/createsubmission", response_model=SubmissionResponse)
async def file_create_submission(
    file_id: int,
    request: Request,
    profile_name: str = Form(...),
    execution_mode: str = Form("exec"),
    runtime: int = Form(10),
    password: Optional[str] = Form(None),
    drop_path: Optional[str] = Form(""),
    comment: Optional[str] = Form(None),
    project: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    _: None = Depends(require_auth),
):
    """Create a new submission for an existing file"""
    # Check if file exists
    db_file = db.query(File).filter(File.id == file_id).first()
    if db_file is None:
        raise HTTPException(status_code=404, detail="File not found")
    
    # Check if allowed
    profile = db_get_profile_by_name(db, profile_name)
    if not profile:
        raise HTTPException(status_code=400, detail="Profile not found")
    if not profile.enabled:
        raise HTTPException(status_code=400, detail="Profile is disabled")
    
    # Password check
    if len(profile.password) > 0:
        if not password or password != profile.password:
            raise HTTPException(status_code=403, detail="Invalid password for profile")

    # Extract data with defaults
    comment = comment or ""
    project = project or ""
    try:
        runtime_sanitized = sanitize_runtime_seconds(runtime)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    runtime_final = runtime_sanitized if runtime_sanitized is not None else 10
    drop_path = drop_path or ""
    execution_mode = execution_mode or "exec"
    
    if not profile_name:
        raise HTTPException(status_code=400, detail="Profile is required")
    
    # Create the submission
    submission_id = db_create_submission(
        db,
        file_id,
        profile_name,
        comment,
        project,
        runtime=runtime_final,
        drop_path=drop_path,
        execution_mode=execution_mode,
        user=get_user_from_request(request),
    )
    
    # Retrieve the created submission to return full details
    db_submission = db.query(Submission).options(joinedload(Submission.file), joinedload(Submission.profile)).filter(Submission.id == submission_id).first()
    is_admin = get_user_from_request(request) == "admin"
    return submission_to_response(db_submission, is_admin)


@router.post("/submissions/{submission_id}/shutdown-vm")
async def shutdown_vm_for_submission(
    submission_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(require_auth),
):
    """Manually shutdown VM for a submission (for testing purposes)"""
    db_submission = db.query(Submission).filter(Submission.id == submission_id).first()
    if db_submission is None:
        raise HTTPException(status_code=404, detail="Submission not found")
    
    db_submission_change_status_quick(db, db_submission, "stop")
    return {"message": "VM shutdown initiated"}


@router.post("/submissions/{submission_id}/repoll-mde")
def repoll_mde(
    submission_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(require_auth),
):
    """Fetch MDE alerts once for a completed submission without resolving them."""
    submission = db.query(Submission).options(joinedload(Submission.profile)).filter(Submission.id == submission_id).first()
    if submission is None:
        raise HTTPException(status_code=404, detail="Submission not found")
    if submission.completed_at is None or submission.absorber_status == "running":
        raise HTTPException(status_code=409, detail="Wait for submission processing and cloud polling to finish")
    profile_data = deepcopy(submission.profile.data) if submission.profile else {}
    if not profile_data or not profile_data.get("edr_mde"):
        raise HTTPException(status_code=400, detail="Submission profile has no MDE configuration")

    created_at, completed_at, profile_id = submission.created_at, submission.completed_at, submission.profile_id
    # Do not hold a database transaction open during the external request.
    db.rollback()
    plugin = CloudMdePlugin()
    try:
        if not plugin.InitializeClient(profile_data) or not plugin.mdeClient:
            raise RuntimeError("MDE client initialization failed")
        mde_config = profile_data["edr_mde"]
        fetched = plugin.mdeClient.fetch_alerts(
            mde_config.get("device_id"), mde_config.get("hostname"), created_at, completed_at
        )
        observed_at = datetime.now(timezone.utc)
        alerts = plugin.convert_mde_alerts(fetched)
    except Exception:
        logger.exception("Manual MDE poll failed for submission %s", submission_id)
        raise HTTPException(status_code=502, detail="MDE poll failed; check server logs")

    # Acquire a write lock and reject a changed attempt before storing results.
    locked = db.query(Submission).filter(
        Submission.id == submission_id, Submission.created_at == created_at,
        Submission.completed_at == completed_at, Submission.profile_id == profile_id,
        Submission.absorber_status != "running",
    ).update({Submission.updated_at: Submission.updated_at}, synchronize_session=False)
    if not locked:
        db.rollback()
        raise HTTPException(status_code=409, detail="Submission changed while polling; results discarded")
    db.expire_all()
    submission = db.query(Submission).options(joinedload(Submission.profile)).filter(Submission.id == submission_id).first()
    if not submission or not submission.profile or submission.profile.data != profile_data:
        db.rollback()
        raise HTTPException(status_code=409, detail="Submission profile changed while polling; results discarded")

    existing_ids = {alert.alert_id for alert in submission.alerts}
    added = 0
    observation_messages = []
    for alert in alerts:
        if alert.alert_id in existing_ids:
            continue
        existing_ids.add(alert.alert_id)
        alert.submission_id = submission_id
        db.add(alert)
        added += 1
        observation_messages.append(format_mde_observation(alert, observed_at, "manual poll", submission_id))
    if alerts:
        set_edr_verdict(db, submission, "detected", expected_created_at=created_at)
    submission.server_logs = (submission.server_logs or "") + (
        f"[{datetime.utcnow().isoformat()}] Manual MDE poll: {len(alerts)} matching alert(s), {added} new\n"
    )
    for message in observation_messages:
        submission.server_logs += f"[{datetime.utcnow().isoformat()}] {message}\n"
    db.commit()
    for message in observation_messages:
        logger.info(message)
    return {"message": f"MDE poll complete: {len(alerts)} matching alert(s), {added} new.",
            "matched": len(alerts), "added": added}


@router.post("/submissions/{submission_id}/resubmission")
async def resubmission(
    submission_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(require_auth),
):
    """Resubmission a submission that's in error status by resetting it to fresh status"""
    db_submission = db.query(Submission).filter(Submission.id == submission_id).first()
    if db_submission is None:
        raise HTTPException(status_code=404, detail="Submission not found")
    
    #active_states = {"instantiating", "connecting", "processing", "stopping", "removing", "killing"}
    #if db_submission.status in active_states:
    #    raise HTTPException(status_code=400, detail=f"Cannot resubmit a submission in active state '{db_submission.status}'")
    
    if db_submission.profile and not db_submission.profile.enabled:
        raise HTTPException(status_code=400, detail="Profile is disabled")

    # Delete all SubmissionAlerts for this submission
    db.query(SubmissionAlert).filter(SubmissionAlert.submission_id == submission_id).delete()
    
    # Reset submission to fresh status
    db_submission.status = "fresh"
    db_submission.created_at = datetime.utcnow()
    db_submission.updated_at = datetime.utcnow()
    
    # and all the possile fields
    db_submission.server_logs = ""
    db_submission.process_output = ""
    db_submission.agent_logs = ""
    db_submission.rededr_events = ""
    db_submission.rededr_logs = ""
    db_submission.edr_verdict = ""
    db_submission.completed_at = None
    db_submission.agent_phase = ""
    db_submission.absorber_status = ""
    
    # Add log entry about the resubmission
    log_message = f"[{datetime.utcnow().isoformat()}] Submission reset to 'fresh' status for reprocessing"
    db_submission_add_log(db, db_submission, log_message)
    
    db.commit()
    db.refresh(db_submission)
    
    return {"message": "Submission status reset to 'fresh' for reprocessing", "submission_id": submission_id, "status": db_submission.status}


@router.post("/submissions/{submission_id}/stop_exec")
async def stop_submission_execution(
    submission_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(require_auth),
):
    """Stop execution of a submission"""
    db_submission = db.query(Submission).filter(Submission.id == submission_id).first()
    if db_submission is None:
        raise HTTPException(status_code=404, detail="Submission not found")
    
    # Add log entry about the stop request
    log_message = f"User requested to stop submission execution"
    db_submission.agent_phase = "stop"
    db_submission_add_log(db, db_submission, log_message)
    
    db.commit()
    
    return {"message": "Stop execution request logged", "submission_id": submission_id}


@router.delete("/submissions/{submission_id}")
async def delete_submission(
    submission_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(require_auth),
):
    """Delete a specific submission"""
    db_submission = db.query(Submission).filter(Submission.id == submission_id).first()
    if db_submission is None:
        raise HTTPException(status_code=404, detail="Submission not found")
    
    db.delete(db_submission)
    db.commit()
    return {"message": "Submission deleted successfully"}

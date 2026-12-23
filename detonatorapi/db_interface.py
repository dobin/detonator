from typing import Optional, List
from datetime import datetime
import logging
import os
from .settings import UPLOAD_DIR
import random
import string
from werkzeug.utils import secure_filename

from .database import Submission, File, Profile, get_db_direct
from .utils import mylog

logger = logging.getLogger(__name__)


#
def db_submission_change_status(submission_id: int, status: str, log_message: str = ""):
    thread_db = get_db_direct()
    db_submission = thread_db.get(Submission, submission_id)

    ret = db_submission_change_status_quick(thread_db, db_submission, status, log_message)
    thread_db.close()
    return ret


# Change the status of a submission in the database
# Only use this when you know what you are doing:
# - as a shortcut
# - and not use the db_submission after this
# - or before this
def db_submission_change_status_quick(db, db_submission: Submission, status: str, log_message: str = ""):
    logger.info(f"Submission {db_submission.id} status change from {db_submission.status} to {status}")
    
    db_submission.status = status

    if log_message != "":
        logger.info("  " + log_message)

    #db_submission.updated_at = datetime.utcnow()
    db.commit()


def db_submission_add_log(db, db_submission, log_message: str):
    if log_message is None or log_message == "":
        return
    log = f"[{datetime.utcnow().isoformat()}] {log_message}"
    logger.info(log_message)
    db_submission.server_logs += log + "\n"

    db.commit()


def db_create_file(
        db, 
        filename: str, 
        content: bytes, 
        source_url: str = "", 
        comment: str = "", 
        exec_arguments: str = "", 
        user: str = "",
) -> int:
    file_hash = File.calculate_hash(content)
 
    # prepend 4 random chars to filename to avoid collisions
    filename = secure_filename(filename)
    rand_str = ''.join(random.choices(string.ascii_letters + string.digits, k=4))
    actual_filename = f"{rand_str}_{filename}"

    # Write file content to disk
    file_path = os.path.join(UPLOAD_DIR, f"{actual_filename}")
    with open(file_path, 'wb') as f:
        f.write(content)
    
    # DB: Create file record with path instead of content
    db_file = File(
        filename=actual_filename,
        file_hash=file_hash,
        source_url=source_url,
        comment=comment,
        exec_arguments=exec_arguments,
        user=user
    )
    db.add(db_file)
    try:
        db.commit()
    except Exception:
        try:
            os.remove(file_path)
        except OSError:
            pass
        raise

    logger.info(f"DB: Created file {db_file.id} with filename: {actual_filename}")
    return db_file.id


def db_create_profile(db, 
                      name: str, 
                      vm_ip: str|None,
                      connector: str, 
                      port: int, 
                      rededr_port: int|None, 
                      data: dict, 
                      default_drop_path: str = "", 
                      comment: str = "", 
                      password: str = ""):
    """Create a new profile in the database"""
    db_profile = Profile(
        name=name,
        connector=connector,
        vm_ip=vm_ip,
        port=port,
        rededr_port=rededr_port,
        default_drop_path=default_drop_path,
        comment=comment,
        data=data,
        password=password
    )
    db.add(db_profile)
    db.commit()
    db.refresh(db_profile)
    
    logger.info(f"DB: Created profile {db_profile.id} with name: {name}")
    return db_profile.id


def db_get_profile_id_by_name(db, name: str) -> Optional[int]:
    """Get profile ID by name"""
    profile = db.query(Profile).filter(Profile.name == name).first()
    if profile:
        return profile.id
    return None

def db_get_profile_by_name(db, name: str) -> Optional[Profile]:
    """Get a profile by name"""
    return db.query(Profile).filter(Profile.name == name).first()


def db_get_profile_by_id(db, profile_id: int) -> Optional[Profile]:
    """Get a profile by ID"""
    return db.query(Profile).filter(Profile.id == profile_id).first()


def db_list_profiles(db) -> List[Profile]:
    """List all profiles"""
    return db.query(Profile).all()


def db_create_submission(
    db,
    file_id: int,
    profile_name: str,
    comment: str = "",
    project: str = "",
    runtime: int = 10,
    drop_path: str = "",
    execution_mode: str = "exec",
    user: str = "",
) -> int:
    """Create a submission using a profile name instead of profile_id"""
    profile = db_get_profile_by_name(db, profile_name)
    if not profile:
        raise ValueError(f"Profile '{profile_name}' not found")
    if not profile.enabled:
        raise ValueError(f"Profile '{profile_name}' is disabled")
    
    # get default_drop_path from profile if none given
    # always make sure drop_path is set
    if drop_path == "" and profile.default_drop_path != "":
        drop_path = profile.default_drop_path

    # Create submission directly with the profile instance
    db_submission = Submission(
        file_id=file_id,
        profile_id=profile.id,
        comment=comment,
        project=project,
        runtime=runtime,
        drop_path=drop_path,
        execution_mode=execution_mode,
        user=user,
        server_logs=mylog(f"DB: Submission created"),
        status="fresh",
    )
    db.add(db_submission)
    db.commit()
    logger.info(f"DB: Created submission {db_submission.id}")
    return db_submission.id

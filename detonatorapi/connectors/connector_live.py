import logging
import threading
from typing import Dict, List, Optional

from detonatorapi.db_interface import db_submission_change_status
from detonatorapi.database import get_db_direct, Submission
from detonatorapi.agent.agent_api import AgentApi

from .connector import ConnectorBase

logger = logging.getLogger(__name__)


class ConnectorLive(ConnectorBase):
    def __init__(self):
        pass

    def init(self) -> bool:
        return True

    def get_description(self) -> str:
        """Return a description of what this connector does"""
        return "Connects to already running virtual machine"
    
    def get_comment(self) -> str:
        """Return additional comments about this connector"""
        return "Wait time: Instant. Reproducability: Low"
    
    def get_sample_data(self) -> Dict[str, str]:
        """Return sample data for this connector"""
        return {
        }

    def is_available(self, submission_id: int) -> bool:
        """Check if the agent is reachable, not locked, and no other submission
        is already active on this profile."""
        return self.availability_status(submission_id)[0]

    def availability_status(self, submission_id: int) -> tuple[bool, Optional[str]]:
        """Explain why a Live profile cannot start this submission yet."""
        db = get_db_direct()
        try:
            submission = db.get(Submission, submission_id)
            if not submission:
                return False, "submission was not found"
            profile_name = submission.profile.name if submission.profile else "profile"

            # Check if another submission is already using this profile's VM
            # Queued 'fresh' submissions do not reserve the VM; only a submission
            # that has started (or is awaiting cleanup) does.
            other_active = db.query(Submission).filter(
                Submission.id != submission_id,
                Submission.status.not_in(["fresh", "finished", "error"]),
                Submission.profile_id == submission.profile_id
            ).order_by(Submission.id.asc()).first()
            if other_active:
                reason = (
                    f"profile '{profile_name}' is reserved by submission #{other_active.id} "
                    f"(status '{other_active.status}')"
                )
                if other_active.status == "cleanup_required":
                    reason += (
                        f"; this blocks profile '{profile_name}'. Resubmit or delete "
                        f"submission #{other_active.id} to release it (check the VM's "
                        "DetonatorAgent first only if Server Logs show agent failures)"
                    )
                return False, reason

            agent_ip = submission.profile.vm_ip
            agent_port = submission.profile.port
            if not agent_ip:
                return False, f"profile '{profile_name}' has no VM IP configured"
            agent_api = AgentApi(agent_ip, agent_port)
            if not agent_api.IsReachable():
                return False, f"DetonatorAgent at {agent_ip}:{agent_port} is not reachable"
            if agent_api.IsInUse():
                return False, f"DetonatorAgent at {agent_ip}:{agent_port} is locked/in use"
            return True, None
        finally:
            db.close()

    def instantiate(self, submission_id: int):
        # nothing todo here, the VM is already running
        db_submission_change_status(submission_id, "connect")


    def connect(self, submission_id: int):
        # default agent connect
        super().connect(submission_id)


    def process(self, submission_id: int, pre_wait: int = 0):
        # default agent submission
        super().process(submission_id, pre_wait=pre_wait)


    def stop(self, submission_id: int):
        # nothing todo here, VM keeps running
        db_submission_change_status(submission_id, "finished")


    def remove(self, submission_id: int):
        # nothing todo here, VM keeps running
        db_submission_change_status(submission_id, "finished")


    def kill(self, submission_id: int):
        # nothing todo here, VM keeps running
        db_submission_change_status(submission_id, "finished")

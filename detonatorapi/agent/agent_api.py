from enum import Enum
import requests
from typing import List, Optional, Dict
import json
import logging
import random
from uuid import uuid4
from .feedbackcontainer import FeedbackContainer
from detonatorapi.schemas import EdrAlertsResponse, EdrAlertResponse

logger = logging.getLogger(__name__)
HTTP_TIMEOUT = (3.0, 30.0)  # connect/read; mutating requests are never retried
EXECUTION_TIMEOUT = (3.0, 180.0)  # upload, AV observation and GUI startup


class ExecutionFeedback(Enum):
    OK = 0,
    ERROR = 1,
    VIRUS = 2
    FILE_DETECTED = 3
    LAUNCH_BLOCKED = 4


# Note: Copy from https://github.com/dobin/AgentUi/blob/main/rededrapi.py

class AgentApi:
    def __init__(self, agent_ip: str, agent_port: int = 8080):
        self.agent_url = "http://" + agent_ip + ":" + str(agent_port)
        self.execution_started: Optional[bool] = None
        self.detection_stage: Optional[str] = None
        self.attempt_rejected = False
        self._lock_owner = uuid4().hex
        self.last_error: Optional[str] = None


    def IsInUse(self) -> bool:
        # Check if Agent is locked
        url = self.agent_url + "/api/lock/status"
        try:
            response = requests.get(url, timeout=HTTP_TIMEOUT)
            if response.status_code == 200:
                data = response.json()
                if not isinstance(data, dict) or not isinstance(data.get("in_use"), bool):
                    logger.warning("Agent: CheckLock response missing 'in_use' key")
                    return True  # Unknown availability must not schedule work.

                is_in_use = data["in_use"]
                return is_in_use
            else:
                logger.warning("Agent: CheckLock error: {} {}".format(response.status_code, response.text))
                return True
        except (requests.exceptions.RequestException, ValueError) as e:
            logger.warning(f"Agent: CheckLock error: {e}")
            return True


    def IsReachable(self) -> bool:
        # Check if Agent is reachable
        try:
            response = requests.get(self.agent_url + "/api/lock/status", timeout=(0.5, 1.0))
            data = response.json()
            return response.status_code == 200 and isinstance(data, dict) and isinstance(data.get("in_use"), bool)
        except (requests.exceptions.RequestException, ValueError):
            return False
        

    def AcquireLock(self) -> FeedbackContainer[None]:
        # Acquire lock
        url = self.agent_url + "/api/lock/acquire"
        try:
            response = requests.post(url, params={"owner_token": self._lock_owner}, timeout=HTTP_TIMEOUT)
            if response.status_code != 200:
                error_msg = f"LockAcquire failed: {response.status_code} {response.text}"
                logger.warning(f"Agent: {error_msg}")
                return FeedbackContainer.error(error_msg)
        except requests.exceptions.RequestException as e:
            # The server may have acquired the lock before its response was
            # lost. Reconcile ownership, never blindly release another client.
            try:
                status_response = requests.get(self.agent_url + "/api/lock/status",
                    params={"owner_token": self._lock_owner}, timeout=HTTP_TIMEOUT)
                status = status_response.json()
                if status_response.status_code == 200 and isinstance(status, dict) and status.get("ownedByRequester") is True:
                    return FeedbackContainer.ok()
            except (requests.exceptions.RequestException, ValueError):
                pass
            error_msg = f"LockAcquire error: {e}"
            logger.warning(f"Agent: {error_msg}")
            return FeedbackContainer.error(error_msg)
        return FeedbackContainer.ok()
    

    def ReleaseLock(self, *, force: bool = False) -> FeedbackContainer[None]:
        # Workers release only their own reservation. Explicit operator recovery
        # omits the token so a newly constructed client can unlock a stale owner.
        url = self.agent_url + "/api/lock/release"
        try:
            params = {} if force else {"owner_token": self._lock_owner}
            response = requests.post(url, params=params, timeout=HTTP_TIMEOUT)
            if response.status_code != 200:
                error_msg = f"LockRelease failed: {response.status_code} {response.text}"
                logger.warning(f"Agent: {error_msg}")
                return FeedbackContainer.error(error_msg)
        except requests.exceptions.RequestException as e:
            error_msg = f"LockRelease error: {e}"
            logger.warning(f"Agent: {error_msg}")
            return FeedbackContainer.error(error_msg)
        return FeedbackContainer.ok()

    
    def KillProcess(self, stop_collection: bool = True) -> FeedbackContainer[None]:
        # kill running process
        url = self.agent_url + "/api/execute/kill"
        try:
            response = requests.post(url, params={"stop_collection": str(stop_collection).lower()}, timeout=HTTP_TIMEOUT)
            if response.status_code != 200:
                error_msg = f"kill error: {response.status_code} {response.text}"
                logger.warning(f"Agent: {error_msg}")
                return FeedbackContainer.error(error_msg)
            try:
                payload = response.json()
            except ValueError:
                return FeedbackContainer.error("Agent cleanup response is not valid JSON")
            if not isinstance(payload, dict) or payload.get("status") != "ok":
                return FeedbackContainer.error(f"Agent cleanup failed or returned an unknown status: {response.text[:500]}")
        except requests.exceptions.RequestException as e:
            error_msg = f"kill error: {e}"
            logger.warning(f"Agent: {error_msg}")
            return FeedbackContainer.error(error_msg)
        
        return FeedbackContainer.ok()


    def ExecFile(self, filename: str, file_data: bytes, drop_path: str, exec_arguments: str, execution_mode: str) -> FeedbackContainer[ExecutionFeedback]:
        url = self.agent_url + "/api/execute/exec"
        self.execution_started = None
        self.detection_stage = None
        self.attempt_rejected = False
        
        xor_key = random.randint(64, 255)
        encrypted_data = bytes([b ^ xor_key for b in file_data])
        
        files = {
            "file": (filename, encrypted_data),
        }
        # add trailing slash just to make sure
        if not drop_path.endswith("\\"):
            drop_path += "\\"
        data = {
            "drop_path": drop_path,
            "executable_args": exec_arguments,
            "xor_key": str(xor_key),
            "execution_mode": execution_mode,
#            "executable_name": "",
        }
        # multipart form-data
        try:
            response = requests.post(url, files=files, data=data, timeout=EXECUTION_TIMEOUT)
            
            # its json response for both 200 and 500
            try:
                j = response.json()
            except ValueError:
                return FeedbackContainer.error(f"Agent execution returned invalid JSON (HTTP {response.status_code}): {response.text[:500]}")
            if not isinstance(j, dict):
                return FeedbackContainer.error("Agent execution response is not an object")
            started = j.get("executionStarted")
            self.execution_started = started if isinstance(started, bool) else None
            self.detection_stage = j.get("detectionStage")
            self.attempt_rejected = j.get("attemptAccepted") is False
            # j.Status: string ("ok", "virus", "error")
            # j.Pid: int (0 means weirdness)
            # j.Message: optional message

            if response.status_code != 200:
                error_message = j.get("message", response.text)
                logger.warning(f"Agent didnt like our data: {error_message}")
                return FeedbackContainer.error(error_message)

            status = j.get("status", "")
            pid = j.get("pid", 0)
            message = j.get("message", "")

            if status == "ok":
                if isinstance(pid, bool) or not isinstance(pid, int) or pid < -1:
                    return FeedbackContainer.error("Agent success response has an invalid PID")
                if pid != 0:
                    # All good. It is executed and tracked
                    logger.info(f"Agent: File {filename} executed successfully with PID {pid}")
                else: 
                    # Likely executed, but no pid found
                    logger.warning(f"Agent: File {filename} executed, but PID is 0 (possible tracking or execution issue)")   
                    if message and message!= "":
                        logger.warning(f"Agent message: {message}")
                return FeedbackContainer.ok(ExecutionFeedback.OK)
            elif status == "error":
                # Something went wrong when executing the file
                logger.warning(f"Agent: File {filename} error when executing: {message}")
                return FeedbackContainer.ok(ExecutionFeedback.ERROR)
            elif status == "virus":
                logger.info(f"Agent: File {filename} detected at stage {self.detection_stage or 'unknown'}: {message}")
                logger.info(f"Agent detection evidence: {j.get('detectionEvidence')}, native code: {j.get('nativeErrorCode')}")
                if self.detection_stage == "write" and self.execution_started is False:
                    return FeedbackContainer.ok(ExecutionFeedback.FILE_DETECTED)
                if self.detection_stage == "launch":
                    return FeedbackContainer.ok(ExecutionFeedback.LAUNCH_BLOCKED)
                # Legacy agents conflate write detection and launch blocking.
                # Preserve their positive detection, but do not invent a stage.
                return FeedbackContainer.ok(ExecutionFeedback.VIRUS)
            else: 
                logger.warning(f"Agent: Unknown status in ExecFile response: {status}")
                return FeedbackContainer.error(f"Unknown agent execution status: {status}")

        except requests.exceptions.RequestException as e:
            error_msg = f"Request exception: {e}"
            logger.warning(f"Agent HTTP response error: {error_msg}")
            return FeedbackContainer.error(error_msg)
        
    
    def GetLockStatus(self) -> bool:
        return self.IsInUse()
        

    def GetAgentLogs(self) -> Optional[str]:
        url = self.agent_url + "/api/logs/agent"
        self.last_error = None
        try:
            response = requests.get(url, timeout=HTTP_TIMEOUT)
            if response.status_code == 200:
                data = response.text
                return data
            else:
                self.last_error = f"HTTP {response.status_code} from {url}: {response.text[:300]}"
                logger.warning(f"Agent HTTP response error: {response.status_code} {response.text}")
                return None
        except requests.exceptions.RequestException as e:
            self.last_error = f"request to {url} failed: {e}"
            logger.warning(f"Agent HTTP response error: {e}")
            return None
        

    def ClearAgentLogs(self) -> bool:
        url = self.agent_url + "/api/logs/agent"
        self.last_error = None
        try:
            response = requests.delete(url, timeout=HTTP_TIMEOUT)
            if response.status_code == 200:
                return True
            else:
                self.last_error = f"HTTP {response.status_code} from {url}: {response.text[:300]}"
                logger.warning(f"Agent HTTP response error: {response.status_code} {response.text}")
                return False
        except requests.exceptions.RequestException as e:
            self.last_error = f"request to {url} failed: {e}"
            logger.warning(f"Agent HTTP response error: {e}")
            return False
        

    def GetEdrAlertsResponse(self, finalize: bool = False) -> Optional[EdrAlertsResponse]:
        url = self.agent_url + ("/api/logs/edr/stop" if finalize else "/api/logs/edr")
        self.last_error = None
        try:
            response = requests.post(url, timeout=HTTP_TIMEOUT) if finalize else requests.get(url, timeout=HTTP_TIMEOUT)
            if response.status_code != 200:
                self.last_error = f"HTTP {response.status_code} from {url}: {response.text[:300]}"
                logger.warning(f"Agent HTTP response error: {response.status_code} {response.text}")
                return None

            try:
                data = response.json()
            except ValueError as exc:
                self.last_error = f"invalid JSON from {url}: {exc}"
                logger.warning(f"Agent: Invalid EDR response JSON: {exc}")
                return None

            if not isinstance(data, dict):
                self.last_error = f"response from {url} is not a JSON object"
                logger.warning("Agent: EDR response payload is not a dict")
                return None

            alerts_raw = data.get("alerts")
            if not isinstance(alerts_raw, list):
                self.last_error = f"response from {url} has no alert list"
                logger.warning("Agent: EDR alerts payload is not a list")
                return None

            alerts: List[EdrAlertResponse] = []
            complete = True
            for idx, alert in enumerate(alerts_raw):
                if not isinstance(alert, dict):
                    logger.warning(f"Agent: Alert #{idx} is not a dict: {alert}")
                    complete = False
                    continue
                try:
                    alerts.append(EdrAlertResponse(**alert))
                except TypeError as exc:
                    logger.warning(f"Agent: Alert #{idx} has unexpected shape: {exc} -- payload={alert}")
                    complete = False
                except Exception as exc:
                    # e.g. pydantic ValidationError for null/malformed fields
                    logger.warning(f"Agent: Alert #{idx} failed validation: {exc} -- payload={alert}")
                    complete = False

            if not complete:
                self.last_error = f"response from {url} contained malformed alert entries"
            elif data.get("success") is not True:
                self.last_error = f"agent reported unsuccessful EDR collection ({url})"

            return EdrAlertsResponse(
                success=data.get("success") is True and complete and isinstance(data.get("detected"), bool)
                        and isinstance(data.get("monitoringEnabled", True), bool),
                alerts=alerts,
                detected=data.get("detected") is True or bool(alerts),
                monitoringEnabled=data.get("monitoringEnabled", True) is True,
            )
        except requests.exceptions.RequestException as e:
            self.last_error = f"request to {url} failed: {e}"
            logger.warning(f"Agent HTTP response error: {e}")
            return None
        except Exception as e:
            self.last_error = f"error parsing EDR response from {url}: {e}"
            logger.warning(f"Agent error parsing EDR response: {e}")
            return None


    def GetProcessOutput(self) -> Optional[str]:
        url = self.agent_url + "/api/logs/execution"
        self.last_error = None
        try:
            response = requests.get(url, timeout=HTTP_TIMEOUT)
            if response.status_code == 200:
                data = response.text
                return data
            else:
                self.last_error = f"HTTP {response.status_code} from {url}: {response.text[:300]}"
                logger.warning(f"Agent HTTP response error: {response.status_code} {response.text}")
                return None
        except requests.exceptions.RequestException as e:
            self.last_error = f"request to {url} failed: {e}"
            logger.warning(f"Agent HTTP response error: {e}")
            return None

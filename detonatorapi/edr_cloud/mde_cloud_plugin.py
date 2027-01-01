import logging
import math
import threading
import pprint
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Tuple, List
from sqlalchemy.orm import Session, joinedload
import json

from detonatorapi.database import get_db_direct, Submission, SubmissionAlert, Profile
from detonatorapi.db_interface import db_submission_add_log, db_submission_change_status_quick
from detonatorapi.edr_cloud.mde_cloud_client import MdeCloudClient
from .edr_cloud import EdrCloud


logger = logging.getLogger(__name__)


def format_mde_observation(alert: SubmissionAlert, observed_at: datetime, method: str, submission_id: int) -> str:
    """Describe when this submission first retrieved a new alert from Graph."""
    try:
        raw = json.loads(alert.raw)
        if not isinstance(raw, dict):
            raw = {}
    except (TypeError, ValueError):
        raw = {}

    def parse_timestamp(value):
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.astimezone(timezone.utc) if parsed.utcoffset() is not None else None
        except (ValueError, OverflowError):
            return None

    def elapsed(start, end):
        return f"{(end - start).total_seconds():.3f}s" if start is not None and end is not None else "unavailable"

    first_raw = raw.get("firstActivityDateTime")
    created_raw = raw.get("createdDateTime")
    first = parse_timestamp(first_raw)
    created = parse_timestamp(created_raw)
    return (
        f"MDE alert first observed ({method}): submission_id={submission_id}, alert_id={alert.alert_id}, "
        f"firstActivityDateTime={first_raw or 'unavailable'}, createdDateTime={created_raw or 'unavailable'}, "
        f"observed_at={observed_at.isoformat()}, "
        f"activity_to_creation={elapsed(first, created)}, "
        f"creation_to_observation={elapsed(created, observed_at)}, "
        f"activity_to_observation={elapsed(first, observed_at)}"
    )


class CloudMdePlugin(EdrCloud):

    def __init__(self):
        super().__init__()
        self.mdeClient: MdeCloudClient | None = None


    @staticmethod
    def is_relevant(profile_data: dict) -> bool:
        edr_info = profile_data.get("edr_mde", None)
        return edr_info is not None


    def InitializeClient(self, profile_data) -> bool:
        mydata = profile_data.get("edr_mde", {})

        required_keys = ("tenant_id", "client_id")
        for key in required_keys:
            if key not in mydata:
                raise RuntimeError(f"Profile data edr_mde missing key: {key}")

        if "polling_time_minutes" in mydata:
            polling_minutes = mydata["polling_time_minutes"]
            if isinstance(polling_minutes, bool) or not isinstance(polling_minutes, int) or not 0 <= polling_minutes <= 5256000:
                raise ValueError("edr_mde.polling_time_minutes must be an integer between 0 and 5256000")
            self.polling_time = timedelta(minutes=polling_minutes)
            
        self.mdeClient = MdeCloudClient(
            tenant_id=mydata.get("tenant_id", ""),
            client_id=mydata.get("client_id", ""),
        )
        return True


    def poll(self, db: Session, submission: Submission) -> bool:
        if not submission.profile:
            return False
        device_info = submission.profile.data.get("edr_mde", None)
        if not device_info:
            return False
        device_hostname = device_info.get("hostname", None)
        if not self.mdeClient:
            raise RuntimeError("MDE Client not initialized")

        # Determine polling window
        now = datetime.utcnow()
        time_from = submission.created_at
        time_to = submission.completed_at or now
        
        # Log
        deadline = self.polling_deadline(submission)
        remaining = "pending completion" if deadline is None else f"{max(0, math.ceil((deadline - now).total_seconds()))}s"
        end = time_to.time().isoformat(timespec="microseconds") if time_from.date() == time_to.date() else time_to.isoformat(timespec="microseconds")
        poll_msg = f"MDE poll {submission.id}: {time_from.isoformat(timespec='microseconds')}-{end} UTC, remaining: {remaining}"
        db_submission_add_log(db, submission, poll_msg)

        # Fetch alerts from MDE, convert to our format, and store new alerts in DB
        mde_alerts = self.mdeClient.fetch_alerts(device_hostname, time_from, time_to)
        observed_at = datetime.now(timezone.utc)
        alerts: List[SubmissionAlert] = self.convert_mde_alerts(mde_alerts)
        existing_ids = {alert.alert_id for alert in submission.alerts}
        new_alerts = []
        for alert in alerts:
            if alert.alert_id in existing_ids:
                continue
            existing_ids.add(alert.alert_id)
            new_alerts.append(alert)

        self.store_alerts(db, submission, alerts)
        if new_alerts:
            for alert in new_alerts:
                db_submission_add_log(db, submission, format_mde_observation(alert, observed_at, "automatic poll", submission.id))
            titles = ", ".join(alert.title or str(alert.alert_id) for alert in new_alerts)
            new_alerts_msg = (
                f"MDE poll for submission {submission.id}: gathered "
                f"{len(new_alerts)} new alert(s): {titles}"
            )
            db_submission_add_log(db, submission, new_alerts_msg)
            logger.info(new_alerts_msg)

        return True


    def convert_mde_alerts(self, alerts: List[dict]) -> List[SubmissionAlert]:
        converted_alerts: List[SubmissionAlert] = []
        for alert in alerts:
            # Graph's "title" is a human description ("An active 'X' malware was
            # blocked"), while threatDisplayName is the actual Defender threat
            # name ("Trojan:Win32/X.B!ml") used by threat-intel enrichment and
            # shown in the Threat column. Prefer it whenever it is present.
            mde_title = alert.get("title")
            threat_name = alert.get("threatDisplayName")
            if isinstance(threat_name, str):
                threat_name = threat_name.strip() or None
            title = threat_name or mde_title
            # We have: 
            #   createdDatetime
            #   lastUpdateDateTime
            #   firstActivityDateTime
            #   lastActivityDateTime
            detected_at_str = alert.get("firstActivityDateTime", None)
            detected_at = None
            if detected_at_str:
                try:
                    # Parse ISO 8601 format, e.g. "2026-05-17T15:15:53.4423363Z"
                    detected_at = datetime.fromisoformat(detected_at_str.replace("Z", "+00:00"))
                except (ValueError, TypeError) as exc:
                    logger.warning(f"Failed to parse detected_at '{detected_at_str}': {exc}")

            # Category: prefer the list form, fall back to single string
            categories = alert.get("categories", [])
            if categories:
                category = ", ".join(categories) if isinstance(categories, list) else str(categories)
            else:
                category = alert.get("category", "")

            additional_data = {}
            if isinstance(mde_title, str) and mde_title and title != mde_title:
                additional_data["mde_title"] = mde_title

            submissionAlert = SubmissionAlert(
                source="MDE Cloud Plugin",
                raw=json.dumps(alert),

                alert_id=alert.get("id"),
                title=title,
                severity=alert.get("severity"),
                category=category,
                
                detection_source=alert.get("detectionSource"),
                detected_at=detected_at,
                additional_data=additional_data,
            )
            converted_alerts.append(submissionAlert)
        return converted_alerts


    def finish_monitoring(self, db: Session, submission: Submission) -> bool:
        if not submission.profile:
            return False
        if not self.mdeClient:
            raise RuntimeError("MDE Client not initialized")

        comment = f"Auto-Closed by Detonator (submission {submission.id})"
        incident_ids = set()
        for alert in submission.alerts:
            # We dont need local defender one's
            if alert.source != "MDE Cloud Plugin":
                continue
            
            # Close the alert in MDE
            self.mdeClient.resolve_alert(alert.alert_id, comment)
            db_submission_add_log(db, submission, f"Closed alert {alert.id} in MDE")

            # get incident ID from alert.raw (json of original alert)
            try:
                alert_data = json.loads(alert.raw)
                incident_ids.add(alert_data.get("incidentId"))
            except Exception as exc:
                logger.error(f"Failed to parse alert raw data for alert {alert.id}: {exc}")
                incident_id = None

        # Close all incidents as well (just in case)
        for incident_id in incident_ids:
            self.mdeClient.resolve_incident(incident_id, comment)
            db_submission_add_log(db, submission, f"Closed incident {incident_id} in MDE")
                    
        db.commit()
        return True

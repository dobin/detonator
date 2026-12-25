#!/usr/bin/env python3
"""
Detonator Command Line Client.

Standalone script to submit files to a Detonator API server and wait for the
resulting EDR verdict.

Usage:
    python detonatorcmd.py --profile localdetonator test.exe
"""

import argparse
import contextlib
import json
import os
import sys
import time
from typing import Optional

import requests


class DetonatorClient:
    def __init__(self, baseUrl, adminpassword, debug=False):
        self.baseUrl = baseUrl
        self.adminpassword = adminpassword
        self.debug = debug
        self.last_submission = None
        self.last_error = None

    def get_profiles(self):
        try:
            response = requests.get(
                f"{self.baseUrl}/api/profiles",
                headers={"Authorization": f"Bearer {self.adminpassword}"},
            )
            response.raise_for_status()
            return response.json()
        except requests.RequestException as e:
            print(f"Error fetching profiles: {e}")
            return {}

    def get_profile(self, profile_name):
        profiles = self.get_profiles()
        return profiles.get(profile_name)

    def valid_profile(self, profile_name):
        profiles = self.get_profiles()
        return profile_name in profiles

    def submit_file(
        self,
        filename,
        source_url,
        file_comment,
        submission_comment,
        project,
        profile_name,
        profilepassword,
        runtime,
        drop_path="",
        exec_arguments="",
        randomize_filename=True,
        exec_mode="exec",
        wait_absorber=False,
    ) -> Optional[str]:
        self.last_submission = None
        self.last_error = None
        if not os.path.exists(filename):
            self.last_error = f"File {filename} does not exist"
            print(f"Error: {self.last_error}")
            return None

        upload_filename = os.path.basename(filename)

        # Read the file
        with open(filename, "rb") as f:
            file_content = f.read()

        # Prepare the files dict
        files = {"file": (upload_filename, file_content, "text/plain")}
        data = {
            "source_url": source_url,
            "file_comment": file_comment,
            "submission_comment": submission_comment,
            "project": project,
            "profile_name": profile_name,
            "password": profilepassword,
            "runtime": runtime,
            "drop_path": drop_path,
            "exec_arguments": exec_arguments,
            "execution_mode": exec_mode,
        }
        response = requests.post(
            f"{self.baseUrl}/api/create-submission",
            files=files,
            data=data,
            headers={"Authorization": f"Bearer {self.adminpassword}"},
        )

        submission_id = None
        if response.status_code != 200:
            self.last_error = f"Received status code {response.status_code} from server: {response.text}"
            print(f"Error: Received status code {response.status_code} from server")
            print(response.text)
            return None
        try:
            json_response = response.json()
            submission_id = json_response.get("submission_id")
            status = json_response.get("status")
            print(f"File ID: {json_response.get('file_id')}, Submission ID: {submission_id}")
        except Exception:
            self.last_error = "Response is not valid JSON"
            print("Response is not valid JSON")
            return None
        if status == "error":
            self.last_error = f"Error during submission: {json_response.get('message')}"
            print(self.last_error)
            return None

        # Wait for completion (alerts are printed during polling)
        print("Polling for alerts until submission is complete...")
        final_submission = self._wait_for_submission_completion(
            submission_id, wait_absorber=wait_absorber
        )
        print("")  # because of the ...
        if not final_submission:
            self.last_error = self.last_error or "Submission error"
            print("Submission error")
            return None
        self.last_submission = final_submission
        if final_submission.get("edr_verdict"):
            print(f"Submission Result: {final_submission['edr_verdict']}")
        else:
            print("No edr_verdict available?")

        return submission_id

    def get_submission(self, submission_id):
        """Get a specific submission by ID"""
        try:
            response = requests.get(f"{self.baseUrl}/api/submissions/{submission_id}")
            response.raise_for_status()
            return response.json()
        except requests.RequestException as e:
            print(f"Error getting submission: {e}")
            return None

    def _wait_for_submission_completion(self, submission_id, timeout=3600, wait_absorber=False) -> Optional[dict]:
        start_time = time.time()
        seen_alerts = set()  # Track alerts we've already printed
        absorber_message_printed = False

        submission = None
        try:
            while time.time() - start_time < timeout:
                submission = self.get_submission(submission_id)
                if not submission:
                    self.last_error = "Could not get submission status"
                    print(f"Error: {self.last_error}")
                    return None

                # Check for new alerts
                if submission.get("alerts"):
                    for alert in submission["alerts"]:
                        # Create a unique identifier for each alert
                        alert_key = (alert.get("title"), alert.get("severity"), alert.get("source"))
                        if alert_key not in seen_alerts:
                            print(
                                f"\n[ALERT] [{alert['severity']}] {alert['title']} "
                                f"(Source: {alert['source']})"
                            )
                            seen_alerts.add(alert_key)
                            sys.stdout.flush()

                if submission["status"] == "error":
                    self.last_error = submission.get("error_message", "No error message provided")
                    print(
                        f"Submission {submission_id} finished with error: "
                        f"{self.last_error}"
                    )
                    return submission

                if submission["status"] == "finished":
                    # Check if absorber is still running
                    absorber_status = submission.get("absorber_status", "unknown")
                    if absorber_status == "running":
                        if not wait_absorber:
                            print("Absorber still running; not waiting (--wait-absorber not set).")
                            return submission
                        if not absorber_message_printed:
                            print("Absorber still running. Ctrl-c if you wanna cancel early.")
                            absorber_message_printed = True
                        # we continue polling
                    elif absorber_status == "finished":
                        print("Absorber finished, all detections finished.")
                        return submission
                    elif absorber_status == "error":
                        print(
                            "Absorber finished with error, but submission marked as finished? "
                            "Check server logs for details."
                        )
                        return submission
                    else:
                        print(f"Submission finished with status: {submission['status']}")
                        return submission
                elif self.debug:
                    print(f"Submission {submission_id} status: {submission['status']}")

                time.sleep(1)
        except KeyboardInterrupt:
            print("\nCancelled by user.")
            return submission

        self.last_error = f"Timeout waiting for submission {submission_id} to complete"
        print(self.last_error)
        return None


def print_profiles(profiles):
    if not profiles:
        print("No profiles available or error fetching profiles")
        return

    for profile_name, profile in profiles.items():
        print(f"  {profile_name}")
        print(f"    Connector: {profile.get('connector', '')}")
        print(f"    VM_IP: {profile.get('vm_ip', '')}")
        if profile.get("default_drop_path"):
            print(f"    Default Malware Path: {profile.get('default_drop_path', '')}")
        print(f"    Port: {profile.get('port', '')}")
        if profile.get("comment"):
            print(f"    Comment: {profile.get('comment', '')}")
        if profile.get("data", {}).get("image_reference"):
            image_reference_name = profile.get("data", {}).get("image_reference", "").split("/")[-1]  # Last part
            print(f"    Image Reference: {image_reference_name}")
        print()


def _error_result(args, message):
    """DetonatorAgent-compatible error JSON for MutaGen-ICE's oracle."""
    return {
        "file": getattr(args, "filename", None),
        "dropPath": getattr(args, "drop_path", ""),
        "droppedFileName": None,
        "executionMode": getattr(args, "execution_mode", "exec"),
        "runtime": getattr(args, "runtime", None),
        "server": args.url.rstrip("/") if getattr(args, "url", None) else None,
        "profile": getattr(args, "profile", ""),
        "status": "error",
        "detected": False,
        "alerts": [],
        "alert_count": 0,
        "error": message,
        "message": message,
        "warnings": [],
    }


def _oracle_result(args, submission):
    """Convert a final Detonator API submission into DetonatorAgent JSON."""
    alerts = submission.get("alerts") or []
    if not isinstance(alerts, list):
        alerts = []
    verdict = submission.get("edr_verdict") or ""
    agent_phase = submission.get("agent_phase") or ""
    detected = verdict in ("detected", "file_detected") or bool(alerts)

    if submission.get("status") == "error" or verdict == "error":
        status = "error"
    elif detected:
        status = "virus"
    else:
        status = "ok"

    if agent_phase in ("executing", "finished"):
        execution_started = True
    elif agent_phase in ("no_execution", "error"):
        execution_started = False
    else:
        execution_started = None

    detection_stage = None
    if detected:
        detection_stage = "write" if verdict == "file_detected" or agent_phase == "no_execution" else "execution"

    file_info = submission.get("file")
    dropped_filename = file_info.get("filename") if isinstance(file_info, dict) else None
    error_message = submission.get("error_message") or submission.get("message")
    if status == "error" and not error_message:
        error_message = f"Submission {submission.get('id')} failed"

    return {
        "file": args.filename,
        "dropPath": args.drop_path,
        "droppedFileName": dropped_filename,
        "executionMode": args.execution_mode,
        "runtime": args.runtime,
        "server": args.url.rstrip("/"),
        "profile": args.profile,
        "submissionId": submission.get("id"),
        "status": status,
        "pid": None,
        "detectionStage": detection_stage,
        "executionStarted": execution_started,
        "detectionEvidence": "edr_verdict" if detected else None,
        "nativeErrorCode": None,
        "message": error_message,
        "error": error_message if status == "error" else None,
        "alerts": alerts,
        "alert_count": len(alerts),
        "detected": detected,
        "monitoringEnabled": None,
        "absorberStatus": submission.get("absorber_status"),
        "edrVerdict": verdict,
        "warnings": [],
    }


def main():
    parser = argparse.ArgumentParser(description="Detonator Command Line Client")
    parser.add_argument("filename", nargs="?", help="File to submit")

    # Connection related
    parser.add_argument("--url", default="http://localhost:8000", help="API base URL")
    parser.add_argument("--profilepassword", default="", help="Password for the profile (if required)")
    parser.add_argument("--adminpassword", default="", help="Admin password for API authentication")

    # Submission related
    parser.add_argument("--profile", "-p", default="", help="Profile to use")
    parser.add_argument("--file-comment", "-c", default="", help="Comment for the file")
    parser.add_argument("--submission-comment", "-sc", default="", help="Comment for the submission")
    parser.add_argument("--project", "-j", default="", help="Project name for the submission")
    parser.add_argument("--source-url", "-s", default="", help="Source URL of the file")
    parser.add_argument(
        "--exec_arguments",
        "-a",
        default="",
        help="Command line arguments (parameter or dll function) to pass to the executable",
    )
    # parser.add_argument("--timeout", type=int, default=3600, help="Timeout in seconds for submission completion")
    parser.add_argument("--runtime", "-r", type=int, default=10, help="Runtime in seconds")
    parser.add_argument(
        "--execution-mode",
        "-e",
        default="exec",
        choices=["exec", "autoit", "clickfix"],
        help="Execution mode (default: exec)",
    )
    parser.add_argument(
        "--no-randomize-filename",
        action="store_true",
        default=False,
        help="Randomize filename before upload",
    )
    parser.add_argument("--drop-path", "--droppath", dest="drop_path", default="", help="Path to drop malware files")
    parser.add_argument(
        "--wait-absorber",
        action="store_true",
        default=False,
        help="Wait until the cloud absorber has finished before returning",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit one DetonatorAgent-compatible JSON result on stdout (for MutaGen-ICE oracle use)",
    )

    # generic
    parser.add_argument("--debug", action="store_true", help="Enable debug output")

    args = parser.parse_args()
    detClient = DetonatorClient(args.url, args.adminpassword, args.debug)

    if not args.filename:
        if args.json:
            print(json.dumps(_error_result(args, "filename is required")))
            return 1
        print("Error: filename is required")
        parser.print_help()
        return 0

    # Check: if file exists
    if not os.path.exists(args.filename):
        message = f"File {args.filename} does not exist"
        if args.json:
            print(json.dumps(_error_result(args, message)))
            return 1
        print(f"Error: {message}")
        return 0

    if args.json:
        error = None
        with contextlib.redirect_stdout(sys.stderr):
            # Check: Profile
            if not detClient.valid_profile(args.profile):
                error = f"Profile '{args.profile}' not found"
                print(f"Error: {error}")
                print("Available profiles:")
                print_profiles(detClient.get_profiles())
            else:
                print("Detonator Command Line Client")
                print("-  To be used with Detonator API")
                print("-  Not DetonatorUI, or DetonatorAgent directly")
                detClient.submit_file(
                    args.filename,
                    args.source_url,
                    args.file_comment,
                    args.submission_comment,
                    args.project,
                    args.profile,
                    args.profilepassword,
                    args.runtime,
                    args.drop_path,
                    args.exec_arguments,
                    not args.no_randomize_filename,
                    args.execution_mode,
                    args.wait_absorber,
                )
                if detClient.last_submission is None:
                    error = detClient.last_error or "Submission failed"
        if error is not None:
            print(json.dumps(_error_result(args, error)))
            return 1
        result = _oracle_result(args, detClient.last_submission)
        print(json.dumps(result))
        return 1 if result["status"] == "error" else 0

    # Check: Profile
    if not detClient.valid_profile(args.profile):
        print(f"Error: Profile '{args.profile}' not found")
        print("Available profiles:")
        print_profiles(detClient.get_profiles())
        return 0

    print("Detonator Command Line Client")
    print("-  To be used with Detonator API")
    print("-  Not DetonatorUI, or DetonatorAgent directly")

    detClient.submit_file(
        args.filename,
        args.source_url,
        args.file_comment,
        args.submission_comment,
        args.project,
        args.profile,
        args.profilepassword,
        args.runtime,
        args.drop_path,
        args.exec_arguments,
        not args.no_randomize_filename,
        args.execution_mode,
        args.wait_absorber,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())


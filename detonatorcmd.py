#!/usr/bin/env python3
"""
Detonator Command Line Client.

Standalone script to submit files to a Detonator API server and wait for the
resulting EDR verdict.

Usage:
    python detonatorcmd.py --profile localdetonator test.exe
"""

import argparse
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
    ) -> Optional[str]:
        if not os.path.exists(filename):
            print(f"Error: File {filename} does not exist")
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
            print(f"Error: Received status code {response.status_code} from server")
            print(response.text)
            return None
        try:
            json_response = response.json()
            submission_id = json_response.get("submission_id")
            status = json_response.get("status")
            print(f"File ID: {json_response.get('file_id')}, Submission ID: {submission_id}")
        except Exception:
            print("Response is not valid JSON")
            return None
        if status == "error":
            print(f"Error during submission: {json_response.get('message')}")
            return None

        # Wait for completion (alerts are printed during polling)
        print("Polling for alerts until submission is complete...")
        final_submission = self._wait_for_submission_completion(submission_id)
        print("")  # because of the ...
        if not final_submission:
            print("Submission error")
            return None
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

    def _wait_for_submission_completion(self, submission_id, timeout=3600) -> Optional[dict]:
        start_time = time.time()
        seen_alerts = set()  # Track alerts we've already printed
        absorber_message_printed = False

        submission = None
        try:
            while time.time() - start_time < timeout:
                submission = self.get_submission(submission_id)
                if not submission:
                    print("Error: Could not get submission status")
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
                    print(
                        f"Submission {submission_id} finished with error: "
                        f"{submission.get('error_message', 'No error message provided')}"
                    )
                    return submission

                if submission["status"] == "finished":
                    # Check if absorber is still running
                    absorber_status = submission.get("absorber_status", "unknown")
                    if absorber_status == "running":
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

        print(f"Timeout waiting for submission {submission_id} to complete")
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
    parser.add_argument("--drop-path", default="", help="Path to drop malware files")

    # generic
    parser.add_argument("--debug", action="store_true", help="Enable debug output")

    args = parser.parse_args()

    detClient = DetonatorClient(args.url, args.adminpassword, args.debug)

    if not args.filename:
        print("Error: filename is required")
        parser.print_help()
        return

    # Check: if file exists
    if not os.path.exists(args.filename):
        print(f"Error: File {args.filename} does not exist")
        return

    # Check: Profile
    if not detClient.valid_profile(args.profile):
        print(f"Error: Profile '{args.profile}' not found")
        print("Available profiles:")
        print_profiles(detClient.get_profiles())
        return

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
    )


if __name__ == "__main__":
    main()

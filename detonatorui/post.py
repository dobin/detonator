from flask import Blueprint, request, jsonify, session, redirect, url_for, Response
import requests
import logging
import json

from .config import API_BASE_URL
from .auth import api_headers, is_auth_enabled

from detonatorapi.utils import (
    filename_randomizer,
    RUNTIME_MIN_SECONDS,
    RUNTIME_MAX_SECONDS,
    DETECTION_WINDOW_MIN_MINUTES,
    DETECTION_WINDOW_MAX_MINUTES,
)

logger = logging.getLogger(__name__)
post_bp = Blueprint('post', __name__)


# Routes that are allowed for guest users (unauthenticated)
GUEST_ALLOWED_ROUTES = [
    'post.create_submission',  # Allow guest users to submit files with restricted runtime
]


@post_bp.before_request
def require_auth_for_post():
    """Require authentication for POST routes, except those explicitly allowed for guests."""
    # Allow guest access to specific routes
    if request.endpoint in GUEST_ALLOWED_ROUTES:
        return None
    
    # Require authentication for all other POST routes
    if is_auth_enabled() and not session.get("authenticated"):
        return jsonify({"error": "Authentication required. Please log in.", "auth_required": True}), 401


def handle_api_response(response, operation_name="operation"):
    """Helper function to handle API responses consistently"""
    if response.status_code == 200:
        return response.json()
    elif response.status_code == 401:
        return {
            "error": "Authentication required. Please log in.",
            "auth_required": True
        }, 401
    elif response.status_code == 403:
        return {
            "error": "Access forbidden. Check permissions or profile password.",
            "forbidden": True
        }, 403
    elif response.status_code == 429:
        return {"error": response.json().get("detail", "Too many failed attempts.")}, 429
    elif response.status_code == 413:
        return {
            "error": "File too large. Maximum allowed size is 128 MB."
        }, 413
    else:
        logger.error(f"API error for {operation_name}: {response.status_code} - {response.text}")
        return {"error": f"API error: {response.text}"}, response.status_code


@post_bp.route("/api/create-submission", methods=["POST"])
def create_submission():
    """Proxy endpoint to upload files with automatic submission creation to FastAPI"""
    try:
        files = {}
        data = {}

        if 'file' in request.files:
            # fix filename handling
            uploaded_file = request.files['file']
            filename = uploaded_file.filename

            # Check if filename randomization is enabled
            randomize = request.form.get('randomize_filename') == 'on'
            if randomize and filename:
                filename = filename_randomizer(filename)

            files['file'] = (filename, uploaded_file.stream, uploaded_file.content_type)

        if 'source_url' in request.form:
            data['source_url'] = request.form['source_url']

        if 'file_comment' in request.form:
            data['file_comment'] = request.form['file_comment']

        if 'submission_comment' in request.form:
            data['submission_comment'] = request.form['submission_comment']

        if 'exec_arguments' in request.form:
            data['exec_arguments'] = request.form['exec_arguments']

        if 'project' in request.form:
            data['project'] = request.form['project']

        if 'profile_name' in request.form:
            data['profile_name'] = request.form['profile_name']

        if 'password' in request.form:
            data['password'] = request.form['password']

        if 'token' in request.form:
            data['token'] = request.form['token']

        if 'runtime' in request.form:
            raw_runtime = request.form['runtime'].strip()
            if raw_runtime:
                try:
                    runtime_value = int(raw_runtime)
                except ValueError:
                    return {"error": "Invalid runtime value"}, 400
                if runtime_value < RUNTIME_MIN_SECONDS or runtime_value > RUNTIME_MAX_SECONDS:
                    return {
                        "error": f"Runtime must be between {RUNTIME_MIN_SECONDS} and {RUNTIME_MAX_SECONDS} seconds"
                    }, 400
                data['runtime'] = runtime_value

        if 'drop_path' in request.form:
            data['drop_path'] = request.form['drop_path']

        if 'execution_mode' in request.form:
            data['execution_mode'] = request.form['execution_mode']

        response = requests.post(f"{API_BASE_URL}/api/create-submission", files=files, data=data, headers=api_headers())
        return handle_api_response(response, "file upload and submission")
    except requests.RequestException as e:
        return {"error": f"Could not upload file: {str(e)}"}, 500


@post_bp.route("/api/profiles", methods=["POST"])
def create_profile():
    """Proxy endpoint to create a profile via FastAPI"""
    try:
        # Prepare form data
        data = {}

        # Required fields
        if 'name' in request.form:
            data['name'] = request.form['name']
        if 'connector' in request.form:
            data['connector'] = request.form['connector']
        if 'vm_ip' in request.form:
            data['vm_ip'] = request.form['vm_ip']
        if 'port' in request.form:
            data['port'] = request.form['port']
        if 'data' in request.form:
            data['data'] = request.form['data']

        # Optional fields
        if 'default_drop_path' in request.form:
            data['default_drop_path'] = request.form['default_drop_path']
        if 'comment' in request.form:
            data['comment'] = request.form['comment']
        if 'password' in request.form:
            data['password'] = request.form['password']
        if 'rededr_port' in request.form:
            data['rededr_port'] = request.form['rededr_port']

        # Send POST request to FastAPI
        response = requests.post(
            f"{API_BASE_URL}/api/profiles",
            data=data,
            headers=api_headers()
        )

        result = handle_api_response(response, "profile creation")

        # If handle_api_response returned a tuple (error case), return it
        if isinstance(result, tuple):
            return result

        # Success case - return success message
        return jsonify({"message": "Profile created successfully", "profile": result}), 200

    except requests.RequestException as e:
        logger.exception(f"Exception while creating profile: {e}")
        return jsonify({"error": f"Could not create profile: {str(e)}"}), 500


@post_bp.route("/api/profiles/<int:profile_id>/update", methods=["POST"])
def update_profile(profile_id):
    """Proxy endpoint to update a profile via FastAPI"""
    try:
        # Prepare form data
        data = {}

        # Required fields
        if 'name' in request.form:
            data['name'] = request.form['name']
        if 'connector' in request.form:
            data['connector'] = request.form['connector']
        if 'vm_ip' in request.form:
            data['vm_ip'] = request.form['vm_ip']
        if 'port' in request.form:
            data['port'] = request.form['port']
        if 'data' in request.form:
            data['data'] = request.form['data']

        # Optional fields
        if 'default_drop_path' in request.form:
            data['default_drop_path'] = request.form['default_drop_path']
        if 'comment' in request.form:
            data['comment'] = request.form['comment']
        if 'password' in request.form:
            data['password'] = request.form['password']
        if 'rededr_port' in request.form:
            data['rededr_port'] = request.form['rededr_port']

        # Send PUT request to FastAPI
        response = requests.put(
            f"{API_BASE_URL}/api/profiles/{profile_id}",
            data=data,
            headers=api_headers()
        )

        result = handle_api_response(response, "profile update")

        # If handle_api_response returned a tuple (error case), return it
        if isinstance(result, tuple):
            return result

        # Success case - return success message
        return jsonify({"message": "Profile updated successfully", "profile": result}), 200

    except requests.RequestException as e:
        logger.exception(f"Exception while updating profile {profile_id}: {e}")
        return jsonify({"error": f"Could not update profile: {str(e)}"}), 500


@post_bp.route("/api/files/<int:file_id>/update", methods=["POST"])
def update_file(file_id):
    """Proxy endpoint to update a file's metadata via FastAPI"""
    try:
        # Prepare form data
        data = {}

        if 'source_url' in request.form:
            data['source_url'] = request.form['source_url']
        if 'comment' in request.form:
            data['comment'] = request.form['comment']
        if 'exec_arguments' in request.form:
            data['exec_arguments'] = request.form['exec_arguments']

        # Send PUT request to FastAPI
        response = requests.put(
            f"{API_BASE_URL}/api/files/{file_id}",
            data=data,
            headers=api_headers()
        )

        result = handle_api_response(response, "file update")

        # If handle_api_response returned a tuple (error case), return it
        if isinstance(result, tuple):
            return result

        # Success case - return success message
        return jsonify({"message": "File updated successfully", "file": result}), 200

    except requests.RequestException as e:
        logger.exception(f"Exception while updating file {file_id}: {e}")
        return jsonify({"error": f"Could not update file: {str(e)}"}), 500


@post_bp.route("/api/files/<int:file_id>/createsubmission", methods=["POST"])
def create_submission_from_file(file_id):
    """Proxy file-based submission creation through the authenticated UI session."""
    try:
        response = requests.post(
            f"{API_BASE_URL}/api/files/{file_id}/createsubmission",
            data=request.form.to_dict(),
            headers=api_headers(),
        )
        return Response(
            response.content,
            status=response.status_code,
            content_type=response.headers.get("Content-Type", "application/json"),
        )
    except requests.RequestException as e:
        logger.exception(f"Exception while creating submission for file {file_id}: {e}")
        return jsonify({"error": f"Could not create submission: {str(e)}"}), 502


@post_bp.route("/api/files/<int:file_id>/download", methods=["POST"])
def download_file(file_id):
    """Proxy file downloads so browser requests use the authenticated UI session."""
    try:
        response = requests.post(
            f"{API_BASE_URL}/api/files/{file_id}/download",
            headers=api_headers(),
        )
        headers = {}
        content_disposition = response.headers.get("Content-Disposition")
        if content_disposition:
            headers["Content-Disposition"] = content_disposition
        return Response(
            response.content,
            status=response.status_code,
            content_type=response.headers.get("Content-Type", "application/octet-stream"),
            headers=headers,
        )
    except requests.RequestException as e:
        logger.exception(f"Exception while downloading file {file_id}: {e}")
        return jsonify({"error": f"Could not download file: {str(e)}"}), 502


# --- Admin action proxies (called by templates via fetch) ---

@post_bp.route("/api/profiles/<int:profile_id>/delete", methods=["POST", "DELETE"])
def delete_profile(profile_id):
    """Proxy endpoint to delete a profile via FastAPI"""
    try:
        response = requests.delete(f"{API_BASE_URL}/api/profiles/{profile_id}", headers=api_headers())
        result = handle_api_response(response, "profile deletion")
        if isinstance(result, tuple):
            return result
        return jsonify(result), response.status_code
    except requests.RequestException as e:
        logger.exception(f"Exception while deleting profile {profile_id}: {e}")
        return jsonify({"error": f"Could not delete profile: {str(e)}"}), 500


@post_bp.route("/api/profiles/<int:profile_id>/enabled", methods=["POST"])
def set_profile_enabled(profile_id):
    """Proxy endpoint to enable or disable a profile via FastAPI"""
    try:
        response = requests.post(
            f"{API_BASE_URL}/api/profiles/{profile_id}/enabled",
            data=request.form.to_dict(),
            headers=api_headers(),
        )
        result = handle_api_response(response, "profile enable/disable")
        if isinstance(result, tuple):
            return result
        return jsonify(result), response.status_code
    except requests.RequestException as e:
        logger.exception(f"Exception while enabling/disabling profile {profile_id}: {e}")
        return jsonify({"error": f"Could not update profile: {str(e)}"}), 500


@post_bp.route("/api/profiles/<int:profile_id>/release_lock", methods=["POST"])
def release_lock(profile_id):
    """Proxy endpoint to release a profile lock via FastAPI"""
    try:
        response = requests.post(f"{API_BASE_URL}/api/profiles/{profile_id}/release_lock", headers=api_headers())
        result = handle_api_response(response, "lock release")
        if isinstance(result, tuple):
            return result
        return jsonify(result), response.status_code
    except requests.RequestException as e:
        logger.exception(f"Exception while releasing lock for profile {profile_id}: {e}")
        return jsonify({"error": f"Could not release lock: {str(e)}"}), 500


@post_bp.route("/api/profiles/<int:profile_id>/reboot", methods=["POST"])
def reboot_profile(profile_id):
    """Proxy endpoint to reboot a profile's VM via FastAPI"""
    try:
        response = requests.post(f"{API_BASE_URL}/api/profiles/{profile_id}/reboot", headers=api_headers())
        result = handle_api_response(response, "VM reboot")
        if isinstance(result, tuple):
            return result
        return jsonify(result), response.status_code
    except requests.RequestException as e:
        logger.exception(f"Exception while rebooting profile {profile_id}: {e}")
        return jsonify({"error": f"Could not reboot VM: {str(e)}"}), 500


@post_bp.route("/api/profiles/<int:profile_id>/revert", methods=["POST"])
def revert_profile(profile_id):
    """Proxy endpoint to revert a profile's VM via FastAPI"""
    try:
        response = requests.post(f"{API_BASE_URL}/api/profiles/{profile_id}/revert", headers=api_headers())
        result = handle_api_response(response, "VM revert")
        if isinstance(result, tuple):
            return result
        return jsonify(result), response.status_code
    except requests.RequestException as e:
        logger.exception(f"Exception while reverting profile {profile_id}: {e}")
        return jsonify({"error": f"Could not revert VM: {str(e)}"}), 500


@post_bp.route("/api/submissions/<int:submission_id>/delete", methods=["POST", "DELETE"])
def delete_submission(submission_id):
    """Proxy endpoint to delete a submission via FastAPI"""
    try:
        response = requests.delete(f"{API_BASE_URL}/api/submissions/{submission_id}", headers=api_headers())
        result = handle_api_response(response, "submission deletion")
        if isinstance(result, tuple):
            return result
        return jsonify(result), response.status_code
    except requests.RequestException as e:
        logger.exception(f"Exception while deleting submission {submission_id}: {e}")
        return jsonify({"error": f"Could not delete submission: {str(e)}"}), 500


@post_bp.route("/api/submissions/<int:submission_id>/repoll-mde", methods=["POST"])
def repoll_mde(submission_id):
    """Proxy an authenticated, single MDE poll."""
    try:
        response = requests.post(
            f"{API_BASE_URL}/api/submissions/{submission_id}/repoll-mde",
            headers=api_headers(),
            timeout=(5, 120),
        )
        if response.status_code != 200:
            try:
                message = response.json().get("detail", "MDE poll failed.")
            except ValueError:
                message = "MDE poll failed."
            return jsonify({"error": message}), response.status_code
        return jsonify(response.json())
    except requests.Timeout:
        return jsonify({"error": "MDE poll timed out; it may still complete. Refresh before retrying."}), 504
    except requests.RequestException:
        logger.exception("Exception while polling MDE for submission %s", submission_id)
        return jsonify({"error": "Could not poll MDE; check server logs."}), 502


@post_bp.route("/api/submissions/<int:submission_id>/resubmission", methods=["POST"])
def resubmit_submission(submission_id):
    """Proxy a resubmission request to FastAPI using the authenticated UI session."""
    try:
        response = requests.post(
            f"{API_BASE_URL}/api/submissions/{submission_id}/resubmission",
            headers=api_headers(),
        )
        result = handle_api_response(response, "submission resubmission")
        if isinstance(result, tuple):
            return result
        return jsonify(result), response.status_code
    except requests.RequestException as e:
        logger.exception(f"Exception while resubmitting submission {submission_id}: {e}")
        return jsonify({"error": f"Could not resubmit submission: {str(e)}"}), 500

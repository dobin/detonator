from flask import Blueprint,  render_template, request, jsonify, redirect, url_for, flash, make_response, session as flask_session
from typing import Optional, Dict
import hashlib
import requests
import logging
import json
import logging

from .config import API_BASE_URL
from .auth import api_headers, is_auth_enabled


get_bp = Blueprint('get', __name__)
logger = logging.getLogger(__name__)


def render_if_changed(template: str, **context):
    """Render a partial, or return 204 if the browser already shows exactly this."""
    html = render_template(template, **context)
    content_hash = hashlib.sha256(html.encode()).hexdigest()
    if request.headers.get("X-Content-Hash") == content_hash:
        return "", 204
    response = make_response(html)
    response.headers["X-Content-Hash"] = content_hash
    return response


# MAIN Pages

@get_bp.route("/")
def index():
    return render_template("index.html")

@get_bp.route("/login")
def login_page():
    return render_template("login.html")

@get_bp.route("/logout")
def logout_page():
    return render_template("logout.html")

@get_bp.route("/files")
def files_page():
    return render_template("files.html")

@get_bp.route("/files/<int:file_id>/create-submission")
def create_file_submission_page(file_id):
    """Page to create a submission for a specific file"""
    try:
        # Fetch file details
        file_response = requests.get(f"{API_BASE_URL}/api/files/{file_id}", headers=api_headers())
        if file_response.status_code == 200:
            file_data = file_response.json()
        else:
            logger.error(f"Failed to fetch file {file_id}: {file_response.status_code}")
            flash(f"Failed to load file: {file_response.text}", "error")
            return redirect(url_for('get.files_page'))
            
        # Fetch profiles
        profiles_response = requests.get(f"{API_BASE_URL}/api/profiles", headers=api_headers())
        if profiles_response.status_code == 200:
            profiles = {name: p for name, p in profiles_response.json().items() if p.get("enabled", True)}
        else:
            logger.error(f"Failed to fetch profiles: {profiles_response.status_code}")
            profiles = {}
    except requests.RequestException as e:
        logger.exception(f"Exception while fetching file {file_id}: {e}")
        flash(f"Error loading file: {str(e)}", "error")
        return redirect(url_for('get.files_page'))
    
    return render_template("create_file_submission.html", file=file_data, profiles=profiles)

@get_bp.route("/files/<int:file_id>/edit")
def edit_file_page(file_id):
    """Page to edit a file's metadata"""
    try:
        # Fetch file details
        file_response = requests.get(f"{API_BASE_URL}/api/files/{file_id}", headers=api_headers())
        if file_response.status_code == 200:
            file_data = file_response.json()
        else:
            logger.error(f"Failed to fetch file {file_id}: {file_response.status_code}")
            flash(f"Failed to load file: {file_response.text}", "error")
            return redirect(url_for('get.files_page'))
    except requests.RequestException as e:
        logger.exception(f"Exception while fetching file {file_id}: {e}")
        flash(f"Error loading file: {str(e)}", "error")
        return redirect(url_for('get.files_page'))
    
    return render_template("edit_file.html", file=file_data)

@get_bp.route("/submissions")
def submissions_page():
    return render_template("submissions.html")

@get_bp.route("/submissions/<int:submission_id>")
def submission_detail_page(submission_id):
    """Page to display details of a specific submission"""
    try:
        response = requests.get(f"{API_BASE_URL}/api/submissions/{submission_id}", headers=api_headers())
        if response.status_code == 200:
            submission = response.json()
        else:
            logger.error(f"Failed to fetch submission {submission_id}: {response.status_code} {response.text}")
            submission = None
    except requests.RequestException as e:
        logger.exception(f"Exception while fetching submission {submission_id}: {e}")
        submission = None
    
    return render_template("submission_details.html", submission=submission)

@get_bp.route("/newsubmission")
def submission_page():
    # Fetch profiles list
    try:
        response = requests.get(f"{API_BASE_URL}/api/profiles", headers=api_headers())
        if response.status_code == 200:
            profiles = {name: p for name, p in response.json().items() if p.get("enabled", True)}
            
            # If user is not authenticated, hide profiles that require a password
            is_authenticated = not is_auth_enabled() or flask_session.get("authenticated", False)
            if not is_authenticated:
                profiles = {name: p for name, p in profiles.items() if not p.get("require_password", False)}
        else:
            logger.error(f"Failed to fetch profiles: {response.status_code} {response.text}")
            profiles = {}
    except requests.RequestException as e:
        logger.exception(f"Exception while fetching profiles: {e}")
        profiles = {}
    
    return render_template("newsubmission.html", profiles=profiles)

@get_bp.route("/upload")
def upload_page():
    return render_template("upload.html")

@get_bp.route("/vms")
def vms_page():
    return render_template("vms.html")

@get_bp.route("/profiles")
def profiles_page():
    return render_template("profiles.html")

@get_bp.route("/profiles/view/<int:profile_id>")
def view_profile_page(profile_id):
    """Page to view a specific profile (read-only)"""
    try:
        # Fetch the profile data
        response = requests.get(f"{API_BASE_URL}/api/profiles/{profile_id}", headers=api_headers())
        if response.status_code == 200:
            profile = response.json()
        else:
            logger.error(f"Failed to fetch profile {profile_id}: {response.status_code} {response.text}")
            flash(f"Failed to load profile: {response.text}", "error")
            return redirect(url_for('get.profiles_page'))
        
        # Fetch available connectors
        connectors_response = requests.get(f"{API_BASE_URL}/api/connectors", headers=api_headers())
        if connectors_response.status_code == 200:
            connectors = connectors_response.json()
        else:
            logger.error(f"Failed to fetch connectors: {connectors_response.status_code}")
            connectors = {}
            
    except requests.RequestException as e:
        logger.exception(f"Exception while fetching profile {profile_id}: {e}")
        flash(f"Error loading profile: {str(e)}", "error")
        return redirect(url_for('get.profiles_page'))
    
    return render_template("edit_profile.html", 
                         profile=profile, 
                         connectors=connectors,
                         readonly=True)

@get_bp.route("/profiles/edit/<int:profile_id>")
def edit_profile_page(profile_id):
    """Page to edit a specific profile"""
    try:
        # Fetch the profile data
        response = requests.get(f"{API_BASE_URL}/api/profiles/{profile_id}", headers=api_headers())
        if response.status_code == 200:
            profile = response.json()
        else:
            logger.error(f"Failed to fetch profile {profile_id}: {response.status_code} {response.text}")
            flash(f"Failed to load profile: {response.text}", "error")
            return redirect(url_for('get.profiles_page'))
        
        # Fetch available connectors
        connectors_response = requests.get(f"{API_BASE_URL}/api/connectors", headers=api_headers())
        if connectors_response.status_code == 200:
            connectors = connectors_response.json()
        else:
            logger.error(f"Failed to fetch connectors: {connectors_response.status_code}")
            connectors = {}
            
    except requests.RequestException as e:
        logger.exception(f"Exception while fetching profile {profile_id}: {e}")
        flash(f"Error loading profile: {str(e)}", "error")
        return redirect(url_for('get.profiles_page'))
    
    return render_template("edit_profile.html", 
                         profile=profile, 
                         connectors=connectors)

@get_bp.route("/profiles/create")
def create_profile_page():
    """Page to create a new profile"""
    try:
        # Fetch available connectors
        connectors_response = requests.get(f"{API_BASE_URL}/api/connectors", headers=api_headers())
        if connectors_response.status_code == 200:
            connectors = connectors_response.json()
        else:
            logger.error(f"Failed to fetch connectors: {connectors_response.status_code}")
            connectors = {}
            
    except requests.RequestException as e:
        logger.exception(f"Exception while fetching connectors: {e}")
        flash(f"Error loading connectors: {str(e)}", "error")
        return redirect(url_for('get.profiles_page'))
    
    # Create a blank profile template
    profile = {
        "name": "",
        "connector": "Live",
        "vm_ip": "",
        "port": 8080,
        "rededr_port": None,
        "default_drop_path": "",
        "comment": "",
        "password": "",
        "data": {}
    }
    
    return render_template("edit_profile.html", 
                         profile=profile, 
                         connectors=connectors,
                         is_create=True)

@get_bp.route("/submissions-table")
def submissions_table_page():
    return render_template("submissions_table.html")


@get_bp.route("/semidatasieve/<int:submission_id>")
def semidatasieve(submission_id):
    """Page to display semidatasieve results for a submission"""
    return render_template("semidatasieve.html", submission_id=submission_id)


@get_bp.route("/proxy/submissions/<int:submission_id>")
def proxy_submission(submission_id):
    """Proxy submission data from the API backend so the browser does not need CORS."""
    try:
        response = requests.get(
            f"{API_BASE_URL}/api/submissions/{submission_id}",
            headers=api_headers(),
        )
        if response.status_code != 200:
            logger.error(
                f"Failed to fetch submission {submission_id} from API: "
                f"{response.status_code} {response.text}"
            )
            return jsonify({"error": "Failed to fetch submission"}), response.status_code
        return jsonify(response.json())
    except requests.RequestException as e:
        logger.exception(f"Exception while proxying submission {submission_id}: {e}")
        return jsonify({"error": str(e)}), 502


@get_bp.route("/semidatasieve/<int:submission_id>/rededr_events")
def semidatasieve_events(submission_id):
    """Return rededr_events for a submission as a JSON array for SemiDataSieve."""
    try:
        response = requests.get(
            f"{API_BASE_URL}/api/submissions/{submission_id}",
            headers=api_headers(),
        )
        if response.status_code != 200:
            logger.error(
                f"Failed to fetch submission {submission_id} from API: "
                f"{response.status_code} {response.text}"
            )
            return jsonify([]), response.status_code
        
        data = response.json()
        rededr_events_str = data.get('rededr_events', '[]')
        try:
            events = json.loads(rededr_events_str)
            if not isinstance(events, list):
                events = []
            return jsonify(events)
        except json.JSONDecodeError:
            logger.error(f"Failed to parse rededr_events for submission {submission_id}")
            return jsonify([]), 500
    except requests.RequestException as e:
        logger.exception(f"Exception while fetching events for submission {submission_id}: {e}")
        return jsonify([]), 502


# Template endpoints for HTMX (return HTML)

@get_bp.route("/templates/files")
def files_template():
    """Template endpoint to render files list via HTMX"""
    try:
        response = requests.get(f"{API_BASE_URL}/api/files", headers=api_headers())
        if response.status_code == 200:
            files = response.json()
            # Sort submissions by ID in descending order (newest first)
            files = sorted(files, key=lambda file: file['id'], reverse=True)
        else:
            files = []
    except requests.RequestException:
        files = []
    
    return render_template("partials/files_list.html", files=files)

@get_bp.route("/templates/submissions")
def submissions_template():
    """Template endpoint to render submissions list via HTMX"""
    try:
        # Build query parameters from request args
        params = {}
        
        # Handle pagination
        skip = request.args.get('skip', 0, type=int)
        limit = request.args.get('limit', 10, type=int)
        params['skip'] = skip
        params['limit'] = limit
        
        # Handle filters
        status = request.args.get('status')
        if status and status != 'all':
            params['status'] = status
            
        project = request.args.get('project')
        if project:
            params['project'] = project
            
        edr_verdict = request.args.get('edr_verdict')
        if edr_verdict:
            params['edr_verdict'] = edr_verdict
            
        search = request.args.get('search')
        if search:
            params['search'] = search
        
        # Handle user filter
        user = request.args.get('user')
        if user:
            params['user'] = user
        
        # Legacy filter support (for backward compatibility)
        filter_status = request.args.get('filter')
        if filter_status and filter_status != 'all':
            params['status'] = filter_status
        
        response = requests.get(f"{API_BASE_URL}/api/submissions", params=params, headers=api_headers())
        if response.status_code == 200:
            submissions = response.json()
        else:
            submissions = []
    except requests.RequestException:
        submissions = []
    
    return render_if_changed("partials/submissions_list.html", submissions=submissions)

@get_bp.route("/templates/submission-details/<int:submission_id>")
def submission_details_template(submission_id):
    """Template endpoint to render submission details via HTMX"""
    submission: Optional[Dict] = {}
    try:
        response = requests.get(f"{API_BASE_URL}/api/submissions/{submission_id}", headers=api_headers())
        if response.status_code == 200:
            submission = response.json()
        else:
            submission = None
    except requests.RequestException:
        submission = None

    return render_if_changed("partials/submission_details.html",
                             submission=submission)

@get_bp.route("/templates/vms")
def vms_template():
    """Template endpoint to render VMs list via HTMX"""
    try:
        response = requests.get(f"{API_BASE_URL}/api/vms", headers=api_headers())
        if response.status_code == 200:
            vms = response.json()
            vms = sorted(vms, key=lambda vm: vm['name'])
        else:
            vms = []
    except requests.RequestException:
        vms = []
    
    return render_template("partials/vms_list.html", vms=vms)

@get_bp.route("/templates/profiles")
def profiles_template():
    """Template endpoint to render profiles list via HTMX"""
    try:
        response = requests.get(f"{API_BASE_URL}/api/profiles", headers=api_headers())
        if response.status_code == 200:
            profiles = response.json()
            
            # If user is not authenticated, hide profiles that require a password
            is_authenticated = not is_auth_enabled() or flask_session.get("authenticated", False)
            if not is_authenticated:
                profiles = {name: p for name, p in profiles.items() if not p.get("require_password", False)}
            
            # Check status for each profile
            for profile_name, profile in profiles.items():
                # Add the name to the template for easier access in templates
                profile['name'] = profile_name

                if not profile.get('enabled', True):
                    continue

                url = f"{API_BASE_URL}/api/profiles/{profile['id']}/status"
                try:
                    status_response = requests.get(url, headers=api_headers())
                    if status_response.status_code == 200:
                        status_data = status_response.json()
                        profile['agent_alive'] = status_data.get('agent_alive', False)
                        profile['agent_inuse'] = status_data.get('agent_inuse', None)
                        profile['rededr_alive'] = status_data.get('rededr_alive', None)
                    else:
                        profile['agent_alive'] = False
                        profile['agent_inuse'] = None
                        profile['rededr_alive'] = None
                except requests.RequestException:
                    profile['agent_alive'] = False
                    profile['agent_inuse'] = None
                    profile['rededr_alive'] = None
        else:
            profiles = {}
    except requests.RequestException:
        profiles = {}
    
    return render_if_changed("partials/profiles_list.html", profiles=profiles)

@get_bp.route("/templates/profiles-overview")
def profiles_overview_template():
    """Template endpoint to render profiles overview for index page via HTMX"""
    try:
        response = requests.get(f"{API_BASE_URL}/api/profiles", headers=api_headers())
        if response.status_code == 200:
            templates = response.json()
            # Add the name to each template for easier access in templates
            for template_name, template in templates.items():
                template['name'] = template_name
        else:
            templates = {}
    except requests.RequestException:
        templates = {}
    
    return render_template("partials/profiles_overview.html", templates=templates)

@get_bp.route("/templates/submissions-table")
def submissions_table_template():
    """Template endpoint to render submissions table via HTMX"""
    try:
        # Build query parameters from request args
        params = {}
        
        # Handle pagination
        skip = request.args.get('skip', 0, type=int)
        limit = request.args.get('limit', 10, type=int)
        params['skip'] = skip
        params['limit'] = limit
        
        # Handle filters
        status = request.args.get('status')
        if status and status != 'all':
            params['status'] = status
            
        project = request.args.get('project')
        if project:
            params['project'] = project
            
        edr_verdict = request.args.get('edr_verdict')
        if edr_verdict:
            params['edr_verdict'] = edr_verdict
            
        search = request.args.get('search')
        if search:
            params['search'] = search
        
        # Handle user filter
        user = request.args.get('user')
        if user:
            params['user'] = user
        
        # Legacy filter support (for backward compatibility)
        filter_status = request.args.get('filter')
        if filter_status and filter_status != 'all':
            params['status'] = filter_status
        
        response = requests.get(f"{API_BASE_URL}/api/submissions", params=params, headers=api_headers())
        if response.status_code == 200:
            submissions = response.json()
        else:
            submissions = []
    except requests.RequestException:
        submissions = []
    
    return render_template("partials/submissions_table_list.html", submissions=submissions)


@get_bp.route("/templates/create-submission/<int:file_id>")
def create_file_submission_template(file_id):
    """Template endpoint to render submission creation form via HTMX"""
    try:
        # Fetch file details
        file_response = requests.get(f"{API_BASE_URL}/api/files/{file_id}", headers=api_headers())
        if file_response.status_code == 200:
            file_data = file_response.json()
        else:
            file_data = None
            
        # Fetch profiles
        profiles_response = requests.get(f"{API_BASE_URL}/api/profiles", headers=api_headers())
        if profiles_response.status_code == 200:
            profiles = {name: p for name, p in profiles_response.json().items() if p.get("enabled", True)}
        else:
            profiles = {}
    except requests.RequestException:
        file_data = None
        profiles = {}
    
    return render_template("partials/file_create_submission.html", file=file_data, profiles=profiles)


@get_bp.route("/api/connectors/<connector_name>")
def get_connector_info(connector_name):
    """Get connector information for display"""
    try:
        response = requests.get(f"{API_BASE_URL}/api/connectors", headers=api_headers())
        if response.status_code == 200:
            connectors = response.json()
            if connector_name in connectors:
                connector = connectors[connector_name]
                if connector.get('comment'):
                    return f'<div class="text-xs bg-subtle p-2 rounded">{connector["comment"]}</div>'
        return ''
    except requests.RequestException:
        return ''

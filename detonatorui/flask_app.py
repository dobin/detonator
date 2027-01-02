from flask import Flask, render_template, request, jsonify, redirect, url_for, flash, session
from functools import wraps
import requests
import os
import logging
from datetime import datetime
from pathlib import Path
import json

from detonatorapi.settings import AUTH_PASSWORD
from detonatorapi.rate_limit import TooManyAttempts, attempt, passwords_match
from detonatorapi.environment import load_project_environment
from detonatorapi.edr_cloud.elastic_rule_resolver import ElasticRuleResolver
from .post import post_bp
from .get import get_bp
from .config import API_BASE_URL, SECRET_KEY
from .auth import is_auth_enabled, api_headers


logger = logging.getLogger(__name__)


app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config['MAX_CONTENT_LENGTH'] = 128 * 1024 * 1024  # 128 MB
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'


@app.errorhandler(413)
def request_entity_too_large(error):
    return jsonify({"error": "File too large. Maximum allowed size is 128 MB."}), 413


app.register_blueprint(post_bp)
app.register_blueprint(get_bp)

# Reduce Flask/Werkzeug HTTP request logging verbosity
logging.getLogger('werkzeug').setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

load_project_environment()

# Initialize Elastic Rule Resolver only when enabled via .env
elastic_rule_resolver = None
if os.getenv("ELASTIC_RULES_ENABLED", "").strip().lower() in ("1", "true", "yes", "on"):
    # CSV path is relative to the project root
    csv_path = Path(__file__).parent.parent / "elastic_rules" / "elastic_rules.csv"
    elastic_rule_resolver = ElasticRuleResolver(csv_path=str(csv_path))


@app.context_processor
def inject_template_globals():
    return {
        'API_BASE_URL': API_BASE_URL,
        'AUTH_ENABLED': is_auth_enabled(),
        'IS_AUTHENTICATED': not is_auth_enabled() or session.get("authenticated", False),
    }


# Authentication



@app.route("/login", methods=["POST"])
def login_post():
    """Validate password and set session cookie."""
    password = request.form.get("password", "")
    if not is_auth_enabled():
        session["authenticated"] = True
        return redirect(request.args.get("return_url", "/"))

    try:
        valid = bool(password) and attempt("admin", lambda: passwords_match(password, AUTH_PASSWORD))
    except TooManyAttempts as exc:
        flash(str(exc), "error")
        return render_template("login.html"), 429, {"Retry-After": str(exc.retry_after)}

    if valid:
        session["authenticated"] = True
        session.permanent = True
        return redirect(request.args.get("return_url") or "/")

    flash("Invalid password. Please try again.", "error")
    return redirect(url_for("get.login_page", return_url=request.args.get("return_url")))


@app.route("/logout")
def logout():
    """Clear the session and redirect to login page."""
    session.clear()
    if is_auth_enabled():
        return redirect(url_for("get.login_page"))
    return redirect(url_for("get.index"))


# Helper function for Jinja2 templates
def get_status_color(status):
    """Get CSS classes for status badges"""
    if not status:
        return 'bg-gray-100 text-gray-800'
    status_colors = {
        'error': 'bg-red-100 text-red-800',
        'instantiating': 'bg-blue-100 text-blue-800',
        'finished': 'bg-blue-100 text-blue-800',
        'processing': 'bg-blue-300 text-blue-800',
        'cleanup_required': 'bg-red-100 text-red-800',
        'polling': 'bg-yellow-100 text-yellow-800',
    }
    return status_colors.get(status.lower(), 'bg-gray-100 text-gray-800')
# Register the function for use in templates
app.jinja_env.globals.update(get_status_color=get_status_color)


def is_submission_active(submission):
    """Whether a submission is still expected to change without user action."""
    if submission.get('absorber_status') == 'running':
        return True
    status = submission.get('status')
    if status == 'cleanup_required':
        # Live VMs wait for an operator; managed VMs continue to be stopped
        return (submission.get('profile') or {}).get('connector') != 'Live'
    return status not in ('finished', 'error', 'killed')
app.jinja_env.globals.update(is_submission_active=is_submission_active)
app.jinja_env.tests['active_submission'] = is_submission_active


def get_submission_diagnosis(submission):
    """Explain failure states in user-facing terms and suggest next actions."""
    if not submission:
        return None
    status = (submission.get('status') or '').lower()
    verdict = (submission.get('edr_verdict') or '').lower()
    profile = submission.get('profile') or {}
    profile_name = profile.get('name') or 'this profile'
    connector = profile.get('connector') or ''

    observation_note = ""
    if verdict == 'observation_failed':
        observation_note = " Local observation also failed, so there is no reliable detection verdict."
    elif verdict == 'error':
        observation_note = " The run ended with an error before observation could produce a verdict."

    if status == 'cleanup_required':
        if connector == 'Live':
            return {
                'title': f"Blocking profile '{profile_name}': resolve this cleanup_required submission",
                'what_happened': (
                    "Detonator could not confirm that the process was stopped, final EDR data was collected, "
                    "or the DetonatorAgent lock was released. This submission therefore remains "
                    f"'cleanup_required'. On a Live profile that keeps profile '{profile_name}' reserved and "
                    "blocks all new submissions using it, even if the VM and DetonatorAgent are healthy again now."
                ),
                'what_it_means': (
                    "The cleanup status is separate from the scan result: this run is inconclusive and must not "
                    "be treated as 'not detected'." + observation_note + " Any alerts already listed remain valid. "
                    "New submissions on this profile cannot start until this submission is resubmitted or deleted."
                ),
                'next_steps': [
                    "If you do not need to rerun this scan: delete this submission to release the profile.",
                    "If you want to rerun it: press Resubmit (this resets the submission to fresh and clears "
                    "'cleanup_required'), or create a new submission after deleting this one.",
                    "Only if Server Logs show DetonatorAgent timeouts or connection failures: check the VM's "
                    f"DetonatorAgent for profile '{profile_name}' first (restart DetonatorAgent or reboot the VM "
                    "if needed), verify the agent is reachable, and release any stale lock on the Profiles page.",
                ],
            }
        return {
            'title': 'Cleanup required: automatic VM cleanup is still pending',
            'what_happened': (
                "Detonator could not confirm all cleanup steps. This connector will still stop/revert/remove "
                "its managed VM automatically instead of leaving it reserved."
            ),
            'what_it_means': (
                "This run is inconclusive and must not be treated as 'not detected'." + observation_note
                + " Any alerts already listed remain valid."
            ),
            'next_steps': [
                "Wait for the submission status to reach 'finished' or 'error', then refresh this page.",
                "If it does not progress, check the Server Logs tab and the VM connector status.",
                "After the profile is healthy again, press Resubmit to rerun the submission.",
            ],
        }

    if verdict == 'observation_failed':
        return {
            'title': 'Observation incomplete: result is inconclusive',
            'what_happened': (
                "A required detector (the local DetonatorAgent EDR collector or a cloud EDR source) "
                "could not complete or finalize its collection. This can be caused by the agent, the cloud source, "
                "a timeout, or an invalid/incomplete response; it does not by itself mean DetonatorAgent is broken."
            ),
            'what_it_means': (
                "Detonator cannot confirm whether the file was detected. Do not treat this as a clean "
                "'not detected'. Any alerts already listed remain valid."
            ),
            'next_steps': [
                "Open Server Logs and identify which collector failed and why (the specific timeout/error is recorded there).",
                "If the local DetonatorAgent failed (timeouts/unreachable/bad response), check the VM's DetonatorAgent "
                f"for profile '{profile_name}' and restart DetonatorAgent or reboot the VM if needed. "
                "If the cloud collector failed, check its configuration/connectivity instead.",
                "Once the failing collector is healthy, press Resubmit to rerun the submission "
                "(or create a new submission).",
            ],
        }

    if status == 'error' or verdict == 'error':
        return {
            'title': 'Processing failed: no reliable result',
            'what_happened': (
                "Detonator could not start or complete the run. Server Logs contains the specific error."
                + observation_note
            ),
            'what_it_means': "No detection conclusion can be drawn from this submission.",
            'next_steps': [
                "Check the Server Logs tab for the error message.",
                f"Verify that profile '{profile_name}' is configured correctly and its agent is reachable.",
                "Press Resubmit to try again once the problem is fixed.",
            ],
        }

    return None


app.jinja_env.globals.update(get_submission_diagnosis=get_submission_diagnosis)


def get_submission_status_color(status):
    if not status:
        return 'bg-gray-100 text-gray-800'
    status_colors = {
        'detected': 'bg-red-100 text-red-800',
        'file_detected': 'bg-red-100 text-red-800',
        'not_detected': 'bg-green-100 text-green-800',
        'pending': 'bg-yellow-100 text-yellow-800',
        'observation_failed': 'bg-red-100 text-red-800',
        'monitoring_disabled': 'bg-gray-100 text-gray-800',
        'clean': 'bg-green-100 text-green-800',
    }
    return status_colors.get(status.lower(), 'bg-gray-100 text-gray-800')
# Register the function for use in templates
app.jinja_env.globals.update(get_submission_status_color=get_submission_status_color)


def get_alert_severity_color(severity):
    if not severity:
        return 'bg-gray-100 text-gray-800'
    colors = {
        'informational': 'bg-gray-100 text-gray-800',
        'low': 'bg-green-100 text-green-800',
        'medium': 'bg-yellow-100 text-yellow-800',
        'high': 'bg-orange-100 text-orange-800',
        'severe': 'bg-red-100 text-red-800',
    }
    return colors.get(severity.lower(), 'bg-gray-200 text-gray-800')


app.jinja_env.globals.update(get_alert_severity_color=get_alert_severity_color)



# Add datetime formatting filter
@app.template_filter('strftime')
def strftime_filter(value, format='%Y-%m-%d %H:%M:%S'):
    """Format datetime objects in templates"""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except:
            return value
    return value.strftime(format)

# decode JSON strings in templates
@app.template_filter('from_json')
def from_json_filter(s):
    """Decode process output without letting malformed agent data break a page."""
    if isinstance(s, dict):
        data = s
    else:
        try:
            data = json.loads(s)
        except (TypeError, json.JSONDecodeError):
            logger.warning("Invalid JSON in process output; displaying it as stdout")
            return {"stdout": s or "", "stderr": ""}

    if not isinstance(data, dict):
        logger.warning("Unexpected process output JSON type: %s", type(data).__name__)
        return {"stdout": s or "", "stderr": ""}

    return {
        "stdout": data.get("stdout", ""),
        "stderr": data.get("stderr", ""),
    }

# Pretty print JSON in templates
@app.template_filter('pretty_json')
def pretty_json_filter(s):
    try:
        obj = json.loads(s)
        return json.dumps(obj, indent=4)
    except Exception:
        logger.warning("Failed to pretty print JSON: %s", s)
        return s  # fallback: return original string if invalid


# Resolve Elastic rule ID to GitHub path
@app.template_filter('resolve_elastic_rule')
def resolve_elastic_rule_filter(rule_id):
    """Resolve Elastic rule ID to relative GitHub path"""
    if not rule_id or not elastic_rule_resolver:
        return None
    path = elastic_rule_resolver.get_path(rule_id)
    if path:
        # Convert absolute path to relative path from detection-rules repo root
        # Example: /path/to/elastic_rules/detection-rules/rules/windows/file.toml
        # Should become: rules/windows/file.toml
        if "detection-rules/" in path:
            return path.split("detection-rules/", 1)[1]
    return None


# Serve the static files
@app.route("/static/<path:filename>")
def static_files(filename):
    """Serve static files from the static directory"""
    return app.send_static_file(filename)

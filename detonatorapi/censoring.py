"""Helpers to censor sensitive profile data in API responses for non-admin users."""

from .database import File, Submission
from .schemas import FileWithSubmissions, ProfileResponse, SubmissionResponse


def censor_profile_response(profile: ProfileResponse, is_admin: bool) -> ProfileResponse:
    """Blank sensitive profile data for non-admin users."""
    if is_admin:
        return profile
    return profile.model_copy(update={"data": {}})


def censor_submission_response(submission: SubmissionResponse, is_admin: bool) -> SubmissionResponse:
    """Blank sensitive profile data on a submission response for non-admin users."""
    if is_admin or submission.profile is None:
        return submission
    return submission.model_copy(
        update={"profile": censor_profile_response(submission.profile, is_admin)}
    )


def submission_to_response(submission: Submission, is_admin: bool) -> SubmissionResponse:
    """Convert a Submission ORM object to a response, censoring profile data if needed."""
    return censor_submission_response(SubmissionResponse.model_validate(submission), is_admin)


def file_to_response(db_file: File, is_admin: bool) -> FileWithSubmissions:
    """Convert a File ORM object to a response, censoring nested profile data if needed."""
    response = FileWithSubmissions.model_validate(db_file)
    if not is_admin:
        response.submissions = [
            censor_submission_response(submission, is_admin)
            for submission in response.submissions
        ]
    return response

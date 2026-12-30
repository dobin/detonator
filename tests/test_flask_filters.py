import unittest

from detonatorui.flask_app import from_json_filter, get_submission_diagnosis


class FromJsonFilterTests(unittest.TestCase):
    def test_decodes_valid_process_output(self):
        result = from_json_filter('{"stdout": "hello", "stderr": "warning"}')

        self.assertEqual(result, {"stdout": "hello", "stderr": "warning"})

    def test_falls_back_to_plain_stdout_for_malformed_json(self):
        result = from_json_filter("plain process output")

        self.assertEqual(result, {"stdout": "plain process output", "stderr": ""})

    def test_falls_back_for_non_object_json(self):
        result = from_json_filter('["unexpected"]')

        self.assertEqual(result, {"stdout": '["unexpected"]', "stderr": ""})

    def test_supplies_missing_output_fields(self):
        result = from_json_filter("{}")

        self.assertEqual(result, {"stdout": "", "stderr": ""})


class SubmissionDiagnosisTests(unittest.TestCase):
    def test_live_cleanup_required_explains_inconclusive_result_and_recovery(self):
        diagnosis = get_submission_diagnosis({
            "status": "cleanup_required",
            "edr_verdict": "observation_failed",
            "profile": {"name": "mde", "connector": "Live"},
        })
        self.assertIn("Blocking profile 'mde'", diagnosis["title"])
        self.assertIn("blocks all new submissions", diagnosis["what_happened"])
        self.assertIn("separate from the scan result", diagnosis["what_it_means"])
        self.assertIn("inconclusive", diagnosis["what_it_means"])
        self.assertIn("not detected", diagnosis["what_it_means"])
        self.assertTrue(any("delete this submission" in step for step in diagnosis["next_steps"]))
        self.assertTrue(any("press Resubmit" in step for step in diagnosis["next_steps"]))
        self.assertTrue(any("Only if Server Logs show DetonatorAgent" in step for step in diagnosis["next_steps"]))

    def test_observation_failed_does_not_claim_agent_is_broken(self):
        diagnosis = get_submission_diagnosis({
            "status": "finished",
            "edr_verdict": "observation_failed",
            "profile": {"name": "mde", "connector": "Live"},
        })
        self.assertIn("does not by itself mean DetonatorAgent is broken", diagnosis["what_happened"])
        self.assertTrue(any("cloud collector failed" in step for step in diagnosis["next_steps"]))

    def test_successful_submission_has_no_diagnosis(self):
        self.assertIsNone(get_submission_diagnosis({
            "status": "finished",
            "edr_verdict": "not_detected",
            "profile": {"name": "mde", "connector": "Live"},
        }))

    def test_observation_failed_and_error_are_explained(self):
        for submission, title in (
            ({"status": "finished", "edr_verdict": "observation_failed",
              "profile": {"name": "mde", "connector": "Proxmox"}}, "Observation incomplete"),
            ({"status": "error", "edr_verdict": "error",
              "profile": {"name": "mde", "connector": "Live"}}, "Processing failed"),
        ):
            with self.subTest(submission=submission):
                self.assertIn(title, get_submission_diagnosis(submission)["title"])


if __name__ == "__main__":
    unittest.main()
import os
import tempfile
import unittest

import job_temp


class JobTempTests(unittest.TestCase):
    def test_attempt_is_private_and_cleanup_preserves_job_artifacts(self):
        with tempfile.TemporaryDirectory() as root:
            job = os.path.join(root, "job")
            os.makedirs(job)
            artifact = os.path.join(job, "clip.mp4")
            with open(artifact, "wb") as stream:
                stream.write(b"keep")
            attempt = job_temp.create_attempt_dir(job)
            self.assertEqual(
                os.path.normcase(os.path.realpath(os.path.dirname(attempt))),
                os.path.normcase(os.path.realpath(
                    os.path.join(job, job_temp.SCRATCH_ROOT_NAME))))
            with open(os.path.join(attempt, "intermediate.tmp"), "wb") as stream:
                stream.write(b"scratch")
            self.assertTrue(job_temp.cleanup_attempt_dir(job, attempt))
            self.assertTrue(os.path.isfile(artifact))
            self.assertFalse(os.path.exists(attempt))

    def test_cleanup_refuses_paths_outside_job_scratch(self):
        with tempfile.TemporaryDirectory() as root:
            job = os.path.join(root, "job")
            os.makedirs(job)
            outside = os.path.join(root, "user-data")
            os.makedirs(outside)
            with open(os.path.join(outside, "keep.bin"), "wb") as stream:
                stream.write(b"keep")
            self.assertFalse(job_temp.cleanup_attempt_dir(job, outside))
            self.assertTrue(os.path.isfile(os.path.join(outside, "keep.bin")))

    def test_usage_limit_is_applied_at_stage_boundary(self):
        with tempfile.TemporaryDirectory() as root:
            payload = os.path.join(root, "large.tmp")
            with open(payload, "wb") as stream:
                stream.write(b"0123456789")
            old = os.environ.get("PROCESSING_TEMP_MAX_GB")
            os.environ["PROCESSING_TEMP_MAX_GB"] = "0.000000001"
            try:
                with self.assertRaisesRegex(RuntimeError, "during transcription"):
                    job_temp.enforce_limit(root, "transcription")
            finally:
                if old is None:
                    os.environ.pop("PROCESSING_TEMP_MAX_GB", None)
                else:
                    os.environ["PROCESSING_TEMP_MAX_GB"] = old


if __name__ == "__main__":
    unittest.main()

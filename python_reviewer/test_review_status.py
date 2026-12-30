import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

# Ensure ai_engine can be imported even if GEMINI_API_KEY is not in the environment
os.environ.setdefault("GEMINI_API_KEY", "test-dummy-key")

import ai_engine
import main
from schemas import AIReviewIssue, AIReviewResponse, WebhookPayload


SAMPLE_DIFF = (
    "diff --git a/sample.py b/sample.py\n"
    "--- a/sample.py\n"
    "+++ b/sample.py\n"
    "@@ -1 +1 @@\n"
    "+x = 1\n"
)


def make_payload(commit_id: str = "2222222") -> WebhookPayload:
    return WebhookPayload(
        ref="refs/heads/main",
        before="1111111",
        after=commit_id,
        repository={
            "id": 1,
            "name": "AI-reviewer",
            "full_name": "user/AI-reviewer",
            "url": "https://github.com/user/AI-reviewer",
        },
        commits=[
            {
                "id": commit_id,
                "message": "test commit",
                "url": f"https://github.com/user/AI-reviewer/commit/{commit_id}",
                "author": {"name": "tester", "email": "tester@example.com"},
            }
        ],
        head_commit={
            "id": commit_id,
            "message": "test commit",
            "url": f"https://github.com/user/AI-reviewer/commit/{commit_id}",
            "author": {"name": "tester", "email": "tester@example.com"},
        },
    )


class TestReviewFailureStatus(unittest.IsolatedAsyncioTestCase):
    async def test_api_failure_exhausts_retries_and_sets_error_status(self):
        payload = make_payload("aaaa111")

        with patch.object(main.github_client, "set_commit_status", new=AsyncMock(return_value=True)) as mock_status, \
             patch.object(main.github_client, "get_compare_diff", new=AsyncMock(return_value=SAMPLE_DIFF)), \
             patch.object(main.github_client, "post_commit_comment", new=AsyncMock(return_value=True)) as mock_comment, \
             patch("main.mark_commit_processed"), \
             patch("ai_engine.asyncio.sleep", new=AsyncMock()) as mock_sleep, \
             patch.object(ai_engine.client.aio.models, "generate_content", new=AsyncMock(side_effect=RuntimeError("Gemini API down"))) as mock_gen:
            await main.process_review_task(payload, "aaaa111", "1111111", "aaaa111")

        self.assertEqual(mock_gen.await_count, ai_engine.MAX_RETRIES)
        self.assertEqual(mock_sleep.await_count, ai_engine.MAX_RETRIES - 1)

        states = [call.kwargs["state"] for call in mock_status.call_args_list]
        self.assertEqual(states, ["pending", "error"])
        self.assertNotIn("success", states)

        comment_body = mock_comment.call_args.kwargs["body"]
        self.assertIn("Automated review failed due to AI or parsing errors", comment_body)
        self.assertNotIn("No major issues found!", comment_body)

    async def test_malformed_json_exhausts_retries_and_returns_failed_fallback(self):
        bad_response = SimpleNamespace(text="not valid json at all", usage_metadata=None)

        with patch("ai_engine.asyncio.sleep", new=AsyncMock()) as mock_sleep, \
             patch("ai_engine.log_failure") as mock_log_failure, \
             patch.object(ai_engine.client.aio.models, "generate_content", new=AsyncMock(return_value=bad_response)) as mock_gen:
            result = await ai_engine.call_ai_with_retry(SAMPLE_DIFF)

        self.assertEqual(mock_gen.await_count, ai_engine.MAX_RETRIES)
        self.assertEqual(mock_sleep.await_count, ai_engine.MAX_RETRIES - 1)
        mock_log_failure.assert_called_once()
        self.assertIsNotNone(result)
        self.assertTrue(result.review_failed)
        self.assertEqual(result.issues, [])
        self.assertNotIn("review_failed", result.model_dump())

    async def test_multi_chunk_propagates_partial_failure(self):
        # Two files totaling > 80,000 chars force review_diffs into two chunks
        file_diffs = {
            "first.py": "+" + ("a" * 45000),
            "second.py": "+" + ("b" * 45000),
        }
        clean_chunk_resp = AIReviewResponse(summary="First chunk ok", issues=[], fixes=[])
        fallback_resp = ai_engine.get_fallback_response()

        with patch("ai_engine.call_ai_with_retry", new=AsyncMock(side_effect=[clean_chunk_resp, fallback_resp])):
            merged = await ai_engine.review_diffs(file_diffs)

        self.assertTrue(merged.review_failed)
        self.assertIn("First chunk ok", merged.summary)
        self.assertIn("Automated review failed", merged.summary)

    async def test_clean_review_still_sets_success_status(self):
        payload = make_payload("bbbb222")
        clean_resp = AIReviewResponse(summary="All good", issues=[], fixes=[])

        with patch.object(main.github_client, "set_commit_status", new=AsyncMock(return_value=True)) as mock_status, \
             patch.object(main.github_client, "get_compare_diff", new=AsyncMock(return_value=SAMPLE_DIFF)), \
             patch.object(main.github_client, "post_commit_comment", new=AsyncMock(return_value=True)) as mock_comment, \
             patch("main.mark_commit_processed"), \
             patch("main.review_diffs", new=AsyncMock(return_value=clean_resp)):
            await main.process_review_task(payload, "bbbb222", "1111111", "bbbb222")

        states = [call.kwargs["state"] for call in mock_status.call_args_list]
        self.assertEqual(states, ["pending", "success"])
        self.assertIn("No major issues found!", mock_comment.call_args.kwargs["body"])

    async def test_issues_found_still_sets_failure_status(self):
        payload = make_payload("cccc333")
        issue_resp = AIReviewResponse(
            summary="Found bug",
            issues=[
                AIReviewIssue(
                    type="bug",
                    description="Null deref",
                    file="sample.py",
                    line_number=1,
                    suggestion="Guard None",
                )
            ],
            fixes=["Add check"],
        )

        with patch.object(main.github_client, "set_commit_status", new=AsyncMock(return_value=True)) as mock_status, \
             patch.object(main.github_client, "get_compare_diff", new=AsyncMock(return_value=SAMPLE_DIFF)), \
             patch.object(main.github_client, "post_commit_comment", new=AsyncMock(return_value=True)), \
             patch("main.mark_commit_processed"), \
             patch("main.review_diffs", new=AsyncMock(return_value=issue_resp)):
            await main.process_review_task(payload, "cccc333", "1111111", "cccc333")

        states = [call.kwargs["state"] for call in mock_status.call_args_list]
        self.assertEqual(states, ["pending", "failure"])


if __name__ == "__main__":
    unittest.main()

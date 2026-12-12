import asyncio
import hashlib
import hmac
import json
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest
from coday_api.dependencies import user_token
from coday_api.main import app
from coday_contracts import AnalyzedFile, Finding, ReviewInput, ReviewResult, ReviewSettings
from coday_core import queue
from coday_core.access import (
    repository_access,
    upsert_installation,
    upsert_repository,
)
from coday_core.config import Settings
from coday_core.db import transaction
from coday_core.db.models import (
    DailyUsage,
    Delivery,
    Installation,
    LoginSession,
    PostedFinding,
    Repository,
    Review,
    now,
)
from coday_core.errors import GitHubError, ServiceError
from coday_core.queue import enqueue, retry_review, today_kst
from coday_pipeline.analyze.diff_parser import parse_patch
from coday_pipeline.ingest.service import ingest
from coday_worker import runner
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

pytestmark = pytest.mark.usefixtures("db")


class FakeGitHub:
    def __init__(self):
        self.settings = Settings(
            _env_file=None,
            github_app_slug="co-day-review",
            internal_retries=0,
            related_file_count=0,
        )
        self.head, self.active, self.permission_value = "head1", True, "admin"
        self.remote_reviews, self.comments = [], []
        self.lose_response = False
        self.post_count = 0
        self.pr_metadata = {"title": "테스트 PR", "body": "최초 PR 본문"}
        self.draft, self.fork, self.bot = False, False, False

    async def check_installation(self, installation_id, full_name=None):
        if not self.active:
            raise ServiceError("access_removed", "접근 해제", 403)
        return {"id": installation_id, "account": {"id": 10, "login": "owner", "type": "User"}}

    async def installation_token(self, *args):
        return "test-token"

    async def permission(self, *args):
        return self.permission_value

    async def request(self, token, method, path, **kwargs):
        if path.endswith("/pulls/1"):
            return {
                "state": "open",
                "draft": self.draft,
                **self.pr_metadata,
                "changed_files": 1,
                "user": {"type": "Bot" if self.bot else "User", "login": "author"},
                "head": {"sha": self.head, "repo": {"id": 999 if self.fork else 20}},
                "base": {"sha": "base"},
            }
        if "/issues/comments/" in path:
            comment = next(
                item for item in self.comments if item["id"] == int(path.rsplit("/", 1)[1])
            )
            comment.update(kwargs["data"])
            return comment
        if path.endswith("/comments") and method == "POST":
            comment = {
                "id": len(self.comments) + 1,
                "user": {"login": self.settings.bot_login},
                **kwargs["data"],
            }
            self.comments.append(comment)
            return comment
        if path.endswith("/reviews") and method == "POST":
            self.post_count += 1
            result = {
                "id": self.post_count,
                "user": {"login": self.settings.bot_login},
                "state": "COMMENTED",
                **kwargs["data"],
            }
            self.remote_reviews.append(result)
            if self.lose_response:
                self.lose_response = False
                raise GitHubError(0, True)
            return result
        raise AssertionError((method, path))

    async def pages(self, token, path, **kwargs):
        if path.endswith("/files"):
            return [
                {
                    "filename": "calc.py",
                    "status": "modified",
                    "additions": 1,
                    "deletions": 1,
                    "changes": 2,
                    "patch": "@@ -1 +1 @@\n-x = 0\n+x = 1 / 0\n",
                }
            ]
        if path.endswith("/reviews"):
            return self.remote_reviews
        if path.endswith("/comments"):
            return self.comments
        raise AssertionError(path)


@pytest.fixture
def github():
    with transaction() as db:
        upsert_installation(db, {"id": 1, "account": {"id": 10, "login": "owner", "type": "User"}})
        upsert_repository(db, 1, {"id": 20, "full_name": "owner/test", "private": True})
    return FakeGitHub()


@pytest.mark.parametrize(
    "body_fields",
    [{}, {"body": None}, {"body": "## 변경 목적\n\n" + "본문 " * 1024}],
    ids=["missing", "null", "markdown"],
)
async def test_review_stores_pr_metadata_and_passes_it_to_worker(github, monkeypatch, body_fields):
    title = "제목" * 300
    github.pr_metadata = {"title": title, **body_fields}
    review_id = await enqueue(github, 20, 1, "pr-body", "manual", "owner")
    github.pr_metadata = {"title": "수정한 제목", "body": "수정한 본문"}
    assert await enqueue(github, 20, 1, "pr-body", "manual", "owner") == review_id
    assert await enqueue(github, 20, 1, "pr-body-active", "manual", "owner") == review_id

    judge = AsyncMock(return_value=ReviewResult())
    monkeypatch.setattr(runner, "judge", judge)
    await execute(github, review_id)

    judge.assert_awaited_once()
    inputs = judge.call_args.args[0]
    assert (inputs.pr_title, inputs.pr_body) == (title[:512], body_fields.get("body") or "")
    with transaction() as db:
        review = db.get(Review, review_id)
        assert (review.title, review.pr_body) == (title[:512], body_fields.get("body"))
        assert review.input == inputs.model_dump(mode="json")
        assert review.status == "completed"


def finding(path="calc.py", line=1):
    return Finding(
        category="bug",
        severity="High",
        title="0으로 나누기",
        condition="이 경로에서 나눗셈을 실행하면 예외가 발생합니다.",
        evidence="분모가 0입니다.",
        recommendation="분모를 확인하세요.",
        path=path,
        line=line,
        side="RIGHT",
        start_line=None,
        suggestion="x = 0",
    )


@contextmanager
def claimed_review():
    claimed = runner.claim()
    try:
        yield claimed
    finally:
        if claimed is not None:
            _, connection, key, _ = claimed
            try:
                connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
            finally:
                connection.close()


async def execute(github, review_id):
    with claimed_review() as claimed:
        assert claimed and claimed[0] == review_id
        _, connection, _, pid = claimed
        await runner.run_review(github, review_id, connection, pid)


# 유효한 서명의 webhook만 접수하고, 같은 delivery로 리뷰를 한 번만 큐에 넣는지 확인한다.
async def test_signed_webhook_queues_one_review_per_delivery(github):
    payload = {
        "installation": {"id": 1},
        "repository": {"id": 20, "full_name": "owner/test", "private": True},
        "action": "opened",
        "number": 1,
        "pull_request": {
            "state": "open",
            "draft": False,
            "user": {"type": "User", "login": "owner"},
            "head": {"repo": {"id": 20}},
        },
    }
    raw = json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(b"test-secret", raw, hashlib.sha256).hexdigest()
    with TestClient(app) as client:
        app.state.settings = Settings(
            _env_file=None, github_webhook_secret="test-secret", github_app_slug="co-day-review"
        )
        headers = {
            "x-github-event": "pull_request",
            "x-github-delivery": "one",
            "x-hub-signature-256": signature,
        }
        assert (
            client.post(
                "/api/webhooks/github",
                content=raw,
                headers={**headers, "x-hub-signature-256": "bad"},
            ).status_code
            == 401
        )
        assert client.post("/api/webhooks/github", content=raw, headers=headers).status_code == 202
        assert client.post("/api/webhooks/github", content=raw, headers=headers).status_code == 202
    with transaction() as db:
        assert db.scalar(select(func.count()).select_from(Delivery)) == 1
    await runner.process_delivery(github)
    with transaction() as db:
        review = db.scalar(select(Review))
        assert db.scalar(select(func.count()).select_from(Review)) == 1
        assert review.status == "queued"
        assert review.trigger == "automatic"


# 처리 대상이 아닌 웹훅은 deliveries에 저장하지 않고, 설치 중단은 즉시 완료 상태로 기록해 중복 재전송을 막는지 확인한다.
async def test_webhook_filters_noise_and_records_revocation_completed(github):
    def post(client: TestClient, event: str, delivery_id: str, payload: dict):
        raw = json.dumps(payload).encode()
        signature = "sha256=" + hmac.new(b"test-secret", raw, hashlib.sha256).hexdigest()
        return client.post(
            "/api/webhooks/github",
            content=raw,
            headers={
                "x-github-event": event,
                "x-github-delivery": delivery_id,
                "x-hub-signature-256": signature,
            },
        )

    with TestClient(app) as client:
        app.state.settings = Settings(
            _env_file=None, github_webhook_secret="test-secret", github_app_slug="co-day-review"
        )
        ignored = [
            ("ping", "d-ping", {"zen": "keep it simple"}),
            (
                "installation",
                "d-perms",
                {"action": "new_permissions_accepted", "installation": {"id": 1}},
            ),
            (
                "pull_request",
                "d-edited",
                {
                    "action": "edited",
                    "installation": {"id": 1},
                    "repository": {"id": 20, "full_name": "owner/test"},
                    "number": 1,
                    "pull_request": {
                        "state": "open",
                        "draft": False,
                        "user": {"type": "User", "login": "owner"},
                        "head": {"repo": {"id": 20}},
                    },
                },
            ),
            (
                "pull_request",
                "d-draft",
                {
                    "action": "opened",
                    "installation": {"id": 1},
                    "repository": {"id": 20, "full_name": "owner/test"},
                    "number": 1,
                    "pull_request": {
                        "state": "open",
                        "draft": True,
                        "user": {"type": "User", "login": "owner"},
                        "head": {"repo": {"id": 20}},
                    },
                },
            ),
            (
                "issue_comment",
                "d-comment-edited",
                {
                    "action": "edited",
                    "installation": {"id": 1},
                    "repository": {"id": 20, "full_name": "owner/test"},
                    "issue": {"number": 1, "state": "open", "pull_request": {"url": "..."}},
                    "comment": {
                        "user": {"type": "User", "login": "owner"},
                        "body": "@co-day-review review",
                    },
                },
            ),
            (
                "issue_comment",
                "d-bot-comment",
                {
                    "action": "created",
                    "installation": {"id": 1},
                    "repository": {"id": 20, "full_name": "owner/test"},
                    "issue": {"number": 1, "state": "open", "pull_request": {"url": "..."}},
                    "comment": {
                        "user": {"type": "Bot", "login": "co-day-review[bot]"},
                        "body": "@co-day-review review",
                    },
                },
            ),
        ]
        for event, delivery_id, payload in ignored:
            assert post(client, event, delivery_id, payload).status_code == 202
        with transaction() as db:
            assert db.scalar(select(func.count()).select_from(Delivery)) == 0

        valid_comment = {
            "action": "created",
            "installation": {"id": 1},
            "repository": {"id": 20, "full_name": "owner/test"},
            "issue": {"number": 1, "state": "open", "pull_request": {"url": "..."}},
            "comment": {
                "user": {"type": "User", "login": "owner"},
                "body": "@co-day-review review",
            },
        }
        assert post(client, "issue_comment", "d-manual", valid_comment).status_code == 202
        with transaction() as db:
            manual_delivery = db.get(Delivery, "d-manual")
            assert manual_delivery is not None and manual_delivery.status == "queued"

        suspend_payload = {"action": "suspend", "installation": {"id": 1}}
        assert post(client, "installation", "d-suspend", suspend_payload).status_code == 202
        with transaction() as db:
            delivery = db.get(Delivery, "d-suspend")
            assert delivery is not None and delivery.status == "completed"
            assert db.get(Installation, 1).active is False
            # 이후 재개된 상태에서 동일 delivery_id가 재전송돼도 중복 비활성화되지 않는다.
            db.get(Installation, 1).active = True

        assert post(client, "installation", "d-suspend", suspend_payload).status_code == 202
        with transaction() as db:
            assert db.get(Installation, 1).active is True


# 수동 재리뷰는 현재 head를 새로 분석하고, 이전 리뷰에 있던 문제도 다시 게시하는지 확인한다.
@pytest.mark.parametrize("next_head", ["head1", "head2"])
async def test_manual_review_reanalyzes_and_republishes_current_head(
    github, monkeypatch, next_head
):
    calls = []

    async def judge(inputs, *args):
        calls.append((github.head, inputs.pr_title, inputs.pr_body))
        return ReviewResult(findings=[finding(), finding()])

    monkeypatch.setattr(runner, "judge", judge)
    first = await enqueue(github, 20, 1, "automatic-first", "automatic")
    await execute(github, first)
    with transaction() as db:
        assert db.get(Review, first).status == "completed"
        assert db.scalar(select(func.count()).select_from(PostedFinding)) == 1
    assert len(github.comments) == 1
    assert "완료" in github.comments[0]["body"]
    assert github.remote_reviews[0]["event"] == "COMMENT"
    assert github.remote_reviews[0]["commit_id"] == "head1"
    github.head = next_head
    github.pr_metadata = {"title": "새 제목", "body": "새 본문"}
    second = await enqueue(github, 20, 1, "manual-second", "manual", "owner")
    assert second != first
    await execute(github, second)
    assert calls == [("head1", "테스트 PR", "최초 PR 본문"), (next_head, "새 제목", "새 본문")]
    assert github.remote_reviews[1]["commit_id"] == next_head
    assert len(github.remote_reviews[1]["comments"]) == 1
    assert github.remote_reviews[1]["comments"] == github.remote_reviews[0]["comments"]
    with transaction() as db:
        assert db.get(Review, second).status == "completed"
        assert db.scalar(select(func.count()).select_from(PostedFinding)) == 2


async def test_retry_before_analyze_completes_uses_original_pr_metadata(github, monkeypatch):
    review_id = await enqueue(github, 20, 1, "retry-analyze", "manual", "owner")
    with monkeypatch.context() as patch:
        patch.setattr(
            runner,
            "analyze",
            AsyncMock(side_effect=ServiceError("incomplete_diff", "diff 수집 실패")),
        )
        await execute(github, review_id)
    with transaction() as db:
        review = db.get(Review, review_id)
        assert review.status == "failed"
        assert review.error_code == "incomplete_diff"
        assert review.input is None

    github.pr_metadata = {"title": "수정한 제목", "body": "수정한 본문"}
    judge = AsyncMock(return_value=ReviewResult())
    monkeypatch.setattr(runner, "judge", judge)
    await retry_review(github, review_id, "owner")
    await execute(github, review_id)

    judge.assert_awaited_once()
    inputs = judge.call_args.args[0]
    assert (inputs.pr_title, inputs.pr_body) == ("테스트 PR", "최초 PR 본문")
    with transaction() as db:
        review = db.get(Review, review_id)
        assert review.status == "completed"
        assert (review.title, review.pr_body) == ("테스트 PR", "최초 PR 본문")
        assert review.input == inputs.model_dump(mode="json")


# 실패 후 재시도하면 전체 입력과 최초 설정을 유지하는지 확인한다.
async def test_retry_reuses_full_input_and_frozen_configuration(github, monkeypatch):
    review_id = await enqueue(github, 20, 1, "retry", "manual", "owner")
    files = [
        AnalyzedFile(
            file_path="a.py", status="added", hunks=parse_patch("@@ -0,0 +1 @@\n+x = 1\n")
        ),
        AnalyzedFile(
            file_path="b.py", status="added", hunks=parse_patch("@@ -0,0 +1 @@\n+y = 2\n")
        ),
    ]
    analyze = AsyncMock(return_value=ReviewInput(files=files))
    monkeypatch.setattr(runner, "analyze", analyze)
    expected = ReviewInput(files=files, pr_title="테스트 PR", pr_body="최초 PR 본문")
    calls = []

    async def broken(inputs, instructions, settings, reserve_attempt):
        calls.append(inputs)
        raise RuntimeError("재시도 확인을 위해 발생시킨 오류")

    monkeypatch.setattr(runner, "judge", broken)
    await execute(github, review_id)
    with transaction() as db:
        assert db.get(Review, review_id).status == "failed"
        assert db.get(Review, review_id).result is None
        assert db.get(Review, review_id).error_code == "analysis_failed"
        install = db.get(Installation, 1)
        install.settings = {
            **install.settings,
            "instructions": "변경된 리뷰 지침",
            "automatic": False,
        }
    assert not github.remote_reviews
    assert "## CO-DAY · 실패" in github.comments[0]["body"]
    assert "AI 분석에 실패했습니다." in github.comments[0]["body"]
    assert "게시할 문제를 발견하지 못했습니다." not in github.comments[0]["body"]

    async def recovered(inputs, instructions, settings, reserve_attempt):
        calls.append(inputs)
        assert instructions == ""
        return ReviewResult()

    monkeypatch.setattr(runner, "judge", recovered)
    github.pr_metadata = {"title": "수정한 제목", "body": "수정한 본문"}
    await retry_review(github, review_id, "owner")
    await execute(github, review_id)
    analyze.assert_awaited_once()
    assert calls == [expected, expected]
    assert len(github.remote_reviews) == 1
    assert "분석 범위에서 게시할 문제를 발견하지 못했습니다." in github.remote_reviews[0]["body"]
    with transaction() as db:
        review = db.get(Review, review_id)
        assert review.status == "completed"
        assert (review.title, review.pr_body) == (expected.pr_title, expected.pr_body)
        assert review.input == expected.model_dump(mode="json")


# 게시 응답이 유실되어 재시도해도 리뷰를 중복 게시하거나 통계를 중복 집계하지 않는지 확인한다.
async def test_lost_publication_response_recovers_without_duplicate(github, monkeypatch):
    calls = 0

    async def judge(*args):
        nonlocal calls
        calls += 1
        return ReviewResult(findings=[finding()])

    monkeypatch.setattr(runner, "judge", judge)
    review_id = await enqueue(github, 20, 1, "lost", "automatic")
    github.lose_response = True
    await execute(github, review_id)
    with transaction() as db:
        assert db.get(Review, review_id).status == "failed"
    await retry_review(github, review_id, "owner")
    await execute(github, review_id)
    assert github.post_count == 1
    assert calls == 1
    with transaction() as db:
        assert db.get(Review, review_id).status == "completed"
        assert db.scalar(select(func.count()).select_from(PostedFinding)) == 1


# opened·ready_for_review로 최초 한 번만 자동 리뷰하고, 이후에는 댓글 요청으로 실행하는지 확인한다.
@pytest.mark.parametrize("initially_draft", [False, True])
async def test_pr_automatically_reviews_once_then_requires_comment(github, initially_draft):
    payload = {
        "installation": {"id": 1},
        "repository": {"id": 20, "full_name": "owner/test", "private": True},
        "number": 1,
    }
    for action in ("synchronize", "reopened"):
        await ingest(github, f"before-{action}", "pull_request", {**payload, "action": action})
    with transaction() as db:
        assert db.scalar(select(func.count()).select_from(Review)) == 0

    github.draft = initially_draft
    await ingest(github, "opened", "pull_request", {**payload, "action": "opened"})
    with transaction() as db:
        assert db.scalar(select(func.count()).select_from(Review)) == (0 if initially_draft else 1)
    if initially_draft:
        github.draft = False
        await ingest(github, "ready", "pull_request", {**payload, "action": "ready_for_review"})
    with transaction() as db:
        first = db.scalar(select(Review))
        assert first.trigger == "automatic"
        first.status = "completed"

    for head in ("head1", "head2"):
        github.head = head
        for action in ("opened", "ready_for_review", "synchronize", "reopened"):
            await ingest(github, f"{head}-{action}", "pull_request", {**payload, "action": action})
    with transaction() as db:
        assert db.scalar(select(func.count()).select_from(Review)) == 1

    await ingest(
        github,
        "manual-comment",
        "issue_comment",
        {
            **payload,
            "action": "created",
            "issue": {"number": 1, "pull_request": {"url": "https://example.test/pulls/1"}},
            "comment": {
                "user": {"type": "User", "login": "owner"},
                "body": "@co-day-review review",
            },
        },
    )
    with transaction() as db:
        assert db.scalar(select(func.count()).select_from(Review)) == 2
        manual = db.scalar(select(Review).where(Review.trigger == "manual"))
        assert manual.head_sha == "head2"
        assert manual.status == "queued"


# 수동 리뷰 기록이 있으면 자동 리뷰를 켠 뒤 ready_for_review 이벤트가 와도 자동 실행하지 않는지 확인한다.
async def test_manual_review_then_enable_automatic_and_ready_does_not_run(github):
    github.draft = True
    with transaction() as db:
        db.get(Installation, 1).settings = ReviewSettings(automatic=False).model_dump()
    first = await enqueue(github, 20, 1, "manual-first", "manual", "owner")
    with transaction() as db:
        db.get(Review, first).status = "completed"
        db.get(Installation, 1).settings = ReviewSettings(automatic=True).model_dump()

    github.draft = False
    for head in ("head1", "head2"):
        github.head = head
        await ingest(
            github,
            f"ready-{head}",
            "pull_request",
            {
                "installation": {"id": 1},
                "repository": {"id": 20, "full_name": "owner/test", "private": True},
                "number": 1,
                "action": "ready_for_review",
            },
        )
    with transaction() as db:
        assert db.scalar(select(func.count()).select_from(Review)) == 1


# 최초 리뷰가 failed·cancelled여도 head 변경이나 ready_for_review로 자동 리뷰를 반복하지 않는지 확인한다.
@pytest.mark.parametrize("status", ["failed", "cancelled"])
async def test_unsuccessful_first_review_does_not_enable_another_automatic_run(github, status):
    first = await enqueue(github, 20, 1, "first", "automatic")
    with transaction() as db:
        db.get(Review, first).status = status
    assert await enqueue(github, 20, 1, "ready-again", "automatic") is None
    github.head = "head2"
    assert await enqueue(github, 20, 1, "new-head-ready", "automatic") is None
    with transaction() as db:
        assert db.scalar(select(func.count()).select_from(Review)) == 1


# 같은 head의 중복 요청을 합치고, 최신 head로 작업이 교체되어도 PR 잠금이 유지되는지 확인한다.
async def test_manual_latest_head_duplicate_and_worker_lock(github):
    first = await enqueue(github, 20, 1, "a", "automatic")
    assert await enqueue(github, 20, 1, "b", "manual", "owner") == first
    with claimed_review() as claimed:
        assert claimed and claimed[0] == first
        with transaction() as db:
            db.get(Review, first).heartbeat_at = now() - timedelta(minutes=5)
        with claimed_review() as duplicate:
            assert duplicate is None
        github.head = "head2"
        second = await enqueue(github, 20, 1, "c", "manual", "owner")
        assert second != first
        with claimed_review() as replacement:
            assert replacement is None  # 작업이 교체되어도 PR 단위 advisory lock은 유지된다.
        with transaction() as db:
            assert db.get(Review, first).status == "superseded"
    with claimed_review() as next_claim:
        assert next_claim and next_claim[0] == second


# draft·fork·bot PR은 자동 리뷰를 건너뛰고, Write 이상 권한으로만 수동 요청할 수 있는지 확인한다.
@pytest.mark.parametrize("condition", ["draft", "fork", "bot"])
async def test_draft_fork_and_bot_require_authorized_manual_review(github, condition):
    setattr(github, condition, True)
    assert await enqueue(github, 20, 1, "auto", "automatic") is None
    github.permission_value = "read"
    with pytest.raises(ServiceError, match="권한"):
        await enqueue(github, 20, 1, "manual-read", "manual", "reader")
    github.permission_value = "write"
    assert await enqueue(github, 20, 1, "manual-write", "manual", "writer")


# 전체 중지를 켜도 진행 중인 리뷰는 완료하고, 새 요청은 차단하는지 확인한다.
async def test_pause_blocks_new_requests_but_running_review_completes(github, monkeypatch):
    review_id = await enqueue(github, 20, 1, "pause", "automatic")

    async def judge(*args):
        with transaction() as db:
            db.get(Installation, 1).paused = True
        return ReviewResult()

    monkeypatch.setattr(runner, "judge", judge)
    await execute(github, review_id)
    with transaction() as db:
        assert db.get(Review, review_id).status == "completed"
    with pytest.raises(ServiceError, match="중지"):
        await enqueue(github, 20, 1, "blocked", "manual", "owner")


# head가 바뀌면 이전 head를 대상으로 한 실패 리뷰의 재시도를 거부하는지 확인한다.
async def test_head_change_blocks_retry_of_failed_review(github):
    review_id = await enqueue(github, 20, 1, "original", "automatic")
    with transaction() as db:
        db.get(Review, review_id).status = "failed"
    github.head = "head2"
    with pytest.raises(ServiceError, match="새 커밋"):
        await retry_review(github, review_id, "owner")


# GitHub App의 저장소 접근 권한이 없어지면 대시보드 접근을 막고 기존 리뷰 설정은 보존하는지 확인한다.
async def test_access_removal_blocks_dashboard_and_preserves_review_settings(github):
    review_id = await enqueue(github, 20, 1, "original", "automatic")
    github.active = False
    with pytest.raises(ServiceError):
        await repository_access(github, 20, "owner")
    with transaction() as db:
        assert db.get(Repository, 20).active is False
        assert db.get(Review, review_id).settings is not None


# public 저장소라도 명시적인 저장소 권한이 없는 사용자의 대시보드 접근은 거부하는지 확인한다.
async def test_public_readability_does_not_grant_dashboard_access(github):
    with transaction() as db:
        db.get(Repository, 20).private = False
    github.permission_value = "none"
    with pytest.raises(ServiceError) as error:
        await repository_access(github, 20, "outsider")
    assert error.value.status == 403


# 로그인하지 않은 조회·재시도 요청과 유효하지 않은 OAuth state를 거부하는지 확인한다.
def test_unauthenticated_requests_and_invalid_oauth_state_are_rejected(github):
    with TestClient(app) as client:
        assert client.get("/api/reviews?repository_id=20").status_code == 401
        assert client.post("/api/reviews/unknown/retry").status_code == 401
        response = client.get("/api/auth/callback?code=x&state=y", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/?login_error=oauth_state"


# 존재하지 않는 경로는 첫 화면으로 리다이렉트하고, 존재하지 않는 /api/ 경로는 그대로 404를 돌려주는지 확인한다.
def test_unknown_page_redirects_home_but_api_stays_404(github):
    with TestClient(app) as client:
        page = client.get("/does-not-exist", follow_redirects=False)
        assert page.status_code == 303
        assert page.headers["location"] == "/"
        assert client.get("/api/does-not-exist").status_code == 404


# 로그인 콜백이 실패하면 return_to의 쿼리를 남긴 채 오류 코드를 붙여 리다이렉트하는지 확인한다.
def test_login_callback_failure_redirects_to_ui(github, monkeypatch):
    async def rejected_oauth(**data):
        raise ServiceError("login_failed", "GitHub 로그인이 만료되었거나 승인되지 않았습니다.", 401)

    with TestClient(app) as client:
        app.state.settings = Settings(_env_file=None, github_client_id="client")
        monkeypatch.setattr(app.state.github, "oauth", rejected_oauth)
        login = client.get(
            "/api/auth/login", params={"return_to": "/?review=123"}, follow_redirects=False
        )
        state = parse_qs(urlparse(login.headers["location"]).query)["state"][0]

        response = client.get(f"/api/auth/callback?code=x&state={state}", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/?review=123&login_error=login_failed"


# 만료된 토큰을 동시에 갱신해도 데드락 없이 OAuth 갱신을 한 번만 수행하는지 확인한다.
async def test_concurrent_user_token_refresh_does_not_deadlock():
    key = Fernet.generate_key().decode()
    fernet = Fernet(key.encode())
    with transaction() as db:
        session = LoginSession(
            id="session-concurrent-refresh",
            user_id=10,
            login="owner",
            token=fernet.encrypt(b"expired-token").decode(),
            refresh_token=fernet.encrypt(b"refresh-1").decode(),
            token_expires_at=now() - timedelta(minutes=1),
            csrf="csrf-token",
            expires_at=now() + timedelta(days=7),
        )
        db.add(session)

    oauth_calls = 0

    async def slow_oauth(**data):
        nonlocal oauth_calls
        oauth_calls += 1
        assert data == {"grant_type": "refresh_token", "refresh_token": "refresh-1"}
        await asyncio.sleep(0.05)
        return {
            "access_token": "fresh-token",
            "refresh_token": "refresh-2",
            "expires_in": 28800,
        }

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                settings=Settings(_env_file=None, token_encryption_key=key),
                github=SimpleNamespace(oauth=slow_oauth),
            )
        )
    )
    first, second = await asyncio.gather(
        user_token(request, session),
        user_token(request, session),
    )
    assert (first, second) == ("fresh-token", "fresh-token")
    assert oauth_calls == 1
    with transaction() as db:
        updated = db.get(LoginSession, session.id)
        assert fernet.decrypt(updated.token.encode()).decode() == "fresh-token"
        assert fernet.decrypt(updated.refresh_token.encode()).decode() == "refresh-2"


# 수동 리뷰 중 head가 바뀌면 결과 게시를 막고 진행 댓글에 중단과 새 리뷰 요청 방법을 안내하는지 확인한다.
async def test_new_head_during_manual_review_finishes_progress_comment(github, monkeypatch):
    review_id = await enqueue(github, 20, 1, "new-head", "manual", "owner")

    async def changed(*args):
        github.head = "head2"
        return ReviewResult()

    monkeypatch.setattr(runner, "judge", changed)
    await execute(github, review_id)
    assert github.remote_reviews == []
    assert "실패" in github.comments[0]["body"]
    assert "새 리뷰" in github.comments[0]["body"]
    with transaction() as db:
        assert db.get(Review, review_id).status == "superseded"


def daily_count():
    with transaction() as db:
        usage = db.get(DailyUsage, (1, today_kst()))
        return usage.count if usage else 0


async def finished_review(github, key):
    review_id = await enqueue(github, 20, 1, key, "manual", "owner")
    with transaction() as db:
        db.get(Review, review_id).status = "completed"
    return review_id


# 설치 계정별 하루 한도까지만 새 리뷰를 만들고, 넘으면 수동 요청은 거부하고 자동 리뷰는 건너뛰는지 확인한다.
async def test_daily_limit_blocks_new_reviews_after_limit(github):
    for key in ["d1", "d2", "d3"]:
        assert await finished_review(github, key)
    assert daily_count() == 3
    with pytest.raises(ServiceError, match="한도") as error:
        await enqueue(github, 20, 1, "d4", "manual", "owner")
    assert error.value.code == "daily_limit"
    with transaction() as db:
        assert db.scalar(select(func.count(Review.id))) == 3
    assert daily_count() == 3


# 한도를 다 쓴 설치 계정은 자동 리뷰를 에러 없이 건너뛰는지 확인한다.
async def test_daily_limit_skips_automatic_review(github):
    with transaction() as db:
        db.add(DailyUsage(installation_id=1, day=today_kst(), count=3))
    assert await enqueue(github, 20, 1, "auto", "automatic") is None
    with transaction() as db:
        assert db.scalar(select(func.count(Review.id))) == 0


# 같은 PR의 중복 요청처럼 새 리뷰를 만들지 않는 요청은 한도를 차감하지 않는지 확인한다.
async def test_daily_limit_ignores_requests_that_reuse_active_review(github):
    first = await enqueue(github, 20, 1, "a", "manual", "owner")
    assert await enqueue(github, 20, 1, "b", "manual", "owner") == first
    assert await enqueue(github, 20, 1, "a", "manual", "owner") == first
    assert daily_count() == 1


# 재시도도 하루 한도를 차감하고, 한도를 넘으면 리뷰 상태를 바꾸지 않고 거부하는지 확인한다.
async def test_daily_limit_counts_retries(github):
    github.settings.max_daily_reviews = 2
    review_id = await enqueue(github, 20, 1, "r", "manual", "owner")
    with transaction() as db:
        db.get(Review, review_id).status = "failed"
    await retry_review(github, review_id, "owner")
    assert daily_count() == 2
    with transaction() as db:
        db.get(Review, review_id).status = "failed"
    with pytest.raises(ServiceError) as error:
        await retry_review(github, review_id, "owner")
    assert error.value.code == "daily_limit"
    with transaction() as db:
        review = db.get(Review, review_id)
        assert review.status == "failed"
        assert review.attempt == 2
    assert daily_count() == 2


# 한국 날짜가 바뀌면 한도가 다시 채워지는지 확인한다.
async def test_daily_limit_resets_next_day(github, monkeypatch):
    github.settings.max_daily_reviews = 1
    today = today_kst()
    await finished_review(github, "day1")
    with pytest.raises(ServiceError, match="한도"):
        await enqueue(github, 20, 1, "day1-again", "manual", "owner")
    monkeypatch.setattr(queue, "today_kst", lambda: today + timedelta(days=1))
    assert await enqueue(github, 20, 1, "day2", "manual", "owner")
    with transaction() as db:
        assert db.get(DailyUsage, (1, today)).count == 1
        assert db.get(DailyUsage, (1, today + timedelta(days=1))).count == 1


# 이미 처리된 request_key 재요청은 외부 PR 조회 없이 기존 리뷰 ID를 그대로 반환하는지 확인한다.
async def test_duplicate_request_key_returns_existing_without_github_pr_fetch(github, monkeypatch):
    first = await enqueue(github, 20, 1, "dup-key", "automatic")
    assert first is not None

    async def fail_github(*args, **kwargs):
        raise AssertionError("이미 처리된 request_key에서는 GitHub API가 호출되지 않아야 합니다.")

    monkeypatch.setattr(github, "installation_token", fail_github)
    monkeypatch.setattr(github, "request", fail_github)
    assert await enqueue(github, 20, 1, "dup-key", "automatic") == first

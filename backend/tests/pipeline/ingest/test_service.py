"""웹훅 수신 분류(필터링) 검증"""

import pytest

from coday.pipeline.ingest.service import classify_delivery

SLUG = "test-app"


def _pr_payload(action: str = "opened", **pr_overrides) -> dict:
    pr = {
        "state": "open",
        "draft": False,
        "user": {"type": "User", "login": "alice"},
        "head": {"repo": {"id": 20}},
        **pr_overrides,
    }
    return {
        "action": action,
        "installation": {"id": 1},
        "repository": {"id": 20, "full_name": "owner/repo"},
        "number": 7,
        "pull_request": pr,
    }


def _comment_payload(
    action: str = "created",
    body: str = "@test-app review",
    issue_overrides: dict | None = None,
    comment_overrides: dict | None = None,
) -> dict:
    issue = {
        "number": 7,
        "state": "open",
        "pull_request": {"url": "https://api.github.com/repos/owner/repo/pulls/7"},
        **(issue_overrides or {}),
    }
    comment = {
        "user": {"type": "User", "login": "alice"},
        "body": body,
        **(comment_overrides or {}),
    }
    return {
        "action": action,
        "installation": {"id": 1},
        "repository": {"id": 20, "full_name": "owner/repo"},
        "issue": issue,
        "comment": comment,
    }


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("created", "queued"),
        ("unsuspend", "queued"),
        ("deleted", "completed"),
        ("suspend", "completed"),
        ("new_permissions_accepted", None),
    ],
)
def test_classify_installation_events(action, expected):
    payload = {"action": action, "installation": {"id": 1}}
    assert classify_delivery("installation", payload, SLUG) == expected


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("added", "queued"),
        ("removed", "queued"),
        ("unknown", None),
    ],
)
def test_classify_installation_repositories_events(action, expected):
    payload = {"action": action, "installation": {"id": 1}}
    assert classify_delivery("installation_repositories", payload, SLUG) == expected


@pytest.mark.parametrize("action", ["opened", "ready_for_review"])
def test_classify_eligible_pull_request_events(action):
    assert classify_delivery("pull_request", _pr_payload(action=action), SLUG) == "queued"


@pytest.mark.parametrize(
    "payload",
    [
        _pr_payload(action="edited"),
        _pr_payload(action="labeled"),
        _pr_payload(action="closed"),
        _pr_payload(action="synchronize"),
        _pr_payload(action="reopened"),
        _pr_payload(draft=True),
        _pr_payload(state="closed"),
        _pr_payload(user={"type": "Bot", "login": "dependabot[bot]"}),
        _pr_payload(user={"type": "User", "login": "custom[bot]"}),
        _pr_payload(head={"repo": {"id": 999}}),
        _pr_payload(head={"repo": None}),
    ],
)
def test_classify_drops_non_actionable_pull_request_events(payload):
    assert classify_delivery("pull_request", payload, SLUG) is None


@pytest.mark.parametrize(
    "body",
    [
        "@test-app review",
        "  @TEST-APP   REVIEW \n",
    ],
)
def test_classify_eligible_issue_comment_events(body):
    assert classify_delivery("issue_comment", _comment_payload(body=body), SLUG) == "queued"


@pytest.mark.parametrize(
    "payload",
    [
        _comment_payload(action="edited"),
        _comment_payload(action="deleted"),
        _comment_payload(body="LGTM"),
        _comment_payload(body="@test-app review please"),
        _comment_payload(body="@other-app review"),
        _comment_payload(issue_overrides={"pull_request": None}),
        _comment_payload(issue_overrides={"state": "closed"}),
        _comment_payload(comment_overrides={"user": {"type": "Bot", "login": "test-app[bot]"}}),
        _comment_payload(comment_overrides={"user": {"type": "User", "login": "helper[bot]"}}),
    ],
)
def test_classify_drops_non_actionable_issue_comment_events(payload):
    assert classify_delivery("issue_comment", payload, SLUG) is None


def test_classify_drops_unsupported_and_malformed_events():
    assert classify_delivery("ping", {"zen": "ok"}, SLUG) is None
    assert classify_delivery("github_app_authorization", {"action": "revoked"}, SLUG) is None
    assert classify_delivery("check_suite", {"action": "requested"}, SLUG) is None
    assert classify_delivery("installation", {"action": "created"}, SLUG) is None
    assert classify_delivery("issue_comment", _comment_payload(), "") is None

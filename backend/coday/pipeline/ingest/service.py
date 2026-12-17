"""웹훅 이벤트를 검증하고 리뷰 작업을 큐에 등록"""

import hashlib
import hmac
import re
from typing import Literal

from coday.core.access import disable_access, upsert_installation, upsert_repository
from coday.core.db import transaction
from coday.core.errors import ServiceError
from coday.core.github import GitHub
from coday.core.models import Repository
from coday.core.queue import enqueue

WEBHOOK_EVENTS = frozenset(
    {
        "pull_request",
        "issue_comment",
        "installation",
        "installation_repositories",
    }
)


def verify_signature(body: bytes, signature: str, secret: str) -> bool:
    if not secret:
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def is_bot_user(user: object) -> bool:
    if not isinstance(user, dict):
        return False
    return user.get("type") == "Bot" or str(user.get("login", "")).endswith("[bot]")


def is_review_command(body: object, app_slug: str) -> bool:
    if not app_slug or not isinstance(body, str):
        return False
    command = rf"@{re.escape(app_slug)}\s+review"
    return re.fullmatch(command, body.strip(), re.IGNORECASE) is not None


def classify_delivery(
    event: str, payload: dict, app_slug: str
) -> Literal["queued", "completed"] | None:
    """웹훅 payload를 검사해 deliveries 저장 상태('queued'/'completed') 또는 무시(None)를 반환한다."""
    match (event, payload):
        case (
            "installation",
            {"action": "deleted" | "suspend", "installation": {"id": int(install_id)}},
        ) if install_id:
            return "completed"
        case (
            "installation",
            {"action": "created" | "unsuspend", "installation": {"id": int(install_id)}},
        ) if install_id:
            return "queued"
        case (
            "installation_repositories",
            {"action": "added" | "removed", "installation": {"id": int(install_id)}},
        ) if install_id:
            return "queued"
        case (
            "pull_request",
            {
                "action": "opened" | "ready_for_review",
                "installation": {"id": int(install_id)},
                "repository": {"id": int(repo_id)},
                "pull_request": {
                    "state": "open",
                    "draft": False,
                    "user": dict(user),
                    "head": {"repo": {"id": int(head_repo_id)}},
                },
            },
        ) if install_id and repo_id and head_repo_id == repo_id and not is_bot_user(user):
            return "queued"
        case (
            "issue_comment",
            {
                "action": "created",
                "installation": {"id": int(install_id)},
                "repository": {"id": int(repo_id)},
                "issue": {"state": "open", "pull_request": dict()},
                "comment": {"user": dict(user), "body": str(body)},
            },
        ) if install_id and repo_id and not is_bot_user(user) and is_review_command(body, app_slug):
            return "queued"
        case _:
            return None


def apply_revocation(db, event: str, payload: dict):
    installation_id = payload.get("installation", {}).get("id")
    if not installation_id:
        return
    if event == "installation" and payload.get("action") in {"deleted", "suspend"}:
        disable_access(db, installation_id)
    if event == "installation_repositories" and payload.get("repositories_removed"):
        disable_access(db, installation_id, [r["id"] for r in payload["repositories_removed"]])


async def ingest(github: GitHub, delivery_id: str, event: str, payload: dict):
    installation_id = payload.get("installation", {}).get("id")
    if not installation_id:
        return
    if event == "installation" and payload.get("action") in {"deleted", "suspend"}:
        return
    data = await github.check_installation(installation_id)
    with transaction() as db:
        upsert_installation(db, data)
    if event in {"installation", "installation_repositories"}:
        token = await github.installation_token(installation_id)
        repositories = await github.pages(token, "/installation/repositories", key="repositories")
        with transaction() as db:
            active_ids = {repo["id"] for repo in repositories}
            from sqlalchemy import select

            previous = list(
                db.scalars(select(Repository).where(Repository.installation_id == installation_id))
            )
            disable_access(
                db,
                installation_id,
                [repo.id for repo in previous if repo.id not in active_ids],
            )
            for repo in repositories:
                upsert_repository(db, installation_id, repo)
        return
    if event not in {"pull_request", "issue_comment"} or "repository" not in payload:
        return
    repository = payload["repository"]
    await github.check_installation(installation_id, repository["full_name"])
    with transaction() as db:
        upsert_repository(db, installation_id, repository)
    if event == "pull_request" and payload.get("action") in {"opened", "ready_for_review"}:
        await enqueue(
            github,
            repository["id"],
            payload["number"],
            delivery_id,
            "automatic",
        )
    elif (
        event == "issue_comment"
        and payload.get("action") == "created"
        and payload.get("issue", {}).get("pull_request")
    ):
        comment = payload["comment"]
        if not is_bot_user(comment["user"]) and is_review_command(
            comment["body"], github.settings.github_app_slug
        ):
            try:
                await enqueue(
                    github,
                    repository["id"],
                    payload["issue"]["number"],
                    delivery_id,
                    "manual",
                    requester=comment["user"]["login"],
                )
            except ServiceError as error:
                if error.code not in {"forbidden", "paused", "pr_closed", "daily_limit"}:
                    raise

# 환경 설정 로딩
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://coday:coday@localhost:5432/coday"
    public_url: str = "http://localhost:5173"
    github_app_id: str = ""
    github_app_slug: str = ""
    github_client_id: str = ""
    github_client_secret: SecretStr = SecretStr("")
    github_private_key_path: Path = Path("github-app.pem")
    github_webhook_secret: SecretStr = SecretStr("")
    token_encryption_key: SecretStr = SecretStr("")
    review_provider: Literal["openai", "meta", "upstage"] = "openai"
    review_model: str = "gpt-5.6-terra"
    review_api_key: SecretStr = SecretStr("")
    reasoning_effort: Literal["medium", "high"] = "medium"
    langfuse_tracing_enabled: bool = False
    langfuse_base_url: str = ""
    langfuse_public_key: str = ""
    langfuse_secret_key: SecretStr = SecretStr("")

    # 동시 처리 리뷰 수
    worker_concurrency: int = Field(default=2, ge=1, le=16)
    # 리뷰 처리 제한 시간(초)
    job_timeout_seconds: int = Field(default=1800, ge=60)
    # 리뷰당 AI 호출 한도(내부 재시도 포함)
    max_ai_calls: int = Field(default=100, ge=1)
    # 설치 계정별 하루 리뷰 실행 한도(새 리뷰와 재시도 포함, 한국 시간 0시 초기화)
    max_daily_reviews: int = Field(default=3, ge=1)
    # 개별 파일 크기 제한(바이트)
    max_file_bytes: int = Field(default=2_000_000, ge=1000)
    # 수집 단계 전체 입력 크기 제한(바이트)
    max_input_bytes: int = Field(default=20_000_000, ge=1000)
    # 리뷰 요청의 입력 토큰 한도
    max_input_tokens: int = Field(default=200_000, ge=1)
    # PR 본문 토큰 한도. 잘림 표시를 포함할 여유를 둔다.
    max_pr_body_tokens: int = Field(default=4_000, ge=8)
    # 리뷰 요청의 출력 토큰 한도(추론 토큰 포함)
    max_output_tokens: int = Field(default=50_000, ge=1)
    # 관련 파일 후보의 최대 크기(바이트)
    max_related_file_bytes: int = Field(default=18000, ge=500)
    # 함께 조회할 관련 파일 수
    related_file_count: int = Field(default=5, ge=0, le=20)
    # 외부 요청의 내부 재시도 횟수
    internal_retries: int = Field(default=2, ge=0, le=5)
    # 중단된 워커 작업의 복구 횟수 한도
    worker_recoveries: int = Field(default=3, ge=1, le=10)
    # API 서버에서 제공할 프런트엔드 빌드 결과 경로
    web_dist: Path = Path("apps/web/dist")

    @property
    def review_base_url(self) -> str | None:
        return {
            "openai": None,  # OpenAI SDK 기본 주소
            "meta": "https://api.meta.ai/v1",
            "upstage": "https://api.upstage.ai/v1",
        }[self.review_provider]

    @property
    def secure_cookies(self) -> bool:
        return self.public_url.startswith("https://")

    @property
    def bot_login(self) -> str:
        return f"{self.github_app_slug}[bot]"

    def validate_auth(self) -> None:
        required = [
            self.github_app_id,
            self.github_app_slug,
            self.github_client_id,
            self.github_client_secret.get_secret_value(),
            self.github_webhook_secret.get_secret_value(),
            self.token_encryption_key.get_secret_value(),
        ]
        if not all(required) or not self.github_private_key_path.is_file():
            raise RuntimeError("GitHub App 인증 환경 변수를 먼저 설정하세요.")


@lru_cache
def get_settings() -> Settings:
    return Settings()

from herd_common.auth_settings import AuthSecretKey, JwtAlgorithm
from herd_common.base_settings import HerdBaseSettings
from herd_common.internal_client import UpstreamTimeoutSeconds


class Settings(HerdBaseSettings):
    database_url: str  # db login, password, and url go here via DATABASE_URL env var
    db_schema: str = "acl"
    secret_key: AuthSecretKey
    algorithm: JwtAlgorithm = "HS256"
    cors_origins: str = ""
    auth_service_url: str = "http://auth:8000"
    # Seconds each call to the auth service may take, per phase (issue #1346).
    auth_timeout_seconds: UpstreamTimeoutSeconds = 10.0
    # Shared with other services for service-to-service calls with no acting
    # user. Empty disables the internal-token endpoints (issue #704).
    internal_api_token: str = ""

    log_level: str = "INFO"


settings = Settings()

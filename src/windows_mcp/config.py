"""Environment-backed settings for the local Windows PC MCP server."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

VALID_SHELLS = ("powershell", "pwsh", "cmd")


def _int_env(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


def _float_env(name: str, default: float, *, minimum: float = 0.1, maximum: float = 1.0) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a float") from exc
    if not (minimum <= value <= maximum):
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _default_data_dir() -> Path:
    local_app_data = os.getenv("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "windows-mcp"
    return Path.home() / ".windows-mcp"


def _path_env(name: str, default: Path) -> Path:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    return Path(os.path.expandvars(raw)).expanduser()


def _parse_allowed_roots(raw: str) -> tuple[Path, ...]:
    if not raw.strip():
        return ()
    roots: list[Path] = []
    for item in raw.split(";"):
        cleaned = item.strip()
        if cleaned:
            roots.append(Path(os.path.expandvars(cleaned)).expanduser().resolve())
    return tuple(roots)


@dataclass(frozen=True, slots=True)
class Settings:
    mcp_transport: str
    mcp_host: str
    mcp_port: int
    public_url: str
    allowed_hosts: tuple[str, ...]
    oauth_owner_password: str
    oauth_allowed_redirect_hosts: tuple[str, ...]
    oauth_db_path: Path
    oauth_access_token_ttl: int
    oauth_refresh_token_ttl: int

    default_shell: str
    default_working_directory: Path
    allowed_roots: tuple[Path, ...]

    command_timeout_seconds: int
    command_max_timeout_seconds: int
    max_command_length: int
    max_output_bytes: int
    max_file_bytes: int
    command_audit_log: Path
    log_level: str
    preview_enabled_by_default: bool = False
    preview_default_fps: int = 6
    preview_max_fps: int = 15
    preview_default_scale: float = 0.6
    preview_default_quality: int = 65
    preview_idle_timeout_seconds: int = 300

    @classmethod
    def from_env(cls) -> Settings:
        data_dir = _default_data_dir()
        default_cwd_raw = os.getenv("DEFAULT_WORKING_DIRECTORY", "").strip()
        default_cwd = (
            Path(os.path.expandvars(default_cwd_raw)).expanduser()
            if default_cwd_raw
            else Path.home()
        )
        return cls(
            mcp_transport=os.getenv("MCP_TRANSPORT", "streamable-http").strip().lower(),
            mcp_host=os.getenv("MCP_HOST", "127.0.0.1").strip(),
            mcp_port=_int_env("MCP_PORT", 5002),
            public_url=os.getenv("MCP_PUBLIC_URL", "https://win-mcp.pawatax.co.ke")
            .strip()
            .rstrip("/"),
            allowed_hosts=tuple(
                item.strip()
                for item in os.getenv("MCP_ALLOWED_HOSTS", "win-mcp.pawatax.co.ke").split(",")
                if item.strip()
            ),
            oauth_owner_password=os.getenv("OAUTH_OWNER_PASSWORD", ""),
            oauth_allowed_redirect_hosts=tuple(
                item.strip().lower()
                for item in os.getenv(
                    "OAUTH_ALLOWED_REDIRECT_HOSTS",
                    "vertexaisearch.cloud.google.com,"
                    "gemini.google.com,aistudio.google.com,"
                    "oauth-redirect.googleusercontent.com,"
                    "oauth-redirect-sandbox.googleusercontent.com,"
                    "oauth-redirect-test.googleusercontent.com,"
                    "chatgpt.com,chat.openai.com,platform.openai.com,"
                    "claude.ai,claude.com,anthropic.com,console.anthropic.com,"
                    "localhost,127.0.0.1",
                ).split(",")
                if item.strip()
            ),
            oauth_db_path=_path_env("OAUTH_DB_PATH", data_dir / "oauth.sqlite3"),
            oauth_access_token_ttl=_int_env("OAUTH_ACCESS_TOKEN_TTL", 3600, minimum=60),
            oauth_refresh_token_ttl=_int_env(
                "OAUTH_REFRESH_TOKEN_TTL", 30 * 24 * 3600, minimum=3600
            ),
            default_shell=os.getenv("DEFAULT_SHELL", "powershell").strip().lower(),
            default_working_directory=default_cwd,
            allowed_roots=_parse_allowed_roots(os.getenv("ALLOWED_ROOTS", "")),
            command_timeout_seconds=_int_env("COMMAND_TIMEOUT_SECONDS", 120),
            command_max_timeout_seconds=_int_env("COMMAND_MAX_TIMEOUT_SECONDS", 1800),
            max_command_length=_int_env("MAX_COMMAND_LENGTH", 32768),
            max_output_bytes=_int_env("MAX_OUTPUT_BYTES", 65536),
            max_file_bytes=_int_env("MAX_FILE_BYTES", 2 * 1024 * 1024),
            command_audit_log=_path_env("COMMAND_AUDIT_LOG", data_dir / "command_audit.jsonl"),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
            preview_enabled_by_default=_bool_env("ENABLE_LIVE_PREVIEW", False),
            preview_default_fps=_int_env("PREVIEW_DEFAULT_FPS", 6, minimum=1),
            preview_max_fps=_int_env("PREVIEW_MAX_FPS", 15, minimum=1),
            preview_default_scale=_float_env(
                "PREVIEW_DEFAULT_SCALE", 0.6, minimum=0.25, maximum=1.0
            ),
            preview_default_quality=_int_env("PREVIEW_DEFAULT_QUALITY", 65, minimum=30),
            preview_idle_timeout_seconds=_int_env("PREVIEW_IDLE_TIMEOUT_SECONDS", 300, minimum=30),
        )

    def validate_common(self) -> None:
        if self.default_shell not in VALID_SHELLS:
            raise ValueError(f"DEFAULT_SHELL must be one of: {', '.join(VALID_SHELLS)}.")
        if self.command_max_timeout_seconds < self.command_timeout_seconds:
            raise ValueError("COMMAND_MAX_TIMEOUT_SECONDS must be >= COMMAND_TIMEOUT_SECONDS.")

    def validate_http(self) -> None:
        self.validate_common()
        if self.mcp_transport != "streamable-http":
            raise ValueError("MCP_TRANSPORT must be 'streamable-http' for remote mode.")
        if not 1 <= self.mcp_port <= 65535:
            raise ValueError("MCP_PORT must be between 1 and 65535.")
        if not self.public_url.startswith("https://"):
            raise ValueError(
                "MCP_PUBLIC_URL must be the public https:// origin of this MCP server."
            )
        if len(self.oauth_owner_password) < 16:
            raise ValueError("OAUTH_OWNER_PASSWORD must contain at least 16 characters.")
        if not self.allowed_hosts:
            raise ValueError("MCP_ALLOWED_HOSTS must contain the public hostname.")
        if not self.oauth_allowed_redirect_hosts:
            raise ValueError("OAUTH_ALLOWED_REDIRECT_HOSTS cannot be empty.")

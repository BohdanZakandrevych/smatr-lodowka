import os
import shlex
from pathlib import Path


ENVIRONMENT_KEYS = (
    "GEMINI_API_KEY",
    "SCRAPER_BATCH_SIZE",
    "TZ",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "POSTGRES_DB",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "DOWNLOAD_DIR",
)


def main() -> None:
    environment = Path("/run/cron.env")
    lines = [
        f"export {key}={shlex.quote(os.environ[key])}"
        for key in ENVIRONMENT_KEYS
        if key in os.environ
    ]
    environment.write_text("\n".join(lines) + "\n", encoding="utf-8")
    environment.chmod(0o600)


if __name__ == "__main__":
    main()

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
OUTPUT_DIR = DATA_DIR / "tailored"
SHOT_DIR = DATA_DIR / "screenshots"
DB_PATH = DATA_DIR / "jobapply.db"

for d in (DATA_DIR, UPLOAD_DIR, OUTPUT_DIR, SHOT_DIR):
    d.mkdir(parents=True, exist_ok=True)


def _load_env():
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


_load_env()

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
JOOBLE_API_KEY = os.getenv("JOOBLE_API_KEY", "")
JOOBLE_API_URL = os.getenv("JOOBLE_API_URL", "https://jooble.org/api").rstrip("/")
SERPAPI_KEY = os.getenv("SERPAPI_KEY", "")
SERPAPI_MIN_HOURS = float(os.getenv("SERPAPI_MIN_HOURS", "20"))   # protects the 250/month free quota
ADZUNA_APP_ID = os.getenv("ADZUNA_APP_ID", "")
ADZUNA_APP_KEY = os.getenv("ADZUNA_APP_KEY", "")
ADZUNA_COUNTRY = os.getenv("ADZUNA_COUNTRY", "gb")
DAILY_REFRESH_HOUR = int(os.getenv("DAILY_REFRESH_HOUR", "7"))
HEADLESS = os.getenv("HEADLESS", "1") == "1"
DRY_RUN = os.getenv("DRY_RUN", "1") == "1"

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_env():
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


_load_env()  # real environment variables always win over .env


def _int(name, default):
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return int(default)


# ------------------------------------------------------------------ storage
DATA_DIR = Path(os.getenv("DATA_DIR") or (BASE_DIR / "data"))
UPLOAD_DIR = DATA_DIR / "uploads"
OUTPUT_DIR = DATA_DIR / "tailored"
SHOT_DIR = DATA_DIR / "screenshots"
DB_PATH = DATA_DIR / "jobapply.db"
for d in (DATA_DIR, UPLOAD_DIR, OUTPUT_DIR, SHOT_DIR):
    d.mkdir(parents=True, exist_ok=True)

# --------------------------------------------------------------------- AI
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
AI_MATCH_MAX = _int("AI_MATCH_MAX", 24)          # jobs re-ranked by Claude per search (cost control)

# ---------------------------------------------------------- search engines
JOOBLE_API_KEY = os.getenv("JOOBLE_API_KEY", "")
JOOBLE_API_URL = os.getenv("JOOBLE_API_URL", "https://jooble.org/api").rstrip("/")
JOOBLE_DAILY_LIMIT = _int("JOOBLE_DAILY_LIMIT", 100)
SERPAPI_KEY = os.getenv("SERPAPI_KEY", "")
SERPAPI_MIN_HOURS = float(os.getenv("SERPAPI_MIN_HOURS", "20"))   # automatic searches only
SERPAPI_MONTHLY_LIMIT = _int("SERPAPI_MONTHLY_LIMIT", 250)         # never exceed the free plan
ADZUNA_APP_ID = os.getenv("ADZUNA_APP_ID", "")
ADZUNA_APP_KEY = os.getenv("ADZUNA_APP_KEY", "")
ADZUNA_COUNTRY = os.getenv("ADZUNA_COUNTRY", "gb")
DAILY_REFRESH_HOUR = _int("DAILY_REFRESH_HOUR", 7)

# ---------------------------------------------------------------- applying
HEADLESS = os.getenv("HEADLESS", "1") == "1"
DRY_RUN = os.getenv("DRY_RUN", "1") == "1"
MAX_APPLICATIONS_PER_DAY = _int("MAX_APPLICATIONS_PER_DAY", 25)   # safety net against runaway clicking
IN_DOCKER = os.getenv("IN_DOCKER", "0") == "1"
BROWSER_ARGS = ["--no-sandbox", "--disable-dev-shm-usage"] if IN_DOCKER else []

# ---------------------------------------------------------- hosted / security
HOSTED = os.getenv("HOSTED", "0") == "1"          # set by the Docker image
APP_PASSWORD = os.getenv("APP_PASSWORD", "")      # empty = no login (local use only)
SESSION_DAYS = _int("SESSION_DAYS", 14)
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "auto")  # auto | 1 | 0


def session_secret() -> bytes:
    """Stable secret for signing login cookies. From SESSION_SECRET or generated once into the data volume."""
    env = os.getenv("SESSION_SECRET", "")
    if env:
        return env.encode()
    f = DATA_DIR / ".session_secret"
    if not f.exists():
        f.write_bytes(os.urandom(32).hex().encode())
        try:
            f.chmod(0o600)
        except OSError:
            pass
    return f.read_bytes().strip()

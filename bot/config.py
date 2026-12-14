import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _ids(v: str) -> set[int]:
    return {int(x) for x in v.split(",") if x.strip().isdigit()}


BOT_TOKEN = os.environ["BOT_TOKEN"]
API_SERVER = os.getenv("LOCAL_API_URL", "").strip()  # set => local Bot API (2GB)
ADMIN_IDS = _ids(os.getenv("ADMIN_IDS", ""))
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "1900" if API_SERVER else "49"))
MAX_CONCURRENT = int(os.getenv("MAX_CONCURRENT", "3"))
RATE_LIMIT = int(os.getenv("RATE_LIMIT_PER_MIN", "5"))
PROXY = os.getenv("PROXY") or None
POT_URL = os.getenv("POT_URL", "").strip()
COOKIES_DIR = Path(os.getenv("COOKIES_DIR", "cookies"))
TMP_DIR = Path(os.getenv("TMP_DIR", "tmp"))
DB_PATH = os.getenv("DB_PATH", "data/bot.db")
AUDD_TOKEN = os.getenv("AUDD_TOKEN", "").strip()
UPDATE_HOURS = int(os.getenv("AUTO_UPDATE_HOURS", "24"))

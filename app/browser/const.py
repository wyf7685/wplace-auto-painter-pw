from app.const import DATA_DIR

# How long (seconds) playwright may sit completely idle before being shut down.
PLAYWRIGHT_IDLE_TIMEOUT: int = 60 * 10  # 10 minutes

# Local directory used as PLAYWRIGHT_BROWSERS_PATH.
PLAYWRIGHT_BROWSERS_PATH = DATA_DIR / "playwright-browsers"

PLAYWRIGHT_DOWNLOAD_MIRROR = "https://registry.npmmirror.com/-/binary/playwright"

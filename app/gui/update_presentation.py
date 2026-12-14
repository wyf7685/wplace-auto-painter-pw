lazy from .update_controller import UpdateState

UPDATE_BUTTON_ACTION_MAP: dict[UpdateState, str] = {
    "idle": "check",
    "unsupported": "open_releases",
    "checking": "checking",
    "current": "check_again",
    "available": "download",
    "downloading": "downloading",
    "ready": "restart",
    "applying": "applying",
    "error": "retry",
}


def is_intermediate(version: str, latest_version: str) -> bool:
    return bool(version and latest_version and version != latest_version)


def download_percent(downloaded: int, total: int) -> int:
    return max(0, min(100, round(downloaded * 100 / total))) if total > 0 else 0

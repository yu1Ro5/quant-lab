"""Local setup and automatic run selection for AAPL opening-range checks."""

import re
import subprocess
import sys
from datetime import datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryFile
from zoneinfo import ZoneInfo

from quant_lab.integrations.webull.recording_client import (
    KEYCHAIN_SERVICES,
    interactive_terminal,
    safe_error,
)
from quant_lab.live.operations import history_orb
from quant_lab.live.operations.market_recording import ET
from quant_lab.market_data.sessions import regular_session_schedule

JST = ZoneInfo("Asia/Tokyo")


def _revision() -> str:
    root = history_orb.ROOT
    if not (root / ".git").exists():
        raise FileNotFoundError
    return subprocess.check_output(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=root,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=5,
    ).strip()


def _credentials_ready() -> bool:
    if sys.platform == "linux":
        if not interactive_terminal():
            print("FAIL interactive_terminal_required")
            return False
        print(
            "PASS interactive_terminal 実行時にApp KeyとApp Secretを非表示で入力します"
        )
        return True
    # Query item metadata only. Do not request, capture or print passwords.
    if sys.platform != "darwin" or not Path("/usr/bin/security").is_file():
        print("FAIL macOS_keychain_unavailable")
        return False
    ready = True
    for service in KEYCHAIN_SERVICES:
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", service],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
        )
        if result.returncode:
            print(f"FAIL keychain_item_unavailable service={service}")
            ready = False
    if ready:
        print("PASS keychain_items")
    return ready


def _doctor(now: datetime, directory: Path) -> int:
    schedule = regular_session_schedule(
        now.date().isoformat(), (now.date() + timedelta(days=14)).isoformat()
    )
    upcoming = schedule[schedule["open"] > now].iloc[0]
    opened = upcoming["open"].tz_convert(JST)
    print(
        f"observe_JST={opened - history_orb.LEAD} open_JST={opened} "
        f"verify_from_JST={upcoming['close'].tz_convert(JST) + history_orb.SETTLE}"
    )
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryFile(dir=directory):
        print(f"PASS output_directory={directory}")
    ready = _credentials_ready()
    day = opened.tz_convert(ET).date()
    path = directory / f"{day}.json"
    if path.exists() or path.is_symlink():
        print(f"FAIL observation_file_already_exists file={path}")
        return 1
    return int(not ready)


def main(command: str) -> int:
    try:
        sdk = version("webull-openapi-python-sdk")
        if sys.version_info[:2] != (3, 14) or sdk != "3.1.2":
            print("FAIL expected Python 3.14 and Webull SDK 3.1.2")
            return 1
        try:
            sha = _revision()
        except OSError, subprocess.SubprocessError:
            print("FAIL git_checkout_required")
            return 1
        directory = (Path.home() / ".quant-lab" / "webull-orb").resolve()
        if directory.is_relative_to(history_orb.ROOT):
            print("FAIL output_must_be_outside_repository")
            return 1
        now = datetime.now(ET)
        if command == "doctor":
            print(f"PASS Python 3.14 Webull SDK {sdk} sha={sha}")
            return _doctor(now, directory)
        if command == "observe":
            day = now.date().isoformat()
            path = directory / f"{day}.json"
            mode = "observe"
        else:
            latest = max(
                (
                    file
                    for file in directory.glob("*.json")
                    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", file.stem)
                ),
                default=None,
            )
            if latest is None:
                print("UNCONFIRMED no_saved_observation")
                return 2
            path = latest
            day = path.stem
            mode = "compare"
        print(f"session_ET={day} file={path} sha={sha}", flush=True)
        return history_orb.run(mode, day, path, sha=sha)
    except KeyboardInterrupt:
        print("UNCONFIRMED cancelled")
        return 130
    except Exception as exc:
        print(f"FAIL {safe_error(exc)}")
        return 1

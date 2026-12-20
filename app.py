"""Domino's Build Sheet Generator - local web app.

Supervisors enter their PWR login and store numbers in a browser page on
their own PC. The app pulls last week's (or a boost week's) Ideal Usage and
sales from PWR and turns them into printable PDF build sheets.

The web page is only reachable from this PC (127.0.0.1).
"""
import os
import sys

# Updaters before 2.4.3 started the new exe inside the old exe's temp folder,
# which is deleted when the old one exits, so files like unicodedata.pyd and
# Playwright's node.exe vanish. Check before importing anything that needs
# them, and restart once with a clean environment so this copy unpacks its own.
if getattr(sys, "frozen", False) and not os.environ.get("BSG_RELAUNCHED"):
    _mei = getattr(sys, "_MEIPASS", "")
    if not (os.path.isdir(os.path.join(_mei, "templates"))
            and os.path.isfile(os.path.join(_mei, "playwright", "driver", "node.exe"))):
        import subprocess
        _env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1", BSG_RELAUNCHED="1")
        subprocess.Popen([sys.executable], env=_env, creationflags=0x00000008)  # DETACHED_PROCESS
        os._exit(0)

import copy
import json
import math
import re
import socket
import subprocess
import threading
import time
import urllib.request
import webbrowser
from datetime import date, datetime, timedelta
from pathlib import Path

# When frozen, PyInstaller's Playwright support can point the browser search
# at the temporary extraction folder (PLAYWRIGHT_BROWSERS_PATH=0), which is
# wiped on exit. Always use the normal per-user folder instead, which is
# where "playwright install chromium" puts it:
#   %LOCALAPPDATA%\ms-playwright
if getattr(sys, "frozen", False):
    _pw_path = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "")
    if _pw_path in ("", "0"):
        _local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(Path(_local) / "ms-playwright")

from flask import Flask, jsonify, render_template, request, send_from_directory

APP_NAME = "BuildSheetGenerator"
APP_VERSION = "2.4.5"
HOST = "127.0.0.1"
DEFAULT_PORT = 5000

PWR_LOGIN_URL = "https://pwr.dominos.com/PWR/Login.aspx"
PWR_BASE = "https://pwr.dominos.com/PWR"
PWR_REPORT_URL = f"{PWR_BASE}/MobileJS/MobileKeys.aspx?RPT=4&RGID=2"

GITHUB_REPO = "SacradesTheSilent/build-sheet-generator"


def _parse_version(v):
    """Parse 'v2.1.1' or '2.1.1' into (2, 1, 1) tuple for comparison."""
    v = v.lstrip("v").strip()
    try:
        return tuple(int(x) for x in v.split(".")[:3])
    except (ValueError, AttributeError):
        return (0, 0, 0)


def check_for_update():
    """Check GitHub Releases for a newer version. Returns (download_url, new_version) or None."""
    if not getattr(sys, "frozen", False):
        return None  # Only check when running as exe
    try:
        url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
        req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": APP_NAME})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())
        latest_tag = data.get("tag_name", "")
        if _parse_version(latest_tag) <= _parse_version(APP_VERSION):
            return None
        # Find the .exe asset
        for asset in data.get("assets", []):
            if asset["name"].endswith(".exe"):
                return asset["browser_download_url"], latest_tag
    except Exception:
        pass  # Network error, rate limit, etc. — silently skip
    return None


def _has_console_window():
    try:
        import ctypes
        return bool(ctypes.windll.kernel32.GetConsoleWindow())
    except Exception:
        return True


_NO_CONSOLE = getattr(sys, "frozen", False) and not _has_console_window()


def no_console():
    """True when running as the windowless exe (no command window to print to or read from)."""
    return _NO_CONSOLE


def _message_box(text, flags):
    try:
        import ctypes
        # MB_SETFOREGROUND | MB_TOPMOST so it isn't hidden behind other windows
        return ctypes.windll.user32.MessageBoxW(None, text, "Build Sheet Generator", flags | 0x10000 | 0x40000)
    except Exception:
        return 0


def show_message(text, error=False):
    """Pop up a message (windowless exe) or print it (console)."""
    if no_console():
        _message_box(text, 0x10 if error else 0x40)   # MB_ICONERROR / MB_ICONINFORMATION
    else:
        print(f"  {text}")


def ask_yes_no(text):
    if no_console():
        return _message_box(text, 0x4 | 0x20) == 6     # MB_YESNO | MB_ICONQUESTION -> IDYES
    try:
        answer = input(f"  {text} (Y/n): ").strip().lower()
    except (EOFError, OSError):
        return False
    return not answer or answer in ("y", "yes")


def relaunch_self(exe=None):
    """Start a fresh copy of the exe and leave.

    PYINSTALLER_RESET_ENVIRONMENT makes the new copy unpack its own files. Without
    it, it reuses this copy's temp folder, which is deleted when this one exits,
    and Playwright's Node.js goes missing (the 2.4.2 "does not include Node.js" crash)."""
    env = os.environ.copy()
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    env["BSG_RELAUNCHED"] = "1"
    subprocess.Popen([exe or sys.executable], env=env, creationflags=0x00000008)  # DETACHED_PROCESS
    sys.exit(0)


def bundled_files_missing():
    """True when this exe's unpacked files are gone (it was started by an older
    updater and borrowed that copy's temp folder)."""
    if not getattr(sys, "frozen", False):
        return False
    base = Path(getattr(sys, "_MEIPASS", ""))
    return not (base / "playwright" / "driver" / "node.exe").is_file() or not (base / "templates").is_dir()


def prompt_and_update(download_url, new_version):
    """Ask user to update. If yes, download to temp, replace self, restart."""
    import tempfile
    import shutil

    print(f"\n  Update available: {APP_VERSION} → {new_version}")
    if not ask_yes_no(f"Update available: {APP_VERSION} → {new_version}. Install now?"):
        print("  Skipped. You can update later by re-launching.")
        return

    print(f"  Downloading {new_version}...")
    tmp_path = os.path.join(tempfile.gettempdir(), f"{APP_NAME}_update.exe")
    try:
        req = urllib.request.Request(download_url, headers={"User-Agent": APP_NAME})
        with urllib.request.urlopen(req, timeout=120) as resp:
            with open(tmp_path, "wb") as f:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
    except Exception as e:
        show_message(f"Update download failed: {e}", error=True)
        return

    # Replace current exe and restart
    current_exe = sys.executable
    backup = current_exe + ".old"
    try:
        if os.path.exists(backup):
            os.remove(backup)
        os.rename(current_exe, backup)
        shutil.move(tmp_path, current_exe)
        print(f"  Updated to {new_version}. Restarting...")
        relaunch_self(current_exe)
        sys.exit(0)
    except Exception as e:
        print(f"  Update failed: {e}")
        # Try to restore backup
        if os.path.exists(backup) and not os.path.exists(current_exe):
            os.rename(backup, current_exe)
            print("  Restored previous version.")


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
def resource_path(relative):
    """Path to a bundled file (works both from source and inside the exe)."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / relative


OUTPUT_DIR = Path.home() / "Documents" / "BuildSheets"
SETTINGS_PATH = OUTPUT_DIR / "settings.json"
FILENAME_RE = re.compile(r"^\d{1,6}_\d{8}(_(sun|tue|thu))?\.pdf$")
STORE_RE = re.compile(r"^\d{3,6}$")

app = Flask(
    __name__,
    template_folder=str(resource_path("templates")),
    static_folder=str(resource_path("static")),
)


# ---------------------------------------------------------------------------
# Settings (editable by the user in Documents\BuildSheets\settings.json)
# ---------------------------------------------------------------------------
# Order windows are day offsets from the order week's Sunday, both ends inclusive.
# Trucks arrive two days after the order. Rule: each order covers from its
# truck day through two days past the NEXT truck.
#   Sunday order   -> truck Tue, next truck Thu -> Tue (2) .. Sat (6)
#   Tuesday order  -> truck Thu, next truck Sun -> Thu (4) .. Tue (9)
#   Thursday order -> truck Sun, next truck Tue -> Sun (7) .. Thu (11)
DEFAULT_SETTINGS = {
    "_help": (
        "order_windows: [first_day, last_day] counted from Sunday = 0 "
        "(both days included; 7 = next Sunday). "
        "items: [name on sheet, PWR code, units per case, 'whole' or 'half']. "
        "Delete this file to restore defaults."
    ),
    "rounding": "whole-cases",
    "order_windows": {
        "sunday": [2, 6],
        "tuesday": [4, 9],
        "thursday": [7, 11],
    },
    "items": [
        ["LG", "14SCRDO", 8, "whole"],
        ["MD", "12SCRDO", 11, "whole"],
        ["SM", "10SCRDO", 1, "whole"],
        ["BP", "12PANCR", 9, "whole"],
        ["Cheese", "CHEESE", 15, "whole"],
        ["Sauce", "SAUCEBA", 6, "whole"],
        ["Pep", "PEPPERO", 25, "whole"],
        ["Prov", "PROVOLON", 15, "whole"],
        ["Philly", "PHLSTK", 6, "whole"],
        ["Grilled Chicken", "GRILCHIK", 8, "whole"],
        ["Sausage", "ITALSAU", 20, "whole"],
        ["Ham", "HAM", 10, "whole"],
        ["Onion", "ONIONS", 1, "whole"],
        ["Green Pep", "GRNPEPP", 1, "whole"],
        ["Mushroom", "MUSHROO", 5, "whole"],
        ["Spinach", "SPINACH", 1, "whole"],
        ["12in Box", "12PIZBO", 100, "whole"],
        ["14in Box", "14PIZBO", 50, "whole"],
        ["Black Box", "12PANBO", 100, "whole"],
        ["ALF", "ALFRED", 4, "whole"],
        ["Bacon", "BACON", 10, "whole"],
        ["Beef", "BEEF", 10, "whole"],
        ["String Cheese", "STRNGCHS", 15, "whole"],
    ],
}

WINDOW_KEYS = ["sunday", "tuesday", "thursday"]
WINDOW_LABELS = {"sunday": "Sunday Order", "tuesday": "Tuesday Order", "thursday": "Thursday Order"}
WINDOW_SHORT = {"sunday": "sun", "tuesday": "tue", "thursday": "thu"}
DELIVERY_DAYS = {"sunday": "Tuesday", "tuesday": "Thursday", "thursday": "Sunday"}
# Windows shipped before 2.2.0 (assumed next-day trucks). Saved settings with
# exactly these are replaced with the new defaults.
OLD_DEFAULT_WINDOWS = {"sunday": [1, 4], "tuesday": [3, 7], "thursday": [5, 9]}
# Order nights can run a little past midnight; until this hour the app still
# treats it as the previous day.
LATE_NIGHT_CUTOFF_HOURS = 3


def _validate_settings(raw):
    """Return (settings, problems). Bad sections fall back to defaults."""
    problems = []
    settings = copy.deepcopy(DEFAULT_SETTINGS)

    windows = raw.get("order_windows")
    if windows == OLD_DEFAULT_WINDOWS:
        windows = None
        problems.append("Order windows updated to the 2-day truck schedule (Tue-Sat, Thu-Tue, Sun-Thu)")
    if windows is not None:
        try:
            parsed = {}
            for key in WINDOW_KEYS:
                start, end = (int(v) for v in windows[key])
                if not (0 <= start <= end <= 13):
                    raise ValueError(f"{key} days must be 0-13 with first <= last")
                parsed[key] = [start, end]
            settings["order_windows"] = parsed
        except Exception as e:
            problems.append(f"order_windows ignored ({e}); using defaults")

    items = raw.get("items")
    if items is not None:
        try:
            parsed = []
            for row in items:
                name, code, units, mode = row
                units = float(units)
                if units <= 0 or mode not in ("whole", "half") or not str(code).strip():
                    raise ValueError(f"bad item row {row}")
                parsed.append([str(name), str(code).strip().upper(), units, mode])
            if not parsed:
                raise ValueError("item list is empty")
            settings["items"] = parsed
        except Exception as e:
            problems.append(f"items ignored ({e}); using defaults")

    return settings, problems


def load_settings():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    if not SETTINGS_PATH.exists():
        try:
            SETTINGS_PATH.write_text(json.dumps(DEFAULT_SETTINGS, indent=2), encoding="utf-8")
        except OSError:
            pass
        return copy.deepcopy(DEFAULT_SETTINGS), []
    try:
        raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        return copy.deepcopy(DEFAULT_SETTINGS), [f"settings.json could not be read ({e}); using defaults"]
    # 2.3.1: stores order whole cases only, so saved half-case rounding becomes whole.
    if raw.get("rounding") != "whole-cases" and isinstance(raw.get("items"), list):
        for it in raw["items"]:
            if isinstance(it, list) and len(it) >= 4 and it[3] == "half":
                it[3] = "whole"
        raw["rounding"] = "whole-cases"
        try:
            SETTINGS_PATH.write_text(json.dumps(raw, indent=2), encoding="utf-8")
        except OSError:
            pass
    settings, problems = _validate_settings(raw)
    if raw.get("order_windows") == OLD_DEFAULT_WINDOWS:
        try:
            raw["order_windows"] = DEFAULT_SETTINGS["order_windows"]
            SETTINGS_PATH.write_text(json.dumps(raw, indent=2), encoding="utf-8")
        except OSError:
            pass
    return settings, problems


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------
def get_order_windows(sunday, windows_cfg):
    """{key: (start_date, end_date)} for the week starting on `sunday`."""
    return {
        key: (sunday + timedelta(days=windows_cfg[key][0]), sunday + timedelta(days=windows_cfg[key][1]))
        for key in WINDOW_KEYS
    }


def _in_week(d, monday):
    return monday is not None and monday <= d <= monday + timedelta(days=6)


def _in_range(d, rng):
    return bool(rng) and rng[0] <= d <= rng[1]


def history_day(d, mode, last_boost=None, new_boost=None, today=None, closed=()):
    """Which past day supplies the numbers for day `d`, and what kind of day it is.

    last_boost / new_boost are (first_day, last_day) ranges; boosts can run any
    length (a 10-day boost is fine). `closed` days (holidays) are never used.

    Boost day (inside the new boost, boost box ticked):
      1. the same weekday earlier in this same boost, if it's already finished;
      2. otherwise the latest matching weekday of the last boost.
    Any other day: the same weekday last week, stepping back a week at a time
    past days that aren't finished yet, boost days, and closed days."""
    usable = lambda x: (today is None or x < today) and x not in closed
    if mode == "boost" and _in_range(d, new_boost):
        src = d - timedelta(days=7)
        while _in_range(src, new_boost):
            if usable(src):
                return src, "boost"
            src -= timedelta(days=7)
        if last_boost:
            src = last_boost[1] - timedelta(days=(last_boost[1].weekday() - d.weekday()) % 7)
            while src >= last_boost[0]:
                if usable(src):
                    return src, "boost"
                src -= timedelta(days=7)
    src = d - timedelta(days=7)
    while (not usable(src) or _in_range(src, last_boost) or _in_range(src, new_boost)):
        src -= timedelta(days=7)
    return src, ("normal" if src == d - timedelta(days=7) else "older")


AVG_WEEKS = 3   # backtest on 3814 (29 order nights): 3-week average missed 5.8% vs 7.4% for last week only


def _is_holiday(d, holidays):
    return (d.month, d.day) in holidays


def history_sources(d, mode, last_boost=None, new_boost=None, today=None, closed=(), holidays=(), weeks=AVG_WEEKS):
    """Past days that supply day `d`'s numbers: [(day, kind, weight), ...]; weights add to 1.

    Holiday (e.g. 10/31, 12/23, 12/24, 12/26, 12/31): the same date last year, scaled later by
    how this year's sales compare to last year's.
    Boost day: one matching boost day (see history_day).
    Any other day: the average of the same weekday over the last `weeks` usable
    weeks, skipping unfinished days, boosts, closed days and holidays."""
    if d in closed:
        return []           # store's closed that day: nothing to build for it
    if _is_holiday(d, holidays):
        try:
            return [(d.replace(year=d.year - 1), "holiday", 1.0)]
        except ValueError:      # Feb 29
            pass
    if mode == "boost" and _in_range(d, new_boost):
        src, kind = history_day(d, mode, last_boost, new_boost, today, closed)
        if kind == "boost":
            return [(src, kind, 1.0)]
    usable = lambda x: ((today is None or x < today) and x not in closed and not _is_holiday(x, holidays)
                        and not _in_range(x, last_boost) and not _in_range(x, new_boost))
    found, src = [], d - timedelta(days=7)
    while len(found) < weeks and src > d - timedelta(days=7 * (weeks + 8)):
        if usable(src):
            found.append(src)
        src -= timedelta(days=7)
    if not found:
        found = [history_day(d, "normal", last_boost, new_boost, today, closed)[0]]
    kind = "avg" if len(found) > 1 else "normal"
    return [(x, kind, 1.0 / len(found)) for x in found]


def history_segments(window_start, window_end, mode, last_boost=None, new_boost=None, today=None, closed=(),
                     holidays=(), weeks=AVG_WEEKS):
    """Group the window's history days into contiguous PWR date ranges.

    Each target day can draw on several past days (the weekly average), so the
    ranges come in layers: layer 0 holds each day's most recent source, layer 1
    the next, and so on. Returns [{"start", "end", "kind", "weight",
    "covers_start", "covers_end"}, ...]; a range's usage counts `weight` times."""
    per_day = []
    d = window_start
    while d <= window_end:
        per_day.append((d, history_sources(d, mode, last_boost, new_boost, today, closed, holidays, weeks)))
        d += timedelta(days=1)
    segments = []
    for layer in range(max((len(srcs) for _, srcs in per_day), default=0)):
        last = None
        for d, srcs in per_day:
            if layer >= len(srcs):
                last = None
                continue
            src, kind, w = srcs[layer]
            if (last and last["kind"] == kind and abs(last["weight"] - w) < 1e-9
                    and last["end"] + timedelta(days=1) == src):
                last["end"] = src
                last["covers_end"] = d
            else:
                last = {"start": src, "end": src, "kind": kind, "weight": w, "covers_start": d, "covers_end": d}
                segments.append(last)
    return segments


def build_plan(target_sunday, windows_cfg, mode, last_boost=None, new_boost=None, today=None, closed=(),
               holidays=()):
    """{key: {"covers": (start, end), "segments": [...]}} for each order column.

    `today` is the order day; history days that aren't finished by then come
    from one week further back. Boosts are (first_day, last_day) ranges."""
    if mode == "boost" and new_boost is None:
        raise ValueError("Boost mode needs the boost's dates")
    plan = {}
    for key, (start, end) in get_order_windows(target_sunday, windows_cfg).items():
        plan[key] = {
            "covers": (start, end),
            "segments": history_segments(start, end, mode, last_boost, new_boost, today, closed, holidays),
        }
    return plan


def describe_segments(segments):
    """Short human summary of where a column's numbers come from."""
    parts = []
    avg = [x for x in segments if x["kind"] == "avg"]
    if avg:
        n = round(1 / min(x["weight"] for x in avg))
        parts.append(f"avg of last {n} wks ({fmt_md(min(x['start'] for x in avg))}-{fmt_md(max(x['end'] for x in avg))})")
    for x in segments:
        rng = fmt_md(x["start"]) if x["start"] == x["end"] else f"{fmt_md(x['start'])}-{fmt_md(x['end'])}"
        if x["kind"] == "boost":
            parts.append(f"boost {rng}")
        elif x["kind"] == "holiday":
            scale = x.get("scale")
            parts.append(f"last yr {rng}/{x['start'].year % 100}" + (f" x{scale:.2f}" if scale else ""))
        elif x["kind"] in ("normal", "older"):
            parts.append(rng)
    return " + ".join(parts)


def partial_columns(plan, today):
    """Columns whose history isn't finished yet (last history day is today or later)."""
    return [key for key in WINDOW_KEYS if any(s["end"] >= today for s in plan[key]["segments"])]


def plan_warnings(plan, today, tonight=None, mode="normal", new_boost=None):
    """Warnings worth showing. When tonight's order is known, only its column counts."""
    warnings = []
    keys = [tonight] if tonight else WINDOW_KEYS
    for key in partial_columns(plan, today):
        if key in keys:
            warnings.append(
                f"{WINDOW_LABELS[key]}: history ({describe_segments(plan[key]['segments'])}) isn't finished yet, "
                f"so its numbers will be low."
            )
    # Boost dates matter from the week before the boost through the week after it.
    first = min(plan[k]["covers"][0] for k in WINDOW_KEYS)
    last = max(plan[k]["covers"][1] for k in WINDOW_KEYS)
    if mode == "boost" and (last < new_boost[0] or first > new_boost[1]):
        warnings.append(
            f"None of this week's orders fall in the boost ({fmt_md(new_boost[0])}-{fmt_md(new_boost[1])}). "
            f"Check the boost dates."
        )
    return warnings


def fmt_md(d):
    return f"{d.month}/{d.day}"


def fmt_mdy(d):
    return f"{d.month}/{d.day}/{d.year}"


# ---------------------------------------------------------------------------
# Parsing PWR page text (pure functions, unit-testable)
# ---------------------------------------------------------------------------
NAV_WORDS = {
    "PWR", "Log Off", "REAL TIME▾", "KEYS▾", "Inventory", "GLOBALCARE▾", "CUST CARE▾",
    "QUALITY▾", "MKTG/PROF▾", "ANALYTICS▾", "LOYALTY▾", "TIGER▾", "SCC▾", "TRAINING▾",
    "ADMIN▾", "FAVORITES▾",
}
DEFAULT_IDEAL_INDEX = 8  # Description=0, Type, StoreCt, AvI$, AvI%, CostActual, CostIdeal, ActualUsage, IdealUsage=8


def parse_num(s):
    if s is None:
        return None
    s = str(s).strip()
    if not s or s in ("-", "--"):
        return None
    negative = s.startswith("(") and s.endswith(")")
    if negative:
        s = s[1:-1]
    s = s.replace("$", "").replace(",", "").replace("%", "").strip()
    try:
        val = float(s)
    except ValueError:
        return None
    return -val if negative else val


def split_cells(line):
    """Split a tab-separated row KEEPING empty cells, so columns never shift.

    Only empty cells at the very start/end of the row are dropped."""
    cells = [c.strip() for c in line.rstrip("\r\n").split("\t")]
    while cells and not cells[0]:
        cells.pop(0)
    while cells and not cells[-1]:
        cells.pop()
    return cells


def find_store_sales(text, store_number):
    """Sales value from the RPT=4 table row whose FIRST cell is this store."""
    store_re = re.compile(rf"^(?:store[-\s]*)?0*{re.escape(store_number)}(?!\d)", re.IGNORECASE)
    for line in text.split("\n"):
        if "\t" not in line:
            continue
        cells = split_cells(line)
        if not cells or not store_re.match(cells[0]):
            continue
        for cell in cells[1:]:
            if cell:
                return parse_num(cell)
        return None
    return None


def parse_inventory(text, meta=None):
    """Return (ideal_usage_by_code, notes) from the RPT=102 'All Food Items' text.

    The Ideal Usage column is located from the header row when possible;
    otherwise the known default position is used and any row where that
    position is ambiguous is reported in notes instead of silently guessed."""
    items = {}
    notes = []
    ideal_idx = DEFAULT_IDEAL_INDEX
    header_found = False
    ambiguous = []
    pending_code = None

    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped or stripped in NAV_WORDS:
            continue

        if "\t" in line:
            cells = split_cells(line)
            lowered = [c.lower() for c in cells]
            # Header row: find Ideal Usage relative to Description.
            if "description" in lowered and any(c.startswith("ideal usage") or c == "ideal" for c in lowered):
                d = lowered.index("description")
                i = next(n for n, c in enumerate(lowered) if c.startswith("ideal usage") or c == "ideal")
                if i > d:
                    ideal_idx = i - d
                    header_found = True
                pending_code = None
                continue

        if "\t" not in stripped and len(stripped) <= 15 and re.match(r"^[A-Z0-9]+$", stripped):
            pending_code = stripped
            continue

        if "\t" in line and pending_code:
            cells = split_cells(line)
            if cells and cells[0] in ("Description", "Inventory Code"):
                pending_code = None
                continue
            if len(cells) > ideal_idx:
                val = parse_num(cells[ideal_idx])
                if not header_found:
                    # Old behaviour dropped blank cells; if that would give a
                    # different number, flag it instead of guessing.
                    squeezed = [c for c in cells if c]
                    alt = parse_num(squeezed[ideal_idx]) if len(squeezed) > ideal_idx else None
                    if alt != val:
                        ambiguous.append(pending_code)
                if val is not None:
                    items[pending_code] = val
        pending_code = None

    if meta is not None:
        meta.update({"header_found": header_found, "ideal_index": ideal_idx, "ambiguous": sorted(set(ambiguous))})
    if ambiguous:
        notes.append(
            "Ideal Usage column was ambiguous (blank cells in row) for: " + ", ".join(sorted(set(ambiguous)))
            + ". Check those numbers against PWR."
        )
    return items, notes


def round_up_half(val):
    return None if val is None else math.ceil(val * 2) / 2


def round_up_whole(val):
    return None if val is None else math.ceil(val)


def compute_build_to(ideal_usage, units_per_case, round_mode):
    if ideal_usage is None:
        return None
    raw = ideal_usage / units_per_case
    return round_up_whole(raw) if round_mode == "whole" else round_up_half(raw)


def format_build_to(value, round_mode):
    if value is None:
        return ""
    if round_mode == "whole" or value == int(value):
        return str(int(value))
    return f"{value:.1f}"


# ---------------------------------------------------------------------------
# PWR browser automation
# ---------------------------------------------------------------------------
class PwrLoginError(Exception):
    pass


def _body_text(page):
    try:
        return page.inner_text("body")
    except Exception:
        return ""


def check_logged_in(page):
    body = _body_text(page)[:2000].lower()
    if "invalid username or password" in body:
        raise PwrLoginError("PWR rejected the username or password.")
    if "login.aspx" in page.url.lower():
        if "invalid" in body:
            raise PwrLoginError("PWR rejected the username or password.")
        raise PwrLoginError("PWR session ended (sent back to the login page). Try again.")


def wait_until_settled(page, before_text=None, change_timeout_ms=10000, max_ms=30000, quiet_ms=1200):
    """Wait for the report to finish loading instead of sleeping a fixed time.

    If `before_text` is given, first wait (briefly) for the page to change,
    then wait until the text stops changing for `quiet_ms`."""
    deadline = time.monotonic() + max_ms / 1000
    if before_text is not None:
        # Catch the start of the reload (text changes or "Loading..." shows).
        change_deadline = time.monotonic() + change_timeout_ms / 1000
        while time.monotonic() < change_deadline:
            if _body_text(page) != before_text:
                break
            page.wait_for_timeout(150)
    try:
        page.wait_for_function("() => !document.body.innerText.includes('Loading...')", timeout=max_ms)
    except Exception:
        pass

    last = _body_text(page)
    stable_since = time.monotonic()
    while time.monotonic() < deadline:
        page.wait_for_timeout(400)
        current = _body_text(page)
        if "Loading..." in current or current != last:
            last = current
            stable_since = time.monotonic()
            continue
        if (time.monotonic() - stable_since) * 1000 >= quiet_ms:
            break
    return last


def pwr_login(page, username, password):
    page.goto(PWR_LOGIN_URL, timeout=30000)
    page.wait_for_selector("#txtUsername", timeout=15000)
    page.fill("#txtUsername", username)
    page.fill("#txtPassword", password)
    try:
        page.locator("#btnLogin").click(timeout=5000)
    except Exception:
        page.evaluate("document.getElementById('btnLogin').click()")
    try:
        page.wait_for_url(lambda u: "login.aspx" not in u.lower(), timeout=30000)
    except Exception:
        pass
    if "login.aspx" in page.url.lower():
        body = _body_text(page)
        msg = ""
        for line in body.splitlines():
            line = line.strip()
            if re.search(r"invalid|incorrect|locked|expired|maintenance|disabled|try again", line, re.I):
                msg = line
                break
        raise PwrLoginError("PWR didn't accept that username and password"
                            + (f" (PWR says: {msg[:160]})" if msg else "")
                            + ". Retype them, or sign in at pwr.dominos.com to check.")
    check_logged_in(page)


def _scope_text(page):
    loc = page.locator("#scope-selection")
    return loc.first.inner_text() if loc.count() > 0 else ""


def switch_report(page, report_id, store_number, attempts=3, date_start=None, date_end=None):
    """Open a report already scoped to one store (and dates, if given) via its
    link, the same way PWR's own "Link to this report" does. Returns an error
    string, or None when PWR shows the store."""
    url = (f"{PWR_BASE}/MobileJS/MobileKeys.aspx?RPT={report_id}&RGID=2"
           f"&FilterCode=sr_{store_number}&FilterDesc=Store-{store_number}")
    if date_start and date_end:
        url += f"&FilterDate={date_start:%Y-%m-%d}|{date_end:%Y-%m-%d}|Custom"
    url += "&PopupMode=false"
    scope = ""
    for _ in range(attempts):
        page.goto(url, timeout=30000)
        wait_until_settled(page)
        check_logged_in(page)
        scope = _scope_text(page)
        if store_number in scope:
            return None
        # Fall back to PWR's own switcher once the page is up.
        before = _body_text(page)
        page.evaluate(
            f'PwrJSSpa.ChangeReportAndFilters({report_id}, "sr_{store_number}", "Store-{store_number}", "", "")'
        )
        wait_until_settled(page, before_text=before)
        scope = _scope_text(page)
        if store_number in scope:
            return None
    return f"Could not switch report {report_id} to Store-{store_number} (PWR showed: {scope or 'nothing'})"


def set_custom_date_range(page, start_str, end_str):
    """Set a custom date range on the current report. Returns True if applied."""
    before = _body_text(page)
    page.locator("#date-selection").first.click()
    custom_item = page.locator('[role="menuitem"]:has-text("Custom")').first
    try:
        custom_item.wait_for(state="visible", timeout=5000)
    except Exception:
        return False
    custom_item.click()

    begin_input = page.locator("#custom_date_begin_selector input.dx-texteditor-input").first
    end_input = page.locator("#custom_date_end_selector input.dx-texteditor-input").first
    try:
        begin_input.wait_for(state="visible", timeout=5000)
    except Exception:
        return False
    begin_input.click()
    begin_input.fill(start_str)
    if end_input.count() > 0:
        end_input.click()
        end_input.fill(end_str)
    page.keyboard.press("Enter")
    wait_until_settled(page, before_text=before)
    return True


def select_all_food_items(page):
    row_type = page.locator("#row_type_selection")
    if row_type.count() == 0:
        return "Could not find the row type dropdown on the inventory report"
    before = _body_text(page)
    row_type.first.click()
    all_food = page.locator('[role="menuitem"]:has-text("All Food Items")').first
    try:
        all_food.wait_for(state="visible", timeout=5000)
    except Exception:
        return "Could not find 'All Food Items' on the inventory report"
    all_food.click()
    wait_until_settled(page, before_text=before)
    return None


def scrape_order_data(page, date_start, date_end, store_number):
    """Pull sales (RPT=4) and Ideal Usage (RPT=102) for one store + date range.

    If PWR can't be switched to this store or these dates, nothing is read
    from that report: the sheet shows '--' rather than numbers that might
    belong to another store or another week.
    `inventory_ok` is False when the Ideal Usage numbers can't be trusted."""
    result = {"items": {}, "sales": None, "errors": [], "notes": [], "inventory_ok": False}
    start_str, end_str = fmt_mdy(date_start), fmt_mdy(date_end)
    rng = f"{fmt_md(date_start)}-{fmt_md(date_end)}"

    # --- Sales (RPT=4) first so the store scope is set before RPT=102 ---
    try:
        page.goto(PWR_REPORT_URL, timeout=30000)
        wait_until_settled(page)
        check_logged_in(page)

        err = switch_report(page, 4, store_number, date_start=date_start, date_end=date_end)
        if err:
            result["errors"].append(err)
        if not set_custom_date_range(page, start_str, end_str):
            result["errors"].append(f"Could not set {rng} on the sales report; sales left blank")
        else:
            # The sales row is matched by store number, so a failed scope
            # switch can't pick up another store's sales.
            result["sales"] = find_store_sales(_body_text(page), store_number)
            if result["sales"] is None:
                result["errors"].append(f"Sales for {rng} not found")
    except PwrLoginError:
        raise
    except Exception as e:
        result["errors"].append(f"Sales report error ({rng}): {e}")

    # --- Inventory variance (RPT=102) ---
    try:
        err = switch_report(page, 102, store_number, date_start=date_start, date_end=date_end)
        if err:
            result["errors"].append(err + "; Ideal Usage left blank")
            return result
        err = select_all_food_items(page)
        if err:
            result["errors"].append(err + "; Ideal Usage left blank")
            return result
        # Report switch can reset the date range, so set it again.
        if not set_custom_date_range(page, start_str, end_str):
            result["errors"].append(f"Could not set {rng} on the inventory report; Ideal Usage left blank")
            return result

        items, notes = parse_inventory(_body_text(page))
        result["items"] = items
        result["notes"].extend(notes)
        if items:
            result["inventory_ok"] = True
        else:
            result["errors"].append(f"No inventory rows found for {rng}")
    except PwrLoginError:
        raise
    except Exception as e:
        result["errors"].append(f"Inventory report error ({rng}): {e}")

    return result


def scrape_sales(page, date_start, date_end, store_number):
    """Net sales for one store + date range from the sales report, or None."""
    try:
        page.goto(PWR_REPORT_URL, timeout=30000)
        wait_until_settled(page)
        check_logged_in(page)
        if switch_report(page, 4, store_number, date_start=date_start, date_end=date_end):
            return None
        if not set_custom_date_range(page, fmt_mdy(date_start), fmt_mdy(date_end)):
            return None
        return find_store_sales(_body_text(page), store_number)
    except PwrLoginError:
        raise
    except Exception:
        return None


BOOST_SPIKE = 0.20   # last week this far above the weeks before looks like a boost


def boost_spike_warning(page, store_number, today, last_boost, new_boost):
    """Warn if the last 7 finished days' sales jumped like a boost nobody entered.

    Compares the 7 days before tonight with the same 7 days 1-3 weeks earlier
    (skipping any known boost week)."""
    known = [b for b in (last_boost, new_boost) if b]

    def touches_boost(start):
        return any(_in_range(start + timedelta(days=i), b) for i in range(7) for b in known)

    start = today - timedelta(days=7)
    if touches_boost(start):
        return None
    last = scrape_sales(page, start, start + timedelta(days=6), store_number)
    if not last:
        return None
    before = []
    s = start
    while len(before) < 3 and s > start - timedelta(days=7 * 8):
        s -= timedelta(days=7)
        if touches_boost(s):
            continue
        v = scrape_sales(page, s, s + timedelta(days=6), store_number)
        if v:
            before.append(v)
    if not before:
        return None
    jump = last / (sum(before) / len(before)) - 1
    if jump < BOOST_SPIKE:
        return None
    mid = today - timedelta(days=4)
    likely_monday = mid - timedelta(days=mid.weekday())
    return (f"Store {store_number}: sales for {fmt_md(start)}-{fmt_md(start + timedelta(days=6))} were "
            f"{jump:.0%} above the weeks before. If that was a boost, enter its dates as the last boost "
            f"(probably starting around {fmt_md(likely_monday)}) and run it again, or this order will come in heavy.")


YOY_CAP = (0.8, 1.3)


def yoy_factor(page, store_number, today, closed=()):
    """Last 28 finished days' sales vs the same weekdays a year earlier, capped."""
    end = today - timedelta(days=1)
    start = end - timedelta(days=27)
    now = scrape_sales(page, start, end, store_number)
    then = scrape_sales(page, start - timedelta(days=364), end - timedelta(days=364), store_number)
    if not now or not then:
        return None
    return max(YOY_CAP[0], min(YOY_CAP[1], now / then))


def combine_segments(seg_results, item_codes):
    """Add up the history ranges that make one order column.

    If any range's Ideal Usage couldn't be trusted, the whole column is left
    blank. An item missing from only some ranges is summed from the ones that
    have it and noted, since the total may be low."""
    combined = {"items": {}, "sales": None, "notes": []}
    if not seg_results or not all(r["inventory_ok"] for _, r in seg_results):
        combined["column_failed"] = True
    else:
        combined["column_failed"] = False
        for code in item_codes:
            found = [r["items"][code] * s.get("weight", 1.0) * s.get("scale", 1.0)
                     for s, r in seg_results if code in r["items"]]
            if found:
                combined["items"][code] = sum(found)
                if len(found) < len(seg_results):
                    missing = [describe_segments([s]) for s, r in seg_results if code not in r["items"]]
                    combined["notes"].append(f"{code} not in PWR for {', '.join(missing)}; total may be low")
    sales = [None if r["sales"] is None else r["sales"] * s.get("weight", 1.0) * s.get("scale", 1.0)
             for s, r in seg_results]
    if sales and all(v is not None for v in sales):
        combined["sales"] = sum(sales)
    return combined


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------
def generate_pdf(store_number, target_sunday, plan, orders_data, items, mode,
                 partial_keys, had_errors, output_path, tonight=None):
    from reportlab.lib.colors import Color
    from reportlab.lib.pagesizes import landscape, letter
    from reportlab.lib.units import inch
    from reportlab.pdfgen import canvas

    width, height = landscape(letter)
    c = canvas.Canvas(str(output_path), pagesize=landscape(letter))
    c.setTitle(f"Store {store_number} Build Sheet - week of {fmt_mdy(target_sunday)}")

    black = Color(0, 0, 0)
    grey = Color(0.45, 0.45, 0.45)
    red = Color(0.75, 0.1, 0.1)
    line_grey = Color(0.6, 0.6, 0.6)
    header_colors = [Color(1, 0.95, 0.7), Color(0.7, 0.85, 1), Color(0.7, 1, 0.75)]

    margin = 0.3 * inch
    section_width = (width - 2 * margin) / 3
    top_y = height - margin

    c.setFillColor(black)
    c.setFont("Helvetica-Bold", 16)
    c.drawCentredString(width / 2, top_y - 4, f"Store {store_number} - Build Sheet")
    c.setFont("Helvetica", 9)
    basis = "3-week average" if mode == "normal" else "boost + 3-week average"
    sub = f"Week of {fmt_mdy(target_sunday)}  |  Based on {basis}"
    if tonight:
        sub += f"  |  Tonight: {WINDOW_LABELS[tonight]} ({DELIVERY_DAYS[tonight]} delivery)"
    c.drawCentredString(width / 2, top_y - 18, sub)
    top_y -= 32

    show_partial = [k for k in partial_keys if tonight is None or k == tonight]
    footer_lines = 2 + (1 if show_partial else 0) + (1 if had_errors else 0)
    bottom_limit = margin + footer_lines * 10 + 6
    fixed_rows = 6  # label, covers, based on, sales, column header, gap
    row_height = min(16, (top_y - bottom_limit - 12) / (len(items) + fixed_rows))
    font_size = 7 if row_height >= 12 else 6
    section_height = (len(items) + fixed_rows) * row_height + 8

    for idx, key in enumerate(WINDOW_KEYS):
        x = margin + idx * section_width
        data = orders_data.get(key, {})
        items_data = data.get("items", {})
        failed = data.get("column_failed", False)
        sales = data.get("sales")
        t_start, t_end = plan[key]["covers"]
        partial = key in show_partial
        is_tonight = key == tonight
        dim = tonight is not None and not is_tonight

        c.setFillColor(header_colors[idx])
        c.rect(x + 2, top_y - section_height, section_width - 4, section_height, fill=1, stroke=0)
        if is_tonight:
            c.setStrokeColor(black)
            c.setLineWidth(2.5)
            c.rect(x + 2, top_y - section_height, section_width - 4, section_height, fill=0, stroke=1)

        y = top_y - 13
        c.setFillColor(black)
        c.setFont("Helvetica-Bold", 11)
        c.drawString(x + 8, y, WINDOW_LABELS[key])
        if is_tonight:
            c.setFillColor(red)
            c.drawRightString(x + section_width - 10, y, "<< TONIGHT")
            c.setFillColor(black)

        y -= row_height
        c.setFont("Helvetica", 7)
        c.drawString(x + 8, y, f"Covers {fmt_md(t_start)} - {fmt_md(t_end)}")
        y -= row_height * 0.8
        c.setFillColor(red if partial else grey)
        basis = f"Based on {describe_segments(plan[key]['segments'])}" + ("  (PARTIAL DATA)" if partial else "")
        # Wrap at the column edge so long history lists stay inside their color block.
        from reportlab.pdfbase.pdfmetrics import stringWidth
        max_w = section_width - 18
        lines, cur = [], ""
        for word in basis.split(" "):
            trial = f"{cur} {word}".strip()
            if stringWidth(trial, "Helvetica", 7) <= max_w or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = word
        lines.append(cur)
        if len(lines) > 2:
            lines = [lines[0], lines[1] + " ..."]
        for i, line in enumerate(lines):
            c.drawString(x + 8, y - 8 * i, line)
        y -= 8      # always leave room for two lines so all three columns line up
        c.setFillColor(black)

        y -= row_height
        c.setFont("Helvetica-Bold", 9)
        c.drawString(x + 8, y, "Expected sales:")
        c.drawString(x + 92, y, f"${sales:,.2f}" if sales is not None else "n/a")

        y -= row_height + 2
        c.setFont("Helvetica-Bold", 7)
        c.drawString(x + 8, y, "Item")
        c.drawString(x + 85, y, "Build To")
        c.drawString(x + 130, y, "On Hand")
        c.drawString(x + 180, y, "Order")

        c.setFont("Helvetica", font_size)
        c.setStrokeColor(line_grey)
        c.setLineWidth(0.4)
        for item_name, pwr_code, units, round_mode in items:
            y -= row_height
            c.setFillColor(grey if dim else black)
            c.drawString(x + 8, y, item_name)
            ideal = None if failed else items_data.get(pwr_code)
            if ideal is None:
                c.setFillColor(grey)
                c.drawString(x + 85, y, "--")
            else:
                c.drawString(x + 85, y, format_build_to(compute_build_to(ideal, units, round_mode), round_mode))
            c.setFillColor(black)
            # write-in lines for On Hand / Order
            c.line(x + 128, y - 2, x + 168, y - 2)
            c.line(x + 178, y - 2, x + section_width - 10, y - 2)

    # Footer
    c.setFont("Helvetica", 7)
    fy = margin
    c.setFillColor(grey)
    c.drawString(margin, fy, f"Generated {datetime.now().strftime('%m/%d/%Y %I:%M %p')}  |  Build Sheet Generator v{APP_VERSION}")
    fy += 10
    c.drawString(margin, fy, "'--' = no trustworthy PWR number for that item/order. Build To = Ideal Usage / units per case, rounded up to whole cases.")
    if had_errors:
        fy += 10
        c.setFillColor(red)
        c.drawString(margin, fy, "Some PWR data could not be pulled for this store. Those spots show '--'. See the app for details.")
    if show_partial:
        fy += 10
        c.setFillColor(red)
        c.drawString(margin, fy, "PARTIAL DATA: the history for the marked order wasn't finished when this sheet was made.")

    c.showPage()
    c.save()
    return str(output_path)


# ---------------------------------------------------------------------------
# Job runner
# ---------------------------------------------------------------------------
state_lock = threading.Lock()
job_state = {
    "status": "idle",  # idle | running | done | error
    "progress": "",
    "current_store": "",
    "stores_total": 0,
    "stores_done": 0,
    "results": [],
    "warnings": [],
    "error": None,
}


def update_state(**kwargs):
    with state_lock:
        job_state.update(kwargs)


def run_job(username, password, store_numbers, target_sunday, mode, last_boost, new_boost,
            tonight, settings, closed=(), holidays=()):
    from playwright.sync_api import sync_playwright

    items = settings["items"]
    item_codes = [code for _, code, _, _ in items]
    try:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        today = order_day()
        plan = build_plan(target_sunday, settings["order_windows"], mode, last_boost, new_boost, today, closed, holidays)
        partial_keys = partial_columns(plan, today)
        update_state(warnings=plan_warnings(plan, today, tonight, mode, new_boost))

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_context(viewport={"width": 1920, "height": 1080}).new_page()

                update_state(progress="Logging into PWR...")
                pwr_login(page, username, password)

                for i, store_num in enumerate(store_numbers):
                    update_state(current_store=store_num)
                    orders_data, store_errors, store_notes = {}, [], []
                    update_state(progress=f"Store {store_num}: checking last week for an unmarked boost...")
                    spike = boost_spike_warning(page, store_num, today, last_boost, new_boost)
                    if spike:
                        with state_lock:
                            job_state["warnings"] = job_state.get("warnings", []) + [spike]
                        store_errors.append(spike)
                    # Holidays copy last year's day, scaled by how sales compare to last year.
                    yoy = None
                    if any(sg["kind"] == "holiday" for k in WINDOW_KEYS for sg in plan[k]["segments"]):
                        update_state(progress=f"Store {store_num}: comparing sales to last year for holidays...")
                        yoy = yoy_factor(page, store_num, today, closed)
                    cache = {}
                    for key in WINDOW_KEYS:
                        seg_results = []
                        for seg in plan[key]["segments"]:
                            seg = dict(seg)
                            if seg["kind"] == "holiday":
                                seg["scale"] = yoy or 1.0
                            rng = (seg["start"], seg["end"])
                            if rng not in cache:
                                update_state(progress=(
                                    f"Store {store_num} ({i + 1}/{len(store_numbers)}): "
                                    f"{WINDOW_LABELS[key]}, {fmt_md(seg['start'])}-{fmt_md(seg['end'])}..."
                                ))
                                cache[rng] = scrape_order_data(page, seg["start"], seg["end"], store_num)
                            data = cache[rng]
                            seg_results.append((seg, data))
                            store_errors.extend(f"{WINDOW_LABELS[key]}: {e}" for e in data["errors"])
                            store_notes.extend(f"{WINDOW_LABELS[key]}: {n}" for n in data["notes"])
                        combined = combine_segments(seg_results, item_codes)
                        orders_data[key] = combined
                        store_notes.extend(f"{WINDOW_LABELS[key]}: {n}" for n in combined["notes"])
                        if combined["column_failed"]:
                            store_errors.append(f"{WINDOW_LABELS[key]}: left blank ('--') because PWR data couldn't be trusted")

                    suffix = f"_{WINDOW_SHORT[tonight]}" if tonight else ""
                    filename = f"{store_num}_{target_sunday:%Y%m%d}{suffix}.pdf"
                    output_path = OUTPUT_DIR / filename
                    result = {
                        "store": store_num,
                        "filename": filename,
                        "missing_items": [
                            name for name, code, _, _ in items
                            if not any(code in orders_data[k]["items"] for k in WINDOW_KEYS)
                            and not all(orders_data[k]["column_failed"] for k in WINDOW_KEYS)
                        ],
                        "errors": store_errors,
                        "notes": store_notes,
                    }
                    try:
                        generate_pdf(store_num, target_sunday, plan, orders_data, items, mode,
                                     partial_keys, bool(store_errors), output_path, tonight)
                    except PermissionError:
                        # Don't stop the other stores over one open file.
                        result["filename"] = None
                        result["errors"] = [f"{filename} is open in another program (probably a PDF viewer). "
                                            f"Close it and run this store again."] + store_errors
                    with state_lock:
                        job_state["results"].append(result)
                        job_state["stores_done"] = i + 1
            finally:
                browser.close()

        update_state(status="done", progress="Done. PDFs saved to Documents\\BuildSheets.")
    except PwrLoginError as e:
        update_state(status="error", error=str(e), progress=str(e))
    except Exception as e:
        update_state(status="error", error=f"Something went wrong: {e}", progress=f"Error: {e}")


# ---------------------------------------------------------------------------
# Web routes
# ---------------------------------------------------------------------------
@app.after_request
def add_no_cache_headers(response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@app.route("/")
def index():
    return render_template("index.html", version=APP_VERSION)


@app.route("/api/health")
def health():
    return jsonify({"app": APP_NAME, "version": APP_VERSION})


def order_day(now=None):
    """Today's date for ordering purposes (just after midnight still counts as the night before)."""
    now = now or datetime.now()
    return (now - timedelta(hours=LATE_NIGHT_CUTOFF_HOURS)).date()


def auto_detect_target_sunday(now=None):
    """Return (target_sunday, tonight_key) from the day of the week.

    The order week starts on the most recent Sunday (today on a Sunday night).
    Each column's history is the same days one week earlier; any day that
    isn't finished in PWR yet comes from two weeks back instead.
    On Friday and Saturday, defaults to next week (the coming Sunday's order);
    on other non-order days, this week. No order night label on non-order days.
    Before 3 AM counts as the previous day."""
    today = order_day(now)
    # The order week starts on the most recent Sunday (today, on a Sunday).
    # History comes from the week(s) before, so nothing future is pulled.
    days_since_sun = (today.weekday() + 1) % 7  # Sun=0, Mon=1, ..., Sat=6
    target = today - timedelta(days=days_since_sun)
    # Thursday's is the week's last order, so on Friday and Saturday the next
    # order is the coming Sunday's (often placed a day early on Saturday).
    if today.weekday() in (4, 5):
        target += timedelta(days=7)
    tonight = {6: "sunday", 1: "tuesday", 3: "thursday"}.get(today.weekday())
    return target, tonight


@app.route("/api/config")
def get_config():
    settings, problems = load_settings()
    target_sunday, tonight = auto_detect_target_sunday()
    return jsonify({
        "order_windows": settings["order_windows"],
        "settings_problems": problems,
        "output_dir": str(OUTPUT_DIR),
        "auto_sunday": target_sunday.isoformat(),
        "auto_order_night": tonight.capitalize() if tonight else None,
        "auto_delivery_day": DELIVERY_DAYS[tonight] if tonight else None,
    })


def _parse_iso_date(value, label):
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise ValueError(f"{label} is not a valid date")


def _parse_range(data, start_key, end_key, label, legacy_key=None):
    """(first_day, last_day) from two ISO dates; a missing end means a 7-day boost."""
    start_raw = str(data.get(start_key) or (data.get(legacy_key) if legacy_key else "") or "").strip()
    if not start_raw:
        return None
    start = _parse_iso_date(start_raw, f"{label} start")
    end_raw = str(data.get(end_key) or "").strip()
    end = _parse_iso_date(end_raw, f"{label} end") if end_raw else start + timedelta(days=6)
    if end < start:
        raise ValueError(f"The {label.lower()} ends before it starts.")
    if (end - start).days > 20:
        raise ValueError(f"The {label.lower()} is over 3 weeks long. Check the dates.")
    return (start, end)


# 12/23 and 12/26 added after Team Silver 2025: 12/23 ran +48% vs a normal
# weekday and 12/26 ran -21%, so the weekly average misses both.
DEFAULT_HOLIDAYS = ["10/31", "12/23", "12/24", "12/26", "12/31"]


def parse_plan_inputs(data):
    """(target_sunday, mode, last_boost, new_boost, tonight, closed). Raises ValueError.

    Boosts are (first_day, last_day) ranges; closed is a set of dates to skip."""
    mode = str(data.get("mode") or "normal").strip()
    if mode not in ("normal", "boost"):
        raise ValueError("Unknown mode.")

    auto_sunday, auto_tonight = auto_detect_target_sunday()
    sunday_raw = str(data.get("sunday_date") or "").strip()
    target_sunday = _parse_iso_date(sunday_raw, "Sunday date") if sunday_raw else auto_sunday
    if target_sunday.weekday() != 6:
        raise ValueError(f"{fmt_mdy(target_sunday)} is not a Sunday.")
    # Tonight's order is only known when she's on the auto-picked week.
    tonight = auto_tonight if target_sunday == auto_sunday else None

    last_boost = _parse_range(data, "last_boost_start", "last_boost_end", "Last boost", "boost_monday")
    new_boost = None
    # A "last" boost that hasn't ended yet is really the current one: its
    # remaining days are boost days, not days to skip.
    if mode == "normal" and last_boost and last_boost[1] >= order_day():
        mode, new_boost, last_boost = "boost", last_boost, None
    if mode == "boost":
        new_boost = new_boost or _parse_range(data, "new_boost_start", "new_boost_end", "Current boost", "new_boost_monday")
        if new_boost is None:
            raise ValueError("Enter the current boost's start and end dates.")
        if last_boost and last_boost[1] >= new_boost[0]:
            raise ValueError("The last boost has to end before the current boost starts.")

    holidays = set()
    for x in (data.get("holidays") if data.get("holidays") is not None else DEFAULT_HOLIDAYS):
        m = re.match(r"^(\d{1,2})[/-](\d{1,2})$", str(x).strip())
        if not m:
            raise ValueError(f"Holiday '{x}' should look like 12/24.")
        holidays.add((int(m.group(1)), int(m.group(2))))

    closed = set()
    raw = data.get("closed_dates") or []
    if isinstance(raw, str):
        raw = [x for x in re.split(r"[,\s]+", raw) if x]
    for x in raw:
        closed.add(_parse_iso_date(str(x), "Closed day"))
    return target_sunday, mode, last_boost, new_boost, tonight, closed, holidays


@app.route("/api/preview", methods=["POST"])
def preview():
    data = request.get_json(silent=True) or {}
    try:
        target_sunday, mode, last_boost, new_boost, tonight, closed, holidays = parse_plan_inputs(data)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    settings, _ = load_settings()
    today = order_day()
    plan = build_plan(target_sunday, settings["order_windows"], mode, last_boost, new_boost, today, closed, holidays)
    partial = partial_columns(plan, today)
    columns = []
    for key in WINDOW_KEYS:
        start, end = plan[key]["covers"]
        columns.append({
            "key": key,
            "label": WINDOW_LABELS[key],
            "covers": f"{fmt_md(start)}-{fmt_md(end)}",
            "based_on": describe_segments(plan[key]["segments"]),
            "partial": key in partial and (tonight is None or key == tonight),
            "tonight": key == tonight,
        })
    return jsonify({"columns": columns, "warnings": plan_warnings(plan, today, tonight, mode, new_boost)})


@app.route("/api/start", methods=["POST"])
def start_job():
    data = request.get_json(silent=True) or {}
    username = str(data.get("username") or "").strip()
    password = str(data.get("password") or "")  # never strip passwords
    stores_raw = str(data.get("stores") or "").strip()

    if not username or not password:
        return jsonify({"error": "Username and password are required."}), 400

    store_numbers = list(dict.fromkeys(s for s in re.split(r"[,\s]+", stores_raw) if s))
    if not store_numbers:
        return jsonify({"error": "Enter at least one store number."}), 400
    bad = [s for s in store_numbers if not STORE_RE.match(s)]
    if bad:
        return jsonify({"error": f"Store numbers should be digits only: {', '.join(bad)}"}), 400

    try:
        target_sunday, mode, last_boost, new_boost, tonight, closed, holidays = parse_plan_inputs(data)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    settings, _ = load_settings()

    with state_lock:
        if job_state["status"] == "running":
            return jsonify({"error": "A job is already running."}), 409
        job_state.update({
            "status": "running",
            "progress": "Starting...",
            "current_store": "",
            "stores_total": len(store_numbers),
            "stores_done": 0,
            "results": [],
            "warnings": [],
            "error": None,
        })

    threading.Thread(
        target=run_job,
        args=(username, password, store_numbers, target_sunday, mode, last_boost, new_boost, tonight, settings,
              closed, holidays),
        daemon=True,
    ).start()
    return jsonify({"status": "started", "stores": store_numbers})


@app.route("/api/status")
def get_status():
    with state_lock:
        return jsonify(copy.deepcopy(job_state))


@app.route("/api/download/<filename>")
def download_pdf(filename):
    if not FILENAME_RE.match(filename):
        return jsonify({"error": "Invalid file name"}), 400
    if not (OUTPUT_DIR / filename).is_file():
        return jsonify({"error": "File not found"}), 404
    return send_from_directory(OUTPUT_DIR, filename, as_attachment=False, mimetype="application/pdf")


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------
STARTUP_LOG = OUTPUT_DIR / "startup.log"


def log_startup(message):
    """Print and also append to Documents\\BuildSheets\\startup.log for troubleshooting."""
    print(message)
    try:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        with open(STARTUP_LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {message.strip()}\n")
    except OSError:
        pass


def safe_pause(prompt="Press Enter to exit..."):
    """Wait for Enter only when a person is at an interactive console."""
    if no_console():
        return
    try:
        if sys.stdin is not None and sys.stdin.isatty():
            input(prompt)
        else:
            time.sleep(5)
    except (EOFError, OSError, RuntimeError, KeyboardInterrupt):
        pass


def chromium_ready():
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            p.chromium.launch(headless=True).close()
        return True
    except Exception as e:
        first_line = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
        log_startup(f"  Browser check failed: {first_line}")
        return False


def install_chromium():
    """Install Playwright's Chromium using Playwright's own bundled driver.

    (sys.executable is this exe when frozen, so 'python -m playwright' can't be used.)"""
    from playwright._impl._driver import compute_driver_executable, get_driver_env

    try:
        driver = compute_driver_executable()
    except Exception as e:
        log_startup(f"  Playwright driver not found: {e}")
        return False
    cmd = list(driver) if isinstance(driver, (tuple, list)) else [str(driver)]
    env = get_driver_env()
    log_startup(f"  Installing to: {env.get('PLAYWRIGHT_BROWSERS_PATH', '(default)')}")
    try:
        # Give the installer real output handles: with none (the windowless exe),
        # Playwright's installer exits with code 1 right away.
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        with open(OUTPUT_DIR / "browser_install.log", "a", encoding="utf-8") as out:
            result = subprocess.run(cmd + ["install", "chromium"], env=env, timeout=900,
                                    stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode != 0:
            log_startup(f"  Install exited with code {result.returncode}")
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired) as e:
        log_startup(f"  Install failed: {e}")
        return False


def ensure_playwright_browsers():
    log_startup(f"  Browser folder: {os.environ.get('PLAYWRIGHT_BROWSERS_PATH', '(Playwright default)')}")
    if chromium_ready():
        return True
    log_startup("  First-time setup: downloading the browser component (about 450 MB). This only happens once.")
    if no_console():
        show_message("First-time setup: downloading a browser component (about 450 MB). "
                     "This only happens once. Click OK and the app will open when it's done.")
    if install_chromium() and chromium_ready():
        log_startup("  Browser component installed.")
        return True
    log_startup("  Could not set up the browser component. Check the internet connection and run the app again.")
    log_startup(f"  Details are in {STARTUP_LOG}")
    if no_console():
        show_message("Could not set up the browser component. Check the internet connection and "
                     f"run the app again.\n\nDetails are in {STARTUP_LOG}", error=True)
    return False


def existing_instance(port):
    try:
        with urllib.request.urlopen(f"http://{HOST}:{port}/api/health", timeout=1.5) as r:
            return json.loads(r.read().decode()).get("app") == APP_NAME
    except Exception:
        return False


def port_free(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((HOST, port))
            return True
        except OSError:
            return False


APP_LOG = OUTPUT_DIR / "app.log"


def redirect_output_to_log():
    """The windowless exe has nowhere to print, so status lines go to Documents\\BuildSheets\\app.log."""
    try:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        if APP_LOG.exists() and APP_LOG.stat().st_size > 1_000_000:
            APP_LOG.unlink()
        f = open(APP_LOG, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = f
    except OSError:
        pass
    # Don't log every page request (the old command window filled up with these).
    import logging
    logging.getLogger("werkzeug").setLevel(logging.WARNING)


@app.route("/api/quit", methods=["POST"])
def quit_app():
    """Stop the app (the windowless exe has no window to close)."""
    threading.Timer(0.5, lambda: os._exit(0)).start()
    return jsonify({"ok": True})


def main():
    port = int(os.environ.get("PORT", DEFAULT_PORT))
    if no_console():
        redirect_output_to_log()
    if bundled_files_missing():
        if not os.environ.get("BSG_RELAUNCHED"):
            log_startup("  Unpacked files missing (started by the updater); restarting fresh.")
            relaunch_self()
        show_message("Build Sheet Generator couldn't unpack its files. Close it and open it again.", error=True)
        sys.exit(1)
    print("=" * 50)
    print(f"  Build Sheet Generator v{APP_VERSION}")
    print("=" * 50)

    # Check for updates (only when frozen as exe)
    update_info = check_for_update()
    if update_info:
        prompt_and_update(*update_info)

    if existing_instance(port):
        print("  Already running. Opening it in your browser.")
        webbrowser.open(f"http://{HOST}:{port}")
        time.sleep(2)
        return
    while not port_free(port) and port < DEFAULT_PORT + 20:
        port += 1

    if not ensure_playwright_browsers():
        safe_pause()
        sys.exit(1)

    _, problems = load_settings()
    for p in problems:
        print(f"  Settings warning: {p}")

    url = f"http://{HOST}:{port}"
    print(f"  Opening in your browser. If it doesn't open, go to: {url}")
    print(f"  PDFs are saved to: {OUTPUT_DIR}")
    print("  Use Close app at the bottom of the page to stop the app." if no_console() else "  Close this window to stop the app.")
    print("=" * 50)
    threading.Timer(1.5, webbrowser.open, args=[url]).start()
    app.run(host=HOST, port=port, debug=False)


if __name__ == "__main__":
    main()

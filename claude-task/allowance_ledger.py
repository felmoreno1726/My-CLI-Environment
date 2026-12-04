"""Read how much allowance each coding-agent account has left and the order to spend it in."""

import json
import os
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from transcript_spend import DEFAULT_LOGIN, read_priced_messages


CODEX = "codex"
ANTIGRAVITY = "antigravity"
OTHER_PROVIDER_NAMES = {CODEX: "Codex", ANTIGRAVITY: "Antigravity"}
LEDGER_CACHE = Path.home() / ".cache/claude-task/ledger.json"
ALLOWANCE_HISTORY = Path.home() / ".local/share/claude-task/allowance-history.json"
SOURCE_TIMEOUT_SECONDS = 45
WEEKLY = "weekly"
FIVE_HOUR = "5-hour"
WINDOW_LENGTHS = {WEEKLY: timedelta(days=7), FIVE_HOUR: timedelta(hours=5)}
MINIMUM_CALIBRATION_PERCENT_POINTS = 5
CAPACITY_MAX_AGE = timedelta(days=21)
DEFAULT_PUBLISHING_RESERVE_PERCENT = 10


@dataclass(frozen=True)
class WorkStanding:
    eligible: bool
    reason: str = ""
    rank: tuple = ()
    quota_used_percent: float = 0
    refills_at: datetime | None = None


def read_ledger(settings, max_age_seconds):
    cached = _read_json(LEDGER_CACHE)
    now = datetime.now(timezone.utc)
    if cached and (now - datetime.fromisoformat(cached["read_at"])).total_seconds() <= max_age_seconds:
        return cached
    sources = _read_sources()
    history = _read_json(ALLOWANCE_HISTORY) or {"default_login": [], "windows": {}, "capacity_usd": {}}
    _record_default_login(history, sources["claude"], now)
    messages = read_priced_messages(now)
    allowances = [
        *_claude_allowances(sources["claude"], settings, history, messages, now),
        _codex_allowance(sources["codex"], sources["codex_cost"]),
        _antigravity_allowance(sources["antigravity"], settings),
    ]
    for allowance in allowances:
        _estimate_dollars_left(history, allowance, now)
    ledger = {
        "read_at": now.isoformat(),
        "allowances": allowances,
        "work_order": _work_order(allowances),
        "publishing_account": settings.get("publishing_account"),
        "publishing_reserve_percent": publishing_reserve_percent(settings),
        "unpriced_models": sorted({message.model for message in messages if message.usd is None}),
    }
    _write_json(ALLOWANCE_HISTORY, history)
    _write_json(LEDGER_CACHE, ledger)
    return ledger


def work_standing(account, settings, now):
    """Rank one cswap account row for ordinary work, or say why it cannot take any."""
    if account.get("disabled") or account.get("usageStatus") != "ok":
        return WorkStanding(False, "usage is unreadable; run claude-task doctor")
    model = settings.get("work_quota_model")
    usage = account.get("usage") or {}
    weekly = usage.get("sevenDay") or {}
    quota = _scoped_quota(usage, model) if model else weekly
    if "rejected" in usage or weekly.get("pct") is None or quota.get("pct") is None:
        return WorkStanding(False, f"no {model or WEEKLY} reading")
    refills_at = _parse_time(quota.get("resetsAt"))
    weekly_refills_at = _parse_time(weekly.get("resetsAt"))
    if any(end is not None and end <= now for end in (refills_at, weekly_refills_at)) or not (model or refills_at):
        return WorkStanding(False, "the usage reading is out of date")
    session_used = (usage.get("fiveHour") or {}).get("pct") or 0
    most_used = max(quota["pct"], weekly["pct"], session_used)
    if most_used >= 100:
        return WorkStanding(False, "an allowance is used up", quota_used_percent=quota["pct"], refills_at=refills_at)
    reserve = publishing_reserve_percent(settings)
    publishes_artifacts = account["role"] == settings.get("publishing_account")
    if publishes_artifacts and max(weekly["pct"], session_used) >= 100 - reserve:
        return WorkStanding(False, f"its last {reserve}% is kept for artifact publishing",
                            quota_used_percent=quota["pct"], refills_at=refills_at)
    rank = (most_used >= settings["preferred_usage_ceiling_percent"], refills_at is None,
            (refills_at or now).timestamp(), quota["pct"] if model else most_used, most_used, account["number"])
    return WorkStanding(True, rank=rank, quota_used_percent=quota["pct"], refills_at=refills_at)


def publishing_reserve_percent(settings):
    return settings.get("publishing_reserve_percent", DEFAULT_PUBLISHING_RESERVE_PERCENT)


def account_name(settings, key):
    """The display name of a configured Claude account, or of Codex or Antigravity."""
    return OTHER_PROVIDER_NAMES.get(key) or settings["accounts"][key]["name"]


def render_ledger(ledger, current_account=None):
    read_at = datetime.fromisoformat(ledger["read_at"]).astimezone()
    names = {allowance["key"]: allowance["label"] for allowance in ledger["allowances"]}
    lines = [f"Allowances at {read_at:%a %b %-d, %-I:%M %p %Z}."
             + (f" This chat runs on {names[current_account]}." if current_account in names else "")]
    for allowance in ledger["allowances"]:
        lines.append("  " + _render_allowance(allowance))
    order = [names[key] for key in ledger["work_order"]]
    lines.append("Spend first for work: " + (", then ".join(order) if order else "nothing has room right now") + ".")
    if ledger["publishing_account"] in names:
        lines.append(f"The last {ledger['publishing_reserve_percent']}% of {names[ledger['publishing_account']]}'s "
                     f"weekly and {FIVE_HOUR} allowance is kept for artifact publishing.")
    has_estimate = any(quota["left_usd"] is not None for allowance in ledger["allowances"] for quota in allowance["quotas"])
    lines.append("Dollar figures are estimates at API list prices from this machine's saved chats." if has_estimate
                 else f"A dollar estimate appears once a limit has moved {MINIMUM_CALIBRATION_PERCENT_POINTS} points "
                      "while being watched.")
    if ledger["unpriced_models"]:
        lines.append("No price on file for: " + ", ".join(ledger["unpriced_models"]) + ".")
    return "\n".join(lines)


def _render_allowance(allowance):
    name = allowance["label"] + (f" ({allowance['plan']})" if allowance["plan"] else "")
    if allowance["problem"]:
        return f"{name}: {allowance['problem']}"
    started = [quota for quota in allowance["quotas"] if quota["used_percent"] or quota["refills_at"]]
    quotas = "; ".join(_render_quota(quota) for quota in started) or "unused"
    note = f" — {allowance['note']}" if allowance["note"] else ""
    return f"{name}: {quotas}{note}"


def _render_quota(quota):
    text = f"{quota['name']} {quota['used_percent']:g}% used"
    if quota["left_usd"] is not None:
        text += f", about ${quota['left_usd']:,.0f} left"
    if quota["refills_at"]:
        text += f", refills {datetime.fromisoformat(quota['refills_at']).astimezone():%a %b %-d %-I:%M %p}"
    return text


def _read_sources():
    codexbar = shutil.which("codexbar")
    commands = {
        "claude": ["cswap", "list", "--json"],
        "codex": [codexbar, "usage", "--provider", "codex", "--format", "json"],
        "antigravity": [codexbar, "usage", "--provider", "antigravity", "--format", "json"],
        "codex_cost": [codexbar, "cost", "--provider", "codex", "--format", "json"],
    }
    with ThreadPoolExecutor(max_workers=len(commands)) as pool:
        readings = {name: pool.submit(_read_source, command) for name, command in commands.items()}
        return {name: reading.result() for name, reading in readings.items()}


def _read_source(command):
    """Return the command's JSON, or a sentence saying why it is unavailable."""
    if command[0] is None:
        return "CodexBar's command-line tool is not installed"
    try:
        result = subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                timeout=SOURCE_TIMEOUT_SECONDS, env=_default_profile_environment())
        return json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        return "the usage lookup timed out"
    except (OSError, ValueError):
        return "the usage lookup failed"


def _default_profile_environment():
    """Inside a chat on an account's own profile, cswap reports that account as the active one.
    Without the profile setting it reports the default login, which is what the timeline tracks."""
    return {name: value for name, value in os.environ.items() if name != "CLAUDE_CONFIG_DIR"}


def _claude_allowances(snapshot, settings, history, messages, now):
    roles = {account["workspace"]: role for role, account in settings["accounts"].items()}
    rows = snapshot.get("accounts", []) if isinstance(snapshot, dict) else []
    found = {roles[row["organizationUuid"]]: row for row in rows if row["organizationUuid"] in roles}
    for role, account in settings["accounts"].items():
        row = found.get(role)
        if row is None:
            yield _allowance(role, "claude", label=account["name"],
                             problem=snapshot if isinstance(snapshot, str) else "missing from cswap list")
            continue
        standing = work_standing(dict(row, role=role), settings, now)
        usage = row.get("usage") or {}
        windows = [(scoped["name"], scoped) for scoped in usage.get("scoped", [])]
        windows += [(WEEKLY, usage.get("sevenDay")), (FIVE_HOUR, usage.get("fiveHour"))]
        quotas = [_claude_quota(name, window, row["number"], history, messages)
                  for name, window in windows if window and window.get("pct") is not None]
        yield _allowance(
            role, "claude", label=account["name"], plan=_plan_label(row.get("plan") or {}), quotas=quotas,
            account_number=row["number"],
            problem=None if row.get("usageStatus") == "ok" else "login or usage needs attention; run claude-task doctor",
            takes_work=standing.eligible, work_rank=list(standing.rank), note=standing.reason,
        )


def _claude_quota(name, window, account_number, history, messages):
    refills_at = _parse_time(window.get("resetsAt"))
    spent = None
    if refills_at:
        started_at = (refills_at - WINDOW_LENGTHS.get(name, WINDOW_LENGTHS[WEEKLY])).timestamp()
        model_family = "" if name in WINDOW_LENGTHS else name.casefold()
        spent = sum(message.usd or 0 for message in messages
                    if message.sent_at >= started_at and model_family in message.model
                    and _paying_account(history, message) == account_number)
    return _quota(name, window["pct"], refills_at, spent)


def _paying_account(history, message):
    if message.account_number != DEFAULT_LOGIN:
        return message.account_number
    earlier = [number for since, number in history["default_login"] if since <= message.sent_at]
    return earlier[-1] if earlier else None


def _record_default_login(history, snapshot, now):
    """The default profile's login can be changed at any time; remember which account held it when."""
    if not isinstance(snapshot, dict):
        return
    active = snapshot.get("activeAccountNumber")
    timeline = history["default_login"]
    if not timeline or timeline[-1][1] != active:
        timeline.append([now.timestamp(), active])


def _codex_allowance(usage, cost):
    if not isinstance(usage, list) or not usage:
        return _allowance(CODEX, CODEX, problem=usage if isinstance(usage, str) else "no usage reported")
    report = usage[0]
    labels = report.get("rateWindowLabels") or {}
    quotas = []
    for slot in ("primary", "secondary", "tertiary"):
        window = (report.get("usage") or {}).get(slot)
        if window:
            name = _window_name(window, labels.get(slot))
            quotas.append(_quota(name, window["usedPercent"], _parse_time(window.get("resetsAt")),
                                 _codex_spend(cost, window)))
    resets = (report.get("resetCredits") or {}).get("available") or 0
    expires = _parse_time((report.get("resetCredits") or {}).get("nextExpiresAt"))
    note = f"{resets} saved reset, expires {expires.astimezone():%b %-d}" if resets and expires else ""
    return _allowance(CODEX, CODEX, quotas=quotas, note=note,
                      takes_work=all(quota["used_percent"] < 100 for quota in quotas))


def _codex_spend(cost, window):
    """CodexBar prices Codex usage per local day, so a window's spend counts whole days."""
    refills_at = _parse_time(window.get("resetsAt"))
    if not isinstance(cost, list) or not cost or not refills_at:
        return None
    first_day = (refills_at - timedelta(minutes=window["windowMinutes"])).astimezone().date().isoformat()
    return sum(day["totalCost"] for day in cost[0].get("daily", []) if day["date"] >= first_day)


def _antigravity_allowance(usage, settings):
    if not isinstance(usage, list) or not usage:
        return _allowance(ANTIGRAVITY, ANTIGRAVITY, problem=usage if isinstance(usage, str) else "no usage reported")
    windows = (usage[0].get("usage") or {}).get("extraRateWindows") or []
    quotas = [_quota(window["title"], window["window"]["usedPercent"], _parse_time(window["window"].get("resetsAt")), None)
              for window in windows]
    takes_work = bool(settings.get("antigravity_takes_work"))
    return _allowance(ANTIGRAVITY, ANTIGRAVITY, quotas=quotas, takes_work=takes_work,
                      note="" if takes_work else "personal tasks only until work is allowed in accounts.json")


def _allowance(key, provider, **fields):
    return {"key": key, "label": OTHER_PROVIDER_NAMES.get(key), "provider": provider, "plan": "", "account_number": None,
            "quotas": [], "problem": None, "takes_work": False, "work_rank": [], "note": "", **fields}


def _quota(name, used_percent, refills_at, spent_usd):
    return {"name": name, "used_percent": used_percent, "refills_at": refills_at.isoformat() if refills_at else None,
            "spent_usd": spent_usd, "left_usd": None}


def _estimate_dollars_left(history, allowance, now):
    """Learn each quota's size from how many dollars moved its percentage, then price what is left."""
    for quota in allowance["quotas"]:
        size_key = f"{allowance['key']}/{quota['name']}"
        _learn_capacity(history, size_key, allowance["plan"], quota, now)
        capacity = history["capacity_usd"].get(size_key) or _same_plan_capacity(history, allowance, quota)
        if capacity:
            quota["left_usd"] = capacity["usd"] * (100 - quota["used_percent"]) / 100


def _learn_capacity(history, size_key, plan, quota, now):
    if quota["refills_at"] is None or quota["spent_usd"] is None:
        return
    reading = [quota["used_percent"], quota["spent_usd"]]
    window = history["windows"].get(size_key)
    if window is None or window["refills_at"] != quota["refills_at"] or quota["used_percent"] < window["first"][0]:
        history["windows"][size_key] = {"refills_at": quota["refills_at"], "first": reading}
        return
    percent_points = quota["used_percent"] - window["first"][0]
    dollars = quota["spent_usd"] - window["first"][1]
    known = history["capacity_usd"].get(size_key)
    is_stale = known and now - datetime.fromisoformat(known["learned_at"]) > CAPACITY_MAX_AGE
    if percent_points >= MINIMUM_CALIBRATION_PERCENT_POINTS and dollars > 0 and (
            not known or is_stale or percent_points >= known["percent_points"]):
        history["capacity_usd"][size_key] = {"usd": dollars / percent_points * 100, "percent_points": percent_points,
                                             "plan": plan, "learned_at": now.isoformat()}


def _same_plan_capacity(history, allowance, quota):
    if not allowance["plan"]:
        return None
    matches = [capacity for size_key, capacity in history["capacity_usd"].items()
               if capacity["plan"] == allowance["plan"] and size_key.endswith("/" + quota["name"])]
    return max(matches, key=lambda capacity: capacity["percent_points"], default=None)


def _work_order(allowances):
    claude = sorted((a for a in allowances if a["provider"] == "claude" and a["takes_work"]),
                    key=lambda a: a["work_rank"])
    others = [a for a in allowances if a["provider"] != "claude" and a["takes_work"] and not a["problem"]]
    return [allowance["key"] for allowance in (*claude, *others)]


def _scoped_quota(usage, model):
    return next((window for window in usage.get("scoped", []) if window["name"].casefold() == model.casefold()), {})


def _plan_label(plan):
    multiplier = re.search(r"(\d+x)$", plan.get("tier") or "")
    return " ".join(filter(None, [plan.get("label"), multiplier.group(1) if multiplier else ""]))


def _window_name(window, label):
    lengths = {int(length.total_seconds() // 60): name for name, length in WINDOW_LENGTHS.items()}
    return lengths.get(window.get("windowMinutes"), (label or "usage").lower())


def _parse_time(timestamp):
    if not timestamp:
        return None
    moment = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    nearest_minute = (moment + timedelta(seconds=30)).replace(second=0, microsecond=0)
    return nearest_minute if moment.timestamp() > 0 else None


def _read_json(path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return None


def _write_json(path, content):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        json.dump(content, stream)
    os.replace(stream.name, path)

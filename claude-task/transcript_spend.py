"""Price the Claude usage recorded in this machine's saved chats."""

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from saved_chats import DEFAULT_PROFILE, account_profiles_directory


SPEND_CACHE = Path.home() / ".cache/claude-task/transcript-spend.json"
SPEND_CACHE_SCHEMA = 2
RETENTION = timedelta(days=9)
DEFAULT_LOGIN = 0
CONVERSATION_ROW = b'{"parentUuid"'
ASSISTANT_ROW = b'"type":"assistant"'
TOKENS_PER_PRICE_UNIT = 1_000_000
FIVE_MINUTE_CACHE_WRITE_MULTIPLIER = 1.25
ONE_HOUR_CACHE_WRITE_MULTIPLIER = 2.0
FAST_MODE_MULTIPLIER = 2.0


@dataclass(frozen=True)
class ModelPrice:
    input_usd: float
    output_usd: float
    cache_read_usd: float


# Anthropic API list prices per million tokens. Claude Code's own per-session cost records
# reproduce exactly from these, so the totals here match what /cost reports.
API_LIST_PRICES = {
    "claude-fable-5-2": ModelPrice(8.00, 40.00, 0.20),
    "claude-opus-5-5": ModelPrice(4.00, 20.00, 0.20),
    "claude-sonnet-5-5": ModelPrice(2.00, 10.00, 0.10),
    "claude-haiku-5-5": ModelPrice(0.10, 0.50, 0.01),
}


@dataclass(frozen=True)
class PricedMessage:
    """One model response. `account_number` is the cswap slot whose profile saved it, or
    DEFAULT_LOGIN when the default profile did: that login changes, so the caller resolves it."""
    sent_at: float
    account_number: int
    model: str
    usd: float | None


def read_priced_messages(now):
    """Return every model response saved within the retention period, counted once."""
    oldest = (now - RETENTION).timestamp()
    cache = _read_cache()
    scanned = {}
    for transcript in _recent_transcripts(oldest):
        key = str(transcript)
        scanned[key] = _scan_transcript(transcript, cache.get(key), oldest)
    _write_cache(scanned)
    return _count_each_response_once(scanned)


def _recent_transcripts(oldest):
    for profile in (DEFAULT_PROFILE, *account_profiles_directory().glob("*")):
        for transcript in (profile / "projects").rglob("*.jsonl"):
            try:
                if transcript.stat().st_mtime >= oldest:
                    yield transcript
            except FileNotFoundError:
                continue  # Claude can remove old chats during the scan.


def _scan_transcript(transcript, previous, oldest):
    stat = transcript.stat()
    state = previous if previous and previous["offset"] <= stat.st_size else {"offset": 0, "messages": {}}
    state["created_at"] = getattr(stat, "st_birthtime", stat.st_ctime)
    with transcript.open("rb") as stream:
        stream.seek(state["offset"])
        for line in stream:
            if not line.endswith(b"\n"):
                break  # Claude is still writing this row; read it on the next scan.
            state["offset"] += len(line)
            _record_row(state["messages"], line)
    state["messages"] = {key: message for key, message in state["messages"].items() if message[0] >= oldest}
    return state


def _record_row(messages, line):
    if not line.startswith(CONVERSATION_ROW) or ASSISTANT_ROW not in line:
        return
    row = json.loads(line)
    message = row.get("message") or {}
    usage = message.get("usage")
    model = message.get("model") or ""
    if row.get("type") != "assistant" or not usage or not model.startswith("claude") or not row.get("timestamp"):
        return
    key = message.get("id") or row["uuid"]
    usd = _price(model, usage)
    earlier = messages.get(key)
    # One response is saved as several rows; the last carries its final output count.
    if earlier is None or (usd or 0) >= (earlier[2] or 0):
        messages[key] = [_epoch_seconds(row["timestamp"]), model, usd]


def _epoch_seconds(timestamp):
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()


def _price(model, usage):
    price = API_LIST_PRICES.get(model)
    if price is None:
        return None
    writes = usage.get("cache_creation") or {}
    five_minute_writes = writes.get("ephemeral_5m_input_tokens", usage.get("cache_creation_input_tokens", 0))
    one_hour_writes = writes.get("ephemeral_1h_input_tokens", 0)
    input_equivalent_tokens = (
        usage.get("input_tokens", 0)
        + five_minute_writes * FIVE_MINUTE_CACHE_WRITE_MULTIPLIER
        + one_hour_writes * ONE_HOUR_CACHE_WRITE_MULTIPLIER
    )
    usd = (
        input_equivalent_tokens * price.input_usd
        + usage.get("output_tokens", 0) * price.output_usd
        + usage.get("cache_read_input_tokens", 0) * price.cache_read_usd
    ) / TOKENS_PER_PRICE_UNIT
    return usd * (FAST_MODE_MULTIPLIER if usage.get("speed") == "fast" else 1)


def _count_each_response_once(scanned):
    """A resumed or moved chat copies its earlier responses into a new file, so the oldest
    file holding a response names the account that paid for it."""
    responses = {}
    for path, state in sorted(scanned.items(), key=lambda item: item[1]["created_at"]):
        account_number = _profile_account_number(Path(path))
        for key, (sent_at, model, usd) in state["messages"].items():
            responses.setdefault(key, PricedMessage(sent_at, account_number, model, usd))
    return list(responses.values())


def _profile_account_number(transcript):
    account_profiles = account_profiles_directory()
    if not transcript.is_relative_to(account_profiles):
        return DEFAULT_LOGIN
    profile_name = transcript.relative_to(account_profiles).parts[0]
    return int(profile_name.partition("-")[0])


def _read_cache():
    try:
        cache = json.loads(SPEND_CACHE.read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return cache["transcripts"] if cache.get("schema") == SPEND_CACHE_SCHEMA else {}


def _write_cache(scanned):
    SPEND_CACHE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=SPEND_CACHE.parent, delete=False) as cache:
        json.dump({"schema": SPEND_CACHE_SCHEMA, "transcripts": scanned}, cache)
    os.replace(cache.name, SPEND_CACHE)

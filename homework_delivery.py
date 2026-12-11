# ABOUTME: Queues original homework durably and delivers it to a private webhook.
# ABOUTME: Keeps dashboard delivery independent of the email seen-item ledger.

import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4
from zoneinfo import ZoneInfo

PRAGUE = ZoneInfo("Europe/Prague")
OUTBOX_SCHEMA = 2


def now():
    return datetime.now(PRAGUE)


def deadline_times(text, posted_at):
    """Resolve a source minute in the posting date's September–August school year."""
    match = re.fullmatch(
        r"\s*(?:to\s+)?(\d{1,2})\.\s*(\d{1,2})\."
        r"\s*(?:(\d{4})\s*)?,\s*(\d{1,2}):(\d{2})\s*",
        text,
    )
    if not match or posted_at is None or posted_at.tzinfo is None:
        raise ValueError("invalid-deadline")
    day, month, year, hour, minute = match.groups()
    posted_at = posted_at.astimezone(PRAGUE)
    if year is None:
        start_year = posted_at.year - (posted_at.month < 9)
        year = start_year + (int(month) < 9)
    due = datetime(int(year), int(month), int(day), int(hour), int(minute),
                   tzinfo=PRAGUE)
    # Reject nonexistent and ambiguous local minutes rather than inventing an offset.
    if (due.astimezone(timezone.utc).astimezone(PRAGUE) != due
            or due.utcoffset() != due.replace(fold=1).utcoffset()
            or due < posted_at):
        raise ValueError("invalid-deadline")
    expires = due + timedelta(minutes=1)
    if due.weekday() == 4 and due.hour == 23 and due.minute == 59:
        expires += timedelta(days=2)
    return due, expires


def assignment_packet(item, detail, discovered_at):
    query = parse_qs(urlsplit(item.get("url") or "").query)
    assignment_id = query.get("assignment", [""])[0]
    if (urlsplit(item.get("url") or "").path != "/assignments/detail"
            or not re.fullmatch(r"[0-9]+", assignment_id) or not detail):
        raise ValueError("invalid-assignment")
    due, expires = deadline_times(detail.get("Deadline", ""), item.get("timestamp"))
    packet = {
        "schema": 1,
        "assignment_id": assignment_id,
        "posted_at": item["timestamp"].astimezone(PRAGUE).isoformat(),
        "title": detail.get("name", item["title"]),
        "course": re.split(r"\s+[-—]\s+", detail.get("course_name", ""))[0].strip(),
        "instructions": detail.get("paragraphs", []),
        "deadline_text": detail["Deadline"],
        "due_at": due.isoformat(),
        "display_expires_at": expires.isoformat(),
    }
    packet["packet_id"] = hashlib.sha256(
        json.dumps(packet, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    packet["discovered_at"] = discovered_at.isoformat()
    return packet


def webhook_config(env):
    """Validate settings without exposing the private webhook address."""
    url = env.get("HOMEWORK_WEBHOOK_URL", "").strip()
    if not url:
        return None
    parsed = urlsplit(url)
    timeout = float(env.get("HOMEWORK_TIMEOUT", "15"))
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment
            or not re.fullmatch(r"/school/[A-Za-z0-9_-]{32,128}", parsed.path)
            or any(c.isspace() or ord(c) < 32 for c in url)
            or (parsed.port is not None and not 1 <= parsed.port <= 65535)
            or not math.isfinite(timeout) or not 1 <= timeout <= 120):
        raise ValueError("invalid-homework-config")
    return {"url": url, "timeout": timeout}


def atomic_save(path, state):
    temporary = path.with_name(f".{path.name}.{uuid4().hex}")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(state, output, ensure_ascii=False, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def transport(config, messages, timeout):
    """Bound all networking and response waits together in a disposable process."""
    if timeout <= 0:
        return [], "homework-timeout"
    try:
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--publish"],
            input=json.dumps({"config": config, "messages": messages}),
            text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout, check=True,
        )
        response = json.loads(result.stdout)
        return response["acked"], response["error"]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return [], "homework-unavailable"


def publish_batch(config, messages):
    """Run only in the bounded worker; never log exception text or settings."""
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = build_opener(ProxyHandler({}), NoRedirect())
    acked = []
    deadline = time.monotonic() + config["timeout"]
    try:
        for message in messages:
            if "expires_at" in message:
                if datetime.fromisoformat(message["expires_at"]) <= now():
                    acked.append(message["id"])
                    continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return acked, "homework-timeout"
            request = Request(
                config["url"],
                data=json.dumps({
                    "schema": 1, "kind": message["kind"], "payload": message["payload"],
                }, ensure_ascii=False, allow_nan=False).encode(),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with opener.open(request, timeout=remaining) as response:
                body = response.read(4097)
                receipt = json.loads(body) if len(body) <= 4096 else None
                if (response.status != 200 or len(body) > 4096
                        or not isinstance(receipt, dict) or set(receipt) != {"accepted"}
                        or receipt["accepted"] is not True):
                    return acked, "homework-delivery-failed"
            acked.append(message["id"])
        return acked, None
    except HTTPError as error:
        error.close()
        return acked, "homework-unavailable"
    except Exception:
        return acked, "homework-unavailable"


class HomeworkPublisher:
    def __init__(self, cookies_file, env=None):
        env = os.environ if env is None else env
        self.enabled = bool(env.get("HOMEWORK_WEBHOOK_URL", "").strip())
        self.errors = []
        self.config = None
        self.lock = None
        self.ready = False
        self.state_readable = False
        self.path = Path(cookies_file).parent / "homework-outbox.json"
        self.state = {
            "schema": OUTBOX_SCHEMA, "source_checked_at": None,
            "assignments": {}, "receipts": {},
        }
        if not self.enabled:
            return
        try:
            self.config = webhook_config(env)
            self.path = Path(env.get("HOMEWORK_OUTBOX_FILE") or self.path)
            if self.path.resolve() == Path(cookies_file).resolve():
                raise ValueError("invalid-outbox-path")
            destination = hashlib.sha256(self.config["url"].encode()).hexdigest()
            self.lock = self.path.with_suffix(".lock").open("a")
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if self.path.exists():
                with self.path.open(encoding="utf-8") as source:
                    state = json.load(source)
                if (state.get("schema") != OUTBOX_SCHEMA
                        or state.get("destination") != destination
                        or not isinstance(state.get("assignments"), dict)
                        or not isinstance(state.get("receipts"), dict)):
                    raise ValueError("invalid-outbox")
                checked_at = state["source_checked_at"]
                if checked_at is not None and datetime.fromisoformat(checked_at).tzinfo is None:
                    raise ValueError("invalid-outbox")
                for assignment_id, entry in state["assignments"].items():
                    packet = entry["packet"]
                    if (not re.fullmatch(r"[0-9]+", assignment_id)
                            or packet["assignment_id"] != assignment_id
                            or packet["schema"] != 1
                            or not re.fullmatch(r"[a-f0-9]{64}", packet["packet_id"])
                            or not all(isinstance(packet[field], str) for field in
                                       ("title", "course", "deadline_text"))
                            or not isinstance(packet["instructions"], list)
                            or not all(isinstance(value, str) for value in packet["instructions"])
                            or set(entry) != {"packet"}):
                        raise ValueError("invalid-outbox")
                    for field in ("posted_at", "discovered_at", "due_at", "display_expires_at"):
                        if datetime.fromisoformat(packet[field]).tzinfo is None:
                            raise ValueError("invalid-outbox")
                for assignment_id, receipt in state["receipts"].items():
                    if (not re.fullmatch(r"[0-9]+", assignment_id)
                            or set(receipt) != {"packet_id", "display_expires_at"}
                            or not re.fullmatch(r"[a-f0-9]{64}", receipt["packet_id"])
                            or datetime.fromisoformat(receipt["display_expires_at"]).tzinfo is None):
                        raise ValueError("invalid-outbox")
                self.state = state
            else:
                self.state["destination"] = destination
            self.state_readable = True
            self.ready = True
        except Exception:
            self.fail("homework-config-or-outbox-error")

    def fail(self, code):
        if code not in self.errors:
            self.errors.append(code)
            print(f"Warning: {code}.", file=sys.stderr)

    def save(self):
        try:
            atomic_save(self.path, self.state)
            return True
        except OSError:
            self.fail("homework-outbox-write-failed")
            self.ready = False
            return False

    def source_checked(self):
        if self.enabled:
            self.state["source_checked_at"] = now().isoformat()
            if self.ready:
                self.save()

    def enqueue(self, item, detail):
        if not self.enabled or item["type"] != "assignment":
            return True
        if not self.ready:
            return False
        try:
            packet = assignment_packet(item, detail, now())
        except (ValueError, TypeError, KeyError):
            self.fail("homework-assignment-invalid")
            return False
        assignment_id = packet["assignment_id"]
        previous = self.state["assignments"].get(assignment_id)
        if previous and previous["packet"]["packet_id"] == packet["packet_id"]:
            return True
        receipt = self.state["receipts"].get(assignment_id)
        if receipt and receipt["packet_id"] == packet["packet_id"]:
            return True
        self.state["assignments"][assignment_id] = {"packet": packet}
        if self.save():
            return True
        if previous is None:
            self.state["assignments"].pop(assignment_id)
        else:
            self.state["assignments"][assignment_id] = previous
        return False

    def finish(self, collector_failed=False):
        if not self.enabled:
            return
        try:
            if collector_failed:
                self.fail("collector-failed")
            if not self.config:
                return
            deadline = time.monotonic() + self.config["timeout"]
            messages = []
            if self.ready:
                active = {}
                for assignment_id, entry in self.state["assignments"].items():
                    packet = entry["packet"]
                    if datetime.fromisoformat(packet["display_expires_at"]) <= now():
                        continue
                    active[assignment_id] = entry
                    messages.append({
                        "id": assignment_id,
                        "kind": "assignment",
                        "payload": packet,
                        "expires_at": packet["display_expires_at"],
                    })
                self.state["assignments"] = active
                receipts = {
                    assignment_id: receipt for assignment_id, receipt in
                    self.state["receipts"].items()
                    if datetime.fromisoformat(receipt["display_expires_at"]) > now()
                }
                self.state["receipts"] = receipts
                pending_before_ack = dict(active)
                receipts_before_ack = dict(receipts)
                if messages:
                    acked, error = transport(self.config, messages,
                                             deadline - time.monotonic())
                    if error:
                        self.fail(error)
                    for assignment_id in acked:
                        packet = active.pop(assignment_id)["packet"]
                        if datetime.fromisoformat(packet["display_expires_at"]) > now():
                            receipts[assignment_id] = {
                                "packet_id": packet["packet_id"],
                                "display_expires_at": packet["display_expires_at"],
                            }
                if not self.save():
                    self.state["assignments"] = pending_before_ack
                    self.state["receipts"] = receipts_before_ack
            pending = len(self.state["assignments"]) if self.state_readable else None
            oldest_pending_at = None
            if self.state_readable:
                oldest_pending_at = min(
                    (entry["packet"]["discovered_at"]
                     for entry in self.state["assignments"].values()),
                    key=datetime.fromisoformat, default=None,
                )
            status = {
                "schema": 1, "state": "error" if self.errors else "ok",
                "source_checked_at": self.state.get("source_checked_at"),
                "generated_at": now().isoformat(), "outbox_pending": pending,
                "oldest_pending_at": oldest_pending_at,
            }
            if self.errors:
                status["error"] = ", ".join(self.errors)
            _, error = transport(self.config, [{
                "id": "status", "kind": "school_status",
                "payload": status,
            }], deadline - time.monotonic())
            if error:
                self.fail(error)
        except Exception:
            self.fail("homework-outbox-error")
        finally:
            if self.lock:
                self.lock.close()


if __name__ == "__main__":
    try:
        request = json.load(sys.stdin)
        acked, error = publish_batch(request["config"], request["messages"])
        print(json.dumps({"acked": acked, "error": error}))
    except Exception:
        print(json.dumps({"acked": [], "error": "homework-unavailable"}))

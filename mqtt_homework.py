# ABOUTME: Queues original homework durably and publishes retained MQTT 5 packets.
# ABOUTME: Keeps broker delivery independent of the email seen-item ledger.

import fcntl
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

PRAGUE = ZoneInfo("Europe/Prague")
OUTBOX_SCHEMA = 2


def now():
    return datetime.now(PRAGUE)


def deadline_times(text, posted_at):
    """Resolve a source minute in the posting date's August–July school year."""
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
        start_year = posted_at.year - (posted_at.month < 8)
        year = start_year + (int(month) < 8)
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


def mqtt_config(env):
    """Validate all enabled settings without importing the optional client."""
    host = env.get("MQTT_HOST", "").strip()
    if not host:
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if (len(host) > 253 or not all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in host.rstrip(".").encode("idna").decode("ascii").split(".")
        )):
            raise ValueError("invalid-mqtt-config")
    tls = env.get("MQTT_TLS", "false").lower()
    if tls not in ("true", "false"):
        raise ValueError("invalid-mqtt-config")
    tls = tls == "true"
    root = env.get("MQTT_TOPIC_ROOT", "kindle-dashboard/v1")
    if (not root or root.startswith(("/", "$")) or root.endswith("/")
            or "//" in root or any(ord(c) < 32 or ord(c) == 127 or c in "+#" for c in root)
            or len(root.encode()) > 65000):
        raise ValueError("invalid-mqtt-config")
    port = int(env.get("MQTT_PORT", "8883" if tls else "1883"))
    timeout = float(env.get("MQTT_TIMEOUT", "15"))
    if not 1 <= port <= 65535 or not math.isfinite(timeout) or not 1 <= timeout <= 120:
        raise ValueError("invalid-mqtt-config")
    user, password = env.get("MQTT_USERNAME", ""), env.get("MQTT_PASSWORD", "")
    client_id = env.get("MQTT_CLIENT_ID", "")
    ca, cert, key = (env.get(name, "") for name in
                     ("MQTT_CA_FILE", "MQTT_CERT_FILE", "MQTT_KEY_FILE"))
    if ((password and not user) or bool(cert) != bool(key)
            or ((ca or cert or key) and not tls)
            or any(ord(c) < 32 for c in client_id) or len(client_id.encode()) > 65535
            or "\x00" in user or "\x00" in password
            or len(user.encode()) > 65535 or len(password.encode()) > 65535):
        raise ValueError("invalid-mqtt-config")
    return dict(host=host, port=port, root=root, timeout=timeout, tls=tls,
                username=user, password=password, ca=ca, cert=cert, key=key,
                client_id=client_id)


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
    """Bound DNS, TCP, TLS and PUBACK waits together in a disposable process."""
    if timeout <= 0:
        return [], "mqtt-timeout"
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
        return [], "mqtt-unavailable"


def publish_batch(config, messages):
    """Run only in the bounded worker; never log exception text or settings."""
    import paho.mqtt.client as mqtt
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.properties import Properties

    acked = []
    connected = threading.Event()
    rejected = set()
    connect_failed = []
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv5,
                         client_id=config["client_id"])
    client.connect_timeout = config["timeout"]

    def on_connect(client, userdata, flags, reason, properties):
        if reason.is_failure:
            connect_failed.append(True)
        connected.set()

    def on_publish(client, userdata, mid, reason, properties):
        if reason.is_failure:
            rejected.add(mid)

    client.on_connect = on_connect
    client.on_publish = on_publish
    if config["username"]:
        client.username_pw_set(config["username"], config["password"] or None)
    if config["tls"]:
        client.tls_set(ca_certs=config["ca"] or None,
                       certfile=config["cert"] or None, keyfile=config["key"] or None)
    try:
        client.connect(config["host"], config["port"], keepalive=30)
        client.loop_start()
        if not connected.wait(config["timeout"]) or connect_failed:
            return acked, "mqtt-connect-failed"
        for message in messages:
            properties = Properties(PacketTypes.PUBLISH)
            if "expires_at" in message:
                remaining = (
                    datetime.fromisoformat(message["expires_at"]).astimezone(timezone.utc)
                    - now().astimezone(timezone.utc)
                ).total_seconds()
                if remaining <= 0:
                    acked.append(message["id"])
                    continue
                properties.MessageExpiryInterval = math.ceil(remaining)
            info = client.publish(
                message["topic"], json.dumps(message["payload"], ensure_ascii=False),
                qos=1, retain=True, properties=properties,
            )
            info.wait_for_publish(timeout=config["timeout"])
            if (info.rc != mqtt.MQTT_ERR_SUCCESS or not info.is_published()
                    or info.mid in rejected):
                return acked, "mqtt-publish-failed"
            acked.append(message["id"])
        return acked, None
    except Exception:
        return acked, "mqtt-unavailable"
    finally:
        client.disconnect()
        client.loop_stop()


class HomeworkPublisher:
    def __init__(self, cookies_file, env=None):
        env = os.environ if env is None else env
        self.enabled = bool(env.get("MQTT_HOST", "").strip())
        self.errors = []
        self.config = None
        self.lock = None
        self.ready = False
        self.state_readable = False
        self.path = Path(cookies_file).parent / "mqtt-outbox.json"
        self.state = {
            "schema": OUTBOX_SCHEMA, "source_checked_at": None,
            "assignments": {}, "receipts": {},
        }
        if not self.enabled:
            return
        try:
            self.config = mqtt_config(env)
            self.path = Path(env.get("MQTT_OUTBOX_FILE") or self.path)
            if self.path.resolve() == Path(cookies_file).resolve():
                raise ValueError("invalid-outbox-path")
            destination = {key: self.config[key] for key in ("host", "port", "root")}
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
            self.fail("mqtt-config-or-outbox-error")

    def fail(self, code):
        if code not in self.errors:
            self.errors.append(code)
            print(f"Warning: {code}.", file=sys.stderr)

    def save(self):
        try:
            atomic_save(self.path, self.state)
            return True
        except OSError:
            self.fail("mqtt-outbox-write-failed")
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
            self.fail("mqtt-assignment-invalid")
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
                        "topic": f'{self.config["root"]}/assignments/{assignment_id}',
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
                "id": "status", "topic": f'{self.config["root"]}/school/status',
                "payload": status,
            }], deadline - time.monotonic())
            if error:
                self.fail(error)
        except Exception:
            self.fail("mqtt-outbox-error")
        finally:
            if self.lock:
                self.lock.close()


if __name__ == "__main__":
    try:
        request = json.load(sys.stdin)
        acked, error = publish_batch(request["config"], request["messages"])
        print(json.dumps({"acked": acked, "error": error}))
    except Exception:
        print(json.dumps({"acked": [], "error": "mqtt-unavailable"}))

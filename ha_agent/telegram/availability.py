"""Курсор Telegram, підписки й фонові перевірки Home Assistant."""

import json
import logging
import time
from datetime import datetime
from math import isfinite
from pathlib import Path
from threading import Event, Lock
from zoneinfo import ZoneInfo

from .. import ha_client
from ..config import Settings
from . import alerts

logger = logging.getLogger(__name__)


def _valid_timestamp(value):
    return type(value) in (int, float) and isfinite(value) and value >= 0


def _validate_rules(rules):
    if not isinstance(rules, dict):
        raise ValueError
    for user, entries in rules.items():
        if str(int(user)) != user or not isinstance(entries, list):
            raise ValueError
        seen = set()
        for rule in entries:
            if (
                not alerts.valid_rule(rule)
                or type(rule.get("active", False)) is not bool
                or not _valid_timestamp(rule.get("since", 0))
                or not _valid_timestamp(rule.get("last_sent", 0))
                or (rule["kind"], rule["key"]) in seen
            ):
                raise ValueError
            seen.add((rule["kind"], rule["key"]))


def _load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.setdefault("users", {}), dict):
            raise ValueError
        if ("last" in data or "at" in data) and (
            type(data.get("last")) is not int
            or data["last"] < 0
            or not _valid_timestamp(data.get("at"))
        ):
            raise ValueError
        for user, entry in data["users"].items():
            if (
                str(int(user)) != user
                or not isinstance(entry, dict)
                or entry.get("mode") not in ("on", "quiet")
                or (entry.get("since") is not None and not _valid_timestamp(entry["since"]))
            ):
                raise ValueError
        _validate_rules(data.get("rules", {}))
        return data
    except FileNotFoundError:
        return {"users": {}}
    except (ValueError, OverflowError):
        raise RuntimeError(
            f"Пошкоджено файл стану Telegram {path}. Відновіть його з резервної копії "
            "з актуальним номером останньої події перед запуском."
        ) from None


class Availability:
    def __init__(self, settings: Settings, path: Path):
        self.settings = settings
        self.path = path
        self.lock = Lock()
        self.stop = Event()
        self.failures = 0
        self.data = _load_state(path)
        self.users = self.data["users"]
        self.zone = ZoneInfo(settings.home_timezone)

    def _save(self, data):
        self.path.parent.mkdir(exist_ok=True, parents=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(data), encoding="utf-8")
        temp.replace(self.path)

    def accept(self, update_id: int) -> bool:
        # Telegram can restart numbering after a week of inactivity.
        with self.lock:
            if (
                update_id <= self.data.get("last", -1)
                and time.time() - self.data.get("at", 0) < 604800
            ):
                return False
            updated = dict(self.data, last=update_id, at=time.time())
            self._save(updated)
            self.data = updated
            return True

    def mode(self, chat_id: int) -> str:
        with self.lock:
            return self.users.get(str(chat_id), {}).get("mode", "off")

    def subscribe(self, chat_id: int, mode: str) -> None:
        with self.lock:
            users = self.users.copy()
            key = str(chat_id)
            if mode == "off":
                users.pop(key, None)
            else:
                users[key] = dict(users.get(key, {}), mode=mode)
            self._save(dict(self.data, users=users))
            self.data["users"] = self.users = users

    def rules(self, chat_id):
        with self.lock:
            return [r.copy() for r in self.data.get("rules", {}).get(str(chat_id), [])]

    def configure(self, chat_id, kind, key, value):
        user = str(chat_id)
        with self.lock:
            rules = self.data.get("rules", {}).copy()
            entries = [r for r in rules.get(user, []) if (r["kind"], r["key"]) != (kind, key)]
            if value is not None:
                rule = {"kind": kind, "key": key, "value": value}
                if not alerts.valid_rule(rule):
                    raise ValueError("Некоректне правило сповіщень.")
                entries.append(rule)
            if entries:
                rules[user] = entries
            else:
                rules.pop(user, None)
            updated = dict(self.data, rules=rules)
            self._save(updated)
            self.data = updated

    def check_devices(self, bot):
        with self.lock:
            targets = [
                (user, rule)
                for user, entries in self.data.get("rules", {}).items()
                if int(user) in bot.allowed_user_ids
                for rule in entries
            ]
        if not targets:
            return
        try:
            snapshot = ha_client.get_states(self.settings)
        except ha_client.HomeAssistantError:
            return
        if not isinstance(snapshot, list) or not all(
            isinstance(s, dict)
            and isinstance(s.get("entity_id"), str)
            and isinstance(s.get("state"), str)
            and isinstance(s.get("attributes", {}), dict)
            for s in snapshot
        ):
            return
        states = {s["entity_id"]: s for s in snapshot}
        if not states:
            return
        now = time.time()
        for user, rule in targets:
            if self.stop.is_set():
                return
            self._check_rule(bot, user, rule, states, now)

    def _check_rule(self, bot, user, rule, states, now):
        updated, text = alerts.transition(rule, states.get(rule["key"], {}), now)
        if updated == rule:
            return
        with self.lock:
            if not any(r is rule for r in self.data["rules"].get(user, [])):
                return
        if text:
            silent = self.mode(int(user)) == "quiet" and not 8 <= datetime.now(self.zone).hour < 22
            try:
                alerts.deliver(bot, self.settings, int(user), rule, text, states, silent)
            except RuntimeError:
                logger.warning("Не вдалося доставити сповіщення про пристрій.")
                return
        with self.lock:
            if any(r is rule for r in self.data["rules"].get(user, [])):
                rule.clear()
                rule.update(updated)
                self._save(self.data)

    def check(self, bot) -> None:
        with self.lock:
            targets = [user for user in self.users if int(user) in bot.allowed_user_ids]
        if not targets:
            self.failures = 0
            return
        try:
            ha_client.check_api_connection(self.settings)
        except ha_client.HomeAssistantError as exc:
            self.failures += 1
            if self.failures < 2:
                return
            error = str(exc) or "Помилка API Home Assistant."
        else:
            self.failures = 0
            error = None
        for user in targets:
            if self.stop.is_set():
                return
            self._notify(bot, user, error)

    def _notify(self, bot, user, error):
        with self.lock:
            subscription = self.users.get(user)
            if subscription is None or bool(subscription.get("since")) == bool(error):
                return
            since = subscription.get("since")
            silent = subscription["mode"] == "quiet" and not 8 <= datetime.now(self.zone).hour < 22
        now = time.time()
        if error:
            text = f"🔴 Агент утратив доступ до Home Assistant. {error}"
        else:
            minutes = max(0, int((now - since) / 60))
            text = f"🟢 Доступ до Home Assistant відновлено. Минуло приблизно {minutes} хв після сповіщення."
        try:
            bot.send_message(int(user), text, silent=silent)
        except RuntimeError:
            logger.warning("Не вдалося надіслати сповіщення про доступність HA.")
            return
        with self.lock:
            if self.users.get(user) is subscription:
                subscription["since"] = now if error else None
                self._save(self.data)

    def run(self, bot) -> None:
        next_api = next_devices = 0
        while not self.stop.is_set():
            try:
                now = time.monotonic()
                if now >= next_api:
                    next_api = now + 60
                    self.check(bot)
                with self.lock:
                    fast = any(
                        r["kind"] in ("motion", "power", "leak")
                        for user, entries in self.data.get("rules", {}).items()
                        if int(user) in bot.allowed_user_ids
                        for r in entries
                    )
                if fast or now >= next_devices:
                    next_devices = now + 60
                    self.check_devices(bot)
            except (OSError, ValueError):
                logger.error("Помилка перевірки сповіщень Home Assistant.")
            self.stop.wait(5)

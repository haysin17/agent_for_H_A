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
        quiet = data.get("quiet", [])
        if not isinstance(quiet, list) or any(
            not isinstance(u, str) or str(int(u)) != u for u in quiet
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
            if entry["mode"] == "quiet":
                entry["mode"] = "on"
                data.setdefault("quiet", []).append(user)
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
        self._pending = None
        self.zone = ZoneInfo(settings.home_timezone)

    def _save(self, data):
        self.path.parent.mkdir(exist_ok=True, parents=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(data), encoding="utf-8")
        temp.replace(self.path)

    @property
    def _current(self):
        return self._pending or self.data

    def _commit(self, *, background=False, **changes):
        updated = dict(self._current, **changes)
        try:
            self._save(updated)
        except OSError:
            if not background:
                raise
            # Повторюємо запис стану, бо повідомлення вже могло бути доставлене.
            if self._pending is None:
                logger.error("Не вдалося зберегти стан сповіщень. Запис буде повторено.")
            self._pending = updated
        else:
            self.data = updated
            self._pending = None

    def _retry_save(self):
        if self._pending is not None:
            self._commit(background=True)

    def accept(self, update_id: int) -> bool:
        # Telegram can restart numbering after a week of inactivity.
        with self.lock:
            if (
                update_id <= self.data.get("last", -1)
                and time.time() - self.data.get("at", 0) < 604800
            ):
                return False
            self._commit(last=update_id, at=time.time())
            return True

    def mode(self, chat_id: int) -> str:
        with self.lock:
            return "on" if str(chat_id) in self.data["users"] else "off"

    def quiet(self, chat_id):
        with self.lock:
            return str(chat_id) in self.data.get("quiet", [])

    def set_quiet(self, chat_id, enabled):
        with self.lock:
            quiet = set(self.data.get("quiet", []))
            if enabled:
                quiet.add(str(chat_id))
            else:
                quiet.discard(str(chat_id))
            self._commit(quiet=sorted(quiet))

    def _silent(self, user):
        return user in self.data.get("quiet", []) and not 8 <= datetime.now(self.zone).hour < 22

    def subscribe(self, chat_id: int, mode: str) -> None:
        if mode not in ("on", "off"):
            raise ValueError("Некоректний режим підписки.")
        with self.lock:
            users = self._current["users"].copy()
            key = str(chat_id)
            if (key in users) == (mode == "on"):
                return
            if mode == "off":
                del users[key]
            else:
                users[key] = {"mode": "on"}
            self._commit(users=users)

    def rules(self, chat_id):
        with self.lock:
            return [r.copy() for r in self.data.get("rules", {}).get(str(chat_id), [])]

    def configure(self, chat_id, kind, key, value):
        user = str(chat_id)
        with self.lock:
            rules = self._current.get("rules", {}).copy()
            entries = [r for r in rules.get(user, []) if (r["kind"], r["key"]) != (kind, key)]
            if value is not None:
                rule = {"kind": kind, "key": key, "value": value}
                if not alerts.valid_rule(rule):
                    raise ValueError("Некоректне правило сповіщень.")
                if any(
                    r["kind"] == kind and r["key"] == key and r["value"] == value
                    for r in rules.get(user, [])
                ):
                    return
                entries.append(rule)
            if entries:
                rules[user] = entries
            else:
                rules.pop(user, None)
            self._commit(rules=rules)

    def check_devices(self, bot):
        with self.lock:
            self._retry_save()
            targets = [
                (user, rule)
                for user, entries in self._current.get("rules", {}).items()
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
            if not any(r is rule for r in self._current["rules"].get(user, [])):
                return
            silent = self._silent(user)
        if text:
            try:
                alerts.deliver(bot, self.settings, int(user), rule, text, states, silent)
            except RuntimeError:
                logger.warning("Не вдалося доставити сповіщення про пристрій.")
                return
        with self.lock:
            rules = self._current["rules"].copy()
            if any(r is rule for r in rules.get(user, [])):
                rules[user] = [updated if r is rule else r for r in rules[user]]
                self._commit(background=True, rules=rules)

    def check(self, bot) -> None:
        with self.lock:
            self._retry_save()
            targets = [user for user in self._current["users"] if int(user) in bot.allowed_user_ids]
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
            subscription = self._current["users"].get(user)
            if subscription is None or (subscription.get("since") is not None) == bool(error):
                return
            since = subscription.get("since")
            silent = self._silent(user)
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
            users = self._current["users"].copy()
            if users.get(user) is subscription:
                users[user] = dict(subscription, since=now if error else None)
                self._commit(background=True, users=users)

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

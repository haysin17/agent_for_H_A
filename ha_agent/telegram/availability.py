"""Per-bot update cursor and opt-in Home Assistant availability alerts."""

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

logger = logging.getLogger(__name__)


def _valid_timestamp(value):
    return type(value) in (int, float) and isfinite(value) and value >= 0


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
        while not self.stop.is_set():
            try:
                self.check(bot)
            except (OSError, ValueError):
                logger.error("Помилка перевірки доступності Home Assistant.")
            self.stop.wait(60)

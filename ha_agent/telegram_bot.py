import json
import logging
import re
import signal
import time
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Lock, Thread, current_thread, main_thread

import httpx
from ollama import Client

from .agent import run_agent
from .config import Settings
from .ha_client import HomeAssistantError
from .telegram import DeliveryUnknown, menu, voice
from .telegram.availability import Availability
from .telegram.dialog import Dialog
from .tools import Attachment

logger = logging.getLogger(__name__)


def _format_exception_for_log(exc, settings):
    details = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    for secret in (
        settings.telegram_bot_token,
        settings.ollama_key,
        settings.ha_token,
    ):
        if secret:
            details = details.replace(secret, "[REDACTED]")
    return details.rstrip()


class TelegramBot:
    def __init__(self, token, allowed_user_ids, poll_timeout=25):
        if not token:
            raise RuntimeError("Задай змінну середовища TELEGRAM_BOT_TOKEN.")
        if not allowed_user_ids:
            raise RuntimeError("Задай TELEGRAM_ALLOWED_USER_IDS зі своїм Telegram user ID.")
        self.token = token
        self.api_url = f"https://api.telegram.org/bot{token}"
        self.allowed_user_ids = allowed_user_ids
        self.poll_timeout = poll_timeout
        self.offset = None
        self.pending_updates = deque()
        self.http = httpx.Client()

    def _api_call(self, method, payload=None, files=None, timeout=35):
        try:
            response = self.http.post(
                f"{self.api_url}/{method}",
                json=payload if files is None else None,
                data=payload if files is not None else None,
                files=files,
                timeout=timeout,
            )
        except (httpx.HTTPError, ValueError) as exc:
            # Текст винятку може містити URL з токеном бота.
            message = f"Telegram API {method} ({type(exc).__name__})."
            if isinstance(exc, httpx.TransportError) and not isinstance(
                exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
            ):
                raise DeliveryUnknown(message) from None
            raise RuntimeError(message) from None
        if not response.is_success:
            error = DeliveryUnknown if response.status_code >= 500 else RuntimeError
            raise error(f"Telegram API {method} (HTTP {response.status_code}).")
        try:
            result = response.json()
        except ValueError:
            raise DeliveryUnknown(f"Telegram API {method} повернув некоректний JSON.") from None
        if not isinstance(result, dict) or type(result.get("ok")) is not bool:
            raise DeliveryUnknown(f"Telegram API {method} повернув некоректну відповідь.")
        if not result["ok"]:
            raise RuntimeError(f"Telegram API відхилив запит {method}.")
        return result.get("result")

    def send_message(
        self, chat_id: int, text: str, reply_markup: dict | None = None, *, silent: bool = False
    ) -> dict:
        text = str(text or "Не вдалося отримати відповідь.")
        result = None
        while text:
            chunk, text = text[:4096], text[4096:]
            payload = {"chat_id": chat_id, "text": chunk}
            if silent:
                payload["disable_notification"] = True
            if reply_markup is not None and not text:
                payload["reply_markup"] = reply_markup
            result = self._api_call("sendMessage", payload)
        return result

    def send_attachment(
        self, chat_id: int, attachment: Attachment, reply_markup=None, *, silent=False
    ) -> dict:
        is_photo = attachment.media_type in {"image/jpeg", "image/png"}
        method = "sendPhoto" if is_photo else "sendDocument"
        field = "photo" if is_photo else "document"
        payload = {"chat_id": chat_id, "caption": attachment.caption}
        if silent:
            payload["disable_notification"] = "true"
        if reply_markup:
            payload["reply_markup"] = json.dumps(reply_markup)
        if attachment.protect_content:
            payload["protect_content"] = "true"
        with BytesIO(attachment.content) as file:
            return self._api_call(
                method,
                payload,
                files={
                    field: (
                        attachment.filename,
                        file,
                        attachment.media_type,
                    ),
                },
            )

    def _fetch_updates(self, timeout=None):
        if timeout is None:
            timeout = self.poll_timeout
        payload = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if self.offset is not None:
            payload["offset"] = self.offset
        updates = self._api_call("getUpdates", payload, timeout=timeout + 10)
        if updates:
            self.offset = max(update["update_id"] for update in updates) + 1
        return updates or []

    def next_update(self) -> dict | None:
        if self.pending_updates:
            return self.pending_updates.popleft()
        updates = self._fetch_updates()
        if not updates:
            return None
        self.pending_updates.extend(updates[1:])
        return updates[0]


class TelegramRuntime:
    def __init__(self, bot: TelegramBot, settings: Settings, client: Client, monitor: Availability):
        self.bot = bot
        self.settings = settings
        self.client = client
        self.monitor = monitor
        self.started = time.monotonic()
        self.active = 0
        self.lock = Lock()
        self.chats = {}
        self.workers = {}
        self.jobs = {}
        self.replies = ThreadPoolExecutor(max_workers=2)

    def _dialog(self, chat_id, user_id):
        key = (chat_id, user_id)
        if key not in self.chats:
            self.chats[key] = Dialog(self.bot, chat_id, user_id)
            self.workers[key] = ThreadPoolExecutor(max_workers=1)
            self.jobs[key] = []
        return self.chats[key]

    def _ack(self, query, accepted):
        try:
            self.bot._api_call(
                "answerCallbackQuery",
                {
                    "callback_query_id": query["id"],
                    "text": "Прийнято" if accepted else "Кнопка неактивна. Відкрий /menu.",
                },
                timeout=5,
            )
        except RuntimeError:
            logger.warning("Telegram не прийняв відповідь на кнопку.")

    def dispatch(self, update: dict):
        query = update.get("callback_query")
        message = (query or update).get("message") or {}
        user_id = (query or message).get("from", {}).get("id")
        chat = message.get("chat", {})
        if (
            user_id not in self.bot.allowed_user_ids
            or chat.get("type") != "private"
            or not chat.get("id")
        ):
            return
        cancel = (
            not query and (message.get("text") or "").strip().split("@", 1)[0].lower() == "/cancel"
        )
        try:
            if not self.monitor.accept(update["update_id"]):
                return
        except OSError:
            logger.error("Не вдалося зберегти номер Telegram-події.")
            if not cancel:
                return
        key = (chat["id"], user_id)
        dialog = self._dialog(*key)
        action = None
        if query:
            action = dialog.click(query)
            self.replies.submit(self._ack, query, action is not None)
            if not action:
                return
        elif cancel:
            dialog.reset_pending()
            for job in self.jobs[key]:
                job.cancel()
            self.replies.submit(
                self._reply,
                dialog,
                "Запит і чергу скасовано. Уже надіслані команди не можна відкликати.",
            )
            return
        self.jobs[key] = [job for job in self.jobs[key] if not job.done()]
        if len(self.jobs[key]) >= 8:
            self.replies.submit(
                self._reply, dialog, "Черга заповнена. Зачекай або скористайся /cancel."
            )
            return
        job = self.workers[key].submit(self._process, dialog, dialog.cancel, message, action)
        self.jobs[key].append(job)

    def _reply(self, dialog, text):
        try:
            self.bot.send_message(dialog.chat_id, text)
        except RuntimeError:
            logger.warning("Помилка надсилання відповіді Telegram.")

    def _process(self, dialog, cancel, message, action):
        if cancel.is_set():
            return
        with self.lock:
            self.active += 1
        try:
            self._handle(dialog, cancel, message, action)
        except (HomeAssistantError, menu.MenuError, voice.VoiceError) as exc:
            if not cancel.is_set():
                self._reply(dialog, str(exc))
        except Exception as exc:  # noqa: BLE001 - one failed request must not stop other chats
            logger.error(
                "Помилка обробки повідомлення Telegram: %s",
                _format_exception_for_log(exc, self.settings),
            )
            if not cancel.is_set():
                self._reply(
                    dialog, "Не вдалося обробити запит. Перед повтором перевір стан пристрою."
                )
        finally:
            with self.lock:
                self.active -= 1

    def _handle(self, dialog, cancel, message, action):
        target, dialog.temperature_choice = dialog.temperature_choice, None
        text = (message.get("text") or "").strip()
        note = message.get("voice")
        ctx = dialog.context(self.settings, cancel, voice=bool(note), menu=bool(action))
        if not action and text.startswith("/"):
            action = (text.split(maxsplit=1)[0].split("@", 1)[0][1:].lower(),)
            if action[0] in {"device", "devices", "plot", "write", "vision", "thermostats"}:
                action = ("help",)
        if action:
            return menu.show(self, dialog, ctx, action)
        if note:
            text = voice.transcribe(self.bot, note, self.settings)
        if not text or cancel.is_set():
            return
        if (
            target is not None
            and time.monotonic() < dialog.expires
            and re.fullmatch(r"термостат(?:\s+(?:у|в|на)\s+[а-яіїєґ’' -]+)?[.!]?", text.casefold())
        ):
            return menu.show(self, dialog, ctx, ("thermostats", target))
        return self._ask(dialog, ctx, text)

    def _ask(self, dialog, ctx, text):
        cancel = ctx.cancel
        history = dialog.history.copy()
        try:
            answer = run_agent(
                text,
                history,
                self.client,
                self.settings,
                context=ctx,
                attachment_callback=dialog.attach,
            )
        except (httpx.TransportError, ConnectionError, TimeoutError) as exc:
            logger.warning("Збій зв’язку з Ollama (%s).", type(exc).__name__)
            hint = (
                "Команду вже намагалися надіслати. Перед повтором перевір стан пристрою."
                if ctx.attempted_writes
                else "Перевір /status. Без Ollama доступні /temperature та інші команди /menu."
            )
            if not cancel.is_set() and not ctx.reported_result:
                self._reply(dialog, f"Немає відповіді від Ollama. {hint}")
            return
        if not cancel.is_set():
            dialog.history = history
            if ctx.temperature_choice is not None:
                return menu.show(self, dialog, ctx, ("thermostats", ctx.temperature_choice))
            if not ctx.reported_result or ctx.reported_result != answer:
                dialog.send(answer)

    def close(self):
        self.monitor.stop.set()
        for dialog in self.chats.values():
            dialog.reset_pending()
        for worker in self.workers.values():
            worker.shutdown(cancel_futures=True)
        self.replies.shutdown(cancel_futures=True)


def _terminate(signum, frame):
    raise SystemExit(0)


def run_telegram_bot(settings: Settings, client: Client) -> None:
    bot = TelegramBot(
        settings.telegram_bot_token, settings.telegram_user_ids, settings.telegram_poll_timeout
    )
    bot_id = settings.telegram_bot_token.partition(":")[0]
    if not bot_id.isdigit():
        raise RuntimeError("Перевір формат TELEGRAM_BOT_TOKEN.")
    monitor = Availability(settings, settings.state_dir / f"telegram-{bot_id}.json")
    runtime = TelegramRuntime(bot, settings, client, monitor)
    watcher = Thread(target=monitor.run, args=(bot,), name="ha-availability")
    watcher.start()
    logger.info("Telegram-бот агента запущений.")
    previous = None
    try:
        if current_thread() is main_thread():
            previous = signal.signal(signal.SIGTERM, _terminate)
        polling_failed = False
        while True:
            try:
                update = bot.next_update()
            except RuntimeError as exc:
                polling_failed = True
                logger.warning("Помилка опитування Telegram. %s Повтор через 5 с.", exc)
                time.sleep(5)
                continue
            if polling_failed:
                logger.info("Опитування Telegram відновлено.")
                polling_failed = False
            if update:
                try:
                    runtime.dispatch(update)
                except RuntimeError as exc:
                    logger.warning("Помилка обробки події Telegram (%s).", type(exc).__name__)
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
        runtime.close()
        watcher.join()
        bot.http.close()

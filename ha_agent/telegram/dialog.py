import logging
import secrets
from dataclasses import dataclass, field
from threading import Event, Lock
from time import monotonic

from ..tools import Attachment, ToolContext

logger = logging.getLogger(__name__)

HVAC_LABELS = {"heat": "Нагрів", "auto": "Авто", "off": "Вимкнено"}


@dataclass
class Question:
    done: Event = field(default_factory=Event)
    approved: bool = False
    deadline: float = 0
    message_id: int = 0


class Dialog:
    """One worker owns the history. Only the poller resolves or cancels a question."""

    def __init__(self, bot, chat_id: int, user_id: int):
        self.bot = bot
        self.chat_id = chat_id
        self.user_id = user_id
        self.history = []
        self.lock = Lock()
        self.cancel = Event()
        self.running = self.cancel
        self.buttons = {}
        self.message_id = None
        self.expires = 0
        self.question = None

    def reset_pending(self):
        with self.lock:
            self.cancel.set()
            self.cancel = Event()
            self.buttons.clear()
            if self.question:
                self.question.done.set()

    def attach(self, attachment):
        if not self.running.is_set():
            self.bot.send_attachment(self.chat_id, attachment)

    def send(self, text: str | Attachment, rows=(), *, question=None):
        if self.running.is_set():
            return None
        if not rows:
            if isinstance(text, Attachment):
                return self.attach(text)
            return self.bot.send_message(self.chat_id, text)
        buttons = {}
        keyboard = []
        for row in rows:
            keys = []
            for label, action in row:
                if isinstance(action, str):
                    keys.append({"text": label[:64], "url": action})
                    continue
                token = secrets.token_urlsafe(12)
                buttons[token] = action
                keys.append({"text": label[:64], "callback_data": token})
            keyboard.append(keys)
        send = self.bot.send_attachment if isinstance(text, Attachment) else self.bot.send_message
        message = send(self.chat_id, text, {"inline_keyboard": keyboard})
        if question:
            question.message_id = message["message_id"]
        with self.lock:
            if self.running.is_set():
                return None
            self.message_id = message["message_id"]
            self.expires = monotonic() + (180 if question else 900)
            self.buttons = buttons
            self.question = question
            if question:
                question.deadline = self.expires

    def click(self, query: dict):
        message = query.get("message", {})
        with self.lock:
            if (
                query.get("from", {}).get("id") != self.user_id
                or message.get("chat", {}).get("id") != self.chat_id
                or message.get("message_id") != self.message_id
                or monotonic() >= self.expires
                or query.get("data") not in self.buttons
            ):
                return None
            choice = self.buttons[query["data"]]
            self.buttons.clear()
            if self.question:
                self.question.approved = choice is True
                self.question.done.set()
                return ()
            return choice

    def edit(self, message_id, text):
        try:
            self.bot._api_call(
                "editMessageText",
                {
                    "chat_id": self.chat_id,
                    "message_id": message_id,
                    "text": text,
                    "reply_markup": {"inline_keyboard": []},
                },
            )
        except RuntimeError:
            logger.warning("Не вдалося оновити повідомлення Telegram.")

    def confirm(self, context: ToolContext, domain, service, key, data, name):
        state = context.read_state(key)
        attrs = state.get("attributes") or {}
        action = {
            "toggle": "Перемкнути",
            "turn_on": "Увімкнути",
            "turn_off": "Вимкнути",
            "set_temperature": "Змінити задану температуру",
            "set_hvac_mode": "Змінити режим термостата",
        }[service]
        details = f"{action} · {name[:150]} ({key})"
        area = context.areas.metadata(key).get("area")
        if area:
            details += f"\nКімната · {area}"
        if "hvac_mode" in data:
            current = state.get("state", "—")
            details += (
                f"\nРежим · {HVAC_LABELS.get(current, current)} → {HVAC_LABELS[data['hvac_mode']]}"
            )
        elif "temperature" in data:
            unit = attrs.get("temperature_unit", "")
            details += f"\nЗараз {attrs.get('current_temperature', '—')} {unit}\nЗадано {attrs.get('temperature', '—')} → {data['temperature']} {unit}"
        elif "brightness_pct" in data:
            details += f"\nЯскравість {data['brightness_pct']} %"
        else:
            details += f"\nПоточний стан {state.get('state', '—')}"
        question = Question()
        self.send(
            "⚠️ Підтвердити дію?\n" + details + "\nЧас на відповідь — 180 с.",
            [[("✅ Підтвердити", True), ("❌ Скасувати", False)]],
            question=question,
        )
        if not context.cancel.is_set():
            question.done.wait(max(0, question.deadline - monotonic()))
        with self.lock:
            self.buttons.clear()
            self.question = None
            approved = question.approved and not context.cancel.is_set()
        if approved:
            context.result_callback = lambda result: self.edit(
                question.message_id, f"{result_text(result)}\n{details}"
            )
        else:
            reason = (
                "Скасовано" if question.done.is_set() or context.cancel.is_set() else "Час минув"
            )
            if question.message_id:
                self.edit(question.message_id, f"{reason}. Дію не виконано.\n{details}")
        return approved

    def context(self, settings, cancel, voice=False):
        self.running = cancel
        ctx = ToolContext(settings, cancel=cancel, confirm_all=voice)
        ctx.confirmation_callback = lambda *args: self.confirm(ctx, *args)
        return ctx


def result_text(result: dict) -> str:
    if result.get("error"):
        return result["error"]
    if result.get("confirmed") is True:
        return "✅ Home Assistant підтвердив потрібний стан."
    return "Команду прийнято, потрібний стан поки не підтверджено."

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
        self.replace_id = None
        self.temperature_choice = None

    def reset_pending(self):
        with self.lock:
            self.cancel.set()
            self.cancel = Event()
            self.temperature_choice = None
            self.buttons.clear()
            if self.question:
                self.question.done.set()

    def attach(self, attachment):
        if not self.running.is_set():
            self.bot.send_attachment(self.chat_id, attachment)

    def send(self, text: str | Attachment, rows=(), *, question=None):
        if self.running.is_set():
            return None
        send = self.bot.send_attachment if isinstance(text, Attachment) else self.bot.send_message
        if not rows:
            return send(self.chat_id, text)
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
        markup = {"inline_keyboard": keyboard}
        replace_id, self.replace_id = self.replace_id, None
        if replace_id and self.edit(replace_id, text, markup):
            message = {"message_id": replace_id}
        else:
            message = send(self.chat_id, text, markup)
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

    def edit(self, message_id, text, markup=None):
        try:
            self.bot._api_call(
                "editMessageText",
                {
                    "chat_id": self.chat_id,
                    "message_id": message_id,
                    "text": text,
                    "reply_markup": markup or {"inline_keyboard": []},
                },
            )
            return True
        except RuntimeError:
            logger.warning("Не вдалося оновити повідомлення Telegram.")
            return False

    def _details(self, context, service, key, data, name, state):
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
            details += f"\nСтан до команди · {state.get('state', '—')}"
        return details

    def confirm(self, context: ToolContext, domain, service, key, data, name, *, menu=False):
        state = context.read_state(key)
        details = self._details(context, service, key, data, name, state)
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
        if approved and menu:
            self.replace_id = question.message_id
        elif approved:

            def report(result):
                text = f"{result_text(result)}\n{details}"
                if result.get("confirmed") and "temperature" in data:
                    unit = (state.get("attributes") or {}).get("temperature_unit", "")
                    status = "уже встановлено" if result.get("changed") is False else "задано"
                    text = f"✅ {name} · {status} {data['temperature']} {unit}".rstrip()
                if not self.edit(question.message_id, text):
                    self.send(text)
                context.reported_result = text

            context.result_callback = report
        else:
            reason = (
                "Скасовано" if question.done.is_set() or context.cancel.is_set() else "Час минув"
            )
            if question.message_id:
                self.edit(question.message_id, f"{reason}. Дію не виконано.\n{details}")
        return approved

    def context(self, settings, cancel, voice=False, menu=False):
        self.running = cancel
        self.replace_id = None
        ctx = ToolContext(
            settings, cancel=cancel, confirm_all=voice, verification_delays=(1, 2, 3, 4)
        )
        ctx.confirmation_callback = lambda *args: self.confirm(ctx, *args, menu=menu)
        return ctx


def result_text(result: dict) -> str:
    if result.get("error"):
        return result["error"]
    if result.get("confirmed") is True:
        return (
            "✅ Потрібний стан уже встановлено."
            if result.get("changed") is False
            else "✅ Виконано."
        )
    return "⚠️ Виконання команди не підтверджено. Перевір стан пристрою."

"""Decode Telegram voice notes in memory, using an optional local Whisper model."""

import logging
import re
from functools import lru_cache
from io import BytesIO
from threading import Lock
from time import monotonic, perf_counter

import httpx

from .. import ha_client
from ..config import CONTROL_DOMAINS, Settings
from ..tools.entities import is_temperature_state

logger = logging.getLogger(__name__)


class VoiceError(ValueError):
    pass


MAX_BYTES = 5 * 1024 * 1024
MAX_SECONDS = 60
_model_lock = Lock()


_HOME_PROMPT = (
    "Розумний дім. Яка погода? Яка температура? У вітальні, на кухні, у спальні, "
    "у ванній, у дитячій. Увімкни чи вимкни світло. Опалення, термостат, тепла підлога."
)


@lru_cache(maxsize=1)
def _device_names(settings: Settings, _quarter_hour: int) -> str:
    # Cache only vocabulary. Device state must be read afresh after transcription.
    try:
        states = ha_client.get_states(settings)
    except (ha_client.HomeAssistantError, ValueError):
        return ""
    if not isinstance(states, list):
        return ""
    names = []
    for state in states:
        if not isinstance(state, dict) or not isinstance(state.get("attributes"), dict):
            continue
        domain = str(state.get("entity_id", "")).partition(".")[0]
        if domain not in CONTROL_DOMAINS and not (
            domain == "sensor" and is_temperature_state(state)
        ):
            continue
        name = state["attributes"].get("friendly_name")
        if not isinstance(name, str) or not re.fullmatch(
            r"[а-яіїєґ'’ -]{2,32}", name, re.IGNORECASE
        ):
            continue
        name = " ".join(name.lower().split())
        if name and name not in names and len(", ".join([*names, name])) <= 110:
            names.append(name)
    return ", ".join(names)


@lru_cache(maxsize=1)
def _model(name: str):
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise VoiceError("Для голосу встанови залежності з requirements-voice.txt.") from exc
    return WhisperModel(
        name, device="cpu", compute_type="int8", cpu_threads=2 if name == "small" else 0
    )


def _download(bot, voice: dict) -> BytesIO:
    if not 0 < voice.get("duration", 0) <= MAX_SECONDS or voice.get("file_size", 0) > MAX_BYTES:
        raise VoiceError("Надішли голосове до 60 секунд і 5 МіБ.")
    file = bot._api_call("getFile", {"file_id": voice["file_id"]})
    path = file.get("file_path", "")
    if file.get("file_size", 0) > MAX_BYTES or not re.fullmatch(r"[\w/-]+\.\w+", path):
        raise VoiceError("Неприпустимий файл голосового повідомлення.")
    audio = BytesIO()
    try:
        with bot.http.stream(
            "GET",
            f"https://api.telegram.org/file/bot{bot.token}/{path}",
            timeout=httpx.Timeout(20, connect=5),
            follow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise VoiceError("Telegram не повернув аудіо.")
            for chunk in response.iter_bytes(65536):
                if audio.tell() + len(chunk) > MAX_BYTES:
                    raise VoiceError("Завелике аудіо. Максимум 5 МіБ.")
                audio.write(chunk)
    except httpx.RequestError:
        raise VoiceError("Не вдалося отримати аудіо з Telegram.") from None
    audio.seek(0)
    return audio


def transcribe(bot, voice: dict, settings: Settings) -> str:
    model = settings.voice_model
    if not model:
        raise VoiceError("Голосове керування вимкнено. Надішли текст.")
    with _download(bot, voice) as audio, _model_lock:
        options = {}
        if model == "small":
            options = {
                "initial_prompt": _HOME_PROMPT,
                "hotwords": _device_names(settings, int(monotonic() // 900)),
                "beam_size": 2,
                "temperature": 0.0,
                "without_timestamps": True,
            }
        recognizer = _model(model)
        start = perf_counter()
        segments, info = recognizer.transcribe(audio, language="uk", vad_filter=True, **options)
        if info.duration > MAX_SECONDS + 0.5:
            raise VoiceError("Голосове повідомлення перевищує 60 секунд.")
        text = " ".join(segment.text.strip() for segment in segments).strip()
        logger.info("Розпізнавання %.1f с аудіо за %.2f с", info.duration, perf_counter() - start)
    if not text or len(text) > 3000:
        raise VoiceError("Не вдалося розпізнати запит. Спробуй коротше повідомлення.")
    return text

import re
from threading import BoundedSemaphore

import httpx
from ollama import RequestError, ResponseError

from . import ha_client
from .config import is_valid_entity_id
from .prompts import VISION
from .tools.camera import camera_available

MODEL_SLOTS = BoundedSemaphore(2)


def camera_question(text):
    text = text.casefold()
    if not re.search(r"\bкамер|\bcamera\.", text):
        return False
    if re.search(
        r"\b(?:не\s+(?:аналіз|проаналіз|опис|передав|надсил|показ|див|роби)|без аналізу|стан\b|статус\b|налаштування\b|список\b|перелік\b)",
        text,
    ):
        return False
    return bool(
        re.search(
            r"\b(?:(?:проаналізуй|опиши|розпізнай)\s+(?:фото|знім|зображення|кадр)|"
            r"проаналізуй (?:усі |всі )?камер|що (?:зараз )?(?:видно|бачиш|показує|відбувається)|"
            r"кого видно|чи (?:є|видно) (?:хтось|люди|людина|авто|машина)|подивись на камер|подивися на камер)",
            text,
        )
    )


def _select_cameras(ctx, text):
    cameras = [
        s
        for s in ctx.states()
        if is_valid_entity_id(s.get("entity_id")) and s["entity_id"].startswith("camera.")
    ]
    text = text.casefold().replace("’", "'")
    ids = set(re.findall(r"\bcamera\.[a-z0-9_]+\b", text))
    if ids:
        selected = [s for s in cameras if s["entity_id"] in ids]
        return selected if len(selected) == len(ids) else []
    if re.search(r"\b(?:усі|всі|усіх|всіх|усіма|всіма)\s+(?:працюючих |активних )?камер", text):
        if re.search(r"\b(?:крім|окрім|без|тільки|лише|за винятком)\b", text):
            return []
        return [s for s in cameras if camera_available(s.get("state"))]
    matches = []
    for state in cameras:
        name = (state.get("attributes") or {}).get("friendly_name") or ""
        name = name.casefold().replace("’", "'")
        if name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text):
            matches.append(state)
    return matches if len(matches) == 1 else []


def describe_cameras(client, ctx, question, key=None):
    if not ctx.settings.vision_model:
        return "Аналіз камер вимкнено. Вкажи OLLAMA_VISION_MODEL і перезапусти агента."
    if ctx.cancel.is_set():
        return "Запит скасовано."
    try:
        cameras = [ctx.read_state(key)] if key else _select_cameras(ctx, question)
    except ha_client.HomeAssistantError as exc:
        return str(exc)
    if not cameras or not cameras[0]:
        return "Уточни точну назву або ID камери. Список доступний у /cameras."
    answers = []
    for camera in cameras:
        if ctx.cancel.is_set():
            return "Запит скасовано."
        name = (camera.get("attributes") or {}).get("friendly_name") or camera["entity_id"]
        try:
            answer = _describe(client, ctx, camera, question)
        except ha_client.HomeAssistantError as exc:
            answer = str(exc)
        except (RequestError, ResponseError, ValueError):
            answer = "Перевір, чи OLLAMA_VISION_MODEL встановлена та підтримує зображення."
        except (httpx.TransportError, ConnectionError, TimeoutError):
            return "\n\n".join([*answers, "Немає відповіді від Ollama. Аналіз зупинено."])
        answers.append(f"📷 {name}\n{answer}")
    return "\n\n".join(answers)


def _describe(client, ctx, camera, question):
    if not camera_available(camera.get("state")):
        return "Камера вимкнена або недоступна."
    try:
        _, image = ha_client.get_camera_image(ctx.settings, camera["entity_id"])
    except ValueError:
        return "Не вдалося отримати знімок. Перевір ID камери в Home Assistant."
    with MODEL_SLOTS:
        if ctx.cancel.is_set():
            return "Запит скасовано."
        response = client.chat(
            model=ctx.settings.vision_model,
            messages=[
                {"role": "system", "content": VISION},
                {"role": "user", "content": question, "images": [image]},
            ],
            options={"temperature": 0, "num_predict": 384},
        )
    return (response.message.content or "").strip() or "Модель не повернула опис кадру."

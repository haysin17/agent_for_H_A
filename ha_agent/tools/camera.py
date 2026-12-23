import re
from datetime import datetime
from zoneinfo import ZoneInfo

from .. import ha_client
from .registry import Attachment, ToolContext, tool


def camera_available(state):
    return state not in (None, "unavailable", "unknown", "off")


def camera_photo(settings, key, caption):
    media_type, image = ha_client.get_camera_image(settings, key)
    extension = "jpg" if media_type == "image/jpeg" else "png"
    now = datetime.now(ZoneInfo(settings.home_timezone))
    return Attachment(
        f"{key}.{extension}",
        media_type,
        image,
        f"{caption}\nОтримано о {now:%H:%M:%S}",
        protect_content=True,
    )


def _photo_requested(text):
    text = text.casefold()
    if re.search(
        r"\b(?:без\s+фото|не\s+(?:надсил|надсила|відправ|показ|покаж|роби|треба|потріб|скид|фотограф))",
        text,
    ):
        return False
    return bool(
        re.search(r"\b(?:фото|сфотограф|знімок|знімк|знімоч|кадр|скрін|snapshot|photo)", text)
    )


@tool(
    "send_camera_snapshots",
    "Надіслати фото з однієї або кількох камер у поточний чат Telegram. Передай точні ID з list_entities для camera.",
    {
        "entity_ids": {
            "type": "array",
            "items": {"type": "string", "pattern": r"^camera\.[a-z0-9_]+$"},
            "minItems": 1,
            "maxItems": 100,
            "uniqueItems": True,
        }
    },
    ["entity_ids"],
)
def send_camera_snapshots(entity_ids: list[str], *, context: ToolContext) -> dict:
    if context.attachment_callback is None:
        return {"error": "Знімки можна отримати в Telegram через /cameras."}
    if not _photo_requested(context.user_text):
        return {"error": "Для надсилання потрібен запит на фото."}
    sent, failed = [], {}
    for key in entity_ids:
        if context.cancel.is_set():
            break
        if key in context.attempted_snapshots:
            failed[key] = "Повторну спробу пропущено."
            continue
        context.attempted_snapshots.add(key)
        try:
            state = context.read_state(key)
            if not state or not camera_available(state.get("state")):
                failed[key] = "Камера вимкнена або недоступна."
                continue
            name = (state.get("attributes") or {}).get("friendly_name") or key
            photo = camera_photo(context.settings, key, f"📷 {name[:100]}\n{key}")
            if context.cancel.is_set():
                break
            context.attachment_callback(photo)
            sent.append(key)
        except ha_client.HomeAssistantError as exc:
            failed[key] = str(exc)
        except RuntimeError:
            failed[key] = "Telegram не підтвердив надсилання."
    return {"sent": sent, "failed": failed}

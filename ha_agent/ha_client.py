import atexit
import json
import logging
from contextlib import closing
from datetime import datetime
from threading import Lock
from time import monotonic
from urllib.parse import quote, urlsplit

import httpx
import websocket

from .areas import Areas
from .config import Settings, is_valid_entity_id

_http = httpx.Client()
atexit.register(_http.close)
_area_lock = Lock()
_area_cache = None
MAX_CAMERA_BYTES = 10_000_000


class HomeAssistantError(RuntimeError):
    def __init__(self, error_code, message):
        super().__init__(message)
        self.error_code = error_code


class HomeAssistantUnavailable(HomeAssistantError):
    def __init__(self, message):
        super().__init__("home_assistant_unavailable", message)


class HomeAssistantAPIError(HomeAssistantError):
    pass


def _headers(settings: Settings):
    return {"Authorization": f"Bearer {settings.ha_token}"}


def _receive(ws, expected):
    message = json.loads(ws.recv())
    if not isinstance(message, dict) or message.get("type") != expected:
        raise ValueError
    return message


def _read_areas(settings: Settings) -> Areas:
    url = urlsplit(settings.ha_url)
    scheme = {"http": "ws", "https": "wss"}[url.scheme]
    endpoint = url._replace(scheme=scheme, path=url.path.rstrip("/") + "/api/websocket").geturl()
    with closing(
        websocket.create_connection(
            endpoint, timeout=min(3, settings.ha_timeout), redirect_limit=0, suppress_origin=True
        )
    ) as ws:
        _receive(ws, "auth_required")
        ws.send(json.dumps({"type": "auth", "access_token": settings.ha_token}))
        _receive(ws, "auth_ok")
        registries = []
        for number, kind in enumerate(("area", "device", "entity"), 1):
            ws.send(json.dumps({"id": number, "type": f"config/{kind}_registry/list"}))
            reply = _receive(ws, "result")
            if reply.get("id") != number or reply.get("success") is not True:
                raise ValueError
            rows = reply["result"]
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError
            registries.append(rows)
    return Areas(*registries)


def get_areas(settings: Settings) -> Areas:
    global _area_cache
    if not settings.ha_token:
        return Areas()
    key = (settings.ha_url, settings.ha_token)
    with _area_lock:
        if _area_cache is not None:
            owner, expires, areas = _area_cache
            if owner == key and monotonic() < expires:
                return areas
        try:
            areas = _read_areas(settings)
            ttl = 300
        except (OSError, websocket.WebSocketException, ValueError, TypeError, KeyError):
            logging.getLogger(__name__).warning(
                "Реєстр кімнат HA недоступний. Пошук за назвами та ID сутностей."
            )
            areas, ttl = Areas(), 30
        _area_cache = (key, monotonic() + ttl, areas)
        return areas


def _request(request_function, *args, **kwargs):
    try:
        return request_function(*args, **kwargs)
    except httpx.RequestError as exc:
        raise HomeAssistantUnavailable("Немає зв'язку з Home Assistant.") from exc


def _raise_for_status(response):
    if response.is_success:
        return

    status_code = response.status_code
    if status_code in {502, 503, 504}:
        raise HomeAssistantUnavailable("Home Assistant тимчасово недоступний.")

    errors = {
        401: (
            "home_assistant_auth_failed",
            "Home Assistant відхилив токен доступу.",
        ),
        400: (
            "home_assistant_bad_request",
            "Home Assistant відхилив некоректний запит.",
        ),
        500: (
            "home_assistant_server_error",
            "Внутрішня помилка Home Assistant.",
        ),
    }
    error_code, message = errors.get(
        status_code,
        ("home_assistant_http_error", f"Помилка Home Assistant (HTTP {status_code})."),
    )
    raise HomeAssistantAPIError(error_code, message)


def get_states(settings: Settings) -> list[dict]:
    response = _request(
        _http.get,
        f"{settings.ha_url}/api/states",
        headers=_headers(settings),
        timeout=settings.ha_timeout,
    )
    _raise_for_status(response)
    return response.json()


def check_api_connection(settings: Settings) -> None:
    response = _request(
        _http.get,
        f"{settings.ha_url}/api/",
        headers=_headers(settings),
        timeout=settings.ha_timeout,
    )
    _raise_for_status(response)
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if (
        response.status_code != 200
        or not isinstance(payload, dict)
        or payload.get("message") != "API running."
    ):
        raise HomeAssistantUnavailable("Не отримано очікуваної відповіді API Home Assistant.")


def get_state(settings: Settings, entity_id: str) -> dict | None:
    response = _request(
        _http.get,
        f"{settings.ha_url}/api/states/{quote(entity_id, safe='')}",
        headers=_headers(settings),
        timeout=settings.ha_timeout,
    )
    if response.status_code == 404:
        return None
    _raise_for_status(response)
    return response.json()


def get_camera_image(settings: Settings, entity_id: str) -> tuple[str, bytes]:
    if not is_valid_entity_id(entity_id) or not entity_id.startswith("camera."):
        raise ValueError("Некоректний ID камери.")
    image = bytearray()
    try:
        with _http.stream(
            "GET",
            f"{settings.ha_url}/api/camera_proxy/{entity_id}",
            headers=_headers(settings),
            timeout=settings.ha_timeout,
            follow_redirects=False,
        ) as response:
            _raise_for_status(response)
            media_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
            signature = {"image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG\r\n\x1a\n"}.get(
                media_type
            )
            if not signature:
                raise HomeAssistantAPIError("camera_format", "Камера не повернула JPEG або PNG.")
            for chunk in response.iter_bytes(65536):
                if len(image) + len(chunk) > MAX_CAMERA_BYTES:
                    raise HomeAssistantAPIError(
                        "camera_size", "Знімок завеликий для Telegram (понад 10 МБ)."
                    )
                image.extend(chunk)
    except httpx.RequestError:
        raise HomeAssistantUnavailable("Не вдалося завантажити знімок із Home Assistant.") from None
    if not image.startswith(signature):
        raise HomeAssistantAPIError("camera_format", "Камера повернула некоректне зображення.")
    return media_type, bytes(image)


def get_history(
    settings: Settings, entity_id: str, start: datetime, end: datetime
) -> list[list[dict]]:
    response = _request(
        _http.get,
        f"{settings.ha_url}/api/history/period/{quote(start.isoformat(), safe='')}",
        headers=_headers(settings),
        params={
            "filter_entity_id": entity_id,
            "end_time": end.isoformat(),
            "significant_changes_only": 0,
        },
        timeout=settings.ha_history_timeout,
    )
    _raise_for_status(response)
    return response.json()


def call_service(
    settings: Settings,
    domain: str,
    service: str,
    data: dict,
    return_response: bool = False,
) -> list[dict] | dict | None:
    params = {"return_response": ""} if return_response else None
    response = _request(
        _http.post,
        f"{settings.ha_url}/api/services/{quote(domain, safe='')}/{quote(service, safe='')}",
        headers=_headers(settings),
        json=data,
        params=params,
        timeout=(settings.ha_history_timeout if return_response else settings.ha_timeout),
    )
    _raise_for_status(response)
    if not response.content:
        return None
    return response.json()

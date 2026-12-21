import atexit
from datetime import datetime
from urllib.parse import quote

import httpx

from .config import Settings

_http = httpx.Client()
atexit.register(_http.close)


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

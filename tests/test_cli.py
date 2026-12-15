from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from ha_agent import __main__ as cli
from ha_agent.__main__ import cli_confirm
from ha_agent.config import Settings


@pytest.mark.parametrize(
    "answer,expected",
    [("y", True), ("n", False), ("", False)],
)
def test_cli_confirmation_callback_interprets_input(monkeypatch, answer, expected):
    def fake_input(prompt):
        assert "підтвердження" in prompt
        return answer

    monkeypatch.setattr("builtins.input", fake_input)

    assert (
        cli_confirm(
            "switch",
            "turn_on",
            "switch.heater",
            {},
            "Обігрівач",
        )
        is expected
    )


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("timeout"),
        ConnectionError(),
        cli.ResponseError("secret", 404),
        cli.RequestError("secret"),
    ],
)
def test_cli_continues_after_connection_failure(monkeypatch, capsys, failure):
    settings = Settings(ollama_host="http://local", ollama_key="test", ha_token="test")
    monkeypatch.setattr(Settings, "from_env", lambda: settings)
    prompts = iter(["перший запит", "другий запит", ""])
    monkeypatch.setattr("builtins.input", lambda _: next(prompts))
    with patch.object(cli, "build_client") as build:
        chat = build.return_value.chat
        chat.side_effect = [
            failure,
            SimpleNamespace(message=SimpleNamespace(content="Друга відповідь", tool_calls=[])),
        ]
        cli.main()

    output = capsys.readouterr().out
    assert "Ollama" in output
    assert "secret" not in output
    assert "Друга відповідь" in output
    assert [call.kwargs["messages"][1]["content"] for call in chat.call_args_list] == [
        "перший запит",
        "другий запит",
    ]


@pytest.mark.parametrize("end", [EOFError(), "\ufeff", ""])
def test_cli_closed_or_empty_input_exits_without_request(end):
    settings = Settings(ollama_host="http://local", ollama_key="test", ha_token="test")
    with (
        patch.object(Settings, "from_env", return_value=settings),
        patch.object(cli, "build_client") as build,
        patch("builtins.input", side_effect=[end]),
    ):
        cli.main()
        build.return_value.chat.assert_not_called()

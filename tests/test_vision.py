from unittest.mock import Mock, patch

import httpx
import pytest

from ha_agent import ha_client
from ha_agent.agent import run_agent
from ha_agent.config import Settings
from ha_agent.vision import camera_question

DOOR = {"entity_id": "camera.door", "state": "idle", "attributes": {"friendly_name": "Вхід"}}
VISION = Settings(vision_model="vision")


@pytest.mark.parametrize(
    "text",
    [
        "Покажи фото з камери Вхід",
        "Опиши стан камер",
        "Не аналізуй кадр камери Вхід",
        "Які камери працюють?",
    ],
)
def test_no_image_analysis(text):
    assert not camera_question(text)


def test_analysis_has_no_history_or_control_tools():
    client = Mock()
    client.chat.return_value.message.content = "Видно велосипед."
    history = [{"role": "user", "content": "private"}]
    with (
        patch.object(ha_client, "get_states", return_value=[DOOR]),
        patch.object(ha_client, "get_camera_image", return_value=("image/jpeg", b"frame")) as get,
        patch.object(ha_client, "call_service") as post,
    ):
        answer = run_agent("Що видно на камері Вхід?", history, client, VISION)
    assert "велосипед" in answer
    get.assert_called_once_with(VISION, "camera.door")
    post.assert_not_called()
    args = client.chat.call_args.kwargs
    assert args["model"] == "vision" and "tools" not in args
    assert args["messages"][-1]["images"] == [b"frame"]
    assert "private" not in str(args) and len(history) == 1


def test_invalid_camera_does_not_blame_vision_model():
    client = Mock()
    with (
        patch.object(ha_client, "get_states", return_value=[DOOR]),
        patch.object(ha_client, "get_camera_image", side_effect=ValueError("private")),
    ):
        answer = run_agent("Що видно на камері Вхід?", [], client, VISION)
    assert "ID камери" in answer and "OLLAMA" not in answer and "private" not in answer
    client.chat.assert_not_called()


def test_disabled_and_ambiguous_do_not_capture():
    client = Mock()
    with (
        patch.object(
            ha_client, "get_states", return_value=[DOOR, dict(DOOR, entity_id="camera.other")]
        ) as states,
        patch.object(ha_client, "get_camera_image") as get,
    ):
        question = "Проаналізуй кадр камери Вхід"
        assert "вимкнено" in run_agent(question, [], client, Settings())
        states.assert_not_called()
        assert "Уточни" in run_agent(question, [], client, VISION)
    get.assert_not_called()
    client.chat.assert_not_called()


def test_all_cameras_skip_off_and_keep_partial_results():
    client = Mock()
    client.chat.side_effect = httpx.ReadTimeout("private")
    states = [
        DOOR,
        dict(DOOR, entity_id="camera.off", state="off"),
        dict(DOOR, entity_id="camera.two"),
    ]
    with (
        patch.object(ha_client, "get_states", return_value=states),
        patch.object(
            ha_client,
            "get_camera_image",
            side_effect=[ha_client.HomeAssistantUnavailable("offline"), ("image/png", b"image")],
        ) as get,
    ):
        answer = run_agent("Опиши, що видно на всіх камерах", [], client, VISION)
    assert [c.args[1] for c in get.call_args_list] == ["camera.door", "camera.two"]
    assert "offline" in answer and "Ollama" in answer and "private" not in answer

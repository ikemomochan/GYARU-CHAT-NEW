from dataclasses import replace
from types import SimpleNamespace

from fastapi.testclient import TestClient

import app.main as main
from app.core.llm import LanguageModelRateLimitError
from app.core.rate_limit import SlidingWindowRateLimiter
from app.schemas import ChatResponse


class FakeChatService:
    def __init__(self) -> None:
        self.reset_calls = []
        self.closed = False

    def reset_session(self, user_id: str, conversation_id: str) -> None:
        self.reset_calls.append((user_id, conversation_id))

    def close(self) -> None:
        self.closed = True

    async def reply(self, _request) -> ChatResponse:
        return ChatResponse(
            reply="返事",
            recalled_memories=0,
            retrieved_examples=0,
        )


class FakeServiceGetter:
    def __init__(self, service: FakeChatService) -> None:
        self.service = service

    def __call__(self) -> FakeChatService:
        return self.service

    def cache_info(self):
        return SimpleNamespace(currsize=1)

    def cache_clear(self) -> None:
        pass


class RateLimitedChatService(FakeChatService):
    async def reply(self, _request):
        raise LanguageModelRateLimitError


def test_ui_and_public_config_are_available_without_api_key(monkeypatch) -> None:
    monkeypatch.setattr(
        main,
        "settings",
        replace(
            main.settings,
            openai_api_key="",
            reset_state_on_start=False,
        ),
    )
    main.get_chat_service.cache_clear()
    with TestClient(main.app) as client:
        index = client.get("/")
        config = client.get("/api/config")

    assert index.status_code == 200
    assert "りりめろ" in index.text
    assert '<div class="bubble">あーし、おしゃべり系ギャルのりりめろ💖いっぱい話そー</div>' in index.text
    assert 'href="/static/style.css?' in index.text
    assert 'src="/static/app.js?' in index.text
    assert "Meet りりめろ！" in index.text
    assert "最近の悩みや考えてることについて気軽に聞かせてね！" in index.text
    assert "テキストのみのやりとりができるよ！" in index.text
    assert "一度に大人数が起動すると、開けなくなることがあるよ！時間をおいてもう一回開いてみてね！" in index.text
    assert "確認したよ" in index.text
    assert "interactive-widget=resizes-content" in index.text
    assert config.status_code == 200
    assert config.json()["llm_provider"] == "openai"
    assert config.json()["strategy_model"] == main.settings.strategy_model
    assert config.json()["response_model"] == main.settings.response_model
    assert config.json()["tone_model"] == main.settings.tone_model
    assert config.json()["rag_enabled"] is True
    assert config.json()["chat_model"] == main.settings.chat_model
    assert config.json()["style_model"] == main.settings.style_model
    assert config.json()["runtime_id"]
    assert config.json()["api_key_configured"] is False


def test_ui_hides_model_chain_and_uses_mobile_background() -> None:
    script = (main.STATIC_DIR / "app.js").read_text(encoding="utf-8")
    styles = (main.STATIC_DIR / "style.css").read_text(encoding="utf-8")

    assert "strategy_model" not in script
    assert "response_model" not in script
    assert "tone_model" not in script
    assert "value = crypto.randomUUID()" not in script
    assert "function createClientId()" in script
    assert "REQUEST_TIMEOUT_MS = 90_000" in script
    assert "function syncVisualViewport()" in script
    assert 'window.visualViewport?.addEventListener("resize"' in script
    assert 'style.setProperty("--app-height"' in script
    assert "input.disabled = value" not in script
    assert 'NOTICE_ACCEPTED_KEY = "ririmero-usage-notice"' in script
    assert "サーバーを再起動したので" not in script
    assert "あーし、おしゃべり系ギャルのりりめろ💖いっぱい話そー" in script
    assert 'url("/fig/UI-background.png")' in styles
    assert ".assistant .bubble" in styles
    assert "background: #cdfffc" in styles
    assert "background: #ffffff" in styles
    assert "backdrop-filter" not in styles
    assert "height: var(--app-height, 100dvh)" in styles
    assert "position: fixed" in styles
    assert "grid-row: 4" in styles


def test_ui_background_image_is_served() -> None:
    with TestClient(main.app) as client:
        response = client.get("/fig/UI-background.png")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert len(response.content) > 1_000_000


def test_chat_explains_missing_api_key(monkeypatch) -> None:
    monkeypatch.setattr(
        main,
        "settings",
        replace(
            main.settings,
            openai_api_key="",
            reset_state_on_start=False,
        ),
    )
    main.get_chat_service.cache_clear()
    with TestClient(main.app) as client:
        response = client.post(
            "/api/chat",
            json={
                "message": "こんにちは",
                "user_id": "test-user",
                "conversation_id": "test-conversation",
                "history": [],
            },
        )

    assert response.status_code == 503
    assert "OPENAI_API_KEY" in response.json()["detail"]


def test_session_reset_endpoint_clears_server_side_state(monkeypatch) -> None:
    service = FakeChatService()
    monkeypatch.setattr(main, "get_chat_service", FakeServiceGetter(service))

    with TestClient(main.app) as client:
        response = client.post(
            "/api/session/reset",
            json={
                "user_id": "test-user",
                "conversation_id": "test-conversation",
            },
        )

    assert response.status_code == 200
    assert service.reset_calls == [("test-user", "test-conversation")]


def test_openai_rate_limit_is_explained_and_retryable(monkeypatch) -> None:
    service = RateLimitedChatService()
    monkeypatch.setattr(main, "get_chat_service", FakeServiceGetter(service))
    monkeypatch.setattr(
        main,
        "settings",
        replace(main.settings, openai_api_key="test-key"),
    )
    main.chat_rate_limiter.reset()

    with TestClient(main.app) as client:
        response = client.post(
            "/api/chat",
            json={
                "message": "こんにちは",
                "user_id": "test-user",
                "conversation_id": "test-conversation",
                "history": [],
            },
        )

    assert response.status_code == 429
    assert response.headers["retry-after"] == "30"
    assert "OpenAI側" in response.json()["detail"]


def test_rate_limit_key_separates_clients_on_the_same_ip() -> None:
    request = SimpleNamespace(
        headers={"x-forwarded-for": "203.0.113.1"},
        client=SimpleNamespace(host="127.0.0.1"),
    )

    assert main._client_key(request, "phone") != main._client_key(request, "pc")


def test_chat_can_send_more_than_ten_messages(monkeypatch) -> None:
    service = FakeChatService()
    monkeypatch.setattr(main, "get_chat_service", FakeServiceGetter(service))
    monkeypatch.setattr(
        main,
        "settings",
        replace(main.settings, openai_api_key="test-key"),
    )
    monkeypatch.setattr(
        main,
        "chat_rate_limiter",
        SlidingWindowRateLimiter(limit=12, window_seconds=60),
    )
    payload = {
        "message": "こんにちは",
        "user_id": "test-user",
        "conversation_id": "test-conversation",
        "history": [],
    }
    with TestClient(main.app) as client:
        for _ in range(12):
            response = client.post("/api/chat", json=payload)
            assert response.status_code == 200
            assert response.json()["reply"] == "返事"
        blocked = client.post("/api/chat", json=payload)

    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) > 0

import httpx
import pytest

from gateway.config import Settings
from gateway.main import create_app
from gateway.providers.mock import MockProvider


@pytest.fixture
def settings() -> Settings:
    return Settings(providers=["mock"], _env_file=None)


@pytest.fixture
async def client(settings):
    app = create_app(settings, providers=[MockProvider()])
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


def chat(content: str = "hello", **extra) -> dict:
    return {"model": "mock-1", "messages": [{"role": "user", "content": content}], **extra}

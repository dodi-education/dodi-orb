import pytest

from streaming import factory


@pytest.mark.parametrize("value", ["", "   ", "your_gemini_api_key_here", " your_gemini_api_key_here "])
def test_a_missing_or_placeholder_key_is_no_key(monkeypatch, value):
    monkeypatch.setenv("GEMINI_API_KEY", value)
    assert factory.is_provider_available("gemini") is False
    with pytest.raises(ValueError, match="API key not found"):
        factory.create_streaming_provider("gemini", {"model": "m", "voice": "v"})


def test_a_real_key_is_available(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSy-something")
    assert factory.is_provider_available("gemini") is True
    assert factory.is_provider_available("unknown") is False

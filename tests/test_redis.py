import pytest

from jihanki.redis import failure_ttl


@pytest.mark.parametrize("value", ["", "0", "-1", "1.5", "abc"])
def test_invalid_failure_ttl(monkeypatch, value):
    """Ensures invalid retention cannot silently delete or keep failed jobs forever."""
    monkeypatch.setenv("FAILURE_TTL_HOURS", value)

    with pytest.raises(ValueError, match="FAILURE_TTL_HOURS"):
        failure_ttl()

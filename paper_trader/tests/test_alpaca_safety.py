import pytest

from paper_trader.alpaca_client import AlpacaCredentials, AlpacaClient, AlpacaSafetyError, assert_paper_base_url, redact_secrets


def test_accepts_paper_endpoint():
    assert_paper_base_url("https://paper-api.alpaca.markets")


def test_rejects_live_endpoint():
    with pytest.raises(AlpacaSafetyError):
        assert_paper_base_url("https://api.alpaca.markets")


def test_client_rejects_live_endpoint():
    with pytest.raises(AlpacaSafetyError):
        AlpacaClient(AlpacaCredentials("key", "secret", "https://api.alpaca.markets"))


def test_redacts_env_secrets(monkeypatch):
    monkeypatch.setenv("ALPACA_SECRET_KEY", "super-secret-value")
    assert "super-secret-value" not in redact_secrets("upstream echoed super-secret-value")


class _Reply:
    def __init__(self, body: bytes):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _paper_client():
    return AlpacaClient(AlpacaCredentials("key", "secret", "https://paper-api.alpaca.markets"))


def test_stock_price_is_read_from_the_market_data_host(monkeypatch):
    seen = []

    def fake_urlopen(request, timeout=20):
        seen.append((request.get_method(), request.full_url))
        return _Reply(b'{"symbol": "AAPL", "trade": {"p": 187.25}}')

    monkeypatch.setattr("paper_trader.alpaca_client.urlopen", fake_urlopen)

    assert _paper_client().get_latest_trade_price("AAPL") == 187.25
    assert seen == [("GET", "https://data.alpaca.markets/v2/stocks/AAPL/trades/latest")]


def test_stock_price_falls_back_to_the_earlier_request_when_the_data_host_fails(monkeypatch):
    seen = []

    def fake_urlopen(request, timeout=20):
        seen.append(request.full_url)
        if "data.alpaca.markets" in request.full_url:
            raise OSError("unreachable")
        return _Reply(b'{"trade": {"p": 101.5}}')

    monkeypatch.setattr("paper_trader.alpaca_client.urlopen", fake_urlopen)

    assert _paper_client().get_latest_trade_price("AAPL") == 101.5
    assert seen == ["https://data.alpaca.markets/v2/stocks/AAPL/trades/latest",
                    "https://paper-api.alpaca.markets/v2/stocks/AAPL/trades/latest"]


def test_stock_price_is_none_when_no_host_has_a_trade(monkeypatch):
    def fake_urlopen(request, timeout=20):
        return _Reply(b"{}")

    monkeypatch.setattr("paper_trader.alpaca_client.urlopen", fake_urlopen)

    assert _paper_client().get_latest_trade_price("AAPL") is None

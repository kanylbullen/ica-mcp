"""Delad state-fil: en annan process (en till MCP-server, `ica-mcp login`) kan
rotera refresh-token medan vi har en äldre kopia i minnet. Klienten ska då ta
över sessionen från disk i stället för att ge upp med "Inte inloggad".

Inget nätverk: session.post byts mot en fake per test."""

import datetime as dt
import json

import pytest
import requests

from ica_mcp.client import IcaAuthError, IcaClient

CLIENT = {"client_id": "cid", "client_secret": "secret", "scope": "openid"}


def _token(access, refresh, minutes):
    expiry = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=minutes)
    return {"access_token": access, "refresh_token": refresh, "expiry": expiry.isoformat()}


def _write(path, token):
    path.write_text(json.dumps({"client": CLIENT, "token": token}), encoding="utf-8")


class _Resp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            r = requests.Response()
            r.status_code = self.status_code
            raise requests.HTTPError(response=r)

    def json(self):
        return self._body


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.delenv("ICA_USER", raising=False)
    monkeypatch.delenv("ICA_PASS", raising=False)
    return tmp_path / "auth_state.json"


def _client(state, token):
    _write(state, token)
    return IcaClient(state_file=str(state))


def _no_network(*a, **kw):
    pytest.fail("ska inte anropa ICA")


def test_valid_token_in_memory_does_not_read_disk(state):
    c = _client(state, _token("mem", "rt-mem", 30))
    c.session.post = _no_network
    _write(state, _token("disk", "rt-disk", 30))
    assert c._access_token() == "mem"


def test_expired_token_takes_valid_session_from_disk(state):
    c = _client(state, _token("old", "rt-old", -5))
    c.session.post = _no_network
    _write(state, _token("new", "rt-new", 30))  # en annan process förnyade
    assert c._access_token() == "new"


def test_refresh_uses_rotated_refresh_token_from_disk(state):
    c = _client(state, _token("old", "rt-old", -5))
    _write(state, _token("other", "rt-rotated", -1))  # också utgången, men ny refresh-token
    sent = []

    def post(url, data=None, **kw):
        sent.append(data["refresh_token"])
        return _Resp(body={"access_token": "fresh", "expires_in": 900})

    c.session.post = post
    assert c._access_token() == "fresh"
    assert sent == ["rt-rotated"]
    assert json.loads(state.read_text())["token"]["access_token"] == "fresh"


def test_refresh_race_takes_session_saved_meanwhile(state):
    c = _client(state, _token("old", "rt-old", -5))

    def post(url, data=None, **kw):
        _write(state, _token("winner", "rt-winner", 30))  # den andra hann först
        return _Resp(status=400)

    c.session.post = post
    assert c._access_token() == "winner"


def test_401_retry_takes_other_valid_token_from_disk(state):
    c = _client(state, _token("rejected", "rt-old", 30))
    c.session.post = _no_network
    _write(state, _token("new", "rt-new", 30))
    assert c._access_token(force_refresh=True) == "new"


def test_failed_refresh_without_newer_state_still_asks_for_login(state):
    c = _client(state, _token("old", "rt-old", -5))
    c.session.post = lambda *a, **kw: _Resp(status=400)
    with pytest.raises(IcaAuthError, match="Inte inloggad"):
        c._access_token()


def test_missing_state_file_falls_back_to_memory_refresh_token(state):
    c = _client(state, _token("old", "rt-old", -5))
    state.unlink()
    sent = []

    def post(url, data=None, **kw):
        sent.append(data["refresh_token"])
        return _Resp(body={"access_token": "fresh", "expires_in": 900})

    c.session.post = post
    assert c._access_token() == "fresh"
    assert sent == ["rt-old"]


def test_unreadable_state_file_is_ignored(state):
    c = _client(state, _token("old", "rt-old", -5))
    state.write_text("{inte json", encoding="utf-8")
    c.session.post = lambda url, data=None, **kw: _Resp(
        body={"access_token": "fresh", "expires_in": 900})
    assert c._access_token() == "fresh"


def test_disk_state_without_client_is_not_adopted(state):
    c = _client(state, _token("old", "rt-old", -5))
    state.write_text(json.dumps({"token": _token("new", "rt-new", 30)}), encoding="utf-8")
    c.session.post = lambda url, data=None, **kw: _Resp(
        body={"access_token": "fresh", "expires_in": 900})
    assert c._access_token() == "fresh"
    assert c._state["client"] == CLIENT


def test_failed_save_keeps_newer_session_in_memory(state, monkeypatch):
    c = _client(state, _token("old", "rt-old", -5))
    c.session.post = lambda url, data=None, **kw: _Resp(
        body={"access_token": "fresh", "refresh_token": "rt-fresh", "expires_in": 900})

    def broken_replace(*a):
        raise OSError("disk full")

    monkeypatch.setattr("ica_mcp.client.os.replace", broken_replace)
    assert c._access_token() == "fresh"
    # disken har kvar den gamla sessionen; den får inte ersätta minnets nyare
    assert not c._adopt_disk_state()
    assert c._state["token"]["refresh_token"] == "rt-fresh"
    assert not list(state.parent.glob("*.tmp"))


def test_refresh_race_retries_with_rotated_refresh_token(state):
    c = _client(state, _token("old", "rt-old", -5))
    sent = []

    def post(url, data=None, **kw):
        sent.append(data["refresh_token"])
        if data["refresh_token"] == "rt-old":
            _write(state, _token("winner-expired", "rt-winner", -1))
            return _Resp(status=400)
        return _Resp(body={"access_token": "fresh", "expires_in": 900})

    c.session.post = post
    assert c._access_token() == "fresh"
    assert sent == ["rt-old", "rt-winner"]


def test_save_is_atomic_and_private(state):
    c = _client(state, _token("old", "rt-old", 30))
    c._save_state()
    assert not list(state.parent.glob("*.tmp"))
    assert json.loads(state.read_text())["token"]["access_token"] == "old"

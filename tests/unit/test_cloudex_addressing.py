import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from sima_cli.cloudex import client


@pytest.mark.parametrize("payload,expected", [
    ({"address_schemes": ["stable-v1"]}, True),
    ({"address_schemes": []}, False), ({"address_schemes": None}, False),
    ({"address_schemes": "stable-v1"}, False), ({}, False), ([], False),
])
def test_capability_requires_explicit_binary_support(monkeypatch, payload, expected):
    run = Mock(return_value=SimpleNamespace(stdout=json.dumps(payload)))
    monkeypatch.setattr(client.subprocess, "run", run)
    assert client._forwarder_supports_stable_addresses("/pinned/forwarder") is expected
    run.assert_called_once_with(["/pinned/forwarder", "--capabilities"], check=True,
                                capture_output=True, text=True, timeout=2)


@pytest.mark.parametrize("error", [OSError(), subprocess.TimeoutExpired("forwarder", 2),
                                  subprocess.CalledProcessError(2, "forwarder")])
def test_old_or_unavailable_binary_uses_legacy(monkeypatch, error):
    monkeypatch.setattr(client.subprocess, "run", Mock(side_effect=error))
    assert not client._forwarder_supports_stable_addresses("forwarder")


@pytest.mark.parametrize("capable", [False, True])
def test_create_negotiates_only_with_capable_forwarder(capable):
    api = Mock()
    result = client._create_ice_session(api, "same-request", capable, 100)
    data = {"request_id": "same-request"}
    if capable:
        data["address_scheme"] = "stable-v1"
    api.call.assert_called_once_with("POST", "/v1/p2p/ice-sessions", data, deadline=100)
    assert result is api.call.return_value


def test_old_server_rejection_retries_same_request_id_and_deadline():
    old = client.APIError(400, "ICE session creation requires request_id only")
    api = Mock()
    api.call.side_effect = [old, {"session_id": "old-scheme-session"}]
    assert client._create_ice_session(api, "same-request", True, 100) == {"session_id": "old-scheme-session"}
    assert api.call.call_args_list == [
        call("POST", "/v1/p2p/ice-sessions", {"request_id": "same-request", "address_scheme": "stable-v1"}, deadline=100),
        call("POST", "/v1/p2p/ice-sessions", {"request_id": "same-request"}, deadline=100),
    ]


def test_legacy_retry_decodes_real_http_error_envelope(monkeypatch):
    api = client.CloudExAPI("https://cloudex.example.test", "user", "s" * 48, "a" * 32)
    request = Mock(side_effect=[
        SimpleNamespace(ok=False, status_code=400,
                        text=json.dumps({"error": "ICE session creation requires request_id only"})),
        SimpleNamespace(ok=True, json=lambda: {"session_id": "legacy-session"}),
    ])
    monkeypatch.setattr(client.requests, "request", request)
    monkeypatch.setattr(client.time, "time", lambda: 1000)
    assert client._create_ice_session(api, "same-request", True, 1010) == {"session_id": "legacy-session"}
    assert [json.loads(c.kwargs["data"]) for c in request.call_args_list] == [
        {"request_id": "same-request", "address_scheme": "stable-v1"}, {"request_id": "same-request"},
    ]
    assert [c.kwargs["timeout"] for c in request.call_args_list] == [10, 10]


@pytest.mark.parametrize("detail", ['[]', 'null', '{"error":null}', '{"message":"ICE session creation requires request_id only"}',
                                  '{"error":"unsupported address_scheme"}', 'invalid JSON'])
def test_other_error_envelopes_never_trigger_legacy_retry(detail):
    api = Mock()
    error = client.APIError(400, detail)
    api.call.side_effect = error
    with pytest.raises(client.APIError) as raised:
        client._create_ice_session(api, "same-request", True, 100)
    assert raised.value is error
    assert api.call.call_count == 1


@pytest.mark.parametrize("status,detail", [(400, "unsupported address_scheme"),
    (409, "an ICE session is already active for this allocation"), (503, "stable DevKit address pool is full")])
def test_other_errors_never_trigger_legacy_retry(status, detail):
    api = Mock()
    api.call.side_effect = client.APIError(status, detail)
    with pytest.raises(client.APIError):
        client._create_ice_session(api, "same-request", True, 100)
    assert api.call.call_count == 1

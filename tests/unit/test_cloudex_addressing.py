import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from sima_cli.cloudex import client

V1 = frozenset({"stable-v1"})
V1_V2 = frozenset({"stable-v1", "stable-v2"})
V2_ONLY = frozenset({"stable-v2"})
UNSUPPORTED_SCHEME = json.dumps({"error": "unsupported address_scheme"})
REQUEST_ID_ONLY = "ICE session creation requires request_id only"


def create_call(data, deadline=100):
    return call("POST", "/v1/p2p/ice-sessions", data, deadline=deadline)


def body(scheme=None):
    data = {"request_id": "same-request"}
    if scheme:
        data["address_scheme"] = scheme
    return data


@pytest.mark.parametrize("payload,expected", [
    ({"address_schemes": ["stable-v1"]}, V1),
    ({"address_schemes": ["stable-v1", "stable-v2"]}, V1_V2),
    ({"address_schemes": ["stable-v2", {"x": 1}, None, 7]}, V2_ONLY),
    ({"address_schemes": []}, frozenset()), ({"address_schemes": None}, frozenset()),
    ({"address_schemes": "stable-v1"}, frozenset()), ({}, frozenset()), ([], frozenset()),
])
def test_capability_requires_explicit_binary_support(monkeypatch, payload, expected):
    run = Mock(return_value=SimpleNamespace(stdout=json.dumps(payload)))
    monkeypatch.setattr(client.subprocess, "run", run)
    assert client._forwarder_address_schemes("/pinned/forwarder") == expected
    run.assert_called_once_with(["/pinned/forwarder", "--capabilities"], check=True,
                                capture_output=True, text=True, timeout=2)


@pytest.mark.parametrize("error", [OSError(), subprocess.TimeoutExpired("forwarder", 2),
                                  subprocess.CalledProcessError(2, "forwarder")])
def test_old_or_unavailable_binary_uses_legacy(monkeypatch, error):
    monkeypatch.setattr(client.subprocess, "run", Mock(side_effect=error))
    assert client._forwarder_address_schemes("forwarder") == frozenset()


@pytest.mark.parametrize("schemes,expected", [
    (frozenset(), None),                      # neither listed: exactly as before
    (frozenset({"stable-v0"}), None),         # unknown schemes are never sent
    (V1, "stable-v1"),                        # only v1 listed
    (V2_ONLY, "stable-v2"),
    (V1_V2, "stable-v2"),                     # v2 listed: the best one wins
])
def test_create_sends_best_scheme_the_forwarder_lists(schemes, expected):
    api = Mock()
    result = client._create_ice_session(api, "same-request", schemes, 100)
    api.call.assert_called_once_with("POST", "/v1/p2p/ice-sessions", body(expected), deadline=100)
    assert result is api.call.return_value


@pytest.mark.parametrize("detail", [UNSUPPORTED_SCHEME, "unsupported address_scheme"])
def test_v2_refusal_retries_once_with_v1_same_request_id_and_deadline(detail):
    api = Mock()
    api.call.side_effect = [client.APIError(400, detail), {"session_id": "v1-session"}]
    assert client._create_ice_session(api, "same-request", V1_V2, 100) == {"session_id": "v1-session"}
    assert api.call.call_args_list == [create_call(body("stable-v2")), create_call(body("stable-v1"))]


def test_v2_refusal_without_v1_is_final():
    api = Mock()
    error = client.APIError(400, UNSUPPORTED_SCHEME)
    api.call.side_effect = error
    with pytest.raises(client.APIError) as raised:
        client._create_ice_session(api, "same-request", V2_ONLY, 100)
    assert raised.value is error
    assert api.call.call_args_list == [create_call(body("stable-v2"))]


@pytest.mark.parametrize("retry_error", [
    client.APIError(400, UNSUPPORTED_SCHEME),
    client.APIError(400, REQUEST_ID_ONLY),
    client.APIError(503, "stable DevKit address pool is full"),
])
def test_v1_retry_after_v2_refusal_never_retries_again(retry_error):
    api = Mock()
    api.call.side_effect = [client.APIError(400, UNSUPPORTED_SCHEME), retry_error]
    with pytest.raises(client.APIError) as raised:
        client._create_ice_session(api, "same-request", V1_V2, 100)
    assert raised.value is retry_error
    assert api.call.call_count == 2


def test_v1_refused_as_unsupported_is_final():
    api = Mock()
    api.call.side_effect = client.APIError(400, UNSUPPORTED_SCHEME)
    with pytest.raises(client.APIError):
        client._create_ice_session(api, "same-request", V1, 100)
    assert api.call.call_args_list == [create_call(body("stable-v1"))]


@pytest.mark.parametrize("schemes,first", [(V1, "stable-v1"), (V1_V2, "stable-v2"), (V2_ONLY, "stable-v2")])
def test_old_server_rejection_retries_without_field(schemes, first):
    api = Mock()
    api.call.side_effect = [client.APIError(400, REQUEST_ID_ONLY), {"session_id": "old-scheme-session"}]
    assert client._create_ice_session(api, "same-request", schemes, 100) == {"session_id": "old-scheme-session"}
    assert api.call.call_args_list == [create_call(body(first)), create_call(body())]


def test_old_server_retry_without_field_never_retries_again():
    api = Mock()
    second = client.APIError(400, UNSUPPORTED_SCHEME)
    api.call.side_effect = [client.APIError(400, REQUEST_ID_ONLY), second]
    with pytest.raises(client.APIError) as raised:
        client._create_ice_session(api, "same-request", V1_V2, 100)
    assert raised.value is second
    assert api.call.call_count == 2


@pytest.mark.parametrize("refusal,expected", [
    (REQUEST_ID_ONLY, [{"request_id": "same-request", "address_scheme": "stable-v2"}, {"request_id": "same-request"}]),
    ("unsupported address_scheme", [{"request_id": "same-request", "address_scheme": "stable-v2"},
                                    {"request_id": "same-request", "address_scheme": "stable-v1"}]),
])
def test_retry_decodes_real_http_error_envelope(monkeypatch, refusal, expected):
    api = client.CloudExAPI("https://cloudex.example.test", "user", "s" * 48, "a" * 32)
    request = Mock(side_effect=[
        SimpleNamespace(ok=False, status_code=400, text=json.dumps({"error": refusal})),
        SimpleNamespace(ok=True, json=lambda: {"session_id": "retried-session"}),
    ])
    monkeypatch.setattr(client.tls, "request", request)
    monkeypatch.setattr(client.time, "time", lambda: 1000)
    assert client._create_ice_session(api, "same-request", V1_V2, 1010) == {"session_id": "retried-session"}
    assert [json.loads(c.kwargs["data"]) for c in request.call_args_list] == expected
    assert [c.kwargs["timeout"] for c in request.call_args_list] == [10, 10]


@pytest.mark.parametrize("schemes", [V1, V1_V2])
@pytest.mark.parametrize("detail", ['[]', 'null', '{"error":null}', '{"message":"ICE session creation requires request_id only"}',
                                  '{"message":"unsupported address_scheme"}', 'invalid JSON'])
def test_other_error_envelopes_never_trigger_retry(schemes, detail):
    api = Mock()
    error = client.APIError(400, detail)
    api.call.side_effect = error
    with pytest.raises(client.APIError) as raised:
        client._create_ice_session(api, "same-request", schemes, 100)
    assert raised.value is error
    assert api.call.call_count == 1


@pytest.mark.parametrize("schemes", [V1, V1_V2])
@pytest.mark.parametrize("status,detail", [(409, "unsupported address_scheme"), (500, REQUEST_ID_ONLY),
    (409, "an ICE session is already active for this allocation"), (503, "stable DevKit address pool is full")])
def test_other_errors_never_trigger_retry(schemes, status, detail):
    api = Mock()
    api.call.side_effect = client.APIError(status, detail)
    with pytest.raises(client.APIError):
        client._create_ice_session(api, "same-request", schemes, 100)
    assert api.call.call_count == 1


@pytest.mark.parametrize("detail", [UNSUPPORTED_SCHEME, REQUEST_ID_ONLY])
def test_no_scheme_sent_never_retries(detail):
    api = Mock()
    api.call.side_effect = client.APIError(400, detail)
    with pytest.raises(client.APIError):
        client._create_ice_session(api, "same-request", frozenset(), 100)
    assert api.call.call_count == 1

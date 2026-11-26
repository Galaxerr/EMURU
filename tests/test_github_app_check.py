import base64
import json
import os
import secrets
import subprocess
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from emuru.projects import github_app as check

APP_ID = 123_456
NOW = datetime(2026, 11, 24, tzinfo=UTC)


@pytest.mark.parametrize(
    "message",
    [
        "Actual credential abc123",
        "Rejected value ghp_example",
        "Rejected value abc123",
        "See https://example.com/path",
        "Rejected value eyJabc.payload.signature",
        "Rejected value AABBCCDDEEFF001122334455",
    ],
)
def test_pr_rejection_omits_credential_like_messages(message):
    response = Mock()
    response.read.return_value = json.dumps(
        {"errors": [{"resource": "PullRequest", "code": "custom", "message": message}]}
    ).encode()
    public, private = check.pr_rejection(response, "abc123")
    assert public["errors"][0]["message"] == "[redacted]"
    assert private == []


@pytest.mark.parametrize(
    ("body", "classification"),
    [
        (b"\xff", "non-json"),
        (b"{", "non-json"),
        (b"[]", "unexpected-json"),
        (b" " * (check.MAX_PR_ERROR_BODY + 1), "oversized"),
    ],
)
def test_pr_rejection_rejects_malformed_and_oversized_bodies(body, classification):
    response = Mock()
    response.read.return_value = body
    assert check.pr_rejection(response, None) == ({"body": classification}, [])
    response.read.assert_called_once_with(check.MAX_PR_ERROR_BODY + 1)


def test_pr_rejection_limits_private_messages_and_removes_controls():
    response = Mock()
    response.read.return_value = json.dumps(
        {"errors": [{"message": "\u001b\u202e" + "界" * 400}] * 5},
        ensure_ascii=False,
    ).encode()
    public, private = check.pr_rejection(response, None)
    assert public["errors"] == [{"message": "[redacted]"}] * 5
    assert [row["error_index"] for row in private] == list(range(4))
    assert {row["message"] for row in private} == {"界" * 341}


@pytest.fixture
def endpoint():
    jwt = secrets.token_urlsafe()
    token = secrets.token_urlsafe()
    owner = {"id": check.OWNER_ID, "login": check.OWNER}
    path = f"/app/installations/{check.INSTALLATION_ID}"
    repositories = "/installation/repositories?per_page=2"
    repo = {"id": 72, "full_name": "Galaxerr/project", "owner": owner, "private": True}
    response = {
        ("GET", "/app"): {
            "id": APP_ID,
            "owner": owner,
            "slug": check.SLUG,
            "permissions": check.PERMISSIONS,
        },
        ("GET", path): {
            "id": check.INSTALLATION_ID,
            "app_id": APP_ID,
            "app_slug": check.SLUG,
            "account": owner,
            "repository_selection": "selected",
            "permissions": check.PERMISSIONS,
            "suspended_at": None,
        },
        ("GET", "/users/emuru-bot%5Bbot%5D"): {
            "id": check.BOT_ID,
            "login": check.BOT,
            "type": "Bot",
        },
        ("GET", "/repos/Galaxerr/project/installation"): {
            "id": check.INSTALLATION_ID,
            "app_slug": check.SLUG,
        },
        ("POST", f"{path}/access_tokens"): {
            "token": token,
            "permissions": {"metadata": "read"},
            "expires_at": (NOW + timedelta(hours=1)).isoformat(),
        },
        ("GET", repositories): {
            "total_count": 1,
            "repositories": [repo.copy()],
        },
        ("GET", "/repos/Galaxerr/project"): repo,
        ("DELETE", "/installation/token"): {},
    }
    calls = []

    def api(method, url, *, bearer=None, body=None, status=200):
        calls.append((method, url))
        if url.startswith("/app") or url.endswith("/installation"):
            assert bearer == jwt
        elif url.startswith("/users/"):
            assert bearer is None
        else:
            assert bearer == token
        if method == "POST":
            assert body == {
                "permissions": {"metadata": "read"},
                "repositories": ["project"],
            }
            assert status == 201
        if method == "DELETE":
            assert status == 204
        result = response[method, url]
        if isinstance(result, Exception):
            raise result
        return result

    def verify():
        return check.verify(
            APP_ID, ["project"], request=api, signer=lambda *_: jwt, clock=NOW.timestamp
        )

    return response, calls, verify, path


def test_verifies_app_installation_repositories_and_bot(endpoint):
    _, calls, verify, _ = endpoint
    result = verify()
    assert result["app_id"] == APP_ID
    assert result["installation_id"] == check.INSTALLATION_ID
    assert result["verified_repositories"] == [
        {"id": 72, "full_name": "Galaxerr/project", "private": True}
    ]

    assert result["bot_user_id"] == check.BOT_ID
    assert calls[-4:] == [
        ("POST", f"/app/installations/{check.INSTALLATION_ID}/access_tokens"),
        ("GET", "/installation/repositories?per_page=2"),
        ("GET", "/repos/Galaxerr/project"),
        ("DELETE", "/installation/token"),
    ]


@pytest.mark.parametrize(
    ("operation", "permission"),
    [
        ("read", ("contents", "read")),
        ("push", ("contents", "write")),
        ("pr", ("pull_requests", "write")),
        ("pr-read", ("pull_requests", "read")),
    ],
)
def test_publication_token_uses_numeric_scope_and_is_revoked(
    endpoint, operation, permission
):
    response, calls, _, installation_path = endpoint
    permissions = {"metadata": "read", permission[0]: permission[1]}
    response["POST", f"{installation_path}/access_tokens"]["permissions"] = permissions
    response["POST", f"{installation_path}/access_tokens"]["repositories"] = [
        response["GET", "/repos/Galaxerr/project"]
    ]

    def api(method, url, *, bearer=None, body=None, status=200):
        calls.append((method, url))
        if method == "POST":
            assert body == {"permissions": permissions, "repository_ids": [72]}
            assert status == 201
        if method == "DELETE":
            assert status == 204
        return response[method, url]

    with check.publication_token(
        APP_ID,
        "project",
        72,
        operation,
        request=api,
        signer=lambda *_: "jwt",
        clock=NOW.timestamp,
    ) as token:
        assert token == response["POST", f"{installation_path}/access_tokens"]["token"]
        assert ("DELETE", "/installation/token") not in calls
    assert calls[-1] == ("DELETE", "/installation/token")


@pytest.mark.parametrize(
    ("method", "url", "field", "value"),
    [
        ("GET", "/app", "id", 13),
        (
            "GET",
            "/app",
            "permissions",
            {**check.PERMISSIONS, "administration": "write"},
        ),
        ("GET", "installation", "app_id", 13),
        ("GET", "installation", "id", 13),
        ("GET", "installation", "repository_selection", "all"),
        ("GET", "installation", "suspended_at", "2026-11-23T17:51:22Z"),
        ("GET", "installation", "permissions", {"administration": "write"}),
        ("GET", "/users/emuru-bot%5Bbot%5D", "id", 13),
        ("GET", "/repos/Galaxerr/project/installation", "id", 13),
    ],
)
def test_identity_or_scope_mismatch_stops_before_token(
    endpoint, method, url, field, value
):
    response, calls, verify, path = endpoint
    response[method, path if url == "installation" else url][field] = value
    with pytest.raises(check.QualificationError):
        verify()
    assert all(method == "GET" for method, _ in calls)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("permissions", {"contents": "write", "metadata": "read"}),
        ("expires_at", NOW.isoformat()),
        ("expires_at", (NOW + timedelta(hours=2)).isoformat()),
    ],
)
def test_token_rejected_and_revoked_before_inventory(endpoint, field, value):
    response, calls, verify, path = endpoint
    response["POST", f"{path}/access_tokens"][field] = value
    with pytest.raises(check.QualificationError):
        verify()
    assert calls[-2:] == [
        ("POST", f"{path}/access_tokens"),
        ("DELETE", "/installation/token"),
    ]


def test_revokes_on_wider_repository_scope(endpoint):
    response, calls, verify, _ = endpoint
    response["GET", "/installation/repositories?per_page=2"]["total_count"] = 2
    with pytest.raises(check.QualificationError, match="exactly one repository"):
        verify()
    assert calls[-1] == ("DELETE", "/installation/token")


def test_revokes_on_repository_substitution(endpoint):
    response, calls, verify, _ = endpoint
    rows = response["GET", "/installation/repositories?per_page=2"]["repositories"]
    rows[0]["full_name"] = "Galaxerr/other-project"
    with pytest.raises(check.QualificationError, match="identity mismatch"):
        verify()
    assert calls[-1] == ("DELETE", "/installation/token")


def test_revokes_on_private_repository_metadata_id_mismatch(endpoint):
    response, calls, verify, _ = endpoint
    response["GET", "/repos/Galaxerr/project"]["id"] = 73
    with pytest.raises(
        check.QualificationError, match="Repository metadata identity mismatch"
    ):
        verify()
    assert calls[-1] == ("DELETE", "/installation/token")


def test_unconfirmed_revocation_reports_expiry_without_response_detail(endpoint):
    response, _, verify, path = endpoint
    token_data = response["POST", f"{path}/access_tokens"]
    response["DELETE", "/installation/token"] = OSError(token_data["token"])
    with pytest.raises(check.QualificationError, match="revocation unconfirmed") as exc:
        verify()
    assert token_data["expires_at"] in str(exc.value)
    assert token_data["token"] not in str(exc.value)


def test_api_rejects_redirect_without_replaying_token(monkeypatch):
    connection = Mock()
    connection.getresponse.return_value.status = 302
    connect = Mock(return_value=connection)
    monkeypatch.setattr(check.http.client, "HTTPSConnection", connect)
    with pytest.raises(check.QualificationError, match="HTTP 302"):
        check.api("GET", "/app", bearer=secrets.token_urlsafe())
    assert connect.call_args.args == ("api.github.com",)
    connection.request.assert_called_once()
    connection.getresponse.return_value.read.assert_not_called()
    connection.close.assert_called_once()


def test_token_rejection_never_echoes_github_error_body(monkeypatch):
    connection = Mock()
    response = connection.getresponse.return_value
    response.status = 422
    secret = secrets.token_urlsafe()
    response.read.return_value = json.dumps(
        {"message": f"Validation failed: {secret}", "errors": [{"field": "metadata"}]}
    ).encode()
    monkeypatch.setattr(
        check.http.client, "HTTPSConnection", Mock(return_value=connection)
    )
    with pytest.raises(
        check.QualificationError, match="identified the metadata permission"
    ) as exc:
        check.api("POST", "/app/installations/12/access_tokens", status=201)
    assert secret not in str(exc.value)


def test_pr_failure_logs_status_and_request_id_only(monkeypatch, caplog):
    connection = Mock()
    response = connection.getresponse.return_value
    response.status = 422
    response.getheader.return_value = "ABCD:12FF"
    secret = secrets.token_urlsafe()
    response.read.return_value = json.dumps({"message": secret}).encode()
    monkeypatch.setattr(
        check.http.client, "HTTPSConnection", Mock(return_value=connection)
    )
    with pytest.raises(check.QualificationError, match="HTTP 422"):
        check.api("POST", "/repos/Galaxerr/project/pulls", bearer=secret, status=201)
    assert "HTTP 422 (request ABCD:12FF)" in caplog.text
    assert secret not in caplog.text
    response.read.assert_called_once_with(check.MAX_PR_ERROR_BODY + 1)


def test_signer_signs_rs256_and_refuses_symlink(tmp_path, monkeypatch):
    parent = tmp_path / "emuru"
    parent.mkdir(mode=0o755)
    parent.chmod(0o755)
    directory = parent / "github-app"
    directory.mkdir(mode=0o750)
    directory.chmod(0o750)
    key = directory / "private-key.pem"
    public = tmp_path / "test-public.pem"
    with key.open("xb") as handle:
        key.chmod(0o600)
        subprocess.run(
            [
                "/usr/bin/openssl",
                "genpkey",
                "-algorithm",
                "RSA",
                "-pkeyopt",
                "rsa_keygen_bits:2048",
            ],
            stdout=handle,
            stderr=subprocess.DEVNULL,
            check=True,
        )
    subprocess.run(
        ["/usr/bin/openssl", "pkey", "-in", str(key), "-pubout", "-out", str(public)],
        capture_output=True,
        check=True,
    )
    key.chmod(0o440)
    original_fstat = os.fstat

    def fstat(fd):
        info = original_fstat(fd)
        return SimpleNamespace(
            st_uid=0,
            st_gid=0 if info.st_ino == parent.stat().st_ino else os.getegid(),
            st_mode=info.st_mode,
            st_nlink=info.st_nlink,
        )

    monkeypatch.setattr(check, "KEY_PARENT", parent)
    monkeypatch.setattr(check.os, "fstat", fstat)
    header, claims, signature = check.sign_jwt(APP_ID, int(NOW.timestamp())).split(".")
    assert json.loads(base64.urlsafe_b64decode(claims + "==")) == {
        "iat": int(NOW.timestamp()) - 60,
        "exp": int(NOW.timestamp()) + 300,
        "iss": str(APP_ID),
    }
    sig = tmp_path / "test.sig"
    sig.write_bytes(base64.urlsafe_b64decode(signature + "=="))
    subprocess.run(
        [
            "/usr/bin/openssl",
            "dgst",
            "-sha256",
            "-verify",
            str(public),
            "-signature",
            str(sig),
        ],
        input=f"{header}.{claims}".encode(),
        capture_output=True,
        check=True,
    )
    key.unlink()
    with pytest.raises(FileNotFoundError):
        check.sign_jwt(APP_ID, int(NOW.timestamp()))
    key.symlink_to(public)
    with pytest.raises(OSError):
        check.sign_jwt(APP_ID, int(NOW.timestamp()))

"""GitHub App identity, confined signing and repository-scoped tokens."""

import argparse
import base64
import grp
import http.client
import json
import logging
import os
import pwd
import re
import resource
import ssl
import stat
import subprocess
import time
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta

APP_ID = 5891667
SLUG = "emuru-bot"
BOT = f"{SLUG}[bot]"
BOT_ID = 360363921
OWNER = "Galaxerr"
OWNER_ID = 160768649
INSTALLATION_ID = 185097153
KEY_PARENT = "/etc/emuru"
PERMISSIONS = {"contents": "write", "pull_requests": "write", "metadata": "read"}
METADATA_ONLY = {"metadata": "read"}
MAX_RESPONSE = 4 * 1024 * 1024
MAX_PR_ERROR_BODY = 16 * 1024
MAX_PR_MESSAGE_BYTES = 1024
MAX_PR_MESSAGES = 4
PR_CREDENTIAL_LIKE = re.compile(
    r"[a-z][a-z0-9+.-]*://|\b(?:bearer|authorization|x-auth|cookie|tokens?|passwords?|"
    r"secrets?|credentials?|"
    r"api[-_ ]?key|private[-_ ]?key)\b|-----BEGIN|"
    r"\b(?:gh[opusr]_|github_pat_|sk[-_]|eyJ[A-Za-z0-9_-]*\.)|"
    r"\b[0-9]{6,}:[\w-]{10,}\b|[A-Za-z0-9_+/=-]{24,}",
    re.IGNORECASE,
)
publication_response = ContextVar("github_publication_response", default=None)


class QualificationError(RuntimeError):
    pass


class TokenRevocationError(QualificationError):
    def __init__(self, expires):
        self.expires = expires
        super().__init__(
            f"Installation token revocation unconfirmed. Credential use paused until "
            f"{datetime.fromtimestamp(expires, UTC).isoformat()}."
        )


def require(condition, message):
    if not condition:
        raise QualificationError(message)


def encode(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=")


def sign_jwt(app_id, now):
    parent = os.open(KEY_PARENT, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(parent)
        require(
            info.st_uid == 0
            and info.st_gid == 0
            and stat.S_IMODE(info.st_mode) == 0o755,
            "Unexpected credential store ownership or mode.",
        )
        directory = os.open("github-app", os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        info = os.fstat(directory)
        require(
            info.st_uid == 0
            and info.st_gid == os.getegid()
            and stat.S_IMODE(info.st_mode) == 0o750,
            "Unexpected key directory ownership or mode.",
        )
        key = os.open(
            "private-key.pem",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory,
        )
    finally:
        os.close(directory)
    try:
        info = os.fstat(key)
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == 0
            and info.st_gid == os.getegid()
            and stat.S_IMODE(info.st_mode) == 0o440
            and info.st_nlink == 1,
            "Unexpected private key ownership or mode.",
        )
        header = encode(b'{"alg":"RS256","typ":"JWT"}')
        claims = encode(
            json.dumps({"iat": now - 60, "exp": now + 300, "iss": str(app_id)}).encode()
        )
        message = header + b"." + claims
        signed = subprocess.run(
            [
                "/usr/bin/openssl",
                "dgst",
                "-sha256",
                "-sign",
                f"/proc/self/fd/{key}",
                "-passin",
                "pass:",
            ],
            input=message,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            pass_fds=(key,),
            env={"OPENSSL_CONF": "/dev/null"},
            cwd="/",
            timeout=5,
            check=False,
        )
        require(
            signed.returncode == 0 and signed.stdout, "GitHub App JWT signing failed."
        )
        return (message + b"." + encode(signed.stdout)).decode("ascii")
    finally:
        os.close(key)


def api(method, path, *, bearer=None, body=None, status=200):
    headers = {
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "EMURU-App-qualification",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations("/etc/ssl/certs/ca-certificates.crt")
    connection = http.client.HTTPSConnection(
        "api.github.com", timeout=15, context=context
    )
    try:
        connection.request(
            method, path, json.dumps(body) if body is not None else None, headers
        )
        response = connection.getresponse()
        operation = (
            "PR creation"
            if method == "POST" and path.endswith("/pulls")
            else "push activity"
            if method == "GET" and "/activity?" in path
            else None
        )
        if operation is not None:
            request_id = response.getheader("X-GitHub-Request-Id", "")
            if (bearer and bearer in request_id) or not re.fullmatch(
                r"[0-9A-Fa-f:]{1,80}", request_id
            ):
                request_id = None
            observer = publication_response.get()
            if observer is not None or response.status != status:
                logging.getLogger(__name__).log(
                    logging.WARNING if response.status != status else logging.INFO,
                    "GitHub %s returned HTTP %d (request %s)",
                    operation,
                    response.status,
                    request_id or "unknown",
                )
            if observer is not None:
                observer(operation, response.status, request_id)
            if (
                observer is not None
                and operation == "PR creation"
                and not 200 <= response.status < 300
            ):
                error, messages = pr_rejection(response, bearer)
                observer(operation, response.status, request_id, error, messages)
        if (
            response.status == 422
            and method == "POST"
            and path.endswith("/access_tokens")
        ):
            raise QualificationError(token_rejection(response.read(8192)))
        # GitHub error bodies can reflect request data. Never print them.
        require(
            response.status == status,
            f"GitHub API {method} {path} returned HTTP {response.status}.",
        )
        data = response.read(MAX_RESPONSE + 1)
        require(len(data) <= MAX_RESPONSE, "GitHub response exceeded the size limit.")
        return json.loads(data) if data else {}
    finally:
        connection.close()


def pr_rejection(response, bearer):
    try:
        data = response.read(MAX_PR_ERROR_BODY + 1)
    except (OSError, http.client.HTTPException):
        return {"body": "unreadable"}, []
    if len(data) > MAX_PR_ERROR_BODY:
        return {"body": "oversized"}, []
    try:
        error = json.loads(data)
    except (ValueError, RecursionError):
        return {"body": "non-json"}, []
    if not isinstance(error, dict):
        return {"body": "unexpected-json"}, []

    # Reflected request content must never enter durable receipts or owner chat.
    safe_values = {
        "message": ("Validation Failed", "Forbidden", "Not Found", "Bad Request"),
        "resource": ("PullRequest", "Issue", "Repository"),
        "field": (
            "head",
            "head_repo",
            "base",
            "title",
            "body",
            "draft",
            "maintainer_can_modify",
        ),
        "code": (
            "missing",
            "missing_field",
            "invalid",
            "already_exists",
            "unprocessable",
            "custom",
        ),
        "documentation_url": (
            "https://docs.github.com/rest/pulls/pulls#create-a-pull-request",
            "https://docs.github.com/en/rest/pulls/pulls#create-a-pull-request",
            "https://docs.github.com/rest",
        ),
    }
    details = {
        key: error[key] if error[key] in safe_values[key] else "[redacted]"
        for key in ("message", "documentation_url")
        if isinstance(error.get(key), str)
    }
    messages = []
    if isinstance(errors := error.get("errors"), list):
        details["errors"] = [
            {
                key: row[key] if row[key] in safe_values[key] else "[redacted]"
                for key in ("resource", "field", "code", "message")
                if isinstance(row.get(key), str)
            }
            for row in errors[:16]
            if isinstance(row, dict)
        ]
        for index, row in enumerate(errors[:16]):
            if not isinstance(row, dict) or not isinstance(
                message := row.get("message"), str
            ):
                continue
            if (bearer and bearer in message) or PR_CREDENTIAL_LIKE.search(message):
                continue
            message = "".join(
                " " if unicodedata.category(char).startswith("C") else char
                for char in message
            ).strip()
            if message:
                bounded = message.encode()[:MAX_PR_MESSAGE_BYTES].decode(
                    "utf-8", errors="ignore"
                )
                messages.append({"error_index": index, "message": bounded})
            if len(messages) == MAX_PR_MESSAGES:
                break
    return details or {"body": "unrecognized-json"}, messages


def token_rejection(raw):
    message = "GitHub rejected installation token issuance (HTTP 422)."
    try:
        detail = json.loads(raw)
    except (ValueError, UnicodeError):
        return message
    if not isinstance(detail, dict):
        return message
    errors = detail.get("errors", [])
    fields = [detail]
    if isinstance(errors, list):
        fields.extend(row for row in errors if isinstance(row, dict))
    text = " ".join(
        value.casefold()
        for row in fields
        for key in ("message", "field", "code")
        if isinstance(value := row.get(key), str)
    )
    if "metadata" in text:
        return message + " GitHub identified the metadata permission."
    if "repositories" in text or "repository" in text:
        return message + " GitHub identified repository scope."
    if "permission" in text:
        return message + " GitHub identified permission scope."
    return message


def verify_identity(app_id, jwt, request):
    app = request("GET", "/app", bearer=jwt)
    require(
        app["id"] == app_id
        and app["slug"] == SLUG
        and app["owner"]["id"] == OWNER_ID
        and app["permissions"] == PERMISSIONS,
        "GitHub App identity or registered permissions mismatch.",
    )
    path = f"/app/installations/{INSTALLATION_ID}"
    installation = request("GET", path, bearer=jwt)
    require(
        installation["id"] == INSTALLATION_ID
        and installation["app_id"] == app_id
        and installation["app_slug"] == SLUG
        and installation["account"]["id"] == OWNER_ID
        and installation["account"]["login"].casefold() == OWNER.casefold()
        and installation["repository_selection"] == "selected"
        and installation["permissions"] == PERMISSIONS
        and installation["suspended_at"] is None,
        "GitHub installation identity, scope, permissions, or availability mismatch.",
    )
    bot = request("GET", "/users/emuru-bot%5Bbot%5D")
    require(
        bot["id"] == BOT_ID and bot["login"] == BOT and bot["type"] == "Bot",
        "GitHub bot identity mismatch.",
    )
    return path


def verify(app_id, repositories=(), *, request=api, signer=sign_jwt, clock=time.time):
    jwt = signer(app_id, int(clock()))
    path = verify_identity(app_id, jwt, request)
    return {
        "app_id": app_id,
        "installation_id": INSTALLATION_ID,
        "owner": OWNER,
        "owner_id": OWNER_ID,
        "repository_selection": "selected",
        "verified_repositories": [
            verify_repository(name, jwt, path, request, clock) for name in repositories
        ],
        "bot_login": BOT,
        "bot_user_id": BOT_ID,
    }


def repository_path(name, jwt, request):
    require(
        isinstance(name, str)
        and re.fullmatch(r"[A-Za-z0-9._-]{1,100}", name)
        and name not in {".", ".."},
        "Supply the repository name without its owner or URL.",
    )
    path = f"/repos/{OWNER}/{name}"
    membership = request("GET", f"{path}/installation", bearer=jwt)
    require(
        membership["id"] == INSTALLATION_ID and membership["app_slug"] == SLUG,
        "Repository belongs to a different GitHub App installation.",
    )
    return path


def repository_matches(row, name, repository_id):
    return (
        type(row["id"]) is int
        and row["id"] > 0
        and (repository_id is None or row["id"] == repository_id)
        and row["owner"]["id"] == OWNER_ID
        and row["full_name"].casefold() == f"{OWNER}/{name}".casefold()
    )


@contextmanager
def scoped_token(
    request, jwt, installation_path, name, repository_id, permissions, clock
):
    result = request(
        "POST",
        f"{installation_path}/access_tokens",
        bearer=jwt,
        body={"permissions": permissions}
        | (
            {"repositories": [name]}
            if repository_id is None
            else {"repository_ids": [repository_id]}
        ),
        status=201,
    )
    token = result.get("token")
    now = datetime.fromtimestamp(clock(), UTC)
    fence = (now + timedelta(hours=1, minutes=1)).timestamp()
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,4096}", token):
        raise TokenRevocationError(fence)
    try:
        expiration = datetime.fromisoformat(result["expires_at"])
        require(
            expiration.tzinfo is not None
            and now < expiration
            and expiration.timestamp() <= fence,
            "Invalid token expiry.",
        )
        fence = expiration.timestamp()
        require(
            result["permissions"] == permissions,
            "Repository token has unexpected permissions.",
        )
        if repository_id is not None:
            rows = result.get("repositories")
            require(
                isinstance(rows, list)
                and len(rows) == 1
                and repository_matches(rows[0], name, repository_id),
                "Issued repository scope does not match the pinned repository.",
            )
        scope = request("GET", "/installation/repositories?per_page=2", bearer=token)
        rows = scope["repositories"]
        require(
            scope["total_count"] == 1 and isinstance(rows, list) and len(rows) == 1,
            "Verification token did not resolve to exactly one repository.",
        )
        repo = rows[0]
        require(
            repository_matches(repo, name, repository_id),
            "Repository identity mismatch.",
        )
        yield token, repo["id"], expiration.timestamp()
    finally:
        try:
            request("DELETE", "/installation/token", bearer=token, status=204)
        except (
            QualificationError,
            OSError,
            ValueError,
            http.client.HTTPException,
        ):
            raise TokenRevocationError(fence) from None


def verify_repository(name, jwt, installation_path, request, clock):
    path = repository_path(name, jwt, request)
    with scoped_token(
        request, jwt, installation_path, name, None, METADATA_ONLY, clock
    ) as (
        token,
        repo_id,
        _,
    ):
        metadata = request("GET", path, bearer=token)
        require(
            repository_matches(metadata, name, repo_id)
            and type(metadata["private"]) is bool,
            "Repository metadata identity mismatch.",
        )
        return {
            "id": repo_id,
            "full_name": f"{OWNER}/{name}",
            "private": metadata["private"],
        }


@contextmanager
def publication_token(
    app_id,
    name,
    repository_id,
    operation,
    *,
    request=api,
    signer=sign_jwt,
    clock=time.time,
):
    permissions = {
        "read": {"contents": "read"},
        "push": {"contents": "write"},
        "pr": {"pull_requests": "write"},
        "pr-read": {"pull_requests": "read"},
    }.get(operation)
    require(
        permissions is not None and type(repository_id) is int and repository_id > 0,
        "Invalid GitHub App operation or repository identity.",
    )
    jwt = signer(app_id, int(clock()))
    installation = verify_identity(app_id, jwt, request)
    path = repository_path(name, jwt, request)
    with scoped_token(
        request,
        jwt,
        installation,
        name,
        repository_id,
        METADATA_ONLY | permissions,
        clock,
    ) as (token, repo_id, expiration):
        metadata = request("GET", path, bearer=token)
        require(
            repository_matches(metadata, name, repo_id),
            "Repository metadata identity mismatch.",
        )
        require(clock() < expiration, "Installation token expired before use.")
        yield token


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--app-id",
        type=int,
        required=True,
        help="Numeric App ID in GitHub App settings",
    )
    parser.add_argument(
        "--repository",
        action="append",
        default=[],
        help="Selected repo name, repeatable",
    )
    args = parser.parse_args()
    try:
        require(
            args.app_id > 0 and args.app_id != INSTALLATION_ID,
            "Supply the App ID from App settings.",
        )
        account = pwd.getpwnam("emuru-publish")
        group = grp.getgrnam("emuru-publish")
        require(
            account.pw_uid != 0
            and account.pw_gid == group.gr_gid
            and not group.gr_mem
            and (os.geteuid(), os.getegid()) == (account.pw_uid, account.pw_gid)
            and set(os.getgroups()) <= {account.pw_gid}
            and account.pw_shell == "/usr/sbin/nologin"
            and not any(
                user.pw_gid == group.gr_gid and user.pw_name != account.pw_name
                for user in pwd.getpwall()
            ),
            "Run as the dedicated non-root emuru-publish account.",
        )
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        metadata = verify(args.app_id, args.repository)
    except QualificationError as exc:
        parser.exit(1, f"{exc}\n")
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
        http.client.HTTPException,
        subprocess.TimeoutExpired,
    ):
        parser.exit(
            1,
            "GitHub App qualification failed. Check key access, network and API availability.\n",
        )
    print(json.dumps(metadata, indent=2))


if __name__ == "__main__":
    main()

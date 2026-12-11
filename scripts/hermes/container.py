"""Initialize and operate the isolated EMURU Docker deployment."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import stat
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from emuru.deployment import (
    READY_CHECKPOINT,
    gateway_identity,
    snapshot_source,
    source_identity,
)
from emuru.environment import load_env, read_env, write_env
from emuru.models import observations
from emuru.models.gateway import (
    LOCAL_FALLBACK_ENABLED,
    private_path,
    read_route,
    render,
    valid_qualification,
    write_private,
)
from emuru.models.groq import gateway_secret
from emuru.projects import supervisor, supervisor_lifecycle
from emuru.telegram.queue import QueueDiagnosticsError, diagnostics

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = ROOT / "infra/docker/compose.yaml"
DEFAULT_HOME = Path.home() / ".local/state/emuru/container"
DEPLOYMENT_ENV = ROOT / "infra/docker/deployment.env"
CONTAINER_VAULT_PATH = Path("/state/vault")
PROJECT_NAME = "emuru"

COMPOSE_LAYOUT_TRANSITION = {
    "infra/docker/compose.yaml": (
        "54a54bec6edf8b1425594a96bf5007a43211c315c2a34a468861df52145543ae",
        "c1daf88c5ddea1c5c8fc8b4cb1851f61c6e01ec8d23c117bf78d987095a59d3d",
    ),
    "infra/docker/repository-dispatch.compose.yaml": (
        "fd9e4bf44f6518024c44af84107b2c37d294ee918e4544d6add0f24d7127382b",
        "f6438e73edc742947fc55d43d08e9d220786c4de334662dbd767217c0a400352",
    ),
}
PREVIOUS_CODER_COMPOSE = "infra/docker/restricted-coder.compose.yaml"
PREVIOUS_CODER_DIGEST = (
    "eeef0526dd3c96cfb5bd2b5563c1dc5644a6697e421988f05fc1b2ba9e42beed"
)

UPSTREAM_KEYS = {
    "ollama": "OLLAMA_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openai-api": "OPENAI_API_KEY",
}
DEPLOYMENT_PATHS = {
    "EMURU_PROFILE": "profiles/emuru",
    "EMURU_STATE": "state",
    "EMURU_RUNTIME": "runtime",
    "EMURU_ROUTE": "route.json",
    "EMURU_GATEWAY_CONFIG": "litellm.yaml",
    "EMURU_GATEWAY_KEY_FILE": "gateway.key",
    "EMURU_OLLAMA_STATE": "ollama",
    **{
        f"EMURU_{name}_FILE": name.removesuffix("_API_KEY").lower() + "-api.key"
        for name in UPSTREAM_KEYS.values()
    },
}
SIDECAR_SETTINGS = {
    "EMURU_REPOSITORY_PROVIDER",
    "EMURU_REPOSITORY_SOCKET_DIR",
    "EMURU_PUBLICATION_REPOSITORY",
    "EMURU_PUBLICATION_WORKING_BRANCH",
    "EMURU_PUBLICATION_SOCKET_DIR",
    "EMURU_PUBLICATION_STATE_DIR",
    "EMURU_PUBLICATION_KEY_PARENT",
    "EMURU_PUBLICATION_GITHUB_REPOSITORY",
    "EMURU_PUBLICATION_GITHUB_REPOSITORY_ID",
    "EMURU_REPOSITORY_CREATION",
    "VERIFIER_CREDENTIAL_DIR",
}
PRIVATE_DIRECTORIES = (
    "EMURU_PROFILE",
    "EMURU_STATE",
    "EMURU_RUNTIME",
    "EMURU_OLLAMA_STATE",
)


@contextmanager
def lifecycle_lock():
    path = DEPLOYMENT_ENV.with_suffix(".lock")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as stream:
        info = os.fstat(fd)
        if (
            info.st_uid != os.getuid()
            or not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
        ):
            raise ValueError("Lifecycle lock permissions mismatch")
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def deployment_home(value=None):
    path = Path(value or os.environ.get("EMURU_CONTAINER_HOME", DEFAULT_HOME))
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Container home must be an absolute path without '..'")
    return path


def _make_private_directory(path):
    path = private_path(path)
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    if path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o777 != 0o700:
        raise ValueError(f"Private directory must be owner-owned and mode 0700: {path}")


def _write_if_missing(path, value):
    if path.exists():
        info = path.stat()
        if (
            not info.st_mode & 0o100000
            or info.st_uid != os.getuid()
            or info.st_mode & 0o777 != 0o600
        ):
            raise ValueError(f"Private file must be owner-owned and mode 0600: {path}")
        return
    write_private(path, value)


def _deployment_paths(home):
    home = private_path(home)
    paths = {
        key: private_path(home / relative) for key, relative in DEPLOYMENT_PATHS.items()
    }
    for name in ("config.yaml", "vault-target.json", ".env"):
        private_path(paths["EMURU_PROFILE"] / name)
    return paths


def prepare_deployment(home, vault, owner_id):
    """Prepare private directories and Compose values without reading live state."""
    paths = _deployment_paths(home)
    _make_private_directory(home)
    for key in PRIVATE_DIRECTORIES:
        _make_private_directory(paths[key])
    return {
        "EMURU_UID": os.getuid(),
        "EMURU_GID": os.getgid(),
        "EMURU_TELEGRAM_OWNER_ID": owner_id,
        "EMURU_VAULT": vault,
        **paths,
    }


def _saved_owner_id():
    path = DEPLOYMENT_ENV
    if not path.is_file():
        return ""
    for line in path.read_text().splitlines():
        key, separator, value = line.partition("=")
        if key == "EMURU_TELEGRAM_OWNER_ID" and separator:
            return value.strip("'\"")
    return ""


def _vault_path():
    raw = os.environ.get("EMURU_VAULT_PATH", "")
    path = Path(raw)
    if (
        not raw
        or not path.is_absolute()
        or ".." in path.parts
        or not path.is_dir()
        or path.is_symlink()
        or not (path / ".git").exists()
        or not (path / "00_Inbox").is_dir()
    ):
        raise ValueError("EMURU_VAULT_PATH must be an absolute Git vault with 00_Inbox")
    return path.resolve()


def initialize(
    home=None, route_source=None, telegram_owner_id=None, workspace_env=None
):
    """Create one private deployment and return its Compose environment path."""
    if DEPLOYMENT_ENV.exists():
        saved_deployment(home)
        if route_source is not None or telegram_owner_id is not None:
            raise ValueError(
                "Deployment already initialized; edit private state explicitly"
            )
        return DEPLOYMENT_ENV
    if workspace_env is not None:
        workspace_env = private_path(workspace_env)
        load_env(workspace_env)
    home = private_path(deployment_home(home))
    env_path = private_path(DEPLOYMENT_ENV)
    _deployment_paths(home)
    source = private_path(route_source or home / "route.json")
    vault = _vault_path()
    route = read_route(source)
    owner_id = str(
        telegram_owner_id
        or os.environ.get("EMURU_TELEGRAM_OWNER_ID", "")
        or _saved_owner_id()
    )
    if not owner_id.isascii() or not owner_id.isdecimal() or int(owner_id) <= 0:
        raise ValueError(
            "A positive Telegram owner ID is required; pass --telegram-owner-id"
        )
    values = prepare_deployment(home, vault, owner_id)
    values.update(
        {
            key: os.environ[key]
            for key in sorted(SIDECAR_SETTINGS)
            if os.environ.get(key)
        }
    )
    _write_if_missing(
        home / "profiles/emuru/config.yaml", "model: {}\nmcp_servers: {}\n"
    )
    write_private(
        home / "profiles/emuru/vault-target.json",
        json.dumps({"mode": "real", "vault_path": str(CONTAINER_VAULT_PATH)}) + "\n",
    )

    key_path = values["EMURU_GATEWAY_KEY_FILE"]
    gateway_key = os.environ.get("EMURU_GATEWAY_KEY", "")
    if not gateway_key and key_path.exists():
        _write_if_missing(key_path, "")
        gateway_key = key_path.read_text().strip()
    gateway_key = gateway_key or "sk-" + secrets.token_hex(32)
    write_private(key_path, gateway_key + "\n")
    if workspace_env is not None:
        write_env(workspace_env, {"EMURU_GATEWAY_KEY": gateway_key})

    provider = route["primary"]["provider"]
    selected_key = "GROQ_API_KEY" if provider == "groq" else UPSTREAM_KEYS[provider]
    for name in UPSTREAM_KEYS.values():
        secret_path = values[f"EMURU_{name}_FILE"]
        value = os.environ.get(name, "") if name == selected_key else ""
        if name == "GEMINI_API_KEY" and not value and name == selected_key:
            value = os.environ.get("GOOGLE_API_KEY", "")
        write_private(secret_path, value + "\n")
    telegram_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    write_private(
        home / "profiles/emuru/.env",
        f"TELEGRAM_BOT_TOKEN={shlex.quote(telegram_token)}\n",
    )
    route_path = values["EMURU_ROUTE"]
    write_private(route_path, json.dumps(route, indent=2) + "\n")
    write_private(values["EMURU_GATEWAY_CONFIG"], render(route))

    fd, temporary = tempfile.mkstemp(dir=env_path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(
                "".join(
                    f"{key}={shlex.quote(str(value))}\n"
                    for key, value in values.items()
                )
            )
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, env_path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return env_path


def compose(home, *arguments):
    if arguments[:1] in {("config",), ("run",), ("build",), ("pull",), ("logs",)}:
        saved_deployment(home)
        env_path = DEPLOYMENT_ENV
    elif arguments[:1] in {("down",), ("ps",)}:
        env_path = private_path(DEPLOYMENT_ENV)
        info = env_path.stat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise ValueError("Deployment metadata must be owner-owned and mode 0600")
        if home is not None or os.environ.get("EMURU_CONTAINER_HOME"):
            expected = str(deployment_home(home) / "profiles/emuru")
            saved = next(
                (
                    line.partition("=")[2]
                    for line in env_path.read_text().splitlines()
                    if line.startswith("EMURU_PROFILE=")
                ),
                "",
            )
            if shlex.split(saved) != [expected]:
                raise ValueError("Saved deployment does not match the requested home")
    else:
        raise ValueError("Unsupported Compose operation")
    command = [
        "docker",
        "compose",
        "--project-name",
        PROJECT_NAME,
        "--env-file",
        str(env_path),
        "-f",
        str(COMPOSE_FILE),
        *sidecar_options(),
        *arguments,
    ]
    return subprocess.run(command, check=True).returncode


def sidecar_services():
    return [
        *(["restricted-coder"] if os.environ.get("EMURU_REPOSITORY_PROVIDER") else []),
        *(["publication"] if os.environ.get("EMURU_PUBLICATION_REPOSITORY") else []),
        *(["ruleset-verifier"] if os.environ.get("VERIFIER_CREDENTIAL_DIR") else []),
    ]


def sidecar_overlays():
    files = {
        "restricted-coder": ("repository-dispatch",),
        "publication": ("publication",),
        "ruleset-verifier": (),
    }
    return [
        f"infra/docker/{name}.compose.yaml"
        for service in sidecar_services()
        for name in files[service]
    ]


def sidecar_options():
    return [
        *(
            ["--profile", "restricted-coder"]
            if "restricted-coder" in sidecar_services()
            else []
        ),
        *(
            ["--profile", "ruleset-verifier"]
            if "ruleset-verifier" in sidecar_services()
            else []
        ),
        *(
            argument
            for path in sidecar_overlays()
            for argument in ("-f", str(ROOT / path))
        ),
    ]


def deployment_metadata(home=None):
    """Read bindings even when the vault or runtime services are unavailable."""
    env_path = private_path(DEPLOYMENT_ENV)
    info = env_path.stat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600
    ):
        raise ValueError("Deployment metadata must be owner-owned and mode 0600")
    values = {}
    for line in env_path.read_text().splitlines():
        key, separator, raw = line.partition("=")
        if (
            not separator
            or key in values
            or key
            not in {
                "EMURU_UID",
                "EMURU_GID",
                "EMURU_TELEGRAM_OWNER_ID",
                "EMURU_VAULT",
                *DEPLOYMENT_PATHS,
                *SIDECAR_SETTINGS,
            }
        ):
            raise ValueError("Invalid deployment metadata")
        parsed = shlex.split(raw)
        if len(parsed) != 1:
            raise ValueError("Invalid deployment metadata")
        values[key] = parsed[0]
    if values.keys() - SIDECAR_SETTINGS != {
        "EMURU_UID",
        "EMURU_GID",
        "EMURU_TELEGRAM_OWNER_ID",
        "EMURU_VAULT",
        *DEPLOYMENT_PATHS,
    }:
        raise ValueError("Incomplete deployment metadata")
    if values["EMURU_UID"] != str(os.getuid()) or values["EMURU_GID"] != str(
        os.getgid()
    ):
        raise ValueError("Deployment identity mismatch")
    owner = values["EMURU_TELEGRAM_OWNER_ID"]
    if not owner.isascii() or not owner.isdecimal() or int(owner) <= 0:
        raise ValueError("Invalid Telegram owner")
    profile = private_path(values["EMURU_PROFILE"])
    if profile.name != "emuru" or profile.parent.name != "profiles":
        raise ValueError("Invalid deployment profile path")
    saved_home = profile.parents[1]
    if profile != saved_home / "profiles/emuru" or (
        (home is not None or os.environ.get("EMURU_CONTAINER_HOME"))
        and saved_home != deployment_home(home)
    ):
        raise ValueError("Saved deployment does not match the requested home")
    for key, relative in DEPLOYMENT_PATHS.items():
        if private_path(values[key]) != saved_home / relative:
            raise ValueError("Deployment path mismatch")
    return values


def configure_lifecycle(home, command):
    values = deployment_metadata(home)
    unsaved = sorted(
        key for key in SIDECAR_SETTINGS if os.environ.get(key) and key not in values
    )
    if unsaved:
        raise ValueError(
            f"Save deployment settings in {DEPLOYMENT_ENV}: {', '.join(unsaved)}"
        )
    for key, value in values.items():
        if os.environ.get(key, value) != value:
            raise ValueError(f"{key} conflicts with saved deployment settings")
        if key in SIDECAR_SETTINGS:
            os.environ[key] = value
    if command not in {"wake", "up", "rollback"}:
        return
    provider = os.environ.get("EMURU_REPOSITORY_PROVIDER")
    publisher = os.environ.get("EMURU_PUBLICATION_REPOSITORY")
    if os.environ.get("EMURU_REPOSITORY_SOCKET_DIR") and not provider:
        raise ValueError("Configure EMURU_REPOSITORY_PROVIDER for repository dispatch")
    if os.environ.get("VERIFIER_CREDENTIAL_DIR") and not publisher:
        raise ValueError("Ruleset verification requires a configured publisher")
    if not publisher and any(
        os.environ.get(key)
        for key in SIDECAR_SETTINGS
        if key.startswith("EMURU_PUBLICATION_")
    ):
        raise ValueError("Configure EMURU_PUBLICATION_REPOSITORY for publication")
    if os.environ.get("EMURU_REPOSITORY_CREATION") == "1" and not publisher:
        raise ValueError("Repository creation requires a configured publisher")
    for key, enabled in (
        ("VERIFIER_CREDENTIAL_DIR", os.environ.get("VERIFIER_CREDENTIAL_DIR")),
        ("EMURU_REPOSITORY_SOCKET_DIR", provider),
        ("EMURU_PUBLICATION_SOCKET_DIR", publisher),
        ("EMURU_PUBLICATION_STATE_DIR", publisher),
        ("EMURU_PUBLICATION_KEY_PARENT", publisher),
    ):
        if enabled:
            path = Path(os.environ.get(key, ""))
            if not path.is_absolute() or not private_path(path).is_dir():
                raise ValueError(f"Provision the dedicated directory for {key}")
    if os.environ.get("VERIFIER_CREDENTIAL_DIR"):
        credential = Path(os.environ["VERIFIER_CREDENTIAL_DIR"])
        mounts = [
            ROOT,
            Path(values["EMURU_PROFILE"]).parents[1],
            Path(values["EMURU_VAULT"]),
        ]
        mounts.extend(
            Path(os.environ[key])
            for key in SIDECAR_SETTINGS
            if key.endswith(("_DIR", "_PARENT"))
            and key != "VERIFIER_CREDENTIAL_DIR"
            and key in os.environ
        )
        info = credential.stat()
        if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (
            20003,
            20003,
            0o700,
        ):
            raise ValueError(
                "Provision the verifier credential directory as 20003:20003 mode 0700"
            )
        if any(
            credential.is_relative_to(path) or path.is_relative_to(credential)
            for path in mounts
        ):
            raise ValueError(
                "Verifier credentials require a separate directory outside deployment mounts"
            )
    profile = Path(values["EMURU_PROFILE"])
    if not read_env(private_path(profile / ".env")).get("TELEGRAM_BOT_TOKEN"):
        raise ValueError("Provision TELEGRAM_BOT_TOKEN in the private Telegram profile")
    route = read_route(values["EMURU_ROUTE"])
    config = private_path(values["EMURU_GATEWAY_CONFIG"])
    if not config.exists():
        with lifecycle_lock():
            if not config.exists():
                write_private(config, render(route))
    upstream = UPSTREAM_KEYS.get(route["primary"]["provider"])
    if not upstream and not read_env(ROOT / ".env").get("GROQ_API_KEY"):
        raise ValueError("Provision GROQ_API_KEY in the owner-only workspace .env")
    required = ["EMURU_GATEWAY_KEY_FILE"]
    if upstream:
        required.append(f"EMURU_{upstream}_FILE")
    for key in required:
        path = private_path(values[key])
        if path.exists():
            _write_if_missing(path, "")
        if not path.is_file() or not path.read_bytes().strip():
            raise ValueError(f"Provision the credential in {key}")


def saved_deployment(home=None):
    """Read the initialized deployment without changing private files."""
    values = deployment_metadata(home)
    profile = Path(values["EMURU_PROFILE"])
    saved_home = profile.parents[1]
    home_info = saved_home.stat()
    if home_info.st_uid != os.getuid() or stat.S_IMODE(home_info.st_mode) != 0o700:
        raise ValueError("Deployment home permissions mismatch")
    for key, relative in DEPLOYMENT_PATHS.items():
        path = private_path(values[key])
        if path != saved_home / relative:
            raise ValueError("Deployment path mismatch")
        info = path.stat()
        mode = 0o700 if key in PRIVATE_DIRECTORIES else 0o600
        if (
            info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != mode
            or not (
                stat.S_ISDIR(info.st_mode)
                if key in PRIVATE_DIRECTORIES
                else stat.S_ISREG(info.st_mode)
            )
        ):
            raise ValueError("Deployment permissions mismatch")
    route = read_route(values["EMURU_ROUTE"])
    if Path(values["EMURU_GATEWAY_CONFIG"]).read_text() != render(route):
        raise ValueError("Gateway config does not match selected route")
    target = profile / "vault-target.json"
    info = target.stat()
    if (
        info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or json.loads(target.read_text())
        != {"mode": "real", "vault_path": str(CONTAINER_VAULT_PATH)}
    ):
        raise ValueError("Private vault target mismatch")
    vault = private_path(values["EMURU_VAULT"])
    if (
        not vault.is_dir()
        or not (vault / ".git").exists()
        or not (vault / "00_Inbox").is_dir()
    ):
        raise ValueError("Saved vault unavailable")
    return values


def ensure_image(root=None, *, build=True, previous_layout=False):
    """Build with Docker's cache and verify bytes, rather than trusting a tag."""
    root = ROOT if root is None else root
    identity = (
        source_identity(root, previous_layout=True)
        if previous_layout
        else source_identity(root)
    )
    tag = f"emuru:local-{identity}"

    def image_record():
        result = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{json .}}", tag],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode:
            return None
        record = json.loads(result.stdout)
        if (
            record.get("Config", {}).get("Labels", {}).get("io.emuru.source")
            != identity
        ):
            raise ValueError("Image source label mismatch")
        return record["Id"]

    image = image_record()
    if image is None:
        if not build:
            raise ValueError(
                "Verified rollback image unavailable; rollback never builds"
            )
        subprocess.run(
            [
                "docker",
                "build",
                "--pull=false",
                "--tag",
                tag,
                "--label",
                f"io.emuru.source={identity}",
                str(root),
            ],
            check=True,
        )
        image = image_record()
        if image is None:
            raise ValueError("Updated image unavailable")
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "/opt/emuru/.venv/bin/python",
            image,
            "-m",
            "emuru.deployment",
            "identity",
            "--expect",
            identity,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    return identity, image


def prepare_update(command, values, rollback_source=None):
    """Prepare one release without changing credentials, bindings, or database state."""
    profile_home = Path(values["EMURU_PROFILE"])
    home = profile_home.parents[1]
    if rollback_source is None:
        identity, image = ensure_image()
        snapshot = snapshot_source(ROOT, home, identity)
    else:
        if not re.fullmatch(r"[0-9a-f]{64}", rollback_source):
            raise ValueError("Invalid rollback source identity")
        snapshot = private_path(home / "sources" / rollback_source)
        previous_layout = source_identity(snapshot) != rollback_source
        if previous_layout and (
            not (snapshot / PREVIOUS_CODER_COMPOSE).is_file()
            or source_identity(snapshot, previous_layout=True) != rollback_source
        ):
            raise ValueError("Rollback source snapshot mismatch")
        from emuru.deployment import check_review_state

        check_review_state(profile_home, snapshot)
        projects = snapshot / "src/emuru/projects"
        if (snapshot / "scripts/hermes/coder.py").exists() or any(
            intake.is_file() and "def recover_legacy(" in intake.read_text()
            for intake in (
                projects / "repository_intent.py",
                projects / "coder/coder_intent.py",
            )
        ):
            raise ValueError("Rollback target still has a retired coder launcher.")
        if supervisor.enabled(profile_home):
            target = snapshot / "src/emuru/deployment.py"
            if "def check_rollback_projects(" not in target.read_text():
                raise ValueError(
                    "Rollback target lacks the pinned project state reader"
                )
        for name in (
            "infra/docker/compose.yaml",
            "infra/docker/deployment-lock.json",
            "infra/hermes/runtime-lock.json",
            *sidecar_overlays(),
        ):
            old, current = (snapshot / name).read_bytes(), (ROOT / name).read_bytes()
            if old == current:
                continue
            if (
                name == "infra/docker/publication.compose.yaml"
                and "ruleset-verifier" not in sidecar_services()
                and hashlib.sha256(old).hexdigest()
                == "1474b9eb5ec70bb4b8c7c64e3f3622b2efe898064ef6bf20c7c086205c3d54fe"
                and hashlib.sha256(current).hexdigest()
                == "f11ae529f806f42e43b946d81be7a7d302fab7263207548f4b042d7417fe485e"
            ):
                continue
            if not previous_layout or tuple(
                hashlib.sha256(data).hexdigest() for data in (old, current)
            ) != COMPOSE_LAYOUT_TRANSITION.get(name):
                raise ValueError("Rollback runtime or orchestration is incompatible")
        if previous_layout:
            if "restricted-coder" in sidecar_services() and (
                hashlib.sha256(
                    (snapshot / PREVIOUS_CODER_COMPOSE).read_bytes()
                ).hexdigest()
                != PREVIOUS_CODER_DIGEST
            ):
                raise ValueError("Rollback runtime or orchestration is incompatible")
            identity, image = ensure_image(snapshot, build=False, previous_layout=True)
        else:
            identity, image = ensure_image(snapshot, build=False)
    env = {
        **os.environ,
        "EMURU_IMAGE": image,
        "EMURU_SOURCE_ID": identity,
        "EMURU_SOURCE_ROOT": str(snapshot),
        "EMURU_GATEWAY_ID": gateway_identity(snapshot),
    }
    subprocess.run(
        [
            *command,
            "run",
            "--rm",
            "--no-deps",
            "--pull",
            "never",
            "emuru",
            "/opt/emuru/.venv/bin/python",
            "-m",
            "emuru.deployment",
            "profile-sync" if rollback_source is None else "rollback-check",
            *([] if rollback_source is None else ["--expect", identity]),
        ],
        check=True,
        env=env,
    )
    if rollback_source is None and source_identity(ROOT) != identity:
        raise ValueError("Source changed during update; retry wake")
    return env


def record_release(values, env):
    home = Path(values["EMURU_PROFILE"])
    source = Path(env["EMURU_SOURCE_ROOT"])
    record = private_path(home.parents[1] / "release.json")
    payload = (
        json.dumps(
            {
                "source": env["EMURU_SOURCE_ID"],
                "image": env["EMURU_IMAGE"],
                "gateway": env["EMURU_GATEWAY_ID"],
                "configuration": hashlib.sha256(
                    (home / "config.yaml").read_bytes()
                ).hexdigest(),
                "guidance": hashlib.sha256((home / "SOUL.md").read_bytes()).hexdigest(),
                "hermes_commit": json.loads(
                    (source / "infra/hermes/runtime-lock.json").read_text()
                )["commit"],
                "litellm": json.loads(
                    (source / "infra/docker/deployment-lock.json").read_text()
                )["litellm"],
            },
            sort_keys=True,
        )
        + "\n"
    )
    if not record.exists() or record.read_text() != payload:
        write_private(record, payload)


def verify_release(command, env):
    """Verify the actual running image and gateway release labels, never just a tag."""
    for service in ("emuru", "litellm", *sidecar_services()):
        identifier = subprocess.run(
            [*command, "ps", "--quiet", service],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        ).stdout.split()
        if len(identifier) != 1:
            raise ValueError("Deployment service identity unavailable")
        record = json.loads(
            subprocess.run(
                [
                    "docker",
                    "inspect",
                    "--format",
                    '{"image":{{json .Image}},"source":{{json (index .Config.Labels "io.emuru.source")}},"status":{{json .State.Status}},"health":{{with .State.Health}}{{json .Status}}{{else}}null{{end}}}',
                    identifier[0],
                ],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        )
        if record["status"] != "running" or (
            service in ("emuru", "litellm")
            and record["source"] != env["EMURU_SOURCE_ID"]
        ):
            raise ValueError("Running deployment source mismatch")
        if service in sidecar_services() and (
            record["image"] != env["EMURU_IMAGE"] or record["health"] != "healthy"
        ):
            raise ValueError("Running repository sidecar identity or health mismatch")
        if service == "emuru" and record["image"] != env["EMURU_IMAGE"]:
            raise ValueError("Running worker image mismatch")
        if service == "litellm":
            pins = json.loads((ROOT / "infra/docker/deployment-lock.json").read_text())
            expected = subprocess.run(
                ["docker", "image", "inspect", "--format", "{{.Id}}", pins["litellm"]],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            if record["image"] != expected:
                raise ValueError("Running gateway image mismatch")


def require_systemd_idle():
    service = subprocess.run(
        ["systemctl", "--user", "is-active", "emuru-telegram.service"],
        check=False,
        capture_output=True,
        text=True,
    )
    if service.returncode not in (0, 3) or service.stdout.strip() not in (
        "active",
        "inactive",
        "failed",
    ):
        raise ValueError("Cannot establish systemd poller state")
    if service.stdout.strip() == "active":
        raise ValueError("Systemd Telegram poller is active")


def wake(home=None, *, rollback_source=None):
    with lifecycle_lock(), ExitStack() as resources:
        values = saved_deployment(home)
        profile_home = Path(values["EMURU_PROFILE"])
        if rollback_source is None:
            project_warning = supervisor_lifecycle.wake_inspection(profile_home, ROOT)
        else:
            project_warning = supervisor_lifecycle.wake_inspection(
                profile_home, ROOT, rollback=True
            )
        if rollback_source is not None and project_warning:
            raise ValueError(
                f"Rollback requires reconciled project work. {project_warning}"
            )
        require_systemd_idle()
        command = [
            "docker",
            "compose",
            "--project-name",
            PROJECT_NAME,
            "--env-file",
            str(DEPLOYMENT_ENV),
            "-f",
            str(COMPOSE_FILE),
            *sidecar_options(),
        ]
        running = subprocess.run(
            [*command, "ps", "--status", "running", "--services", "emuru"],
            check=True,
            capture_output=True,
            text=True,
        )
        if running.stdout.strip() == "emuru":
            if rollback_source is not None:
                raise ValueError("Stop the worker before rollback")
            if supervisor.enabled(profile_home):
                try:
                    identity, image = ensure_image(build=False)
                    verify_release(
                        command,
                        {
                            **os.environ,
                            "EMURU_SOURCE_ID": identity,
                            "EMURU_IMAGE": image,
                        },
                    )
                    project_warning = supervisor_lifecycle.clear_after_wake(
                        profile_home, ROOT, image=image
                    )
                except (ValueError, OSError, subprocess.CalledProcessError) as error:
                    project_warning = f"Running release compatibility unproven; sleep fence retained ({type(error).__name__})."
            elif sidecar_services():
                identity, image = ensure_image(build=False)
                verify_release(
                    command,
                    {**os.environ, "EMURU_SOURCE_ID": identity, "EMURU_IMAGE": image},
                )
            if project_warning:
                raise ValueError(f"EMURU degraded: {project_warning}")
            report = status(home)
            readiness = report["state"]
            if report["services"].get("ollama") != "running":
                readiness = "UNAVAILABLE"
            if readiness != "READY":
                raise ValueError(
                    f"Running deployment readiness: {readiness}. Check service status."
                )
            print(
                "EMURU worker already running; updates deferred until explicit sleep/wake"
            )
            return
        if running.stdout.strip():
            raise ValueError("Unexpected Compose worker state")
        existing = subprocess.run(
            [*command, "ps", "--all", "--format", "json", "emuru", *sidecar_services()],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        if existing:
            records = (
                json.loads(existing)
                if existing.startswith("[")
                else [json.loads(line) for line in existing.splitlines()]
            )
            if any(item.get("State") not in STOPPED_STATES for item in records):
                raise ValueError("Worker is not safely stopped")
        env = (
            prepare_update(command, values)
            if rollback_source is None
            else prepare_update(command, values, rollback_source)
        )
        if (
            "EMURU_ROUTE" in values
            and read_route(values["EMURU_ROUTE"])["primary"]["provider"] == "groq"
        ):
            env["EMURU_GROQ_API_KEY_FILE"] = resources.enter_context(
                gateway_secret(ROOT / ".env")
            )
        if "publication" in sidecar_services():
            subprocess.run(
                [
                    *command,
                    "run",
                    "--rm",
                    "--no-deps",
                    "--entrypoint",
                    "/opt/emuru/.venv/bin/python",
                    "publication",
                    "-I",
                    "-B",
                    "-c",
                    "from emuru.projects import github_app as app; import time; app.sign_jwt(app.APP_ID, int(time.time()))",
                ],
                check=True,
                env=env,
            )
        subprocess.run(
            [
                *command,
                "up",
                "-d",
                "--wait",
                "--wait-timeout",
                "180",
                "--pull",
                "missing" if rollback_source is None else "never",
                "--no-build",
                "ollama",
                "litellm",
            ],
            check=True,
            env=env,
        )
        subprocess.run(
            [
                *command,
                "run",
                "--rm",
                "--no-deps",
                "litellm",
                "python",
                "-m",
                "emuru.models.startup",
            ],
            check=True,
            env=env,
        )
        for args in (
            ("scripts/hermes/telegram.sh", "--check"),
            (
                "/opt/emuru/.venv/bin/python",
                "scripts/hermes/vault.py",
                "target",
                "--require-real",
            ),
        ):
            subprocess.run(
                [
                    *command,
                    "run",
                    "--rm",
                    "--no-deps",
                    "--pull",
                    "never",
                    "emuru",
                    *args,
                ],
                check=True,
                env=env,
            )
        require_systemd_idle()
        started = datetime.now(UTC).isoformat()
        ready = False
        try:
            if sidecar_services():
                subprocess.run(
                    [
                        *command,
                        "up",
                        "-d",
                        "--wait",
                        "--wait-timeout",
                        "30",
                        "--no-build",
                        "--pull",
                        "never",
                        *sidecar_services(),
                    ],
                    check=True,
                    env=env,
                )
            subprocess.run(
                [
                    *command,
                    "--profile",
                    "agent",
                    "up",
                    "-d",
                    "--no-deps",
                    "--no-build",
                    "--pull",
                    "never",
                    "emuru",
                ],
                check=True,
                env=env,
            )
            for _ in range(60):
                worker = subprocess.run(
                    [*command, "logs", "--no-color", "--since", started, "emuru"],
                    check=True,
                    capture_output=True,
                    text=True,
                    env=env,
                )
                if READY_CHECKPOINT in worker.stdout:
                    break
                running = subprocess.run(
                    [*command, "ps", "--status", "running", "--services", "emuru"],
                    check=True,
                    capture_output=True,
                    text=True,
                    env=env,
                )
                if not running.stdout.strip():
                    break
                time.sleep(1)
            else:
                worker = None
            if worker is None or READY_CHECKPOINT not in worker.stdout:
                raise ValueError("Guarded worker did not reach READY")
            running = subprocess.run(
                [*command, "ps", "--status", "running", "--services", "emuru"],
                check=True,
                capture_output=True,
                text=True,
                env=env,
            )
            if running.stdout.strip() != "emuru":
                raise ValueError("Guarded worker exited after READY")
            verify_release(command, env)
            record_release(values, env)
            ready = True
        finally:
            if not ready:
                subprocess.run([*command, "stop", "emuru"], check=True, env=env)
                if sidecar_services():
                    subprocess.run(
                        [*command, "stop", *sidecar_services()], check=True, env=env
                    )
        if supervisor.enabled(profile_home):
            project_warning = supervisor_lifecycle.clear_after_wake(
                profile_home, Path(env["EMURU_SOURCE_ROOT"]), image=env["EMURU_IMAGE"]
            )
        if project_warning:
            raise ValueError(f"EMURU degraded: {project_warning}")
        print("EMURU READY")


SERVICES = ("emuru", "litellm", "ollama")
STOPPED_STATES = {"exited", "created", "dead"}


def docker_compose(*arguments):
    return subprocess.run(
        [
            "docker",
            "compose",
            "--project-name",
            PROJECT_NAME,
            "--env-file",
            str(DEPLOYMENT_ENV),
            "-f",
            str(COMPOSE_FILE),
            *sidecar_options(),
            *arguments,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def containers():
    identifiers = docker_compose("ps", "--all", "--quiet").split()
    if not identifiers:
        return {}
    template = (
        '{"id":{{json .Id}},"instance":{{json .Config.Hostname}},'
        '"service":{{json (index .Config.Labels "com.docker.compose.service")}},'
        '"project":{{json (index .Config.Labels "com.docker.compose.project")}},'
        '"oneoff":{{json (index .Config.Labels "com.docker.compose.oneoff")}},'
        '"status":{{json .State.Status}},"started":{{json .State.StartedAt}},'
        '"health":{{with index .State "Health"}}{{json .Status}}{{else}}null{{end}}}'
    )
    result = subprocess.run(
        ["docker", "inspect", "--format", template, *identifiers],
        check=True,
        capture_output=True,
        text=True,
    )
    found = {}
    for line in result.stdout.splitlines():
        item = json.loads(line)
        name = item["service"]
        if item["oneoff"] == "True":
            continue
        if (
            item["project"] != PROJECT_NAME
            or name not in (*SERVICES, *sidecar_services())
            or name in found
        ):
            raise ValueError("Unexpected deployment containers")
        if item["status"] not in STOPPED_STATES | {
            "running",
            "restarting",
            "paused",
            "removing",
        }:
            raise ValueError("Unknown container state")
        found[name] = item
    if not found:
        raise ValueError("Deployment observation inconclusive")
    return found


def sleep(home=None, *, remove=False):
    with lifecycle_lock():
        values = deployment_metadata(home)
        with supervisor_lifecycle.sleeping(Path(values["EMURU_PROFILE"]), ROOT):
            _sleep_services(remove)
    print("EMURU STOPPED")


def _sleep_services(remove):
    docker_compose("stop", "--timeout", "660", "emuru")
    worker = containers().get("emuru")
    if worker and worker["status"] not in STOPPED_STATES:
        raise ValueError("Worker stop not confirmed; inference retained")
    if sidecar_services():
        docker_compose("stop", *sidecar_services())
        current = containers()
        if any(
            current[name]["status"] not in STOPPED_STATES
            for name in sidecar_services()
            if name in current
        ):
            raise ValueError(
                "Repository sidecar stop not confirmed; inference retained"
            )
    docker_compose("stop", "litellm", "ollama")
    if any(item["status"] not in STOPPED_STATES for item in containers().values()):
        raise ValueError("Inference stop not confirmed")
    if remove:
        docker_compose("down", "--remove-orphans")


def status(home=None):
    """Observe only: no lifecycle lock, queue recovery, exec, or model requests."""
    report = {
        "state": "UNKNOWN",
        "services": {},
        "observed_at": None,
        "last_used": None,
    }
    try:
        values = deployment_metadata(home)
        queue = private_path(
            Path(values["EMURU_PROFILE"]) / "emuru-telegram/queue.sqlite3"
        )
        try:
            report.update(diagnostics(queue))
        except QueueDiagnosticsError as error:
            report.update(queue="unavailable", health=[str(error)])
        current = containers()
        report["services"] = {name: item["status"] for name, item in current.items()}
        worker, gateway = current.get("emuru"), current.get("litellm")
        route = None
        invalid_route = False
        if gateway:
            try:
                route = read_route(values["EMURU_ROUTE"])
            except ValueError:
                invalid_route = True
            except OSError:
                pass
        if gateway and route:
            try:
                logs = subprocess.run(
                    ["docker", "logs", gateway["id"]],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                report.update(
                    observations.read(
                        logs.stdout + "\n" + logs.stderr,
                        route,
                        gateway["instance"],
                        datetime.fromisoformat(gateway["started"]).timestamp(),
                    )
                )
            except (OSError, ValueError, subprocess.CalledProcessError):
                report["state"] = "UNKNOWN"
        if all(item["status"] in STOPPED_STATES for item in current.values()):
            report["state"] = "STOPPED"
        elif any(
            name not in current
            or current[name]["status"] != "running"
            or current[name]["health"] in {"unhealthy", "starting"}
            or (name in sidecar_services() and current[name]["health"] != "healthy")
            for name in ("emuru", "litellm", *sidecar_services())
        ):
            report["state"] = "UNAVAILABLE"
        else:
            worker_logs = subprocess.run(
                ["docker", "logs", "--since", worker["started"], worker["id"]],
                check=True,
                capture_output=True,
                text=True,
            )
            worker_lines = (worker_logs.stdout + "\n" + worker_logs.stderr).splitlines()
            if READY_CHECKPOINT not in worker_lines:
                report["state"] = "UNKNOWN"
            if "EMURU Telegram checkpoint: intake STOPPED" in worker_lines:
                report["state"] = "UNAVAILABLE"
            health = queue.parent / "health.json"
            if (
                health.exists()
                and health.stat().st_mtime
                >= datetime.fromisoformat(worker["started"]).timestamp()
            ):
                report.update(diagnostics(queue, health_file=health))
                report["state"] = "UNAVAILABLE"
            if not isinstance(report["queue"], dict):
                report["state"] = "UNKNOWN"
            if invalid_route:
                report["state"] = "UNAVAILABLE"
            if not LOCAL_FALLBACK_ENABLED and report["state"] == "DEGRADED_PRIMARY":
                report["state"] = "UNAVAILABLE"
            if LOCAL_FALLBACK_ENABLED and report["state"] in {
                "READY",
                "DEGRADED_PRIMARY",
            }:
                local = current.get("ollama")
                if (
                    not valid_qualification(route)
                    or not local
                    or local["status"] != "running"
                    or local["health"] == "unhealthy"
                ):
                    report["state"] = (
                        "LOCAL_UNQUALIFIED"
                        if report["state"] == "READY"
                        else "UNAVAILABLE"
                    )
                elif (
                    report["state"] == "DEGRADED_PRIMARY"
                    and report["observed_at"]
                    < datetime.fromisoformat(local["started"]).timestamp()
                ):
                    report["state"] = "UNKNOWN"
        if containers() != current:
            report["state"] = "UNKNOWN"
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.CalledProcessError,
        QueueDiagnosticsError,
    ):
        report["state"] = "UNKNOWN"
        report["diagnostic"] = "observation_unavailable"
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--home",
        help=f"Private deployment directory (default: {DEFAULT_HOME})",
    )
    parser.add_argument(
        "--route-source",
        help="Owner-only route source (default: route.json in the private directory)",
    )
    parser.add_argument(
        "--telegram-owner-id",
        help="Positive numeric Telegram owner ID (or EMURU_TELEGRAM_OWNER_ID)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("init", help="Create private files and Compose environment")
    subparsers.add_parser("config", help="Validate the generated Compose configuration")
    subparsers.add_parser("up", help="Start with guarded readiness checks")
    subparsers.add_parser("down", help="Stop and remove the isolated deployment")
    subparsers.add_parser("status", help="Show read-only redacted deployment status")
    subparsers.add_parser("sleep", help="Drain worker, then stop inference services")
    subparsers.add_parser(
        "wake", help="Start infrastructure and guarded worker after readiness checks"
    )
    rollback = subparsers.add_parser(
        "rollback", help="Start a compatible verified Docker release using newest state"
    )
    rollback.add_argument(
        "--source", required=True, help="Retained source SHA-256 identity"
    )
    args = parser.parse_args()
    try:
        workspace_env = ROOT / ".env"
        bootstrap = args.command in {"wake", "up"} and not DEPLOYMENT_ENV.exists()
        if bootstrap and (args.route_source or args.telegram_owner_id):
            raise ValueError("Route and owner selection belong to initialization")
        if DEPLOYMENT_ENV.exists():
            configure_lifecycle(args.home, args.command)
        pending = private_path(DEPLOYMENT_ENV.with_suffix(".initializing"))
        resume = args.command in {"wake", "up"} and pending.exists()
        if args.command == "init" or bootstrap or resume:
            with lifecycle_lock():
                home = deployment_home(args.home)
                route_source = args.route_source
                if bootstrap:
                    require_systemd_idle()
                    if DEPLOYMENT_ENV.exists() or (
                        home.exists() and any(home.iterdir())
                    ):
                        raise ValueError(
                            "Existing deployment state: restore its saved deployment.env before wake"
                        )
                    leftovers = subprocess.run(
                        [
                            "docker",
                            "ps",
                            "-aq",
                            "--filter",
                            f"label=com.docker.compose.project={PROJECT_NAME}",
                        ],
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    if leftovers.stdout.strip():
                        raise ValueError(
                            "Existing Compose project: restore deployment.env before wake"
                        )
                    route_source = home.parent / "route.json"
                    route = read_route(route_source)
                    credentials = read_env(workspace_env)
                    upstream = UPSTREAM_KEYS.get(
                        route["primary"]["provider"], "GROQ_API_KEY"
                    )
                    for key in ("TELEGRAM_BOT_TOKEN", upstream):
                        if not credentials.get(key) and not (
                            key == "GEMINI_API_KEY"
                            and credentials.get("GOOGLE_API_KEY")
                        ):
                            raise ValueError(
                                f"Provision {key} in the private workspace .env"
                            )
                    pending.touch(mode=0o600, exist_ok=True)
                if resume and not bootstrap:
                    require_systemd_idle()
                fresh = not DEPLOYMENT_ENV.exists()
                initialize(
                    args.home, route_source, args.telegram_owner_id, workspace_env
                )
                if (fresh or resume) and DEPLOYMENT_ENV.exists():
                    profile = Path(deployment_metadata(args.home)["EMURU_PROFILE"])
                    _write_if_missing(
                        private_path(profile / "SOUL.md"),
                        (ROOT / "agents/emuru/SOUL.md").read_text(),
                    )
                compose(args.home, "pull", "--policy", "missing", "ollama", "litellm")
                compose(args.home, "build", "emuru")
                for arguments in (
                    (
                        "uv",
                        "run",
                        "--frozen",
                        "--no-sync",
                        "python",
                        "scripts/hermes/vault.py",
                        "prepare",
                    ),
                    (
                        "uv",
                        "run",
                        "--frozen",
                        "--no-sync",
                        "python",
                        "scripts/hermes/vault-profile.py",
                        "--apply",
                    ),
                ):
                    compose(args.home, "run", "--rm", "--no-deps", "emuru", *arguments)
                pending.unlink(missing_ok=True)
            print("Private container deployment initialized")
            if args.command == "init":
                print("Start it with ./scripts/service/wake.sh")
                return
            configure_lifecycle(args.home, args.command)
        if args.command in {"wake", "up", "rollback"}:
            if args.route_source is not None or args.telegram_owner_id is not None:
                raise ValueError("Route and owner selection belong to initialization")
            wake(
                args.home,
                rollback_source=args.source if args.command == "rollback" else None,
            )
            return
        if args.command == "status":
            print(json.dumps(status(args.home), sort_keys=True))
        elif args.command in {"sleep", "down"}:
            sleep(args.home, remove=args.command == "down")
        else:
            compose(args.home, "config", "--quiet")
    except (
        OSError,
        ValueError,
        BlockingIOError,
        subprocess.CalledProcessError,
    ) as error:
        if args.command in {"sleep", "down", "status"}:
            raise SystemExit(
                "EMURU lifecycle operation failed; state unconfirmed"
            ) from None
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()

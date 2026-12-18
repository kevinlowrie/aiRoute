#!/usr/bin/env python3
"""ADR-024 device-local aiRoute gateway for Homie-Gang-Leader.

Provides two loopback-bound HTTP endpoints:
* POST /v1/infer  - deterministic provider routing (billiron-gpu -> gemini -> haiku)
                    with fail-closed 502 when all providers fail and secret redaction.
* POST /v1/worker - validated rootless Podman job launcher (or mock in CI).
"""

from __future__ import annotations

import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Callable, Sequence
from urllib.parse import urlparse

DEFAULT_HOST = os.getenv("AIRoute_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.getenv("AIRoute_PORT", "8000"))
MAX_BODY_BYTES = int(os.getenv("AIRoute_MAX_BODY_BYTES", str(1024 * 1024)))
MOCK_PODMAN = os.getenv("MOCK_PODMAN") == "1"
MOCK_INFER = os.getenv("AIRoute_MOCK_INFER") == "1"
CDN_IMAGE_BASE = os.getenv("CDN_IMAGE_BASE", "harbor.internal/homelab")

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_SECRET_KEY_PATTERN = re.compile(
    r"(auth|authorization|api[_-]?key|token|secret|password|passwd|credential)",
    re.IGNORECASE,
)
_SECRET_VALUE_PATTERN = re.compile(
    r"(Bearer\s+\S+|sk-[A-Za-z0-9_\-]{6,}|AIza[A-Za-z0-9_\-]{10,}|gh[pousr]_[A-Za-z0-9]{10,})"
)
_SAFE_IMAGE_NAME = re.compile(r"^[a-z0-9][a-z0-9._/\-:@]*$")
_DIGEST_SUFFIX = re.compile(r"@sha256:[a-f0-9]{64}$")


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    endpoint: str
    model: str
    api_key_env: str = ""
    timeout_s: float = 30.0


class AllProvidersFailedError(RuntimeError):
    """Raised when every configured provider in the precedence chain fails."""

    def __init__(self, attempts: list[dict[str, Any]]):
        self.attempts = attempts
        summary = ", ".join(f"{a['provider']}:{a['error']}" for a in attempts)
        super().__init__(f"All inference providers failed ({summary})")


def log(msg: str) -> None:
    print(f"[aiRoute] {redact_text(msg)}", file=sys.stderr)


def redact_text(value: str) -> str:
    return _SECRET_VALUE_PATTERN.sub("[REDACTED]", value)


def redact_secrets(obj: Any) -> Any:
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if _SECRET_KEY_PATTERN.search(str(k)):
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = redact_secrets(v)
        return cleaned
    if isinstance(obj, list):
        return [redact_secrets(item) for item in obj]
    if isinstance(obj, str):
        return redact_text(obj)
    return obj


def validate_bind_host(host: str, allow_non_loopback: bool = False) -> str:
    normalized = (host or "").strip()
    if not normalized:
        raise ValueError("Bind host must be non-empty")
    if not allow_non_loopback and normalized not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"ADR-024 requires loopback bind (127.0.0.1/::1/localhost); refused '{normalized}'"
        )
    return normalized


def default_provider_chain() -> list[ProviderConfig]:
    """Return ADR-024 ordered provider precedence: Billiron GPU -> Gemini -> Haiku."""
    return [
        ProviderConfig(
            name="billiron-gpu",
            endpoint=os.getenv(
                "AIRoute_BILLIRON_GPU_ENDPOINT",
                "http://127.0.0.1:4000/v1/chat/completions",
            ),
            model=os.getenv("AIRoute_BILLIRON_GPU_MODEL", "billiron-gpu"),
            api_key_env="BILLIRON_GPU_API_KEY",
            timeout_s=float(os.getenv("AIRoute_BILLIRON_GPU_TIMEOUT", "30")),
        ),
        ProviderConfig(
            name="gemini",
            endpoint=os.getenv(
                "AIRoute_GEMINI_ENDPOINT",
                "http://127.0.0.1:4000/v1/chat/completions",
            ),
            model=os.getenv("AIRoute_GEMINI_MODEL", "gemini-2.5-pro"),
            api_key_env="GEMINI_API_KEY",
            timeout_s=float(os.getenv("AIRoute_GEMINI_TIMEOUT", "30")),
        ),
        ProviderConfig(
            name="haiku",
            endpoint=os.getenv(
                "AIRoute_HAIKU_ENDPOINT",
                os.getenv("LITELLM_ENDPOINT", "http://127.0.0.1:4000/v1/chat/completions"),
            ),
            model=os.getenv("AIRoute_HAIKU_MODEL", "claude-haiku"),
            api_key_env="LITELLM_API_KEY",
            timeout_s=float(os.getenv("AIRoute_HAIKU_TIMEOUT", "30")),
        ),
    ]


def http_json_transport(
    provider: ProviderConfig, payload: dict[str, Any], timeout: float
) -> dict[str, Any]:
    outbound = dict(payload)
    outbound.setdefault("model", provider.model)
    body = json.dumps(outbound).encode("utf-8")
    req = urllib.request.Request(provider.endpoint, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    api_key = os.getenv(provider.api_key_env, "") if provider.api_key_env else ""
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def mock_transport(
    provider: ProviderConfig, payload: dict[str, Any], timeout: float
) -> dict[str, Any]:
    return {
        "id": f"mock-{provider.name}",
        "model": payload.get("model") or provider.model,
        "choices": [{"message": {"role": "assistant", "content": f"mock:{provider.name}"}}],
    }


class AiRouteRouter:
    """Deterministic ADR-024 provider precedence router with usage hooks."""

    def __init__(
        self,
        providers: Sequence[ProviderConfig] | None = None,
        transport: Callable[[ProviderConfig, dict[str, Any], float], dict[str, Any]] | None = None,
        usage_recorder: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.providers = list(providers) if providers is not None else default_provider_chain()
        if not self.providers:
            raise ValueError("At least one inference provider must be configured")
        self.transport = transport or (mock_transport if MOCK_INFER else http_json_transport)
        self.usage_recorder = usage_recorder

    def route_infer(self, payload: dict[str, Any], uid: str = "local") -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Inference payload must be a JSON object")
        attempts: list[dict[str, Any]] = []
        started = time.monotonic()

        for provider in self.providers:
            try:
                response = self.transport(provider, payload, provider.timeout_s)
                attempts.append({"provider": provider.name, "status": "ok"})
                latency_ms = int((time.monotonic() - started) * 1000)
                record = {
                    "uid": uid,
                    "provider": provider.name,
                    "model": response.get("model") or provider.model,
                    "status": "ok",
                    "attempts": attempts,
                    "latency_ms": latency_ms,
                }
                if self.usage_recorder:
                    self.usage_recorder(record)
                return {
                    "provider": provider.name,
                    "model": record["model"],
                    "attempts": attempts,
                    "response": response,
                }
            except Exception as exc:  # noqa: BLE001
                safe_err = redact_text(f"{type(exc).__name__}: {exc}")
                attempts.append(
                    {"provider": provider.name, "status": "error", "error": safe_err}
                )
                log(f"provider={provider.name} failed ({safe_err}); failing over")

        raise AllProvidersFailedError(attempts)


def verify_bearer_token(auth_header: str) -> dict[str, str]:
    if not auth_header or not auth_header.startswith("Bearer "):
        raise ValueError("Missing Bearer token")
    token = auth_header[len("Bearer ") :].strip()
    if not token:
        raise ValueError("Empty Bearer token")
    expected = os.getenv("AIRoute_AUTH_TOKEN", "")
    if not expected:
        raise ValueError("AIRoute_AUTH_TOKEN is not configured; refusing fail-open auth")
    if not hmac.compare_digest(token, expected):
        raise ValueError("Invalid device token")
    return {"uid": "local-device"}


def validate_worker_job(job: dict[str, Any], require_digest: bool = False) -> dict[str, Any]:
    if not isinstance(job, dict):
        raise ValueError("Job must be a JSON object")
    image = job.get("image")
    if not isinstance(image, str) or not image.strip():
        raise ValueError("Job missing 'image' field")
    image = image.strip()
    if ".." in image or not _SAFE_IMAGE_NAME.match(image):
        raise ValueError("Invalid image reference")
    if require_digest and not _DIGEST_SUFFIX.search(image):
        raise ValueError("Worker image must be pinned by @sha256 digest")
    cmd = job.get("cmd", [])
    if not isinstance(cmd, list) or not all(isinstance(arg, str) for arg in cmd):
        raise ValueError("'cmd' must be a list of strings")
    env = job.get("env", {})
    if not isinstance(env, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in env.items()
    ):
        raise ValueError("'env' must be a string-to-string mapping")
    mounts = job.get("mounts", [])
    if not isinstance(mounts, list) or not all(isinstance(m, str) for m in mounts):
        raise ValueError("'mounts' must be a list of strings")
    return {"image": image, "cmd": cmd, "env": env, "mounts": mounts}


def launch_podman_job(job: dict[str, Any]) -> dict[str, Any]:
    validated = validate_worker_job(job, require_digest=not MOCK_PODMAN)
    if MOCK_PODMAN or not shutil.which("podman"):
        return {
            "stdout": " ".join(validated["cmd"]),
            "stderr": "",
            "returncode": 0,
        }
    image = validated["image"]
    full_image = image if "/" in image else f"{CDN_IMAGE_BASE}/{image}"
    subprocess.run(
        ["podman", "pull", full_image],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    run_cmd = ["podman", "run", "--rm", "--userns", "keep-id"]
    for mount in validated["mounts"]:
        run_cmd.extend(["-v", mount])
    for k, v in validated["env"].items():
        run_cmd.extend(["-e", f"{k}={v}"])
    run_cmd.append(full_image)
    run_cmd.extend(validated["cmd"])
    log(
        f"Executing podman job image={full_image} env_keys={sorted(validated['env'].keys())} "
        f"mounts={len(validated['mounts'])}"
    )
    proc = subprocess.run(run_cmd, capture_output=True, text=True, check=False)
    return {
        "stdout": redact_text(proc.stdout),
        "stderr": redact_text(proc.stderr),
        "returncode": proc.returncode,
    }


def make_handler(router: AiRouteRouter) -> type[BaseHTTPRequestHandler]:
    class AiRouteHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            log(format % args)

        def _write_json(self, code: int, body: dict[str, Any]) -> None:
            payload = json.dumps(redact_secrets(body)).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._write_json(400, {"error": "invalid Content-Length"})
                return
            if length < 0 or length > MAX_BODY_BYTES:
                self._write_json(413, {"error": "payload too large"})
                return
            raw = self.rfile.read(length) if length else b""
            try:
                data = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                self._write_json(400, {"error": "invalid JSON"})
                return

            try:
                identity = verify_bearer_token(self.headers.get("Authorization", ""))
            except ValueError as exc:
                self._write_json(401, {"error": str(exc)})
                return

            if parsed.path == "/v1/infer":
                try:
                    result = router.route_infer(data, uid=identity["uid"])
                except ValueError as exc:
                    self._write_json(400, {"error": str(exc)})
                    return
                except AllProvidersFailedError as exc:
                    self._write_json(
                        502,
                        {"error": str(exc), "attempts": exc.attempts},
                    )
                    return
                self._write_json(200, result)
            elif parsed.path == "/v1/worker":
                try:
                    result = launch_podman_job(data)
                except ValueError as exc:
                    self._write_json(400, {"error": str(exc)})
                    return
                except Exception as exc:  # noqa: BLE001
                    self._write_json(500, {"error": redact_text(str(exc))})
                    return
                self._write_json(200, result)
            else:
                self._write_json(404, {"error": "unknown endpoint"})

    return AiRouteHandler


def run_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    allow_non_loopback: bool = False,
    router: AiRouteRouter | None = None,
) -> None:
    bind_host = validate_bind_host(host, allow_non_loopback=allow_non_loopback)
    active_router = router or AiRouteRouter(
        usage_recorder=lambda rec: log(
            f"usage uid={rec['uid']} provider={rec['provider']} model={rec['model']} latency_ms={rec['latency_ms']}"
        )
    )
    server = HTTPServer((bind_host, port), make_handler(active_router))
    log(f"aiRoute listening on http://{bind_host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("Shutting down")
        server.server_close()


if __name__ == "__main__":
    run_server(
        allow_non_loopback=os.getenv("AIRoute_ALLOW_NON_LOOPBACK") == "1",
    )

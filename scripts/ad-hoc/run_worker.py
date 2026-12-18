#!/usr/bin/env python3
"""Helper script used by aiRoute to launch a validated rootless Podman container."""

from __future__ import annotations

import json
import sys

from airoute_gateway import launch_podman_job, redact_secrets


def main() -> int:
    try:
        job = json.load(sys.stdin)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": f"Invalid JSON: {exc}"}))
        return 1
    try:
        result = launch_podman_job(job)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps(redact_secrets({"error": str(exc)})))
        return 1
    print(json.dumps(redact_secrets(result)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

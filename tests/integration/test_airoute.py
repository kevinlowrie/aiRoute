import json
import os
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request

SCRIPTS_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "ad-hoc")
)
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

GATEWAY_SCRIPT = os.path.join(SCRIPTS_DIR, "airoute_gateway.py")


class TestAdr024RoutingPrecedence(unittest.TestCase):
    """RED->GREEN unit tests for ADR-024 provider precedence, failover, and hygiene."""

    def test_default_provider_precedence_order(self):
        import airoute_gateway as gw

        providers = gw.default_provider_chain()
        names = [p.name for p in providers]
        self.assertEqual(names, ["billiron-gpu", "gemini", "haiku"])

    def test_billiron_gpu_wins_when_healthy(self):
        import airoute_gateway as gw

        called = []

        def fake_transport(provider, payload, timeout):
            called.append(provider.name)
            return {
                "id": "resp-1",
                "model": provider.model,
                "choices": [{"message": {"content": "from billiron"}}],
            }

        router = gw.AiRouteRouter(
            providers=gw.default_provider_chain(),
            transport=fake_transport,
        )
        result = router.route_infer({"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(called, ["billiron-gpu"])
        self.assertEqual(result["provider"], "billiron-gpu")
        self.assertEqual(result["attempts"], [{"provider": "billiron-gpu", "status": "ok"}])

    def test_failover_billiron_to_gemini(self):
        import airoute_gateway as gw

        called = []

        def fake_transport(provider, payload, timeout):
            called.append(provider.name)
            if provider.name == "billiron-gpu":
                raise TimeoutError("billiron timeout")
            return {"id": "resp-2", "model": provider.model, "choices": []}

        router = gw.AiRouteRouter(
            providers=gw.default_provider_chain(),
            transport=fake_transport,
        )
        result = router.route_infer({"prompt": "summarize"})
        self.assertEqual(called, ["billiron-gpu", "gemini"])
        self.assertEqual(result["provider"], "gemini")
        self.assertEqual(result["attempts"][0]["status"], "error")
        self.assertEqual(result["attempts"][1]["status"], "ok")

    def test_failover_billiron_and_gemini_to_haiku(self):
        import airoute_gateway as gw

        called = []

        def fake_transport(provider, payload, timeout):
            called.append(provider.name)
            if provider.name in ("billiron-gpu", "gemini"):
                raise ConnectionError(f"{provider.name} down")
            return {"id": "resp-3", "model": provider.model, "choices": []}

        router = gw.AiRouteRouter(
            providers=gw.default_provider_chain(),
            transport=fake_transport,
        )
        result = router.route_infer({"prompt": "fallback"})
        self.assertEqual(called, ["billiron-gpu", "gemini", "haiku"])
        self.assertEqual(result["provider"], "haiku")

    def test_all_providers_fail_raises_fail_closed(self):
        import airoute_gateway as gw

        def fake_transport(provider, payload, timeout):
            raise RuntimeError("secret-token=sk-live-12345 failed")

        router = gw.AiRouteRouter(
            providers=gw.default_provider_chain(),
            transport=fake_transport,
        )
        with self.assertRaises(gw.AllProvidersFailedError) as ctx:
            router.route_infer({"prompt": "fail"})
        # Must not echo raw secret-like tokens in error output
        self.assertNotIn("sk-live-12345", str(ctx.exception))
        self.assertEqual(len(ctx.exception.attempts), 3)

    def test_loopback_bind_enforced_by_default(self):
        import airoute_gateway as gw

        with self.assertRaises(ValueError):
            gw.validate_bind_host("0.0.0.0", allow_non_loopback=False)
        self.assertEqual(gw.validate_bind_host("127.0.0.1"), "127.0.0.1")
        self.assertEqual(gw.validate_bind_host("::1"), "::1")

    def test_redaction_strips_secrets(self):
        import airoute_gateway as gw

        dirty = {
            "Authorization": "Bearer super-secret-jwt",
            "api_key": "sk-proj-secret123",
            "safe": "ok",
            "nested": {"x-api-key": "topsecret", "model": "gemini-2.5-pro"},
        }
        clean = gw.redact_secrets(dirty)
        self.assertEqual(clean["Authorization"], "[REDACTED]")
        self.assertEqual(clean["api_key"], "[REDACTED]")
        self.assertEqual(clean["nested"]["x-api-key"], "[REDACTED]")
        self.assertEqual(clean["safe"], "ok")
        self.assertEqual(clean["nested"]["model"], "gemini-2.5-pro")

    def test_worker_rejects_traversal_and_unpinned_latest(self):
        import airoute_gateway as gw

        with self.assertRaises(ValueError):
            gw.validate_worker_job({"image": "../evil", "cmd": ["echo", "hi"]})
        with self.assertRaises(ValueError):
            gw.validate_worker_job(
                {"image": "alpine:latest", "cmd": ["echo", "hi"]},
                require_digest=True,
            )


class TestAiRouteGatewayHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = 18091
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        env = os.environ.copy()
        env["AIRoute_PORT"] = str(cls.port)
        env["AIRoute_HOST"] = "127.0.0.1"
        env["MOCK_PODMAN"] = "1"
        env["AIRoute_MOCK_INFER"] = "1"
        env["AIRoute_AUTH_TOKEN"] = "test-device-token"
        cls.gateway = subprocess.Popen(
            [sys.executable, GATEWAY_SCRIPT],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        time.sleep(0.8)
        cls.auth_header = {"Authorization": "Bearer test-device-token"}

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "gateway") and cls.gateway:
            cls.gateway.terminate()
            try:
                cls.gateway.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cls.gateway.kill()

    def _post(self, path, payload, headers=None):
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self.base_url + path, data=data, method="POST")
        for k, v in (headers if headers is not None else self.auth_header).items():
            req.add_header(k, v)
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.load(resp)

    def test_rejects_unauthorized_request(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post("/v1/infer", {"prompt": "hi"}, headers={})
        self.assertEqual(ctx.exception.code, 401)

    def test_infer_endpoint_uses_precedence(self):
        status, resp = self._post("/v1/infer", {"prompt": "hello"})
        self.assertEqual(status, 200)
        self.assertEqual(resp["provider"], "billiron-gpu")
        self.assertIn("response", resp)

    def test_worker_endpoint(self):
        job = {
            "image": "homie-worker@sha256:" + ("a" * 64),
            "cmd": ["echo", "hello"],
            "env": {"SAFE_VAR": "1"},
            "mounts": [],
        }
        status, resp = self._post("/v1/worker", job)
        self.assertEqual(status, 200)
        self.assertEqual(resp["returncode"], 0)
        self.assertIn("hello", resp["stdout"])


if __name__ == "__main__":
    unittest.main()

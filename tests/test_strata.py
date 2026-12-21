import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import Mock, patch

from core import strata
from core.comfy_unload import ComfyUnload


class _Service(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != "/v1/status" or self.headers.get("Authorization") != "Bearer test":
            return self.send_error(403)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(self.server.status).encode())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/v1/unload?wait=0" or body != {"model": self.server.status["model"]}:
            return self.send_error(400)
        self.server.unloads += 1
        self.server.status["loaded"] = False
        self.path = "/v1/status"
        self.do_GET()


class StrataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.http = HTTPServer(("127.0.0.1", 0), _Service)
        cls.url = f"http://127.0.0.1:{cls.http.server_port}/v1/"
        threading.Thread(target=cls.http.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.http.server_close)
        cls.addClassCleanup(cls.http.shutdown)

    def setUp(self):
        self.status = self.http.status = {
            "service": "strata", "protocol_version": 1, "instance_id": None, "started": 100,
            "model": "test-model", "auto_load": True, "loaded": False,
            "activity": {"in_flight": 0, "requests": 0},
            "processes": {"vision": {"running": False, "loaded": True}},
        }
        self.http.unloads = 0
        self.bridge = ComfyUnload(Mock(running=False, has_managed_models=False))
        self.bridge.ensure_pressure = Mock(return_value=True)
        self.runtime = strata.StrataRuntime(self.bridge)
        self.runtime._make_room = Mock()
        self.bridge.add_runtime(self.runtime)
        self.settings = Mock(idle_unload_seconds=600, comfy_memory_policy="auto")
        settings = patch.object(strata, "llama_cpp_settings", return_value=self.settings)
        settings.start()
        self.addCleanup(settings.stop)

    def session(self, policy):
        return self.runtime.model_session("strata_t8", self.url, "test", "test-model", policy)

    def generate(self):
        self.status["loaded"] = True
        self.status["activity"]["requests"] += 1

    def test_only_local_strata(self):
        with patch.object(strata, "_status") as status:
            for provider, url in [("openai", self.url), ("strata_t8", "https://example.org/v1"),
                                  ("strata_t8", "http://localhost@example.org/v1"),
                                  ("strata_t8", self.url + "proxy")]:
                with self.runtime.model_session(provider, url, "test", "test-model", "after_run"):
                    pass
            status.assert_not_called()

    def test_after_run_waits_for_last_stream_and_handles_exceptions(self):
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            with self.session("after_run"):
                self.generate()
                with self.session("keep_warm"):
                    self.generate()
                self.assertFalse(self.bridge._release(manual=True))
                self.assertEqual(self.http.unloads, 0)
                raise RuntimeError("interrupted")
        self.assertEqual(self.http.unloads, 1)
        self.assertFalse(self.runtime.running)

    def test_comfy_pressure_without_llama_router(self):
        with self.session("comfy"):
            self.generate()
        with self.session("comfy"):
            self.generate()
        self.runtime._make_room.assert_called_once()
        self.assertTrue(self.runtime.has_managed_models)
        self.bridge.available = Mock(side_effect=lambda device: 20 if self.status["loaded"] else 100)
        device = Mock(type="cuda")
        self.bridge._pressure(10, device)
        self.assertEqual(self.http.unloads, 0)
        self.bridge._pressure(80, device)
        self.assertEqual(self.http.unloads, 1)

    def test_keep_warm_and_busy_service(self):
        with self.session("keep_warm"):
            self.generate()
        self.assertFalse(self.bridge._release(manual=False))
        self.status["activity"]["in_flight"] = 1
        self.assertFalse(self.bridge._release(manual=True))
        self.status["activity"]["in_flight"] = 0
        self.assertTrue(self.bridge._release(manual=True))
        self.assertEqual(self.http.unloads, 1)

    def test_replacement_or_external_use_invalidates_unload(self):
        for change in ("started", "requests"):
            with self.session("comfy"):
                self.generate()
            if change == "started":
                self.status["started"] += 1
            else:
                self.status["activity"]["requests"] += 1
            self.assertFalse(self.bridge._release(manual=True))
            self.assertFalse(self.runtime.running)
        self.assertEqual(self.http.unloads, 0)

    def test_failed_request_does_not_unload_preexisting_model(self):
        self.status["loaded"] = True
        with self.session("after_run"):
            pass
        self.assertEqual(self.http.unloads, 0)

    def test_idle_timer_cancelled_on_reuse(self):
        with patch.object(strata.threading, "Timer") as timer:
            with self.session("idle"):
                self.generate()
            timer.return_value.start.assert_called_once()
            with self.session("keep_warm"):
                self.generate()
            timer.return_value.cancel.assert_called_once()
        self.assertEqual(self.http.unloads, 0)

    def test_idle_timeout_releases_model(self):
        with patch.object(strata.threading, "Timer", return_value=Mock()) as timer:
            with self.session("idle"):
                self.generate()
        seconds, callback = timer.call_args.args
        self.assertEqual(seconds, 600)
        with patch.object(strata.threading, "current_thread", return_value=timer.return_value):
            callback(*timer.call_args.kwargs["args"])
        self.assertEqual(self.http.unloads, 1)
        self.assertFalse(self.runtime.running)

    def test_keep_memory_policy_prevents_cold_start_handoff(self):
        self.settings.comfy_memory_policy = "keep"
        with self.session("comfy"):
            self.generate()
        self.runtime._make_room.assert_not_called()

    def test_different_model_is_never_unloaded(self):
        with self.session("keep_warm"):
            self.generate()
        self.status["model"] = "another-model"
        with self.assertLogs("LLMMini", "WARNING"):
            self.assertFalse(self.bridge._release(manual=True))
        self.assertEqual(self.http.unloads, 0)

    def test_fallback_when_hook_incompatible(self):
        self.bridge.ensure_pressure.return_value = False
        with self.assertLogs("LLMMini", "WARNING"), self.session("comfy"):
            self.generate()
        self.assertEqual(self.http.unloads, 1)

    def test_mismatch_never_sends_chat_to_another_model(self):
        self.status["model"] = "unexpected-model"
        with self.assertRaisesRegex(RuntimeError, "unexpected-model"):
            with self.session("comfy"):
                self.fail("mismatched service must not receive the request")
        self.runtime._make_room.assert_not_called()

    def launcher(self, current="test-model", running=True):
        launcher = Mock()
        launcher.connect.return_value = {
            "running": running, "model": {"api_model_id": current}, "job": {"state": "ready" if running else "idle"},
        }
        launcher.scan.return_value = {"test-model": {"id": "test-model"}}
        return launcher

    def test_ensure_reuses_current_and_rejects_switch_during_generation(self):
        launcher = self.launcher()
        with patch.object(strata, "managed_launcher", return_value=launcher):
            with self.session("keep_warm"):
                self.generate()
                with self.assertRaises(RuntimeError):
                    self.runtime.control("strata_t8", self.url, "test", "stop")
                with self.assertRaises(RuntimeError):
                    with self.runtime.model_session("strata_t8", self.url, "test", "other", "comfy"):
                        self.fail("switch during active request")
        launcher.scan.assert_not_called()
        launcher.switch.assert_not_called()
        launcher.stop.assert_not_called()

    def test_start_stopped_service_and_keep_same_model(self):
        launcher = self.launcher(running=False)
        with patch.object(strata, "managed_launcher", return_value=launcher):
            with self.session("after_run"):
                self.generate()
        launcher.connect.assert_called_once_with(start=True)
        launcher.start.assert_called_once()
        launcher.switch.assert_not_called()
        self.assertEqual(self.http.unloads, 1)

    def test_switch_uses_only_a_checked_model_and_confirms_new_id(self):
        launcher = self.launcher("previous")
        self.status["model"] = "previous"
        def switch(profile, changes):
            self.status["model"] = profile["id"]
            return {"model": {"api_model_id": profile["id"]}}
        launcher.switch.side_effect = switch
        with patch.object(strata, "managed_launcher", return_value=launcher):
            with self.session("after_run"):
                self.assertEqual(self.status["model"], "test-model")
                self.generate()
        launcher.switch.assert_called_once_with({"id": "test-model"}, None)

    def test_busy_or_unknown_model_never_restarts_service(self):
        launcher = self.launcher("previous")
        self.status["model"] = "previous"
        self.status["activity"]["in_flight"] = 1
        with patch.object(strata, "managed_launcher", return_value=launcher):
            with self.assertRaises(RuntimeError):
                with self.session("after_run"):
                    self.fail("another client is busy")
            self.status["activity"]["in_flight"] = 0
            launcher.scan.return_value = {}
            with self.assertRaises(ValueError):
                with self.session("after_run"):
                    self.fail("model does not exist")
        launcher.switch.assert_not_called()
        launcher.stop.assert_not_called()

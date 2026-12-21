import configparser
import importlib
import json
import sys
import tempfile
import types
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from core import config, strata_launcher as launcher


class StrataChatTests(unittest.TestCase):
    def test_thinking_and_response_identity(self):
        package = types.ModuleType("strata_chat_test")
        package.__path__ = [str(Path(__file__).resolve().parents[1])]
        sys.modules[package.__name__] = package
        provider = importlib.import_module("strata_chat_test.providers.openai_compatible")
        client = provider.ApiChatClient("strata_t8", "deepseek", "test", "http://127.0.0.1:8080/v1/")
        client._resolve_credentials = Mock(return_value=("test", client.base_url, "", "openai_compatible"))
        sdk = types.ModuleType("openai")
        sdk.OpenAI = Mock()
        create = sdk.OpenAI.return_value.chat.completions.create
        create.return_value = types.SimpleNamespace(model="deepseek", choices=[
            types.SimpleNamespace(message=types.SimpleNamespace(content="OK"), finish_reason="stop")])
        with patch.dict(sys.modules, {"openai": sdk}), patch.object(provider.STRATA, "model_session", return_value=nullcontext()):
            for level in ("auto", "disabled", "low", "medium", "high", "max"):
                result = client.send("test", "", 0, 100, thinking_level=level)
                self.assertEqual(result[0], "OK")
                if level == "auto":
                    self.assertNotIn("reasoning_effort", create.call_args.kwargs)
                else:
                    expected = "none" if level == "disabled" else level
                    self.assertEqual(create.call_args.kwargs["reasoning_effort"], expected)
            create.return_value.model = "another"
            with self.assertRaisesRegex(RuntimeError, "another"):
                client.send("test", "", 0, 100)
            create.return_value = [create.return_value]
            with self.assertRaisesRegex(RuntimeError, "another"):
                client.send("test", "", 0, 100, stream=True)


class LauncherTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.library = self.root / "models"
        self.library.mkdir()
        self.ui = launcher.StrataLauncher(self.root, self.library, 17880, 8080)

    def test_directory_configuration_survives_reload_and_rejects_invalid_changes(self):
        url = "http://127.0.0.1:8080/v1/"
        path = self.root / "config.ini"
        path.write_text("[provider.strata_t8]\napi_key = test\n", encoding="utf-8")
        for filename in ("portable.py", "runtime/python/python.exe", "serve/portable_ui.py"):
            target = self.root / filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.touch()
        meta = self.root / "meta.json"
        meta.write_text('{"name":"Strata-T8","protocol_version":1,"version":"test"}', encoding="utf-8")
        with patch.multiple(config, CONFIG_PATH=path, _ini_cache=None, _providers_cache=None):
            self.assertEqual(launcher.save_installation(f'"{self.root}"', url)["version"], "test")
            first = launcher.managed_launcher("strata_t8", url)
            first.select_library(str(self.library))
            self.assertNotEqual(launcher.directory_settings()["models_dir"], str(self.library))
            first.save_library([{"id": "qwen"}, {"id": "deepseek"}])
            saved = path.read_bytes()
            config._ini_cache = None
            reloaded = launcher.managed_launcher("strata_t8", url)
            self.assertEqual(reloaded.library, self.library)
            self.assertEqual(reloaded.root, self.root)
            self.assertEqual(config.load_ini()["provider.strata_t8"]["default_models"], "qwen,deepseek")
            self.assertEqual(config.load_ini()["provider.strata_t8"]["api_key"], "test")
            for bad in ("", "relative", str(self.root / "missing"), str(path)):
                with self.assertRaises(ValueError):
                    reloaded.select_library(bad)
            with self.assertRaises(ValueError):
                reloaded.save_library([])
            with self.assertRaises(ValueError):
                launcher.save_installation(str(self.library), url)
            meta.write_text('{"name":"other","protocol_version":1}', encoding="utf-8")
            with self.assertRaises(ValueError):
                launcher.save_installation(str(self.root), url)
            self.assertEqual(saved, path.read_bytes())

    def test_failed_save_does_not_replace_active_library_in_memory(self):
        cfg = configparser.ConfigParser()
        cfg.read_dict({"strata_t8": {"models_dir": "original"}, "provider.strata_t8": {"default_models": "old"}})
        with patch.object(launcher, "load_ini", return_value=cfg), patch.object(launcher, "save_ini", side_effect=OSError):
            with self.assertRaises(OSError):
                self.ui.save_library([{"id": "new"}])
        self.assertEqual(cfg["strata_t8"]["models_dir"], "original")
        self.assertEqual(cfg["provider.strata_t8"]["default_models"], "old")

    def test_local_opt_in_only(self):
        cfg = configparser.ConfigParser()
        url = "http://127.0.0.1:8080/v1/"
        with patch.object(launcher, "load_ini", return_value=cfg):
            self.assertIsNone(launcher.managed_launcher("strata_t8", url))
            cfg["strata_t8"] = dict(enabled="true", install_dir=str(self.root), models_dir=str(self.library))
            self.assertIsNotNone(launcher.managed_launcher("strata_t8", url))
            for other in (url.replace("8080", "8082"), url.replace("127.0.0.1", "example.org")):
                self.assertIsNone(launcher.managed_launcher("strata_t8", other))
            self.assertIsNone(launcher.managed_launcher("openai", url))

    def test_does_not_take_over_an_unrelated_port_or_installation(self):
        self.ui._listening = Mock(side_effect=[False, True])
        self.ui._spawn = Mock()
        with self.assertRaises(RuntimeError):
            self.ui.connect(start=True)
        self.ui._spawn.assert_not_called()
        self.ui._listening = Mock(return_value=True)
        self.ui._request = Mock(return_value=dict(service="strata-portable-ui", instance_id="one",
                                                 app_root=str(self.library)))
        with self.assertRaises(RuntimeError):
            self.ui.connect(start=True)
        self.ui._request.assert_called_once_with("/api/identity")

    def test_scan_preserves_separate_profiles_and_validates_switch(self):
        qwen, ds = self.library / "SC117", self.library / "DS1214"
        qwen.mkdir()
        ds.mkdir()
        (self.root / "strata-qwen.json").write_text(json.dumps({
            "model_name": "qwen", "args": ["--max-context", "65536"],
            "vision": {"gpu": True, "native_video": True},
        }), encoding="utf-8")
        def check(path, data):
            self.assertEqual(path, "/api/check")
            if data["path"] == str(self.library):
                raise launcher.InvalidModelDirectory()
            model = dict(path=data["path"], complete=True)
            if data["path"] == str(qwen):
                model.update(family="qwen", api_model_id="qwen")
            else:
                model.update(family="deepseek41", api_model_id="ds", vision_available=True,
                             dspark_available=True, turbo_available=True,
                             deepseek_saved=dict(context=131072, vision="gpu", speed="dspark"))
            return {"model": model}
        self.ui._request = check
        models = self.ui.scan({"vision_available": True})
        self.assertEqual(models["ds"]["options"]["context"], 131072)
        self.assertEqual(models["qwen"]["options"]["context"], 65536)
        self.ui._request = Mock()
        self.ui.wait = Mock()
        for invalid in ({"context": 262144}, {"speed": "balance4"}, {"path": "other"},
                        {"backend": "other"}, {"vision": "cpu"}):
            with self.assertRaises(ValueError):
                self.ui.switch(models["ds"], invalid)
        self.ui._request.assert_not_called()
        self.ui.switch(models["qwen"])
        endpoint, body = self.ui._request.call_args.args
        self.assertEqual((endpoint, body["path"], body["runtime_lane"]), ("/api/import", str(qwen), "compat"))
        self.ui.wait.assert_called_once_with("ready")

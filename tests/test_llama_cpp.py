from __future__ import annotations

import base64
import configparser
import importlib
import hashlib
import io
import json
import struct
import sys
import tempfile
import time
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from core import llama_cpp
from core.chat_cache import ChatCacheKeys
from core import llama_cpp_install, llama_cpp_release
from core import media
from core import qwen_pe
import install as install_hook
import llama_cpp_setup


TEST_PACKAGE = "llama_cpp_provider_test_package"
test_package = types.ModuleType(TEST_PACKAGE)
test_package.__path__ = [str(Path(__file__).resolve().parents[1])]
sys.modules.setdefault(TEST_PACKAGE, test_package)
openai_compatible = importlib.import_module(f"{TEST_PACKAGE}.providers.openai_compatible")
qwen_pe_node = importlib.import_module(f"{TEST_PACKAGE}.nodes.qwen_pe")
local_llama_cpp = importlib.import_module(f"{TEST_PACKAGE}.core.llama_cpp")


class LlamaCppSetupTests(unittest.TestCase):
    def setUp(self):
        self.commit = "a" * 40
        self.pointer = b"b55555\n"
        self.stable = {
            "tag_name": "v5.4.3", "draft": False, "prerelease": False, "target_commitish": self.commit,
            "assets": [self.asset("nightly-tag.txt", self.pointer)],
        }
        self.build = {
            "tag_name": "b55555", "draft": False, "prerelease": True, "target_commitish": self.commit,
            "assets": [
                self.asset("llama-b55555-bin-win-cuda-13.7-x64.zip"),
                self.asset("cudart-llama-bin-win-cuda-13.7-x64.zip"),
                self.asset("llama-b55555-bin-win-cpu-x64.zip"),
            ],
        }

    @staticmethod
    def asset(name, data=b"package"):
        return {"name": name, "size": len(data), "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                "state": "uploaded"}

    def release(self):
        with patch.object(llama_cpp_release, "_read", side_effect=[
            json.dumps(self.stable).encode(), self.pointer, json.dumps(self.build).encode()
        ]):
            return llama_cpp_release.latest_release()

    def test_stable_uses_only_its_own_build_and_matching_cuda_runtime(self):
        release = self.release()
        self.assertEqual(release["tag"], "v5.4.3")
        assets = llama_cpp_release.select_assets(release, "windows-cuda13")
        self.assertEqual(len(assets), 2)
        self.assertTrue(all("/b55555/" in a.url and "13.7-x64" in a.url for a in assets))
        release["assets"][1]["digest"] = None
        with self.assertRaisesRegex(RuntimeError, "SHA256"):
            llama_cpp_release.select_assets(release, "windows-cuda13")

    def test_reject_unrelated_build_invalid_pointer_and_prerelease(self):
        self.build["target_commitish"] = "b" * 40
        with self.assertRaises(RuntimeError):
            self.release()
        self.pointer = b"b99999\n"
        with self.assertRaises(RuntimeError):
            self.release()
        self.stable["prerelease"] = True
        with self.assertRaises(RuntimeError):
            self.release()

    def test_direct_stable_release(self):
        self.stable["assets"] = [self.asset("llama-v5.4.3-bin-ubuntu-x64.tar.gz")]
        assets = llama_cpp_release.select_assets(self.release(), "linux-cpu-x86_64")
        self.assertEqual(assets[0].tag, "v5.4.3")

    def test_checksum_change_after_preview_blocks_install(self):
        release = self.release()
        with (
            patch.object(llama_cpp_setup, "latest_release", return_value=release),
            patch.object(llama_cpp_setup, "_asset_key", return_value="windows-cpu"),
            patch.object(llama_cpp_setup, "_install_prebuilt") as install,
        ):
            preview = llama_cpp_setup.install_runtime("cpu", True, True, 1)
            release["assets"][-1]["digest"] = "sha256:" + "0" * 64
            with self.assertRaisesRegex(RuntimeError, "重新确认"):
                llama_cpp_setup.install_runtime("cpu", True, False, 1, expected=preview)
            install.assert_not_called()

    def test_invalid_archive_and_failed_download_leave_no_files(self):
        asset = llama_cpp_release.select_assets(self.release(), "windows-cpu")[0]
        for error in (b"invalid", b"short", b"oversized", OSError("connection interrupted")):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                with (
                    patch.object(llama_cpp_setup, "PRIVATE_RUNTIME_ROOT", root),
                    patch("urllib.request.urlopen", side_effect=[io.BytesIO(error) if isinstance(error, bytes) else error]),
                    patch.object(llama_cpp_setup, "_extract") as extract,
                    self.assertRaises((RuntimeError, OSError)),
                ):
                    llama_cpp_setup._install_prebuilt({}, [asset], True, None)
                extract.assert_not_called()
                self.assertFalse(any(f.is_file() for f in root.rglob("*")))

    def test_install_and_repair_redownload_and_discard_archives(self):
        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("llama-server", b"new")
        data = bundle.getvalue()
        release = self.release()
        release["assets"] = [self.asset("llama-b55555-bin-win-cpu-x64.zip", data)]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                patch.object(llama_cpp_setup, "PRIVATE_RUNTIME_ROOT", root),
                patch.object(llama_cpp_setup, "PRIVATE_RUNTIME_CONFIG", root / "runtime_config.json"),
                patch.object(llama_cpp_setup, "_validate_runtime"),
                patch.object(llama_cpp_setup, "latest_release", return_value=release),
                patch.object(llama_cpp_setup, "_asset_key", return_value="windows-cpu"),
                patch("urllib.request.urlopen", side_effect=[io.BytesIO(data), io.BytesIO(data)]) as fetch,
            ):
                for _ in range(2):
                    llama_cpp_setup.install_runtime("cpu", force=True, dry_run=False, jobs=1)
                    self.assertEqual(llama_cpp_setup.runtime_metadata()["commit"], self.commit)
                    self.assertEqual((root / "installed/llama-server").read_bytes(), b"new")
                    self.assertFalse(any((root / ".staging").iterdir()))
                    self.assertFalse((root / ".downloads").exists())
                    self.assertFalse((root / "previous").exists())
                self.assertEqual(fetch.call_count, 2)

    def test_runtime_must_match_release_and_all_router_flags(self):
        server = Path("llama-server")
        for commit, flags in (("b" * 40, "--models-preset"), (self.commit, "")):
            with (
                patch.object(llama_cpp_setup.subprocess, "run", side_effect=[
                    Mock(returncode=0, stdout=out, stderr="") for out in
                    ("commit aaaaaaaaa", "CUDA0: GPU", "--models-dir --models-max --jinja --no-webui " + flags)
                ]),
                self.assertRaises(RuntimeError),
            ):
                llama_cpp_setup._validate_runtime(server, "cuda", [], commit)

    def test_switch_restores_on_failure_and_only_cleans_managed_files_after_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                patch.object(llama_cpp_setup, "PRIVATE_RUNTIME_ROOT", root),
                patch.object(llama_cpp_setup, "PRIVATE_RUNTIME_CONFIG", root / "runtime_config.json"),
            ):
                def config(letter):
                    return {"schema_version": 1, "tag": letter, "commit": letter * 40,
                            "backend": "cpu", "executable": "installed/llama-server"}

                def install(letter):
                    payload = root / ("payload-" + letter)
                    payload.mkdir()
                    (payload / "llama-server").write_text(letter)
                    llama_cpp_setup._activate(payload, config(letter), True)

                install("a")
                backup = root / "previous"
                (backup / "installed").mkdir(parents=True)
                (backup / "installed/llama-server").write_text("old")
                (backup / "runtime_config.json").write_text(json.dumps(config("e")))
                legacy = root / ".downloads/b100"
                legacy.mkdir(parents=True)
                archive = legacy / "llama-b100-bin-win-cpu-x64.zip"
                archive.touch()
                (legacy / "notes.txt").write_text("keep")
                (root / "models-preset.ini").write_text("presets")
                with patch.object(llama_cpp_setup, "_write_json", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        install("b")
                self.assertEqual(llama_cpp_setup.runtime_metadata()["tag"], "a")
                self.assertEqual((root / "installed/llama-server").read_text(), "a")
                self.assertTrue(archive.is_file())
                self.assertTrue(backup.is_dir())
                install("c")
                self.assertEqual(llama_cpp_setup.runtime_metadata()["tag"], "c")
                self.assertEqual((root / "installed/llama-server").read_text(), "c")
                self.assertFalse(archive.exists())
                self.assertFalse(backup.exists())
                self.assertFalse(list(root.glob(".switch-*")))
                self.assertEqual((legacy / "notes.txt").read_text(), "keep")
                self.assertEqual((root / "models-preset.ini").read_text(), "presets")

    def test_auto_cuda_requires_driver_and_toolkit(self):
        check = {
            "nvidia_driver": True,
            "nvidia_smi": "/usr/bin/nvidia-smi",
            "nvcc": "",
            "cuda_toolkit": "",
        }
        with patch.object(llama_cpp, "environment_check", return_value=check):
            result = llama_cpp.install_help("auto", "bash", "master")
        self.assertEqual(result["backend"], "cuda")
        self.assertTrue(result["warnings"])
        self.assertIn("-DGGML_CUDA=ON", result["commands"][3])
        self.assertTrue(result["config_examples"])

    def test_cpu_install_help_uses_official_clone_and_standard_cmake(self):
        with patch.object(llama_cpp, "environment_check", return_value={"nvidia_driver": False, "nvcc": "", "cuda_toolkit": ""}):
            result = llama_cpp.install_help("cpu", "bash", "b1234")
        self.assertEqual(result["commands"][0], "git clone https://github.com/ggml-org/llama.cpp.git")
        self.assertEqual(result["commands"][3], "cmake -B build")
        self.assertNotIn("GGML_CUDA", "\n".join(result["commands"]))

    def test_ref_rejects_shell_control_characters(self):
        with self.assertRaises(ValueError):
            llama_cpp.install_help("cpu", "bash", "master; touch bad")

    def test_cli_only_prints_returned_commands(self):
        result = {
            "backend": "cpu", "shell": "bash", "ref": "master", "warnings": [],
            "commands": ["safe command"], "private_install_commands": ["private command"], "config_examples": ["[llama_cpp]"], "note": "display only",
        }
        with (
            patch.object(sys, "argv", ["llama_cpp_setup.py", "print-install"]),
            patch.object(llama_cpp_setup, "install_help", return_value=result),
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            self.assertEqual(llama_cpp_setup.main(), 0)
        self.assertIn("safe command", stdout.getvalue())

    def test_private_install_dry_run_does_not_download(self):
        with (
            patch.object(llama_cpp_setup, "latest_release", return_value=self.release()),
            patch.object(llama_cpp_setup, "_select_backend", return_value="cpu"),
            patch.object(llama_cpp_setup, "_asset_key", return_value="windows-cpu"),
            patch.object(llama_cpp_setup, "_download") as download,
        ):
            result = llama_cpp_setup.install_runtime("auto", False, True, 4)
        self.assertEqual(result["backend"], "cpu")
        download.assert_not_called()

    def test_windows_auto_uses_cuda_release_and_blackwell_package(self):
        check = {"nvidia_driver": True, "gpu_info": "NVIDIA GeForce RTX 5090, 12.0"}
        with (
            patch.object(llama_cpp_setup.platform, "system", return_value="Windows"),
            patch.object(llama_cpp_setup, "_architecture", return_value="x86_64"),
            patch.object(llama_cpp_setup, "environment_check", return_value=check),
        ):
            backend = llama_cpp_setup._select_backend("auto")
            asset_key = llama_cpp_setup._asset_key(backend)
        self.assertEqual(backend, "cuda")
        self.assertEqual(asset_key, "windows-cuda13")

    def test_linux_auto_with_cuda_toolkit_selects_pinned_source(self):
        check = {"nvidia_driver": True, "nvcc": "/usr/local/cuda/bin/nvcc"}
        with (
            patch.object(llama_cpp_setup, "latest_release", return_value=self.release()),
            patch.object(llama_cpp_setup.platform, "system", return_value="Linux"),
            patch.object(llama_cpp_setup, "environment_check", return_value=check),
        ):
            result = llama_cpp_setup.install_runtime("auto", False, True, 4)
        self.assertEqual(result["backend"], "cuda")
        self.assertEqual(result["source"], "pinned-source")

    def test_archive_path_traversal_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.assertRaises(RuntimeError):
                llama_cpp_setup._safe_destination(Path(temp_dir), "../outside")


class LlamaCppSettingsTests(unittest.TestCase):
    def test_runtime_paths_must_be_absolute(self):
        config = configparser.ConfigParser()
        with (
            patch.object(llama_cpp, "load_ini", return_value=config),
            patch.object(llama_cpp, "save_ini"),
            self.assertRaisesRegex(ValueError, "absolute path"),
        ):
            llama_cpp.save_llama_cpp_settings({"executable": "bin/llama-server"})

    def test_private_runtime_uses_relative_config_and_precedes_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            server = root / "installed" / "bin" / "llama-server"
            server.parent.mkdir(parents=True)
            server.write_text("binary", encoding="utf-8")
            server.chmod(0o755)
            config = root / "runtime_config.json"
            config.write_text(json.dumps({
                "schema_version": 1,
                "executable": "installed/bin/llama-server",
                "library_dirs": ["installed/bin"],
            }), encoding="utf-8")
            with (
                patch.object(llama_cpp, "PRIVATE_RUNTIME_ROOT", root),
                patch.object(llama_cpp, "PRIVATE_RUNTIME_CONFIG", config),
                patch.object(llama_cpp.shutil, "which", return_value="/path/llama-server"),
            ):
                result = llama_cpp.resolve_llama_server_spec(llama_cpp.LlamaCppSettings())
        self.assertEqual(result.source, "private")
        self.assertEqual(result.path, server)

    def test_invalid_configured_executable_falls_back_to_private_discovery(self):
        private = llama_cpp.LlamaCppExecutable(Path("/private/llama-server"), "private")
        with patch.object(llama_cpp, "_private_runtime_spec", return_value=private):
            result = llama_cpp.resolve_llama_server_spec(llama_cpp.LlamaCppSettings(executable="/missing/server"))
        self.assertEqual(result, private)

    def test_model_config_round_trip_and_empty_config_resets(self):
        config = configparser.ConfigParser()
        with patch.object(llama_cpp, "load_ini", return_value=config), patch.object(llama_cpp, "save_ini"):
            saved = llama_cpp.save_llama_cpp_model_config("Qwen/VL", {
                "context_size": "65536",
                "image_max_tokens": "512",
                "flash_attn": "on",
                "cache_type_k": "q8_0",
                "supports_image": "enabled",
                "supports_video": "enabled",
                "advanced": "rope-scaling = yarn",
            })
            self.assertEqual(saved["context_size"], 65536)
            self.assertEqual(saved["image_max_tokens"], 512)
            self.assertEqual(saved["supports_video"], "enabled")
            self.assertEqual(llama_cpp.load_llama_cpp_model_configs()["Qwen/VL"]["flash_attn"], "on")
            llama_cpp.save_llama_cpp_model_config("Qwen/VL", {})
            self.assertEqual(llama_cpp.load_llama_cpp_model_configs(), {})

    def test_model_config_rejects_router_and_duplicate_advanced_parameters(self):
        with self.assertRaisesRegex(ValueError, "cannot be overridden"):
            llama_cpp.normalize_llama_cpp_model_config({"advanced": "host = 0.0.0.0"})
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            llama_cpp.normalize_llama_cpp_model_config({"advanced": "rope-scale = 2\nrope-scale = 3"})
        with self.assertRaisesRegex(ValueError, "supports_video"):
            llama_cpp.normalize_llama_cpp_model_config({"supports_video": "maybe"})

    def test_model_preset_uses_global_defaults_and_model_overrides(self):
        config = configparser.ConfigParser()
        config.add_section("llama_cpp")
        config["llama_cpp"][llama_cpp.MODEL_CONFIGS_OPTION] = json.dumps({
            "vision-model": {"context_size": 65536, "n_gpu_layers": 80, "flash_attn": "auto"}
        })
        settings = llama_cpp.LlamaCppSettings(context_size=32768, n_gpu_layers=999)
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(llama_cpp, "load_ini", return_value=config),
                patch.object(llama_cpp, "MODEL_PRESET_PATH", Path(temp_dir) / "models-preset.ini"),
            ):
                path = llama_cpp.write_llama_cpp_model_preset(settings)
                preset = path.read_text(encoding="utf-8")
        self.assertIn("[*]\nctx-size = 32768\nn-gpu-layers = 999", preset)
        self.assertIn("[vision-model]\nctx-size = 65536\nn-gpu-layers = 80\nflash-attn = auto", preset)

    def test_qwen_pe_models_can_use_any_main_and_mmproj_from_the_llm_tree(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            model_root = Path(temp_dir).resolve()
            text_root = model_root / "general-chat"
            edit_root = model_root / "custom-model"
            vision_root = model_root / "projectors" / "unrelated-name"
            text_root.mkdir()
            edit_root.mkdir()
            vision_root.mkdir(parents=True)
            text_model = text_root / "model-a.gguf"
            edit_model = edit_root / "model-b.gguf"
            vision_model = vision_root / "arbitrary.mmproj-f16.gguf"
            text_model.touch()
            edit_model.touch()
            vision_model.touch()

            discovered = qwen_pe.discover_local_pe_models(model_root)
            self.assertCountEqual(discovered["t2i"], ["model-a", "model-b"])
            self.assertCountEqual(discovered["edit"], ["model-a", "model-b"])
            self.assertEqual(discovered["vision"], ["arbitrary.mmproj-f16"])

            config = configparser.ConfigParser()
            config.add_section("llama_cpp")
            config["llama_cpp"][llama_cpp.MODEL_CONFIGS_OPTION] = json.dumps({
                "model-b": {"context_size": 49152}
            })
            settings = llama_cpp.LlamaCppSettings(models_dir=temp_dir)
            with (
                patch.object(llama_cpp, "MODEL_PRESET_PATH", model_root / "models-preset.ini"),
                patch.object(llama_cpp, "load_ini", return_value=config),
                patch.object(llama_cpp, "llama_cpp_settings", return_value=settings),
            ):
                runtime = llama_cpp.LlamaCppRuntime()
                edit_alias = runtime.ensure_model_profile("model-b", "arbitrary.mmproj-f16")
                self.assertEqual(
                    runtime.ensure_model_profile("model-b", "arbitrary.mmproj-f16"),
                    edit_alias,
                )
                preset = llama_cpp.write_llama_cpp_model_preset(
                    settings, list(runtime._dynamic_profiles.values())
                ).read_text(encoding="utf-8")
            self.assertTrue(edit_alias.startswith(llama_cpp.RUNTIME_MODEL_ALIAS_PREFIX))
            self.assertIn("[model-a]", preset)
            self.assertIn(f"[{edit_alias}]", preset)
            self.assertEqual(preset.count(f"[{edit_alias}]"), 1)
            self.assertEqual(preset.count("mmproj ="), 1)
            t2i_section = preset.split("[model-a]", 1)[1].split("\n[", 1)[0]
            edit_section = preset.split(f"[{edit_alias}]", 1)[1].split("\n[", 1)[0]
            self.assertIn(f"model = {text_model}", t2i_section)
            self.assertNotIn("mmproj =", t2i_section)
            self.assertIn(f"model = {edit_model}", edit_section)
            self.assertIn(f"mmproj = {vision_model}", edit_section)
            self.assertIn("ctx-size = 49152", edit_section)

    def test_chat_vision_models_are_scoped_to_the_exact_main_folder(self):
        server = importlib.import_module(f"{TEST_PACKAGE}.server")
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for name in ["first", "second", "first/subfolder"]:
                folder = root / name
                folder.mkdir()
                (folder / "mmproj.gguf").touch()
            (root / "first" / "chat-00001-of-00002.gguf").touch()
            (root / "first" / "chat-00002-of-00002.gguf").touch()
            (root / "second" / "other.gguf").touch()
            (root / "base.gguf").touch()
            (root / "mmproj-root.gguf").touch()
            settings = local_llama_cpp.LlamaCppSettings(models_dir=temp_dir)
            with (
                patch.object(local_llama_cpp, "llama_cpp_settings", return_value=settings),
                patch.object(server, "load_providers", return_value={"llama_cpp": {"default_models": ["chat"]}}),
                patch.object(server, "resolve_provider", return_value={}),
                patch.object(server, "has_provider_credentials", return_value=True),
            ):
                local = server._provider_payload()[0]
                self.assertEqual(local["model_folders"], {"chat": "first", "other": "second", "base": ""})
                grouped = local["vision_by_folder"]
                self.assertEqual(grouped[""], ["mmproj-root"])
                self.assertEqual(len(grouped["first"]), 1)
                runtime = local_llama_cpp.LlamaCppRuntime()
                for folder in ["second", "first/subfolder", ""]:
                    with self.assertRaisesRegex(ValueError, "same folder"):
                        runtime.ensure_model_profile("chat", grouped[folder][0], require_same_vision_folder=True)
                self.assertFalse(runtime._dynamic_profiles)
                alias = runtime.ensure_model_profile("chat", grouped["first"][0], require_same_vision_folder=True)
                self.assertEqual(runtime._dynamic_profiles[alias]["mmproj"], str(root.resolve() / "first" / "mmproj.gguf"))

    def test_general_model_uses_file_stem_id_without_automatic_mmproj_binding(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            model_root = Path(temp_dir)
            qwen_root = model_root / "Qwen3.8-27B-Uncensored"
            qwen_root.mkdir()
            main = qwen_root / "Qwen3.8-27B-Uncensored-Q4_K_M.gguf"
            mmproj = qwen_root / "mmproj-Qwen3.8-27B-Uncensored-f16.gguf"
            main.touch()
            mmproj.touch()

            entries = llama_cpp.discover_llama_cpp_model_entries(model_root)
            catalog = llama_cpp.discover_llama_cpp_model_catalog(model_root)

        public_entry = next(
            entry for entry in entries
            if entry["alias"] == "Qwen3.8-27B-Uncensored-Q4_K_M"
        )
        self.assertEqual(public_entry, {
            "alias": "Qwen3.8-27B-Uncensored-Q4_K_M",
            "model": str(main.resolve()),
            "mmproj": "",
            "config_id": "Qwen3.8-27B-Uncensored-Q4_K_M",
        })
        self.assertEqual(catalog["vision"][0]["path"], str(mmproj.resolve()))
        self.assertFalse(any(
            entry["alias"].startswith(llama_cpp.RUNTIME_MODEL_ALIAS_PREFIX)
            for entry in entries
        ))

    def test_runtime_router_aliases_are_hidden_from_public_model_lists(self):
        runtime = llama_cpp.LlamaCppRuntime()
        internal_id = f"{llama_cpp.RUNTIME_MODEL_ALIAS_PREFIX}deadbeef"
        response = Mock()
        response.json.return_value = {
            "data": [{"id": "public-model"}, {"id": internal_id}]
        }
        with patch.object(runtime, "_request", return_value=response):
            self.assertEqual(runtime.models(), [{"id": "public-model"}])
            self.assertEqual(
                runtime.models(include_internal=True),
                [{"id": "public-model"}, {"id": internal_id}],
            )
            self.assertEqual(runtime._model(internal_id), {"id": internal_id})

    def test_lora_catalog_separates_adapters_and_preserves_merged_models(self):
        def gguf(key, value):
            return (struct.pack("<4sIQQ", b"GGUF", 3, 0, 1)
                    + struct.pack("<Q", len(key)) + key
                    + struct.pack("<IQ", 8, len(value)) + value)

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "a").mkdir()
            (root / "b").mkdir()
            (root / "a" / "Repair-LoRA.gguf").touch()
            (root / "b" / "Repair-LoRA.gguf").touch()
            (root / "custom.gguf").write_bytes(gguf(b"adapter.type", b"lora"))
            (root / "merged-LoRA.gguf").write_bytes(gguf(b"general.type", b"model"))
            (root / "base-00001-of-00002.gguf").touch()
            (root / "base-00002-of-00002.gguf").touch()
            catalog = llama_cpp.discover_llama_cpp_model_catalog(root)
            self.assertEqual([item["id"] for item in catalog["lora"]], [
                "a/Repair-LoRA.gguf", "b/Repair-LoRA.gguf", "custom.gguf",
            ])
            self.assertEqual([item["id"] for item in catalog["main"]], ["base", "merged-LoRA"])

    def test_lora_profiles_are_isolated_and_use_catalog_paths(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for name in ["base", "mmproj", "first-lora", "second-lora"]:
                (root / f"{name}.gguf").touch()
            settings = llama_cpp.LlamaCppSettings(models_dir=temp_dir)
            runtime = llama_cpp.LlamaCppRuntime()
            with (
                patch.object(llama_cpp, "llama_cpp_settings", return_value=settings),
                patch.object(llama_cpp, "MODEL_PRESET_PATH", root / "preset.ini"),
                patch.object(llama_cpp, "load_llama_cpp_model_configs", return_value={"base": {"context_size": 8192}}),
            ):
                first = runtime.ensure_model_profile("base", "", "first-lora.gguf")
                self.assertEqual(first, runtime.ensure_model_profile("base", "", "first-lora.gguf"))
                second = runtime.ensure_model_profile("base", "", "second-lora.gguf")
                vision = runtime.ensure_model_profile("base", "mmproj", "first-lora.gguf")
                self.assertEqual(len({first, second, vision, runtime.ensure_model_profile("base")}), 4)
                for name in ["base.gguf", "../first-lora.gguf", "missing.gguf"]:
                    with self.assertRaisesRegex(ValueError, "LoRA was not found"):
                        runtime.ensure_model_profile("base", "", name)
                path = llama_cpp.write_llama_cpp_model_preset(settings, list(runtime._dynamic_profiles.values()))
                ini = configparser.ConfigParser()
                ini.read_string(path.read_text(encoding="utf-8").split("\n", 1)[1])
                self.assertNotIn("lora", ini["base"])
                self.assertNotIn("mmproj", ini[first])
                self.assertEqual(ini[first]["lora"], str(root.resolve() / "first-lora.gguf"))
                self.assertEqual(ini[second]["lora"], str(root.resolve() / "second-lora.gguf"))
                self.assertEqual(ini[vision]["mmproj"], str(root.resolve() / "mmproj.gguf"))
                self.assertEqual(ini[vision]["lora"], ini[first]["lora"])
                self.assertEqual(ini[vision]["ctx-size"], "8192")

    def test_running_router_hot_reloads_new_profile_without_restart(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            model_root = Path(temp_dir)
            main = model_root / "chat.gguf"
            vision = model_root / "any.mmproj.gguf"
            main.touch()
            vision.touch()
            settings = llama_cpp.LlamaCppSettings(models_dir=temp_dir)
            runtime = llama_cpp.LlamaCppRuntime()
            runtime._process = Mock(poll=Mock(return_value=None))
            runtime._port = 12345
            with (
                patch.object(llama_cpp, "llama_cpp_settings", return_value=settings),
                patch.object(llama_cpp, "write_llama_cpp_model_preset") as write_preset,
                patch.object(runtime, "models") as models,
            ):
                models.side_effect = lambda reload=False, include_internal=False: [
                    {"id": next(iter(runtime._dynamic_profiles))}
                ]
                alias = runtime.ensure_model_profile("chat", "any.mmproj")

            self.assertTrue(alias.startswith(llama_cpp.RUNTIME_MODEL_ALIAS_PREFIX))
            write_preset.assert_called_once()
            models.assert_called_once_with(reload=True, include_internal=True)

    def test_modality_overrides_take_precedence_and_are_not_server_arguments(self):
        record = {"id": "vision-model", "architecture": {"input_modalities": ["text", "image"]}}
        configs = {"vision-model": {"supports_image": "disabled", "supports_video": "enabled"}}
        self.assertEqual(
            llama_cpp.effective_model_input_modalities("vision-model", record, configs),
            ["text", "video"],
        )
        config = configparser.ConfigParser()
        config.add_section("llama_cpp")
        config["llama_cpp"][llama_cpp.MODEL_CONFIGS_OPTION] = json.dumps(configs)
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(llama_cpp, "load_ini", return_value=config),
                patch.object(llama_cpp, "MODEL_PRESET_PATH", Path(temp_dir) / "models-preset.ini"),
            ):
                preset = llama_cpp.write_llama_cpp_model_preset().read_text(encoding="utf-8")
        self.assertNotIn("supports-image", preset)
        self.assertNotIn("supports-video", preset)


class FakeRuntime(llama_cpp.LlamaCppRuntime):
    def __init__(self, visual: bool = True, video: bool = False):
        super().__init__()
        self.visual = visual
        self.video = video
        self.loaded = []
        self.unloaded = []

    def _model(self, model: str, reload: bool = False):
        modalities = ["text"]
        if self.visual:
            modalities.append("image")
        if self.video:
            modalities.append("video")
        return {"id": model, "status": {"value": "unloaded"}, "architecture": {"input_modalities": modalities}}

    def load_model(self, model: str, memory_policy: str | None = None):
        self.loaded.append(model)
        return self._model(model)

    def unload_model(self, model: str, manual: bool = True):
        if manual and self._active.get(model, 0):
            raise llama_cpp.LlamaCppConflictError("active")
        self.unloaded.append(model)

    @property
    def base_url(self):
        return "http://127.0.0.1:12345/"


class LlamaCppLifecycleTests(unittest.TestCase):
    def test_comfy_policy_is_opt_in_and_keep_warm_cancels_management(self):
        runtime = FakeRuntime()
        with patch.object(runtime.comfy_unload, "ensure_pressure", return_value=True):
            with runtime.model_session("a", "comfy"):
                self.assertNotIn("a", runtime._managed)
            self.assertIn("a", runtime._managed)
            with runtime.model_session("a", "keep_warm"):
                with runtime.model_session("a", "comfy"):
                    self.assertNotIn("a", runtime._managed)
            self.assertNotIn("a", runtime._managed)
        self.assertEqual(runtime.unloaded, [])

    def test_comfy_policy_falls_back_on_incompatible_host(self):
        runtime = FakeRuntime()
        with patch.object(runtime.comfy_unload, "ensure_pressure", return_value=False):
            with self.assertLogs("LLMMini", "WARNING"):
                with runtime.model_session("a", "comfy"):
                    pass
        self.assertEqual(runtime.unloaded, ["a"])

    def test_comfy_pressure_only_releases_managed_models_and_manual_skips_busy(self):
        runtime = llama_cpp.LlamaCppRuntime()
        alias = llama_cpp.RUNTIME_MODEL_ALIAS_PREFIX + "hidden"
        states = {alias: "loaded", "warm": "sleeping", "busy": "loaded", "loading": "loading"}
        def request(method, path, **kwargs):
            if method == "POST":
                self.assertEqual(path, "models/unload")
                states[kwargs["json"]["model"]] = "unloaded"
            return Mock(json=lambda: {"data": [
                {"id": model, "status": {"value": status}} for model, status in states.items()
            ]})
        runtime._managed.update({alias, "busy"})
        runtime._active["busy"] = 1
        with patch.object(runtime, "_request_running", side_effect=request) as http:
            self.assertFalse(runtime.release_idle_models(manual=True))
            http.assert_not_called()
            runtime._process = Mock(poll=Mock(return_value=None))
            self.assertTrue(runtime.release_idle_models(manual=False))
            self.assertEqual(states[alias], "unloaded")
            self.assertEqual(states["warm"], "sleeping")
            self.assertTrue(runtime.release_idle_models(manual=True))
            self.assertEqual(states["warm"], "unloaded")
            self.assertEqual(states["busy"], "loaded")
            self.assertEqual(states["loading"], "loading")

    def test_comfy_hook_forwards_arguments_ignores_internal_flush_and_restores(self):
        runtime = llama_cpp.LlamaCppRuntime()
        runtime._process = Mock(poll=Mock(return_value=None))
        runtime._managed.add("chat")
        bridge = runtime.comfy_unload
        def original(memory_required, device, *args, **kwargs):
            return memory_required, device, args, kwargs
        host = types.ModuleType("comfy")
        mm = host.model_management = types.ModuleType("comfy.model_management")
        mm.free_memory = original
        mm.get_free_memory = Mock(return_value=(100, 5))
        device = Mock(type="cuda")
        try:
            with (
                patch.dict(sys.modules, {"comfy": host, "comfy.model_management": mm}),
                patch.object(runtime, "release_idle_models", return_value=False) as release,
                patch.object(bridge, "available", return_value=80),
            ):
                self.assertTrue(bridge.ensure_pressure())
                hook = mm.free_memory
                self.assertTrue(bridge.ensure_pressure())
                self.assertIs(mm.free_memory, hook)
                mm.free_memory(1e30, device)
                mm.free_memory(100, Mock(type="cpu"))
                mm.free_memory(80, device)
                with bridge.suspended():
                    mm.free_memory(100, device)
                release.assert_not_called()
                self.assertEqual(mm.free_memory(100, device, [], for_dynamic=True),
                                 original(100, device, [], for_dynamic=True))
                self.assertEqual(release.call_count, 1)
                release.side_effect = RuntimeError("unavailable")
                with self.assertLogs("LLMMini", "ERROR"):
                    self.assertEqual(mm.free_memory(100, device), original(100, device))
        finally:
            bridge.close()
        self.assertIs(mm.free_memory, original)

    def test_comfy_memory_bound_by_physical_vram_plus_reclaimable_cache(self):
        bridge = llama_cpp.LlamaCppRuntime().comfy_unload
        device = Mock()
        bridge._mm = Mock()
        bridge._mm.get_free_memory.return_value = (30095, 100)
        bridge._nvml = Mock()
        bridge._handles[device] = "handle"
        info = bridge._nvml.nvmlDeviceGetMemoryInfo.return_value
        info.free = 6819
        self.assertEqual(bridge.available(device), 6919)
        info.free = 31000
        self.assertEqual(bridge.available(device), 30095)
        bridge.close()

    def test_after_run_unloads_when_request_count_returns_to_zero(self):
        runtime = FakeRuntime()
        with runtime.model_session("model", "after_run") as (base_url, token):
            self.assertEqual(runtime._active["model"], 1)
            self.assertTrue(base_url.endswith("/v1/"))
            with self.assertRaises(llama_cpp.LlamaCppConflictError):
                runtime.unload_model("model", manual=True)
        self.assertEqual(runtime.unloaded, ["model"])
        self.assertNotIn("model", runtime._active)

    def test_keep_warm_does_not_unload(self):
        runtime = FakeRuntime()
        with runtime.model_session("model", "keep_warm"):
            pass
        self.assertEqual(runtime.unloaded, [])

    def test_concurrent_sessions_only_unload_after_last_request(self):
        runtime = FakeRuntime()
        with runtime.model_session("model", "after_run"):
            with runtime.model_session("model", "after_run"):
                self.assertEqual(runtime._active["model"], 2)
            self.assertEqual(runtime.unloaded, [])
        self.assertEqual(runtime.unloaded, ["model"])

    def test_after_run_policy_is_honored_when_keep_warm_finishes_last(self):
        runtime = FakeRuntime()
        after_run = runtime.model_session("model", "after_run")
        keep_warm = runtime.model_session("model", "keep_warm")
        after_run.__enter__()
        keep_warm.__enter__()
        after_run.__exit__(None, None, None)
        self.assertEqual(runtime.unloaded, [])
        keep_warm.__exit__(None, None, None)
        self.assertEqual(runtime.unloaded, ["model"])

    def test_idle_policy_schedules_unload(self):
        runtime = FakeRuntime()
        settings = llama_cpp.LlamaCppSettings(idle_unload_seconds=0.01)
        with patch.object(llama_cpp, "llama_cpp_settings", return_value=settings):
            with runtime.model_session("model", "idle"):
                pass
            time.sleep(0.05)
        self.assertEqual(runtime.unloaded, ["model"])

    def test_non_visual_model_rejects_image_before_loading(self):
        runtime = FakeRuntime(visual=False)
        with self.assertRaisesRegex(llama_cpp.LlamaCppError, "does not advertise image"):
            with runtime.model_session("text-only", "after_run", has_images=True):
                pass
        self.assertEqual(runtime.loaded, [])

    def test_model_without_video_modality_rejects_video_before_loading(self):
        runtime = FakeRuntime(visual=True, video=False)
        with self.assertRaisesRegex(llama_cpp.LlamaCppError, "does not advertise video"):
            with runtime.model_session("image-only", "after_run", has_video=True):
                pass
        self.assertEqual(runtime.loaded, [])

    def test_video_model_accepts_video_session(self):
        runtime = FakeRuntime(visual=True, video=True)
        with runtime.model_session("video-model", "after_run", has_video=True):
            pass
        self.assertEqual(runtime.loaded, ["video-model"])

    def test_start_uses_argument_array_and_new_process_group(self):
        runtime = llama_cpp.LlamaCppRuntime()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tmp = Path(directory.name)
        settings = llama_cpp.LlamaCppSettings(models_dir=str(tmp / "models"))
        process = Mock()
        process.pid = 123
        process.poll.return_value = None
        process.stdout = []
        with (
            patch.object(llama_cpp, "llama_cpp_settings", return_value=settings),
            patch.object(runtime, "_validate_start", return_value=(llama_cpp.LlamaCppExecutable(tmp / "llama-server", "configured", (tmp,)), "--models-dir --models-max --models-preset --fit")),
            patch.object(llama_cpp, "write_llama_cpp_model_preset", return_value=tmp / "models-preset.ini"),
            patch.object(llama_cpp, "ROUTER_MODELS_ROOT", tmp / "router-models"),
            patch.object(runtime, "_free_port", return_value=43210),
            patch.object(runtime, "status", return_value={"running": True}),
            patch.object(llama_cpp, "check_interrupted"),
            patch.object(llama_cpp.subprocess, "Popen", return_value=process) as popen,
            patch.object(
                llama_cpp.requests,
                "get",
                return_value=Mock(status_code=200, json=Mock(return_value={"data": []})),
            ),
        ):
            self.assertTrue(runtime.start()["running"])
        args, kwargs = popen.call_args
        self.assertIsInstance(args[0], list)
        self.assertNotIn("--api-key", args[0])
        self.assertNotIn("--ctx-size", args[0])
        self.assertNotIn("--n-gpu-layers", args[0])
        self.assertEqual(args[0][args[0].index("--models-dir") + 1], str(tmp / "router-models"))
        self.assertEqual(args[0][args[0].index("--models-preset") + 1], str(tmp / "models-preset.ini"))
        self.assertTrue(kwargs["env"]["LLAMA_API_KEY"])
        self.assertNotIn("shell", kwargs)
        if llama_cpp.os.name != "nt":
            self.assertTrue(kwargs["start_new_session"])

    def test_maintenance_rejects_active_requests_and_blocks_start(self):
        runtime = llama_cpp.LlamaCppRuntime()
        runtime._active["model"] = 1
        with self.assertRaises(llama_cpp.LlamaCppConflictError):
            runtime.begin_maintenance()
        runtime._active.clear()
        runtime.begin_maintenance()
        try:
            with self.assertRaises(llama_cpp.LlamaCppConflictError):
                runtime.start()
        finally:
            runtime.end_maintenance()


class LlamaCppInstallManagerTests(unittest.TestCase):
    def test_new_release_after_confirmation_does_not_stop_router(self):
        manager = llama_cpp_install.LlamaCppInstallManager()
        with (
            patch.object(manager, "plan", return_value={"commit": "b" * 40}),
            patch.object(llama_cpp_install, "RUNTIME") as runtime,
            self.assertRaises(llama_cpp.LlamaCppConflictError),
        ):
            manager.start("auto", expected_commit="a" * 40)
        runtime.begin_maintenance.assert_not_called()
        runtime.stop.assert_not_called()

    class FakeRuntime:
        def __init__(self, conflict: bool = False):
            self.conflict = conflict
            self.maintenance = False
            self.stopped = False

        def begin_maintenance(self):
            if self.conflict:
                raise llama_cpp.LlamaCppConflictError("active")
            self.maintenance = True

        def stop(self):
            self.stopped = True

        def end_maintenance(self):
            self.maintenance = False

    def test_active_request_conflict_is_returned_before_thread_starts(self):
        manager = llama_cpp_install.LlamaCppInstallManager()
        runtime = self.FakeRuntime(conflict=True)
        plan = {"backend": "cpu", "source": "official-release", "runtime_dir": "/runtime", "tag": "b1"}
        with (
            patch.object(manager, "plan", return_value=plan),
            patch.object(llama_cpp_install, "RUNTIME", runtime),
            self.assertRaises(llama_cpp.LlamaCppConflictError),
        ):
            manager.start("auto")
        self.assertIsNone(manager._thread)

    def test_async_install_reports_progress_and_success(self):
        manager = llama_cpp_install.LlamaCppInstallManager()
        runtime = self.FakeRuntime()
        plan = {"backend": "cpu", "source": "official-release", "runtime_dir": "/runtime", "tag": "b1"}

        def install_runtime(backend, force, dry_run, jobs, progress=None, expected=None):
            progress("validating", "validating")
            return {"backend": "cpu", "executable": "/runtime/llama-server"}

        with (
            patch.object(manager, "plan", return_value=plan),
            patch.object(llama_cpp_install, "RUNTIME", runtime),
            patch.object(llama_cpp_install.llama_cpp_setup, "install_runtime", side_effect=install_runtime),
            patch.object(llama_cpp_install, "_private_runtime_metadata", return_value={"tag": "b1"}),
        ):
            manager.start("auto")
            manager._thread.join(timeout=2)
        state = manager.status()
        self.assertEqual(state["state"], "succeeded")
        self.assertEqual(state["phase"], "complete")
        self.assertTrue(runtime.stopped)
        self.assertFalse(runtime.maintenance)

    def test_failed_install_redacts_credentials_and_releases_maintenance(self):
        manager = llama_cpp_install.LlamaCppInstallManager()
        runtime = self.FakeRuntime()
        plan = {"backend": "cpu", "source": "official-release", "runtime_dir": "/runtime", "tag": "b1"}
        with (
            patch.object(manager, "plan", return_value=plan),
            patch.object(llama_cpp_install, "RUNTIME", runtime),
            patch.object(
                llama_cpp_install.llama_cpp_setup,
                "install_runtime",
                side_effect=RuntimeError("token=secret-value build failed"),
            ),
        ):
            manager.start("auto")
            manager._thread.join(timeout=2)
        state = manager.status()
        self.assertEqual(state["state"], "failed")
        self.assertNotIn("secret-value", state["error"])
        self.assertFalse(runtime.maintenance)


class InstallHookTests(unittest.TestCase):
    def test_first_install_failure_does_not_block_manager(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with (
                patch.object(install_hook, "PRIVATE_RUNTIME_ROOT", root),
                patch.object(install_hook.llama_cpp_setup, "install_runtime", side_effect=RuntimeError("offline")) as install_runtime,
                patch("sys.stdout", new_callable=io.StringIO) as stdout,
            ):
                self.assertEqual(install_hook.main(), 0)
            install_runtime.assert_called_once()
            self.assertIn("不会阻止节点安装", stdout.getvalue())

    def test_existing_private_runtime_skips_first_install(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "installed").mkdir()
            with (
                patch.object(install_hook, "PRIVATE_RUNTIME_ROOT", root),
                patch.object(install_hook.llama_cpp_setup, "install_runtime") as install_runtime,
            ):
                self.assertEqual(install_hook.main(), 0)
            install_runtime.assert_not_called()


class LlamaCppMemoryPolicyTests(unittest.TestCase):
    def _modules(self, free_bytes: int):
        torch_module = types.ModuleType("torch")
        torch_module.cuda = Mock()
        torch_module.cuda.is_available.return_value = True
        torch_module.cuda.mem_get_info.return_value = (free_bytes, free_bytes)
        comfy_module = types.ModuleType("comfy")
        comfy_module.__path__ = []
        management = types.ModuleType("comfy.model_management")
        management.unload_all_models = Mock()
        management.soft_empty_cache = Mock()
        return {"torch": torch_module, "comfy": comfy_module, "comfy.model_management": management}, management

    def test_auto_releases_comfy_models_when_estimate_exceeds_free_vram(self):
        runtime = llama_cpp.LlamaCppRuntime()
        with tempfile.TemporaryDirectory() as temp_dir:
            model = Path(temp_dir) / "model.gguf"
            projector = Path(temp_dir) / "mmproj-model.gguf"
            model.write_bytes(b"m" * 32)
            projector.write_bytes(b"p" * 32)
            modules, management = self._modules(0)
            with patch.dict(sys.modules, modules):
                runtime._maybe_release_comfy_memory({"path": str(model)}, "auto")
        management.unload_all_models.assert_called_once_with()
        management.soft_empty_cache.assert_called_once_with()

    def test_keep_policy_never_releases_comfy_models(self):
        runtime = llama_cpp.LlamaCppRuntime()
        modules, management = self._modules(0)
        with patch.dict(sys.modules, modules):
            runtime._maybe_release_comfy_memory({"path": "/missing/model.gguf"}, "keep")
        management.unload_all_models.assert_not_called()


class LlamaCppVideoInputTests(unittest.TestCase):
    def test_video_input_preserves_original_bytes_and_enforces_size_limit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "source.webm"
            payload = b"original-video"
            path.write_bytes(payload)
            encoded = media.video_input_to_base64(path, max_bytes=64)
            self.assertEqual(base64.b64decode(encoded), payload)
            with self.assertRaisesRegex(ValueError, "too large"):
                media.video_input_to_base64(path, max_bytes=4)

    def test_video_descriptor_cannot_escape_comfy_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            folder_paths = types.SimpleNamespace(
                get_temp_directory=lambda: temp_dir,
                get_output_directory=lambda: temp_dir,
                get_input_directory=lambda: temp_dir,
            )
            descriptor = {"video": [{"type": "input", "subfolder": "..", "filename": "outside.mp4"}]}
            with patch.dict(sys.modules, {"folder_paths": folder_paths}):
                with self.assertRaisesRegex(ValueError, "resolve"):
                    media.video_input_to_base64(descriptor)


class ChatCacheKeyTests(unittest.TestCase):
    def setUp(self):
        self.keys = ChatCacheKeys()

    def prepare(self, locked, client="a", workflow="one", node_id="1"):
        request = {
            "client_id": client,
            "extra_data": {"extra_pnginfo": {"workflow": {"id": workflow, "widgets_values": [locked]}}},
            "prompt": {node_id: {"class_type": "LLMMiniApiChat", "inputs": {
                "is_locked": locked, "user_prompt": "message", "history_json": ["10", 1],
            }}},
        }
        self.keys.prepare(request)
        self.assertEqual(request["extra_data"]["extra_pnginfo"]["workflow"]["widgets_values"], [locked])
        return request["prompt"]

    def test_lock_uses_last_completed_generation_and_ignores_unexecuted_requests(self):
        first = self.prepare(False)
        self.keys.completed(first, "1")
        second = self.prepare(False)
        self.assertNotEqual(first, second)
        self.assertEqual(self.prepare(True), first)
        self.keys.completed(second, "1")
        self.assertEqual(self.prepare(True), second)
        self.assertEqual(self.prepare(True)["1"]["inputs"]["history_json"], ["10", 1])
        self.assertNotEqual(self.prepare(False), second)

    def store(self, key, workflow="one", data=None):
        self.keys.provider_enabled = True
        prompt = self.prepare(False, workflow=workflow)
        self.keys.completed(prompt, "1")
        self.keys.store_outputs("1", key, data if data is not None else [[key], ["history"]])
        return prompt

    def test_one_result_per_scope_and_failed_batches_do_not_replace_it(self):
        self.store("a")
        self.store("independent", workflow="two")
        latest = self.store("b")
        self.assertIsNone(self.keys.lookup("a"))
        self.assertEqual(self.keys.lookup("independent"), [["independent"], ["history"]])
        self.assertEqual(self.keys.lookup("b"), [["b"], ["history"]])
        self.keys.completed(self.prepare(False), "1")  # No store callback after a failed batch.
        self.assertEqual(self.prepare(True), latest)
        self.assertEqual(self.keys.lookup("b"), [["b"], ["history"]])

    def test_only_keeps_string_outputs_and_does_not_share_mutable_lists(self):
        data = [["reply", "second"], ["history", "other"]]
        self.store("valid", data=data)
        data[0].clear()
        self.keys.lookup("valid")[1].clear()
        self.assertEqual(self.keys.lookup("valid"), [["reply", "second"], ["history", "other"]])
        self.store("tensor", data=[["reply"], [object()]])
        self.assertIsNone(self.keys.lookup("tensor"))
        self.assertIsNotNone(self.keys.lookup("valid"))

    def test_memory_budget_and_repeated_replacement(self):
        self.keys = ChatCacheKeys(max_bytes=1024)
        for i in range(200):
            self.store(str(i))
        self.assertEqual(len(self.keys._latest), 1)
        self.assertEqual(list(self.keys._by_key), ["199"])
        large = self.store("large", data=[["reply"], ["x" * 1024]])
        self.assertIsNone(self.keys.lookup("large"))
        self.assertIsNone(self.keys.lookup("199"))
        self.assertEqual(self.prepare(True), large)
        self.assertFalse(self.keys._by_key)

    def test_scope_isolated(self):
        first = self.prepare(False)
        self.keys.completed(first, "1")
        for other in (self.prepare(True, client="b"), self.prepare(True, workflow="two"),
                      self.prepare(True, node_id="2")):
            self.assertNotEqual(next(iter(other.values()))["is_changed"], first["1"]["is_changed"])
        self.keys.completed(self.prepare(False, client="b"), "1")
        self.assertEqual(self.prepare(True), first)

    def test_linked_switch_and_other_node_types_are_unchanged(self):
        linked = self.prepare(["10", 0])
        self.assertNotIn("is_changed", linked["1"])
        self.assertEqual(linked["1"]["inputs"]["is_locked"], ["10", 0])
        other = {"class_type": "LLMMiniTranslation", "inputs": {"is_locked": False}}
        self.keys.prepare({"prompt": {"1": other}})
        self.assertNotIn("is_changed", other)
        self.assertFalse(other["inputs"]["is_locked"])


class LlamaCppChatThinkingTests(unittest.TestCase):
    def test_local_chat_uses_selected_main_and_vision_models(self):
        response = Mock(
            choices=[Mock(message=Mock(content="done", reasoning_content=""), finish_reason="stop")],
            usage=None,
        )
        openai_client = Mock()
        openai_client.chat.completions.create.return_value = response
        openai_module = types.ModuleType("openai")
        openai_module.OpenAI = Mock(return_value=openai_client)
        runtime = Mock()
        runtime.ensure_model_profile.return_value = "__llm_mini_runtime__selected"
        runtime.model_session.return_value = MagicMock()
        runtime.model_session.return_value.__enter__.return_value = (
            "http://127.0.0.1:1234/v1/",
            "token",
        )
        client = openai_compatible.ApiChatClient("llama_cpp", "main-model", "", "")

        with (
            patch.object(client, "_resolve_credentials", return_value=("", "", "", "llama_cpp")),
            patch.object(local_llama_cpp, "RUNTIME", runtime),
            patch.dict(sys.modules, {"openai": openai_module}),
        ):
            result = client.send(
                "describe",
                "system",
                0.7,
                256,
                image_url="data:image/png;base64,abc",
                local_vision_model="vision-model",
            )

        self.assertEqual(result[0], "done")
        runtime.ensure_model_profile.assert_called_once_with(
            "main-model", "vision-model", "", require_same_vision_folder=True,
        )
        request = openai_client.chat.completions.create.call_args.kwargs
        self.assertEqual(request["model"], "__llm_mini_runtime__selected")
        self.assertNotIn("lora", request["extra_body"])

    def test_chat_lora_strength_is_per_request_and_preserves_thinking_options(self):
        client = openai_compatible.ApiChatClient("llama_cpp", "main", "", "")
        runtime = MagicMock()
        runtime.model_session.return_value.__enter__.return_value = ("http://localhost/v1/", "test")
        sdk = MagicMock()
        create = sdk.OpenAI.return_value.chat.completions.create
        create.return_value = Mock(choices=[Mock(message=Mock(content="ok", reasoning_content=""), finish_reason="stop")], usage=None)
        with (
            patch.object(client, "_resolve_credentials", return_value=("", "", "", "llama_cpp")),
            patch.object(local_llama_cpp, "RUNTIME", runtime),
            patch.dict(sys.modules, {"openai": sdk}),
        ):
            for scale in (1.0, -0.5, 0):
                client.send("test", "", 0, 256, thinking_level="enabled", local_lora="repair.gguf", lora_scale=scale)
                runtime.ensure_model_profile.assert_called_with(
                    "main", "", "repair.gguf" if scale else "", require_same_vision_folder=True,
                )
                body = create.call_args.kwargs["extra_body"]
                self.assertTrue(body["chat_template_kwargs"]["enable_thinking"])
                self.assertEqual(body.get("lora"), [{"id": 0, "scale": scale}] if scale else None)
            for scale in (float("nan"), float("inf"), -11):
                with self.assertRaisesRegex(ValueError, "LoRA scale"):
                    client.send("test", "", 0, 256, local_lora="repair.gguf", lora_scale=scale)

    def test_local_chat_media_requires_explicit_vision_model(self):
        client = openai_compatible.ApiChatClient("llama_cpp", "main-model", "", "")
        with (
            patch.object(client, "_resolve_credentials", return_value=("", "", "", "llama_cpp")),
            self.assertRaisesRegex(RuntimeError, "vision model"),
        ):
            client.send(
                "describe",
                "system",
                0.7,
                256,
                image_url="data:image/png;base64,abc",
                local_vision_model="None",
            )

    def test_thinking_reserves_final_answer_and_honors_explicit_budget(self):
        apply = openai_compatible.apply_llama_cpp_thinking_level
        for level in ("enabled", "low", "medium", "high", "auto"):
            result = apply({"max_tokens": 128}, level)
            self.assertEqual(result["extra_body"]["reasoning_budget_tokens"], {"low": 32, "high": 96}.get(level, 64))
            self.assertNotIn("reasoning_effort", result)
            if level == "auto":
                self.assertNotIn("chat_template_kwargs", result["extra_body"])
        custom = {"max_tokens": 128, "extra_body": {"reasoning_budget_tokens": 31}}
        self.assertEqual(apply(custom, "enabled")["extra_body"]["reasoning_budget_tokens"], 31)
        self.assertNotIn("reasoning_budget_tokens", apply({"max_tokens": 128}, "disabled")["extra_body"])

    def test_truncated_reasoning_reports_generation_limit(self):
        with self.assertRaisesRegex(RuntimeError, "max_tokens=64") as raised:
            openai_compatible.validate_llama_cpp_final_text("", "secret", {"finish_reason": "length"}, 64)
        self.assertNotIn("secret", str(raised.exception))

    def test_enabled_thinking_explicitly_enables_llama_chat_template(self):
        result = openai_compatible.apply_llama_cpp_thinking_level(
            {"temperature": 0.7},
            "enabled",
        )
        self.assertTrue(result["extra_body"]["chat_template_kwargs"]["enable_thinking"])
        self.assertNotIn("reasoning_effort", result)

    def test_disabled_thinking_uses_llama_server_request_parameters(self):
        result = openai_compatible.apply_llama_cpp_thinking_level(
            {"temperature": 0.7, "extra_body": {"custom": True}},
            "disabled",
        )
        self.assertEqual(result["reasoning_effort"], "none")
        self.assertFalse(result["extra_body"]["chat_template_kwargs"]["enable_thinking"])
        self.assertTrue(result["extra_body"]["custom"])

    def test_auto_thinking_does_not_add_llama_server_parameters(self):
        original = {"temperature": 0.7}
        self.assertEqual(openai_compatible.apply_llama_cpp_thinking_level(original, "auto"), original)

    def test_reasoning_only_response_raises_without_exposing_reasoning(self):
        secret_reasoning = "private chain of thought"
        with self.assertRaises(RuntimeError) as raised:
            openai_compatible.validate_llama_cpp_final_text("", secret_reasoning)
        self.assertIn("reasoning but no final response", str(raised.exception))
        self.assertNotIn(secret_reasoning, str(raised.exception))


class QwenPePromptTests(unittest.TestCase):
    def test_builtin_personas_are_prompt_only_while_node_templates_stay_structured(self):
        persona_root = Path(__file__).resolve().parents[1] / "persona"
        personas = [
            persona_root / "Qwen Image 2.1 PE T2I.txt",
            persona_root / "Qwen Image 2.1 PE Edit.txt",
        ]
        for persona_path in personas:
            with self.subTest(persona=persona_path.name):
                persona = persona_path.read_text(encoding="utf-8")
                self.assertIn("Return only the rewritten", persona)
                self.assertNotIn('"wh_ratio"', persona)
                self.assertNotIn('"ratio_follow"', persona)
                self.assertNotIn('"rewritten_prompt"', persona)

        t2i_template = qwen_pe.load_system_prompt("t2i")
        edit_template = qwen_pe.load_system_prompt("edit")
        self.assertIn('"rewritten_prompt"', t2i_template)
        self.assertIn('"wh_ratio"', t2i_template)
        self.assertIn('"ratio_follow"', edit_template)

    def test_non_local_cache_lock_controls_execution_fingerprint(self):
        locked_first = qwen_pe_node.QwenImagePERewriteNode.fingerprint_inputs(
            provider="openai", is_locked=True
        )
        locked_second = qwen_pe_node.QwenImagePERewriteNode.fingerprint_inputs(
            provider="openai", is_locked=True
        )
        unlocked_first = qwen_pe_node.QwenImagePERewriteNode.fingerprint_inputs(
            provider="openai", is_locked=False
        )
        unlocked_second = qwen_pe_node.QwenImagePERewriteNode.fingerprint_inputs(
            provider="openai", is_locked=False
        )
        local_unlocked_first = qwen_pe_node.QwenImagePERewriteNode.fingerprint_inputs(
            provider="llama_cpp", is_locked=False
        )
        local_unlocked_second = qwen_pe_node.QwenImagePERewriteNode.fingerprint_inputs(
            provider="llama_cpp", is_locked=False
        )

        self.assertEqual(locked_first, locked_second)
        self.assertNotEqual(unlocked_first, unlocked_second)
        self.assertEqual(local_unlocked_first, local_unlocked_second)
        self.assertNotEqual(
            qwen_pe_node.QwenImagePERewriteNode.fingerprint_inputs(
                provider="llama_cpp", system_prompt_input="cinematic"
            ),
            qwen_pe_node.QwenImagePERewriteNode.fingerprint_inputs(
                provider="llama_cpp", system_prompt_input="documentary"
            ),
        )

    def test_qwen_pe_frontend_separates_local_seed_and_cloud_cache_controls(self):
        frontend = (
            Path(__file__).resolve().parents[1] / "web" / "js" / "modules" / "node_setup.js"
        ).read_text(encoding="utf-8")

        self.assertIn("setSeedControlsVisible(node, seedWidget, isLocal);", frontend)
        self.assertIn("linkedWidget.value = \"fixed\";", frontend)
        self.assertIn("setWidgetVisible(node, lockWidget, !isLocal);", frontend)

    def test_qwen_pe_additional_system_prompt_is_a_multiline_widget(self):
        node_source = (
            Path(__file__).resolve().parents[1] / "nodes" / "qwen_pe.py"
        ).read_text(encoding="utf-8")

        self.assertIn(
            'IO.String.Input("system_prompt_input", multiline=True, default="")',
            node_source,
        )
        self.assertNotIn(
            'IO.String.Input("system_prompt_input", optional=True, force_input=True)',
            node_source,
        )

    def test_dynamic_provider_model_id_is_not_rejected_by_static_combo(self):
        self.assertTrue(qwen_pe_node.QwenImagePERewriteNode.validate_inputs(
            provider="llama_cpp",
            model_name="Qwen3.8-27B-Uncensored-Q4_K_M",
        ))

    def test_official_prompts_and_runtime_rules_are_available(self):
        self.assertIn("# Image Prompt Rewriting Expert", qwen_pe.load_system_prompt("t2i"))
        self.assertIn("# Edit Prompt Enhancer", qwen_pe.load_system_prompt("edit"))
        system = qwen_pe.build_system_prompt("edit", 3, True)
        self.assertIn("fully transparent background", system)
        for index in range(1, 4):
            self.assertIn(f"<image{index}>", system)
        self.assertRegex(qwen_pe.prompt_fingerprint("reverse_t2i"), r"^[0-9a-f]{64}$")

    def test_output_language_overrides_descriptive_prose_only(self):
        chinese = qwen_pe.build_system_prompt("t2i", 0, False, "Chinese")
        english = qwen_pe.build_system_prompt("edit", 1, False, "English")

        self.assertIn("descriptive prose in `rewritten_prompt` in Chinese", chinese)
        self.assertNotIn("description is always in English", chinese)
        self.assertIn("Write all descriptive prose in English", english)
        self.assertNotIn("User instruction is in Chinese", english)
        self.assertIn("Language of the TEXT THAT WILL BE RENDERED", english)
        with self.assertRaisesRegex(ValueError, "Unsupported output language"):
            qwen_pe.build_system_prompt("t2i", 0, False, "Japanese")

    def test_missing_official_language_section_fails_loudly(self):
        with (
            patch.object(qwen_pe, "load_system_prompt", return_value="template changed"),
            self.assertRaisesRegex(RuntimeError, "language section was not found"),
        ):
            qwen_pe.build_system_prompt("t2i", 0, False, "Chinese")

    def test_t2i_json_is_split_and_ratio_follow_defaults_empty(self):
        raw = '```json\n{"rewritten_prompt":"A studio portrait.","wh_ratio":"2:3"}\n```'
        self.assertEqual(
            qwen_pe.parse_pe_response(raw, "t2i", 0),
            {
                "rewritten_prompt": "A studio portrait.",
                "wh_ratio": "2:3",
                "ratio_follow": "",
            },
        )

    def test_edit_json_requires_all_multi_image_references(self):
        valid = json.dumps({
            "rewritten_prompt": "Use <image1> as the canvas and transfer the subject from <image2>.",
            "wh_ratio": "",
            "ratio_follow": "<image1>",
        })
        self.assertEqual(qwen_pe.parse_pe_response(valid, "edit", 2)["ratio_follow"], "<image1>")
        missing = json.dumps({
            "rewritten_prompt": "Edit <image1> only.",
            "wh_ratio": "",
            "ratio_follow": "<image1>",
        })
        with self.assertRaisesRegex(ValueError, "Image references"):
            qwen_pe.parse_pe_response(missing, "edit", 2)

    def test_ratio_fields_are_mutually_exclusive(self):
        raw = json.dumps({
            "rewritten_prompt": "Edit the image.",
            "wh_ratio": "1:1",
            "ratio_follow": "<image1>",
        })
        with self.assertRaisesRegex(ValueError, "cannot both"):
            qwen_pe.parse_pe_response(raw, "edit", 1)

    def test_transparency_format_preserves_quoted_text(self):
        result = qwen_pe.format_transparent_prompt(
            'A product on a white background with the label "white background"'
        )
        self.assertIn("on a transparent background", result)
        self.assertIn('"white background"', result)
        self.assertTrue(result.startswith("This is an RGBA image with transparency."))
        self.assertTrue(result.endswith("The image has an alpha channel, and the background is transparent."))

    def test_length_finish_reports_both_generation_and_context_limits(self):
        response = Mock(
            choices=[Mock(finish_reason="length")],
            usage=Mock(prompt_tokens=12000, completion_tokens=24000),
        )
        with (
            patch.object(qwen_pe, "configured_context_size", return_value=49152),
            self.assertRaisesRegex(RuntimeError, "max_tokens=24000") as raised,
        ):
            qwen_pe.response_outputs(response, "edit", 1, False, "pe-edit", 24000)
        self.assertIn("prompt_tokens=12000", str(raised.exception))
        self.assertIn("completion_tokens=24000", str(raised.exception))
        self.assertIn("configured_context=49152", str(raised.exception))

    def test_reasoning_without_final_json_is_rejected(self):
        response = Mock(
            choices=[Mock(
                finish_reason="stop",
                message=Mock(content="", reasoning_content="hidden reasoning"),
            )],
            usage=None,
        )
        with self.assertRaisesRegex(RuntimeError, "reasoning but no final JSON"):
            qwen_pe.response_outputs(response, "t2i", 0, False, "pe-t2i", 24000)

    def test_provider_length_finish_reports_available_usage(self):
        metadata = {
            "finish_reason": "length",
            "usage": {"prompt_tokens": 120, "completion_tokens": 240},
        }
        with self.assertRaisesRegex(RuntimeError, "Increase max_tokens first") as raised:
            qwen_pe.provider_response_outputs("partial", "", metadata, "t2i", 0, False, 24000)
        self.assertIn("prompt_tokens=120", str(raised.exception))
        self.assertIn("completion_tokens=240", str(raised.exception))

    def test_reverse_t2i_builds_direct_image_conditioned_t2i_request(self):
        prompt = qwen_pe.build_reverse_t2i_prompt("keep the label")
        self.assertIn("keep the label", prompt)
        self.assertIn("standalone text-to-image prompt", prompt)
        system = qwen_pe.build_system_prompt(
            "t2i", 0, False, "English", reverse_t2i=True
        )
        self.assertIn("Image-conditioned reverse prompting task", system)
        self.assertIn("Input images are visual sources", system)
        self.assertNotIn("There are no input images", system)
        self.assertRegex(qwen_pe.prompt_fingerprint("reverse_t2i"), r"^[0-9a-f]{64}$")

    def test_additional_system_prompt_is_between_official_template_and_runtime_rules(self):
        system = qwen_pe.build_system_prompt(
            "t2i",
            0,
            True,
            "English",
            additional_system_prompt="Use restrained cinematic lighting.",
        )

        additional = system.index("Additional system instructions:")
        runtime_rule = system.index("Runtime image-reference rule:")
        transparency_rule = system.index("User-selected output mode:")
        precedence_rule = system.index("Mandatory runtime precedence:")
        self.assertGreater(additional, system.index("# Image Prompt Rewriting Expert"))
        self.assertIn("Use restrained cinematic lighting.", system)
        self.assertLess(additional, runtime_rule)
        self.assertLess(runtime_rule, transparency_rule)
        self.assertLess(transparency_rule, precedence_rule)
        self.assertTrue(system.endswith("code fence."))

    def test_local_reverse_t2i_uses_t2i_and_vision_in_one_call(self):
        final_response = Mock(
            choices=[Mock(
                finish_reason="stop",
                message=Mock(
                    content='{"rewritten_prompt":"A detailed red bottle.","wh_ratio":"2:3"}',
                    reasoning_content="",
                ),
            )],
            usage=None,
        )
        with (
            patch.object(qwen_pe_node, "resolve_provider", return_value={"default_models": []}),
            patch.object(
                qwen_pe_node,
                "_local_completion",
                return_value=final_response,
            ) as complete,
        ):
            result = qwen_pe_node.QwenImagePERewriteNode.execute(
                user_prompt="keep the label",
                task="reverse_t2i",
                provider="llama_cpp",
                model_name="",
                t2i_model="t2i.gguf",
                edit_model="edit.gguf",
                vision_model="vision.gguf",
                transparent_rgba=False,
                output_language="English",
                temperature=1.0,
                max_tokens=24000,
                is_locked=True,
                seed=42,
                thinking_level="auto",
                local_unload_policy="after_run",
                system_prompt_input="Use restrained cinematic lighting.",
                images=[object()],
            )
        self.assertEqual(result, ("A detailed red bottle.", "2:3", ""))
        complete.assert_called_once()
        self.assertEqual(complete.call_args.args[0], "t2i.gguf")
        self.assertEqual(complete.call_args.kwargs["vision_model"], "vision.gguf")
        self.assertTrue(complete.call_args.args[3])
        self.assertIn("Image-conditioned reverse prompting task", complete.call_args.args[1])
        self.assertIn("Use restrained cinematic lighting.", complete.call_args.args[1])
        self.assertLess(
            complete.call_args.args[1].index("Additional system instructions:"),
            complete.call_args.args[1].index("Runtime image-reference rule:"),
        )


if __name__ == "__main__":
    unittest.main()

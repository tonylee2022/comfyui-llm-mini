"""Exercise API Chat through an isolated ComfyUI queue with a counting chat client."""
import asyncio
import importlib.util
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch


class PromptText:
    RETURN_TYPES = ("STRING",)
    FUNCTION = "text"

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"message": ("STRING",)}}

    def text(self, message):
        return (message,)


class Capture:
    OUTPUT_NODE = True
    RETURN_TYPES = ()
    FUNCTION = "record"
    results = []

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"text": ("STRING",), "history": ("STRING",), "iteration": ("INT",)}}

    def record(self, text, history, iteration):
        self.results.append((text, history))
        return ()


async def probe(temp):
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root.parents[1]), str(root)]
    import folder_paths
    for name in ("user", "input", "output", "temp"):
        getattr(folder_paths, f"set_{name}_directory")(str(temp / name))
    import server
    import execution
    import nodes
    from app.assets.manager import default_asset_manager
    from aiohttp.test_utils import TestClient, TestServer

    host = server.PromptServer(asyncio.get_running_loop(), default_asset_manager())
    spec = importlib.util.spec_from_file_location("llm_cache_probe", root / "__init__.py")
    plugin = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = plugin
    spec.loader.exec_module(plugin)
    chat = sys.modules[spec.name + ".nodes.chat"]
    nodes.NODE_CLASS_MAPPINGS.update(plugin.NODE_CLASS_MAPPINGS)
    nodes.NODE_CLASS_MAPPINGS["ProbeCapture"] = Capture
    nodes.NODE_CLASS_MAPPINGS["ProbePromptText"] = PromptText
    host.add_routes()
    calls = []

    def reply(**kwargs):
        calls.append(kwargs["user_prompt"])
        return f"reply-{len(calls)}", f"history-{len(calls)}"

    with (
        patch.object(chat.ApiChatClient, "send", side_effect=reply),
        patch.object(chat, "chat_provider_names", return_value=["llama_cpp"]),
        patch.object(chat, "resolve_provider", return_value={"default_models": ["test"]}),
    ):
        async with TestClient(TestServer(host.app)) as client:
            for mode in (execution.CacheType.RAM_PRESSURE, execution.CacheType.CLASSIC, execution.CacheType.LRU):
                executor = execution.PromptExecutor(host, cache_type=mode,
                    cache_args={"ram": 0, "ram_inactive": 0, "lru": 32})
                calls.clear()
                Capture.results.clear()
                # Same node ID and prompt in separate workflows. Simulate ComfyUI
                # reclaiming its execution cache while the other workflow runs.
                steps = [
                    ("one", False, "A", 1), ("one", False, "A", 2), ("one", True, "A", 2),
                    ("two", True, "A", 3), ("one", True, "A", 2), ("two", True, "A", 3),
                    ("one", False, "A", 4), ("two", True, "A", 3), ("one", True, "A", 4),
                    ("one", True, "B", 5), ("one", True, "B", 5),
                    ("one", True, "A", 6), ("two", True, "A", 3), ("one", True, "A", 6),
                ]
                for i, (workflow, locked, text, expected) in enumerate(steps):
                    if i in {4, 5, 8, 12, 13}:
                        executor.reset()
                    inputs = {
                        "provider": "llama_cpp", "model_name": "test", "vision_model": "None",
                        "system_prompt": "", "user_prompt": ["3", 0], "temperature": 0.7, "max_tokens": 50,
                        "is_locked": locked, "local_unload_policy": "after_run",
                        "retain_images_in_history": False, "thinking_level": "auto", "stream": False,
                    }
                    graph = {
                        "1": {"class_type": "LLMMiniApiChat", "inputs": inputs},
                        "2": {"class_type": "ProbeCapture", "inputs": {
                            "text": ["1", 0], "history": ["1", 1], "iteration": i,
                        }},
                        "3": {"class_type": "ProbePromptText", "inputs": {"message": text}},
                    }
                    response = await client.post("/api/prompt", json={
                        "client_id": mode.name, "prompt": graph,
                        "extra_data": {"extra_pnginfo": {"workflow": {"id": workflow}}},
                    })
                    assert response.status == 200, await response.text()
                    item, index = host.prompt_queue.get(timeout=1)
                    run = await executor.execute_async(item[2], item[1], item[3], item[4])
                    host.prompt_queue.task_done(index, run.history_result, None)
                    assert run.success, run.status_messages
                    assert len(calls) == max(step[3] for step in steps[:i + 1]), (mode, i, calls)
                    assert Capture.results[i] == (f"reply-{expected}", f"history-{expected}")
                print(mode.name, "provider calls", len(calls), "outputs", [r[0] for r in Capture.results])


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(probe(Path(folder)))

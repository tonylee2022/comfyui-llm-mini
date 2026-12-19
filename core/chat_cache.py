"""One successful API Chat result per client, workflow and node."""
from __future__ import annotations

import hashlib
import json
import sys
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Lock
from uuid import uuid4


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _input_signature(graph, node_id):
    """Include upstream constants and connections, ignoring unrelated workflow edits."""
    pending = [node_id]
    sources = {}
    while pending:
        current = pending.pop()
        if current in sources:
            continue
        node = graph[current]
        inputs = node.get("inputs") or {}
        sources[current] = (node.get("class_type"), inputs)
        for value in inputs.values():
            if (isinstance(value, list) and len(value) == 2 and isinstance(value[0], str)
                    and isinstance(value[1], int) and value[0] in graph):
                pending.append(value[0])
    return _digest(sources)


@dataclass
class _Result:
    signature: str
    generation: str
    key: str | None
    outputs: tuple
    size: int


class ChatCacheKeys:
    def __init__(self, max_bytes=64 * 1024 * 1024):
        self._latest = OrderedDict()
        self._by_key = {}
        self._max_bytes = max_bytes
        self._size = 0
        self._lock = Lock()
        # ComfyUI copies the execution context into the cache provider's store task.
        self._pending = ContextVar("llm_mini_chat_result", default=None)
        self.provider_enabled = False

    def prepare(self, request):
        """Normalize only the execution prompt. The saved workflow keeps the switch value."""
        extra = request.get("extra_data") or {}
        workflow = (extra.get("extra_pnginfo") or {}).get("workflow") or {}
        workflow_id = (request.get("workflow_metadata") or {}).get("workflow_id") or workflow.get("id")
        client = request.get("client_id") or extra.get("client_id")
        graph = request.get("prompt") or {}
        switches = {}
        for node_id, node in graph.items():
            if not isinstance(node, dict) or node.get("class_type") != "LLMMiniApiChat":
                continue
            inputs = node.get("inputs") or {}
            locked = inputs.get("is_locked")
            if isinstance(locked, bool):
                switches[node_id] = locked
                inputs["is_locked"] = True

        for node_id, locked in switches.items():
            scope = _digest([client, workflow_id, node_id])
            signature = _input_signature(graph, node_id)
            with self._lock:
                last = self._latest.get(scope)
                if locked and last and last.signature == signature:
                    generation = last.generation
                    self._latest.move_to_end(scope)
                else:
                    # A fresh generation also prevents ComfyUI's own cache from
                    # reviving an old answer when the prompt changes A -> B -> A.
                    generation = uuid4().hex
            graph[node_id]["is_changed"] = ["llm-mini-chat", scope, signature, generation]
        return request

    def completed(self, prompt, node_id):
        self._pending.set(None)
        if not prompt:
            return
        key = prompt.get(str(node_id), {}).get("is_changed")
        if not (isinstance(key, list) and len(key) == 4 and key[0] == "llm-mini-chat"):
            return
        marker = (str(node_id), *key[1:])
        if self.provider_enabled:
            # Wait for all list elements to finish before replacing the previous result.
            self._pending.set(marker)
        else:
            self._store(*marker[1:], None, ())

    def store_outputs(self, node_id, key, outputs):
        marker = self._pending.get()
        if not marker or marker[0] != str(node_id):
            return
        if not isinstance(outputs, (list, tuple)) or len(outputs) != 2:
            return
        if not all(isinstance(group, (list, tuple)) and all(isinstance(s, str) for s in group)
                   for group in outputs):
            return
        self._store(*marker[1:], key, tuple(tuple(group) for group in outputs))

    def _discard(self, scope):
        old = self._latest.pop(scope, None)
        if old:
            self._size -= old.size
            if old.key is not None:
                self._by_key.pop(old.key, None)

    def _store(self, scope, signature, generation, key, outputs):
        metadata_size = sum(map(sys.getsizeof, (scope, signature, generation)))
        size = metadata_size + sys.getsizeof(key) + sys.getsizeof(outputs)
        size += sum(sys.getsizeof(group) + sum(map(sys.getsizeof, group)) for group in outputs)
        if size > self._max_bytes:
            # Even without a backup, locking should still hit ComfyUI's own cache.
            key, outputs, size = None, (), metadata_size
        with self._lock:
            self._discard(scope)
            if size > self._max_bytes:
                return
            while self._size + size > self._max_bytes:
                self._discard(next(iter(self._latest)))
            self._latest[scope] = _Result(signature, generation, key, outputs, size)
            if key is not None:
                self._by_key[key] = scope
            self._size += size

    def lookup(self, key):
        with self._lock:
            scope = self._by_key.get(key)
            if scope is None:
                return None
            self._latest.move_to_end(scope)
            return [list(group) for group in self._latest[scope].outputs]


CHAT_CACHE_KEYS = ChatCacheKeys()


def register_chat_results(app):
    from comfy_api.latest import Caching
    from comfy_execution.cache_provider import register_cache_provider, unregister_cache_provider

    class ChatProvider(Caching.CacheProvider):
        def should_cache(self, context, value=None):
            return context.class_type == "LLMMiniApiChat"

        async def on_store(self, context, value):
            CHAT_CACHE_KEYS.store_outputs(context.node_id, context.cache_key_hash, value.outputs)

        async def on_lookup(self, context):
            outputs = CHAT_CACHE_KEYS.lookup(context.cache_key_hash)
            return Caching.CacheValue(outputs=outputs) if outputs is not None else None

    provider = ChatProvider()

    async def cleanup(_app):
        unregister_cache_provider(provider)
        CHAT_CACHE_KEYS.provider_enabled = False

    app.on_cleanup.append(cleanup)
    register_cache_provider(provider)
    CHAT_CACHE_KEYS.provider_enabled = True

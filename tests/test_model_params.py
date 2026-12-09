"""gpt-5.5 rejects temperature; chat calls must pass reasoning_effort instead."""
import ast
import pathlib

import config

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _chain(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join(reversed(parts))


def _calls():
    for d in ("chat", "handlers", "integrations"):
        for path in (ROOT / d).rglob("*.py"):
            tree = ast.parse(path.read_text())
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for call in ast.walk(fn):
                    if isinstance(call, ast.Call) and _chain(call.func).endswith("completions.create"):
                        kws = {k.arg for k in call.keywords if k.arg}
                        if any(k.arg is None for k in call.keywords):
                            # **kwargs: gather keywords of dict(...) literals in the same function
                            for c in ast.walk(fn):
                                if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "dict":
                                    kws |= {k.arg for k in c.keywords if k.arg}
                        yield f"{path.name}:{call.lineno}", kws


def test_no_temperature_in_chat_calls():
    calls = list(_calls())
    assert len(calls) >= 7
    for where, kws in calls:
        assert not kws & {"temperature", "max_tokens"}, where
        assert "reasoning_effort" in kws, where


def test_models_are_gpt_5_5():
    assert config.MODEL_NAME == config.EXTRACTOR_MODEL == config.INTENT_MODEL == "gpt-5.5"
    assert config.TRANSCRIBE_MODEL == "gpt-4o-transcribe"

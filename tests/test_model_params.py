"""gpt-5.5 accepts temperature only alongside reasoning_effort="none"; every chat
call must pass reasoning_effort="none" (and never the legacy max_tokens)."""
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
                        kws = {k.arg: k.value for k in call.keywords if k.arg}
                        if any(k.arg is None for k in call.keywords):
                            # **kwargs: gather keywords of dict(...) literals in the same function
                            for c in ast.walk(fn):
                                if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "dict":
                                    kws |= {k.arg: k.value for k in c.keywords if k.arg}
                        yield f"{path.name}:{call.lineno}", kws


def test_chat_calls_pass_reasoning_effort_none():
    calls = list(_calls())
    assert len(calls) >= 7
    for where, kws in calls:
        assert "max_tokens" not in kws, where
        effort = kws.get("reasoning_effort")
        assert isinstance(effort, ast.Constant) and effort.value == "none", where


def test_models_are_gpt_5_5():
    assert config.MODEL_NAME == config.EXTRACTOR_MODEL == config.INTENT_MODEL == "gpt-5.5"
    assert config.TRANSCRIBE_MODEL == "gpt-4o-transcribe"

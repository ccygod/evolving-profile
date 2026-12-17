"""EP 7.0 M2 E8: failure-ledger classification and plan (pure, no database)."""

import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path


def _tool():
    path = Path(__file__).resolve().parent.parent / "tools" / "failure_ledger.py"
    spec = importlib.util.spec_from_file_location("failure_ledger_tool", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up while being created
    spec.loader.exec_module(module)
    return module


def test_classify_reads_the_head_not_the_traceback():
    t = _tool()
    assert t.classify("lease expired (claim fenced)") == "lease_expired"
    assert t.classify("OutputTooLongError: LLM output exceeded token limits (finish_reason=length)") == "too_long"
    assert t.classify("TimeoutError: Reflect operation timed out after 300 seconds.") == "timeout"
    assert t.classify("ReflectRetrievalUnavailableError: Retrieval unavailable\nTraceback ... timeout ... parse") == "retrieval"
    assert t.classify("SyntaxError: invalid syntax (x.py, line 1)") == "deploy_error"
    assert t.classify("AuthenticationError: 401 invalid api key") == "key_expired"
    assert t.classify("something new") == "other"


def test_plan_operation_actions():
    t = _tool()
    base = {"operation_id": "op1", "bank_id": "b", "operation_type": "refresh_mental_model", "mental_model_id": "mm", "created_at": datetime(2026, 12, 1, tzinfo=UTC)}
    assert t.plan_operation({**base, "error_message": "OutputTooLongError: x"}, newer_exists=True).action == "abandon"
    assert t.plan_operation({**base, "error_message": "OutputTooLongError: x"}, newer_exists=False).action == "retry_after_deploy"
    p = t.plan_operation({**base, "operation_type": "consolidation", "error_message": "lease expired"}, newer_exists=False)
    assert p.action == "retry_now" and p.target == "b"

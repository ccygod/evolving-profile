"""Host-adapter door to the single model-call entry in ``guidance/llm_budget_guard.py``.

Every model request made by host-adapter code goes through ``call_model`` (budget check, foreground
priority, backoff, usage log with caller). This file only makes the guidance directory importable
the same way the other host-adapter entry points do, then re-exports the entry.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_GUIDANCE = Path(os.environ.get("EVOLVING_PROFILE_GUIDANCE_SRC", str(Path(__file__).resolve().parents[2] / "guidance")))
if str(_GUIDANCE) not in sys.path:
    sys.path.insert(0, str(_GUIDANCE))

from llm_budget_guard import BACKGROUND, FOREGROUND, BudgetPaused, call_model, chat_completions_url  # noqa: E402,F401

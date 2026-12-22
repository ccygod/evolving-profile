"""ep-storage-candidates.py lists what could go and never deletes; models in use are never listed."""
import importlib.util
import os
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("ep_storage_candidates", Path(__file__).with_name("ep-storage-candidates.py"))
sc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sc)
NOW = 1_800_000_000.0


@pytest.fixture
def ep(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "EP", tmp_path)
    return tmp_path


def make(root, name, age):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x" * 10)
    os.utime(path, (NOW - age * sc.DAY,) * 2)
    return path


def listed(rule):
    return sorted(c["path"] for c in rule["candidates"])


def test_newest_copy_of_each_context_file_stays(ep):
    for name, age in (("a.json.bak-1", 40), ("a.json.bak-2", 20), ("a.json.bak-3", 10), ("b.sqlite.bak-1", 90), ("a.json", 90)):
        make(ep, f"context/{name}", age)
    assert listed(sc.context_copies(NOW)) == ["context/a.json.bak-1", "context/a.json.bak-2"]


def test_traces_need_age_and_no_reference(ep):
    root = "audit/recall-trace-archive"
    for sha, age in (("aa1", 40), ("aa2", 40), ("aa3", 5)):
        make(ep, f"{root}/objects/aa/{sha}.json.gz", age)
        make(ep, f"{root}/manifests/{sha}.gzip.json", age)
    rule = sc.recall_traces(NOW, lambda: {"aa2"})
    assert listed(rule) == [f"{root}/manifests/aa1.gzip.json", f"{root}/objects/aa/aa1.json.gz"]
    assert rule["kept"]["referenced"]["count"] == 2


def test_traces_are_not_listed_when_the_database_cannot_be_asked(ep):
    make(ep, "audit/recall-trace-archive/objects/aa/aa1.json", 400)

    def down():
        raise RuntimeError("down")

    rule = sc.recall_traces(NOW, down)
    assert rule["candidates"] == [] and "RuntimeError" in rule["error"]


def test_models_in_use_are_never_listed(ep):
    for name in (*sc.MODELS_IN_USE, "named-model", "open-model", "old-model", "new-model"):
        make(ep, f"models/{name}/weights.bin", 1 if name == "new-model" else 400)
    make(ep, "profiles/api.env", 1).write_text("X_MODEL_PATH=/m/named-model\n")
    rule = sc.unused_models(NOW, is_open=lambda p: p.name == "open-model")
    assert listed(rule) == ["models/old-model"]
    assert rule["kept"]["in_use_by_default"]["count"] == 3


def test_default_model_list_matches_the_engine():
    engine = Path(__file__).resolve().parents[1] / "api" / "evolving_profile_api" / "engine" / "search"
    source = (engine / "head_rerank.py").read_text() + (engine / "dense_v2.py").read_text()
    assert all(f"models/{name}\"" in source for name in sc.MODELS_IN_USE)


def test_registry_never_removes_models():
    assert all(e["action"] == "alert_only" for e in sc.REGISTRY_ENTRIES if e["path"].startswith("models"))

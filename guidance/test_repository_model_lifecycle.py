import sys
from pathlib import Path
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parent))

from repository import GuidanceRepository


def _published_model(model_id: str) -> dict:
    return {
        "id": model_id,
        "revision": "sha256:published",
        "model_kind": "atomic_cross_dimensional",
        "status": "active",
        "title": "Published model",
        "dimensions": ["reasoning", "delivery"],
    }


def _candidate_model(model_id: str) -> dict:
    return {
        "id": model_id,
        "revision": "sha256:candidate",
        "model_kind": "atomic_cross_dimensional_candidate",
        "status": "needs_review",
        "title": "Candidate revision",
        "dimensions": ["reasoning", "delivery"],
    }


class ModelLifecycleTests(unittest.TestCase):
    def repo(self) -> GuidanceRepository:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(root))
        return GuidanceRepository(root / "guidance.sqlite3", "bank-a")

    def test_candidate_revision_does_not_leave_superseded_published_model_selectable(self):
        repo = self.repo()
        repo.store_model(_published_model("model-a"))
        repo.store_candidate_model(_candidate_model("model-a"))

        self.assertEqual(repo.model_inventory()["counts"], {"active": 0, "candidates": 1, "archived_legacy": 0})
        self.assertEqual(repo.active_models(), [])

    def test_active_models_returns_only_the_latest_published_revision_per_model(self):
        repo = self.repo()
        repo.store_model(_published_model("model-a"))
        repo.store_model({**_published_model("model-b"), "revision": "sha256:published-b"})

        self.assertEqual([model["id"] for model in repo.active_models()], ["model-a", "model-b"])


class PublicationAuditTests(unittest.TestCase):
    REVIEW = {"support": "supported", "scope_ok": True, "source_role_ok": True, "hypothetical_only": False,
              "conflicts": [], "reviewer_model": "m"}

    def activate(self, review, **payload):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(root))
        repo = GuidanceRepository(root / "guidance.sqlite3", "bank-a")
        proposal = {"text": "回复用中文", "scope": {}, "evidence_refs": [], **payload}
        prepared = repo.prepare(proposal, review, "sha", "owner-a")
        repo.activate(prepared["publication_id"], None, prepared["source_tokens"], "owner-a")
        return repo.active_units()[0]["preference_audit"]

    def test_a_reviewed_publication_is_selectable_at_once(self):
        audit = self.activate(self.REVIEW)
        self.assertEqual((audit["state"], audit["scope_level"]), ("approved", "domain"))

    def test_concrete_file_or_missing_review_is_not_approved(self):
        self.assertEqual(self.activate(self.REVIEW, text="照 a/报告.docx 的版式排")["state"], "restricted")
        self.assertEqual(self.activate({})["state"], "needs_review")

    def test_task_local_unit_is_audited_as_task_scope(self):
        self.assertEqual(self.activate(self.REVIEW, nature="task_local")["scope_level"], "task")

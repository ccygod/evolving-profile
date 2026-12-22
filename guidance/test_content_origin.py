"""同一条消息出现在两个会话文件里只算一个来源；真的说了两遍仍算两个；没有指纹的旧记录照旧。"""
import json

from observation_publish import _independent_origin
from preference_review import content_origin, precheck


def _meta(line, path="a.jsonl"):
    return {"source_role": "user", "statement_kind": "request", "independent_user_evidence": True,
            "source_record": {"session_id": "s", "raw_line_sha256": line, "transcript_path": path}}


def test_copies_share_one_origin_and_real_repeats_do_not():
    assert content_origin(_meta("l1", "a.jsonl")) == content_origin(_meta("l1", "b.jsonl")) != content_origin(_meta("l2"))
    assert content_origin({"source_record": json.dumps({"raw_line_sha256": "l1"})}) == content_origin(_meta("l1"))
    assert content_origin({}) is None and content_origin({"source_record": "{"}) is None


def test_publication_counts_the_line_not_the_path():
    def origin(line, group):
        return _independent_origin({"memory_metadata": _meta(line)}, {"source_authority_verified": True, "verified_evidence_group_id": group})
    assert origin("l1", "by-path-a") == origin("l1", "by-path-b") != origin("l2", "by-path-a")


def test_precheck_counts_copies_once():
    rows = [{"locatable": True, "role": "user", "evidence_group_id": content_origin(_meta("l1", p))} for p in "ab"]
    assert precheck({"evidence_ids": ["1", "2"]}, rows)["independent_user_groups"] == 1

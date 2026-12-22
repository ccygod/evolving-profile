from evolving_profile_api.engine.source_search import literal_source_matches


def test_literal_source_search_matches_any_term_and_returns_stable_spans():
    text = "[role: user]\n请修好固定页脚。\n[user:end]\n\n[role: assistant]\n处理中。\n[assistant:end]"
    items = literal_source_matches(
        text,
        terms=["固定页脚", "不存在"],
        match="any",
        role="user",
        document_id="doc-1",
        chunk_id="chunk-1",
    )
    assert len(items) == 1
    assert items[0]["document_id"] == "doc-1"
    assert items[0]["format_role"] == "user"
    assert items[0]["span_start"] < items[0]["span_end"]
    assert "固定页脚" in items[0]["text"]


def test_literal_source_search_rejects_term_in_wrong_role():
    text = "[role: assistant]\n固定页脚已经处理。\n[assistant:end]"
    assert literal_source_matches(
        text,
        terms=["固定页脚"],
        match="all",
        role="user",
        document_id="doc-1",
        chunk_id="chunk-1",
    ) == []


def test_two_character_terms_use_the_pair_index_only_when_every_term_is_indexed():
    from evolving_profile_api.engine.source_search import source_predicate

    params = ["bank"]
    merged = source_predicate(["备份", "知识库"], "any", params, table="public.chunks", pair_fn="public.f")
    assert merged.count("SELECT chunk_id") == 2 and merged.count("public.f(") == 1
    assert params == ["bank", "%备份%", "%知识库%", "备份"]

    for needles, match, fn in ((["备份", "a"], "any", "public.f"), (["ab", "备份"], "any", "public.f"),
                               (["备份"], "any", None), (["备份", "知识库"], "all", "public.f")):
        params = ["bank"]
        sql = source_predicate(needles, match, params, table="t", pair_fn=fn)
        assert "to_tsvector" not in sql and len(params) == 1 + len(needles)

    both = source_predicate(["备份", "报价"], "all", ["bank"], table="t", pair_fn="public.f")
    assert both.count("to_tsvector") == 1 and both.count("LIKE") == 2

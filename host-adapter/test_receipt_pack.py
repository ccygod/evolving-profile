import json

from lib import receipt_pack as rp


def _event():
    check = {"admission": {"checks": ["x" * 90, "y" * 90], "reason": "z" * 80}}
    items = [{"id": f"m{i}", "text": f"memory {i} " * 12, **check} for i in range(4)]
    return {"query_id": "q1", "injected_ids": ["m0"], "injected_items": [items[0]], "candidate_items": items,
            "rejected_items": items[1:], "pipeline_stages": {"delivered": [items[0]], "rejected": items[1:]}}


def test_round_trip_is_exact_and_smaller():
    event = _event()
    packed = rp.pack(event)
    line = json.dumps(packed, ensure_ascii=False, sort_keys=True)
    assert len(line) < 0.6 * len(json.dumps(event, ensure_ascii=False))
    assert rp.unpack(json.loads(line)) == event


def test_what_raw_line_readers_use_is_kept_in_full():
    event = _event()
    packed = rp.pack(event)
    assert packed["injected_items"] == event["injected_items"]
    assert packed["injected_ids"] == ["m0"] and packed["query_id"] == "q1"


def test_lines_without_copies_and_old_lines_pass_unchanged():
    plain = {"query_id": "q", "injected_items": []}
    assert rp.pack(plain) is plain and rp.unpack(plain) is plain
    assert rp.unpack("text") == "text"


def test_an_event_that_already_carries_a_pointer_key_is_left_alone():
    event = {**_event(), "note": {rp.REF: ["a"]}}
    assert rp.pack(event) is event


def test_a_pointer_to_nothing_stays_visible():
    assert rp.unpack({rp.MARK: 1, "a": {rp.REF: ["gone"]}}) == {"a": {rp.REF: ["gone"]}}


def test_packing_twice_changes_nothing():
    packed = rp.pack(_event())
    assert rp.pack(packed) is packed

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'host-adapter'))


def test_budget_fields_are_exactly_what_the_host_receives():
    # 分页预算只按宿主收得到的字段计；若投影规则新增或删掉字段，这里提醒两边一起改。
    from recall_first import HOST_VISIBLE_FIELDS
    from lib.host_projection import _PREFERENCE_FIELDS
    assert set(HOST_VISIBLE_FIELDS) <= set(_PREFERENCE_FIELDS)
    for heavy in ('evidence_manifest', 'selection_reason', 'governance', 'source_locator', 'scope'):
        assert heavy not in HOST_VISIBLE_FIELDS
        assert heavy not in _PREFERENCE_FIELDS

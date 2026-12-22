import recall


def test_talking_about_the_work_is_not_a_memory_correction():
    for text in ("格式你再合适一下有没有不对的", "这些工具都更新到最新版了吗", "是不是点错了吧", "这里字打错了", "不是这个意思，把标题放左边"):
        assert not recall.explicit_correction(text), text


def test_memory_or_old_material_corrections_still_count():
    for text in ("你记错了，是周五", "以附件为准", "不要用前面的数", "旧版本作废，以新版本为准"):
        assert recall.explicit_correction(text), text

"""复审三级 4：发布代码的注释与文档字符串不写本机统计（库文件大小、记录条数、本机评测分数）。"""
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILES = sorted((HERE / "lib").glob("process_*.py")) + [HERE / "lib" / "inventory_reconcile.py"]
PATTERNS = [re.compile(r"\d+(\.\d+)?\s*MB\b"), re.compile(r"\d+(\.\d+)?\s*万条"), re.compile(r"\b\d{2,3}/\d{2,3}\b(?!\s*[)\]])")]


def test_no_local_statistics_in_comments():
    hits = []
    for path in FILES:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for pattern in PATTERNS:
                if pattern.search(line):
                    hits.append(f"{path.name}:{number}")
    assert hits == []

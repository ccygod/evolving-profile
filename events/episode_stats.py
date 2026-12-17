"""存量纪要只读统计：各层篇数、长度分布、旧格式能否无损映射到六栏。不写任何文件。
用法：python episode_stats.py [--root ~/.evolving-profile/summaries]
"""
import argparse
import collections
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import episode_schema as es  # noqa: E402


def collect(root):
    by, mapped = collections.defaultdict(list), collections.Counter()
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x != ".git"]
        for f in files:
            if not f.endswith(".md"):
                continue
            with open(os.path.join(d, f), encoding="utf-8") as fh:
                text = fh.read()
            level = os.path.relpath(d, root).split(os.sep)[0]
            by[level].append(len(text))
            if level == "session":
                doc = es.load_any(text)
                if doc.get("legacy"):
                    r = es.map_report(doc)
                    mapped["legacy"] += 1
                    mapped["lossless"] += int(r["lossless"])
                    mapped["with_project"] += int(bool(doc["project"]))
                    mapped["with_turns"] += int(r["turn_lines"] > 0)
                    mapped["classifiable_without_model"] += int(r["classified"])
                else:
                    mapped["six_column"] += 1
    return by, mapped


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=os.path.expanduser("~/.evolving-profile/summaries"))
    a = ap.parse_args(argv)
    by, mapped = collect(a.root)
    for lvl in ("session", "day", "week", "project"):
        v = sorted(by.get(lvl, []))
        if v:
            print("%s: %d 篇, 字符 min=%d p50=%d p90=%d max=%d" % (lvl, len(v), v[0], v[len(v) // 2], v[int(len(v) * .9)], v[-1]))
        else:
            print("%s: 0 篇" % lvl)
    print("session 映射:", dict(mapped))
    return 0


if __name__ == "__main__":
    sys.exit(main())

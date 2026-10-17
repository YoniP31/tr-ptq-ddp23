#!/usr/bin/env python3
"""Check the project documentation: relative links and #anchors resolve, and no emoji are used.

Usage: python3 tools/scripts/check_doc_links.py [extra_root ...]
Checks README.md, docs/, tools/README.md, fpga/**/*.md, src/ips/tr_ptq/README.md and src/ips/tr_ptq/docs/ of this repository
(plus any extra root given, e.g. a checkout of the synthesis branch). Third-party IP documentation is not checked.
Exit status is the number of problems found.
"""
import os
import re
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
EMOJI = re.compile("[\u2705\u2714\u2716\u274C\u274E\u2753-\u2757\u26A0\u26D4\u2B50\u2B55\u2B1B\u2B1C\U0001F000-\U0001FAFF]")
LINK = re.compile(r"(?<!\!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
FENCE = re.compile(r"^\s*```")


def md_files(extra):
    out = []
    singles = ["README.md", "tools/README.md", "src/ips/tr_ptq/README.md"]
    dirs = ["docs", "fpga", "src/ips/tr_ptq/docs"]
    for s in singles:
        p = os.path.join(ROOT, s)
        if os.path.exists(p):
            out.append(p)
    for d in dirs:
        for dp, dn, fn in os.walk(os.path.join(ROOT, d)):
            dn[:] = [x for x in dn if x not in ("output_files", "db", "incremental_db")]
            out += [os.path.join(dp, f) for f in fn if f.endswith(".md")]
    for e in extra:
        for dp, dn, fn in os.walk(e):
            dn[:] = [x for x in dn if x not in (".git", "tr-vpu_rtl", "export", "workspace")]
            out += [os.path.join(dp, f) for f in fn if f.endswith(".md")]
    return sorted(set(out))


def slug(h):
    h = re.sub(r"`", "", h.strip().lower())
    h = re.sub(r"[^\w\s-]", "", h, flags=re.UNICODE)
    return re.sub(r"\s", "-", h)


def headings(path):
    hs, fence = set(), False
    for line in open(path, encoding="utf-8", errors="replace"):
        if FENCE.match(line):
            fence = not fence
        m = None if fence else re.match(r"^#{1,6}\s+(.*)$", line)
        if m:
            hs.add(slug(m.group(1)))
    return hs


def check(path):
    problems, fence = [], False
    base = os.path.dirname(path)
    for n, line in enumerate(open(path, encoding="utf-8", errors="replace"), 1):
        if FENCE.match(line):
            fence = not fence
            continue
        if EMOJI.search(line):
            problems.append(f"{path}:{n}: emoji or pictograph")
        if fence:
            continue
        for tgt in LINK.findall(line):
            if re.match(r"^(https?:|mailto:)", tgt):
                continue
            file_part, _, anchor = tgt.partition("#")
            dest = path if not file_part else os.path.normpath(os.path.join(base, file_part))
            if not os.path.exists(dest):
                problems.append(f"{path}:{n}: broken link {tgt}")
            elif anchor and dest.endswith(".md") and slug(anchor) not in headings(dest):
                problems.append(f"{path}:{n}: missing anchor {tgt}")
    return problems


if __name__ == "__main__":
    allp = []
    files = md_files([os.path.abspath(e) for e in sys.argv[1:]])
    for f in files:
        allp += check(f)
    print("\n".join(allp) if allp else f"{len(files)} files checked, no problems")
    sys.exit(min(len(allp), 255))

#!/usr/bin/env python3
"""Run tests/test.sh faster: its blocks in parallel, or only some of them.

    tests/fast.py                 every block, 4 at a time
    tests/fast.py -k 'C15z1[01]'  the blocks whose header matches, plus the
                                  earlier blocks that make files they read
    tests/fast.py -l              list the blocks

test.sh stays the one definition of the suite. This script cuts it at its
"# ----" headers (at blank lines before the first header), and a block that
reads a file, variable or function made by an earlier block runs after that
block in the same shell. Unrelated chains run at the same time, each in its
own temporary directory. CINDERPLOT= selects the binary, as for test.sh.
"""
import argparse, os, re, shutil, subprocess, sys, tempfile, time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(HERE, "tests", "test.sh")

FILE = re.compile(r'\$\{?tmpdir\}?/([A-Za-z0-9_.-]*)(\$?)')
WRITE = re.compile(r'(?:>>?\s*|-o\s+)"?\$\{?tmpdir\}?/([A-Za-z0-9_.-]*)(\$?)')
SETVAR = re.compile(r'(?:^|[;{(]|\bdo|\bthen|&&)\s*([A-Za-z_]\w*)=', re.M)
FORVAR = re.compile(r'\bfor\s+([A-Za-z_]\w*)\s+in\b|\bread\s+(?:-r\s+)?([A-Za-z_]\w*)')
USEVAR = re.compile(r'(?<!\\)\$\{?([A-Za-z_]\w*)')
FUNC = re.compile(r'^([A-Za-z_]\w*)\(\)\s*\{', re.M)
SCRATCH = {"out", "err"}


def valid(text):
    return subprocess.run(["sh", "-n"], input=text, text=True,
                          capture_output=True).returncode == 0


def blocks():
    lines = open(SRC).read().splitlines(keepends=True)
    start = next(i for i, l in enumerate(lines) if l.startswith('data="$here')) + 1
    first = next(i for i, l in enumerate(lines) if l.startswith("# ----"))
    pre, out, cur = "".join(lines[:start]), [], []
    for i in range(start, len(lines)):
        cut = lines[i].startswith("# ----") or (i < first and not lines[i].strip())
        if cut and "".join(cur).strip() and valid("".join(cur)):
            out.append((i - len(cur) + 1, "".join(cur)))
            cur = []
        cur.append(lines[i])
    out.append((len(lines) - len(cur) + 1, "".join(cur)))
    assert pre + "".join(t for _, t in out) == "".join(lines)
    return pre, out


def title(line, text):
    for l in text.splitlines():
        if l.strip():
            return "%d: %s" % (line, l.strip("# -")[:90])


def links(pre, bl):
    """For each block, the earlier blocks it must follow."""
    known = set(SETVAR.findall(pre)) | set(FUNC.findall(pre))
    made, deps = {}, []
    for n, (_, text) in enumerate(bl):
        need = set()
        wrote = {}
        for m in WRITE.finditer(text):
            wrote.setdefault(m.group(1) + ("*" if m.group(2) else ""), m.start())
        for m in FILE.finditer(text):
            name = m.group(1) + ("*" if m.group(2) else "")
            if name in SCRATCH or not name:
                continue
            if name in wrote and m.start() <= wrote[name] + len(m.group(0)) + 8:
                continue
            if name in wrote and wrote[name] < m.start():
                continue
            for k, who in made.items():
                if k[0] == "f" and (k[1] == name
                        or (k[1].endswith("*") and name.startswith(k[1][:-1]))
                        or (name.endswith("*") and k[1].startswith(name[:-1]))):
                    need.add(who)
        sets = {}
        for m in SETVAR.finditer(text):
            sets.setdefault(m.group(1), m.start())
        for m in FORVAR.finditer(text):
            sets.setdefault(m.group(1) or m.group(2), m.start())
        funcs = set(FUNC.findall(text))
        for m in USEVAR.finditer(text):
            v = m.group(1)
            if v not in known and sets.get(v, 1 << 60) > m.start() and ("v", v) in made:
                need.add(made["v", v])
        for k, who in made.items():
            if k[0] == "c" and k[1] not in funcs and \
                    re.search(r'(?<![\w$"/.-])%s(?=\s)' % re.escape(k[1]), text):
                need.add(who)
        deps.append(need)
        for w in wrote:
            made["f", w] = n
        for v in sets:
            made["v", v] = n
        for f in funcs - known:
            made["c", f] = n
    return deps


def closure(seed, deps):
    todo, seen = list(seed), set()
    while todo:
        n = todo.pop()
        if n not in seen:
            seen.add(n)
            todo += deps[n]
    return seen


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-k", metavar="REGEX", help="only blocks whose header matches")
    ap.add_argument("-j", type=int, default=4, help="chains at a time (default 4)")
    ap.add_argument("-l", action="store_true", help="list the blocks")
    a = ap.parse_args()
    pre, bl = blocks()
    names = [title(*b) for b in bl]
    if a.l:
        print("\n".join(names))
        return 0
    deps = links(pre, bl)
    pick = range(len(bl))
    if a.k:
        pick = [n for n in pick if re.search(a.k, names[n])]
        if not pick:
            sys.exit("fast.py: no block matches %r (see -l)" % a.k)
    run = sorted(closure(pick, deps))

    root = {n: n for n in run}
    def find(n):
        while root[n] != n:
            n = root[n]
        return n
    for n in run:
        for d in deps[n]:
            root[find(n)] = find(d)
    chains = {}
    for n in run:
        chains.setdefault(find(n), []).append(n)
    chains = sorted(chains.values(), key=lambda c: -sum(
        bl[n][1].count("$CINDERPLOT") for n in c))

    pre = re.sub(r'(?m)^here=.*$', lambda _: "here='%s'" % HERE, pre)
    top = tempfile.mkdtemp(prefix="cinderplot-fast.")
    env = dict(os.environ, TMPDIR=top)
    cache = os.path.join(env.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")), "fontconfig")
    if os.path.isdir(cache):      # a home on a network disk makes every start slow
        shutil.copytree(cache, os.path.join(top, "cache", "fontconfig"))
        env["XDG_CACHE_HOME"] = os.path.join(top, "cache")

    def go(i):
        path = os.path.join(top, "chain%d.sh" % i)
        with open(path, "w") as f:
            f.write(pre)
            for n in chains[i]:
                f.write("\necho '@@%d'\n%s" % (n, bl[n][1]))
            f.write("\necho '@@end'\n")
        t = time.time()
        p = subprocess.run(["sh", path], env=env, cwd=HERE, text=True, errors="replace",
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return i, p.returncode, p.stdout, time.time() - t

    t0, bad, done, slow = time.time(), 0, 0, (0, 0)
    try:
        with ThreadPoolExecutor(a.j) as ex:
            for i, code, log, dt in ex.map(go, range(len(chains))):
                seen = re.findall(r'(?m)^@@(\d+)$', log)
                slow = max(slow, (dt, len(chains[i])))
                if code == 0 and log.rstrip().endswith("@@end") and len(seen) == len(chains[i]):
                    done += len(seen)
                    continue
                bad += 1
                done += max(len(seen) - 1, 0)
                at = names[int(seen[-1])] if seen else "(setup)"
                print("FAILED at test.sh:%s (exit %d)" % (at, code))
                print("".join("    %s\n" % l for l in log.splitlines()[-6:]))
    finally:
        shutil.rmtree(top, ignore_errors=True)
    print("%d of %d blocks passed in %.0f s (%d chains, longest %.0f s with %d blocks)"
          % (done, len(run), time.time() - t0, len(chains), slow[0], slow[1]))
    if not bad:
        print("all tests passed" if not a.k else "selected tests passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

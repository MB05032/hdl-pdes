"""Compile hooked copies of a gated partition's sources: hookmodel.py OBJ_DIR OUT_DIR
 - *__nbagate.cpp: ng_diff also marks the changed blocks (tw_chg)
 - files with marked memory writes: each logs the old element first (tw_mem)
Prints the object files, to be linked before the archive."""
import sys, os, re, glob, subprocess, concurrent.futures as cf
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(os.path.dirname(os.path.dirname(HERE)), "tools")]
import memw  # noqa: E402
from gsplit import VINC as INC  # noqa: E402

def hook(d, o):
    os.makedirs(o, exist_ok=True)
    out = []
    for f in sorted(glob.glob(d + "/V*.cpp")):
        t = open(f).read(); b = os.path.basename(f)
        if b.endswith("__ALL.cpp"):
            continue
        n = 0
        if b.endswith("__nbagate.cpp"):
            pat = "      ch = true;\n      const uint32_t w = off / 8 + 4 * i;\n"
            assert t.count(pat) == 1, "ng_diff not recognised"
            t = t.replace(pat, pat + "      tw_chg(w / 4); tw_chg((w + 3) / 4);\n"); n = 1
        else:
            r, last = [], 0
            for m in memw.mark.finditer(t):
                i = m.end(); j = memw.lvalue(t, i)
                assert j and re.match(r"\s*=[^=]", t[j:j + 60]), "memory write not recognised"
                lv = t[i:j]
                r += [t[last:i], f"tw_mem(&({lv}), sizeof({lv})); "]; last = i; n += 1
            t = "".join(r) + t[last:]
        if n:
            g = os.path.join(o, b)
            t = '#include "tw_hooks.h"\n' + t
            if not os.path.exists(g) or open(g).read() != t or not os.path.exists(g[:-4] + ".o"):
                open(g, "w").write(t); out.append((g, True))
            else:
                out.append((g, False))
    al = glob.glob(d + "/V*__ALL.cpp")
    if al and not glob.glob(d + "/V*nbagate.o"):         # a small model compiled as one file that includes the others
        g = os.path.join(o, os.path.basename(al[0])); src = '#include "tw_hooks.h"\n' + open(al[0]).read()
        dirty = any(x for _, x in out) or not os.path.exists(g[:-4] + ".o") or not os.path.exists(g) or open(g).read() != src
        open(g, "w").write(src); out = [(g, dirty)]
    def cc(x):
        g, dirty = x
        if dirty:
            subprocess.run(["g++", "-std=c++20", "-O2", "-march=native", "-w", "-I", HERE, "-I", d, "-I", INC, "-I", INC + "/vltstd",
                            "-DVM_COVERAGE=0", "-DVM_SC=0", "-DVM_TRACE=0", "-DVM_TIMING=0", "-c", g, "-o", g[:-4] + ".o"], check=True)
        return g[:-4] + ".o"
    with cf.ThreadPoolExecutor(int(os.environ.get("COMPUTEQ_NCPUS", "1"))) as ex:
        return list(ex.map(cc, out))
if __name__ == "__main__":
    print("\n".join(hook(sys.argv[1], sys.argv[2])))

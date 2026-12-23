"""List the forms of the marked memory-write statements of gated partitions."""
import re, glob, sys, collections
mark = re.compile(r"\{ ((?:vlSelfRef\.__VgMem\[\d+\] \|= 0x[0-9a-f]+ULL; ?)+)")
def bal(t, i, o, c):
    d = 0
    while True:
        if t[i] == o: d += 1
        elif t[i] == c:
            d -= 1
            if d == 0: return i + 1
        i += 1
def lvalue(t, i):
    """end of the lvalue vlSelfRef.X[..][..] starting at i"""
    m = re.compile(r"vlSelfRef\.\w+").match(t, i)
    if not m: return None
    j = m.end()
    while True:
        k = j
        while t[k] in " \n\t": k += 1
        if t[k] == "[": j = bal(t, k, "[", "]")
        else: return j
if __name__ == "__main__":
    for b in sys.argv[1:]:
        for d in sorted(glob.glob(b + "/obj_*")):
            forms = collections.Counter(); ex = {}
            for f in glob.glob(d + "/V*.cpp"):
                t = open(f).read()
                for m in mark.finditer(t):
                    i = m.end(); e = bal(t, m.start(), "{", "}")
                    s = t[i:e - 1].strip(); j = lvalue(t, i)
                    if j and re.match(r"\s*=[^=]", t[j:j + 40]):
                        idx = t[i:j].count("["); k = "assign[%d]" % idx + (" multi" if s.count(";") > 1 else "")
                    else: k = "other"
                    forms[k] += 1; ex.setdefault(k, re.sub(r"\s+", " ", re.sub(r"ot_eg_p\d__DOT__\w+", "X", s))[:260])
            print(d.split("/")[-1], dict(forms))
            for k, v in ex.items(): print("   ", k, ":", v)

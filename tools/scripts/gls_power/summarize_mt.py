import re,os
H=os.path.dirname(os.path.abspath(__file__))
def total(tag):
    t=open(f"{H}/reports/{tag}_total.rpt").read()
    rows={m[0]:float(m[4])*1e6 for m in re.findall(r"^\s*(register|logic|clock|Subtotal)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)",t,re.M) for m in [m]}
    return rows
def window(tag):
    m=re.findall(r"Simulation start = (\d+) ps, end = (\d+) ps",open(f"{H}/workspace/{tag}.stdout").read())[-1]
    return (int(m[1])-int(m[0]))/1000
res={}
print("%-12s %-5s %7s %7s %7s %7s %9s %8s"%("pilot","act","P uW","reg","logic","clock","cyc/tile","pJ/tile"))
for op in ["rmsnorm","swiglu","softmax"]:
    for d in ["ibert","tr","vpu"]:
        for k in ["rtl","gate"]:
            tag=f"mt_{d}_{op}_{k}"; r=total(tag); W=window(tag); E=r["Subtotal"]*W/16/1000; res[(d,op,k)]=(r["Subtotal"],E)
            print("%-12s %-5s %7.0f %7.0f %7.0f %7.0f %9.1f %8.1f"%(d+"_"+op,k,r["Subtotal"],r["register"],r["logic"],r["clock"],W/3.3/16,E))
for op in ["rmsnorm","swiglu","softmax"]:
    for k in ["rtl","gate"]:
        a,b=res[("tr",op,k)],res[("vpu",op,k)]
        print("%-8s %-5s VPU/tr power %.2fx energy %.2fx"%(op,k,b[0]/a[0],b[1]/a[1]))
for op in ["rmsnorm","swiglu","softmax"]:
    L=open(f"{H}/reports/mt_vpu_{op}_gate_hier2.rpt").read().splitlines(); kids={}; top=0
    for l in L:
        p=l.split()
        if len(p)==8 and p[7].startswith("/"):
            if p[6]=="0": top=float(p[5])*1e6
            elif p[6]=="1": kids[p[7].split("/")[-1]]=float(p[5])*1e6
    print(op,"VPU gate-level blocks (uW):",{k:round(v) for k,v in sorted(kids.items(),key=lambda x:-x[1])},"glue",round(top-sum(kids.values())),"total",round(top))

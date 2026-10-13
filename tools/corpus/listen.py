"""Build a listening page that compares systems on the same lines.

    python -m tools.corpus.listen corpus/baseline_zeroshot --text corpus/holdout.tsv

Every subfolder of the given folder is one system (e.g. real/, current/, styletts2/),
holding <id>.wav for the same ids. Writes index.html into that folder; open it
in a browser. In blind mode the clips of each line are shuffled and unlabeled,
and 1-5 ratings can be downloaded as a TSV (system names are kept in the file).
"""
import argparse
import csv
import html
import json
import os
import random


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('folder')
    ap.add_argument('--text', help='tsv with id and text columns (shown above each line)')
    ap.add_argument('--seed', type=int, default=0, help='shuffle order for blind mode')
    args = ap.parse_args()

    systems = sorted(d for d in os.listdir(args.folder) if os.path.isdir(os.path.join(args.folder, d)))
    ids = sorted(set.intersection(*[{f[:-4] for f in os.listdir(os.path.join(args.folder, s)) if f.endswith('.wav')}
                                    for s in systems]))
    texts = {}
    if args.text:
        texts = {r['id']: r['text'] for r in csv.DictReader(open(args.text, encoding='utf-8'), delimiter='\t',
                                                             quoting=csv.QUOTE_NONE)}
    rng = random.Random(args.seed)
    lines = [{'id': i, 'text': texts.get(i, ''), 'order': rng.sample(systems, len(systems))} for i in ids]
    page = PAGE.replace('__TITLE__', html.escape(os.path.basename(os.path.abspath(args.folder)))) \
               .replace('__DATA__', json.dumps({'systems': systems, 'lines': lines}).replace('</', '<\\/'))
    out = os.path.join(args.folder, 'index.html')
    open(out, 'w', encoding='utf-8').write(page)
    print(f'wrote {out}: {len(ids)} lines x {len(systems)} systems ({", ".join(systems)})')


PAGE = r'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Listening test</title><style>
:root{--bg:#fafafa;--fg:#1a1a1a;--card:#fff;--mut:#666;--line:#ddd;--acc:#2a62c9}
@media (prefers-color-scheme:dark){:root{--bg:#161616;--fg:#e8e8e8;--card:#202020;--mut:#999;--line:#333;--acc:#7aa7ff}}
body{background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif;max-width:1000px;margin:0 auto;padding:16px}
#bar{position:sticky;top:0;z-index:1;background:var(--bg);padding:8px 0;border-bottom:1px solid var(--line);display:flex;gap:12px;align-items:center;flex-wrap:wrap}
section{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 14px;margin:12px 0}
h2{font-size:14px;margin:0 0 6px;font-weight:500}h2 small{color:var(--mut);font-weight:400}
.clip{display:grid;grid-template-columns:150px 1fr auto;gap:10px;align-items:center;margin:4px 0}
.clip span{color:var(--mut);font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
audio{width:100%;height:32px}.r button{font:inherit;width:28px;padding:2px 0;border:1px solid var(--line);background:var(--bg);color:var(--fg);border-radius:4px;cursor:pointer}
.r button.on{background:var(--acc);color:#fff;border-color:var(--acc)}button.big{font:inherit;padding:6px 12px}
@media (max-width:600px){.clip{grid-template-columns:1fr}}
</style></head><body>
<div id="bar"><b>__TITLE__</b><label><input type="checkbox" id="blind"> blind</label><span id="count"></span>
<button class="big" id="save">Download ratings.tsv</button><span id="means" style="color:var(--mut);font-size:13px"></span></div>
<div id="list"></div>
<script>
const D=__DATA__, K='listen-'+document.title+'-'+location.pathname;
let st={r:{},blind:false};try{st=Object.assign(st,JSON.parse(localStorage.getItem(K)||'{}'))}catch(e){}
const save=()=>{try{localStorage.setItem(K,JSON.stringify(st))}catch(e){}};
function render(){
  const L=document.getElementById('list');L.innerHTML='';
  D.lines.forEach((ln,li)=>{
    const s=document.createElement('section');
    s.innerHTML=`<h2>${li+1}. ${ln.text?ln.text.replace(/</g,'&lt;'):''} <small>${ln.id}</small></h2>`;
    (st.blind?ln.order:D.systems).forEach((sys,k)=>{
      const key=ln.id+'|'+sys,row=document.createElement('div');row.className='clip';
      row.innerHTML=`<span>${st.blind?String.fromCharCode(65+k):sys}</span><audio controls preload="none" src="${encodeURIComponent(sys)}/${encodeURIComponent(ln.id)}.wav"></audio><div class="r"></div>`;
      const r=row.querySelector('.r');
      for(let v=1;v<=5;v++){const b=document.createElement('button');b.textContent=v;if(st.r[key]===v)b.className='on';
        b.onclick=()=>{st.r[key]=st.r[key]===v?undefined:v;if(st.r[key]===undefined)delete st.r[key];save();render()};r.appendChild(b)}
      s.appendChild(row)});
    L.appendChild(s)});
  const n=Object.keys(st.r).length;document.getElementById('count').textContent=n+' / '+D.lines.length*D.systems.length+' rated';
  document.getElementById('means').textContent=st.blind?'':D.systems.map(sys=>{const v=Object.entries(st.r).filter(([k])=>k.endsWith('|'+sys)).map(([,x])=>x);
    return v.length?sys+' '+(v.reduce((a,b)=>a+b,0)/v.length).toFixed(2):null}).filter(Boolean).join(' · ');
}
document.getElementById('blind').checked=st.blind;
document.getElementById('blind').onchange=e=>{st.blind=e.target.checked;save();render()};
document.getElementById('save').onclick=()=>{let o='id\tsystem\trating\n';for(const[k,v]of Object.entries(st.r)){const[i,s]=k.split('|');o+=i+'\t'+s+'\t'+v+'\n'}
  const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([o],{type:'text/tab-separated-values'}));a.download='ratings.tsv';a.click()};
render();
</script></body></html>'''


if __name__ == '__main__':
    main()

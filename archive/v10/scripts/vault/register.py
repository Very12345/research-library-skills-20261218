"""Resolve explicit version-register rows without equating a version with a date."""
import csv, json, io
from collections import defaultdict
from pathlib import Path
def infer(result,out):
    refs=defaultdict(set)
    for row in result['entries']:
        if row.get('doc_id'):
            key=row['source_relpath'].replace(chr(92),'/').removeprefix('./')
            for k in (key,Path(key).name,row['doc_id']):refs[k].add(row['doc_id'])
    def get(row,*keys):
        for key in keys:
            if row.get(key) is not None and str(row[key]).strip():return str(row[key]).strip()
        return ''
    rows=[]
    issues=[]
    for doc in result['documents']:
        if not doc.get('library_relpath'):continue
        path=(out/doc['library_relpath']).resolve()
        if not path.is_relative_to((out/'library').resolve()) or path.suffix.lower() not in ('.csv','.tsv','.json'):continue
        if not path.is_file() or path.stat().st_size>4194304:continue
        try:
            text=path.read_text('utf-8-sig')
            if path.suffix.lower()=='.json':
                data=json.loads(text)
                if isinstance(data,dict):data=next((data[k] for k in ('versions','records','items','documents') if isinstance(data.get(k),list)),[])
                if not isinstance(data,list):continue
                items=[('item:'+str(i),r) for i,r in enumerate(data)]
            else:
                reader=csv.DictReader(io.StringIO(text),delimiter=',' if path.suffix.lower()=='.csv' else '\t')
                items=[('line:'+str(reader.line_num),r) for r in reader]
        except (ValueError,OSError,csv.Error,RecursionError) as exc:
            issues.append({'source':doc['canonical_source'],'reason':type(exc).__name__})
            continue
        lines=text.splitlines()
        for loc,raw in items:
            if not isinstance(raw,dict):continue
            row={str(k).strip().lower():v for k,v in raw.items()}
            target=get(row,'path','target','file','source_path','filename','文件路径','文件','路径').replace(chr(92),'/').removeprefix('./')
            family=get(row,'work_id','series_id','record_id','document_id','family_id','成果编号','文献编号','记录号')
            ver=get(row,'version','revision','版本','版本号')
            prior=get(row,'supersedes','replaces','previous_version','替代','上一版','前版')
            if not target or not (ver or prior):continue
            if loc.startswith('line:'):
                line_no=int(loc.split(':')[1])
                excerpt=lines[line_no-1] if 0 < line_no <= len(lines) else ''
                # extraction.jsonl 对 CSV/TSV 的段落定位是 row:N（N 与原文行号一致含表头）。
                locator=f"row:{line_no}"
            else:
                target_hit=None
                for n,line in enumerate(lines,1):
                    if (target and target in line) or (ver and str(ver) in line):
                        target_hit=(n,line.strip());break
                if target_hit:
                    locator=f"L{target_hit[0]}"; excerpt=target_hit[1]
                else:
                    locator='L1'; excerpt=(lines[0].strip() if lines else (prior or ver))
            ev={'source':doc['canonical_source'],'source_doc':doc.get('doc_id'),'locator':locator,'quote':excerpt,'method':'register-row','fields':row,'source_sha256':doc['sha256']}
            if len(refs[target])!=1:
                issues.append({'reason':'missing_or_ambiguous_target','evidence':ev});continue
            rows.append((family,ver,next(iter(refs[target])),prior,ev))
    series=defaultdict(set)
    proof=defaultdict(list)
    for family,ver,did,prior,ev in rows:
        if family and ver:
            series[family,ver].add(did)
            proof[family,ver].append(ev)
    edges=[]
    for key,ids in series.items():
        if len(ids)>1:issues.append({'reason':'duplicate_family_version','key':key,'ids':sorted(ids),'evidence':proof[key]})
    for family,ver,did,prior,ev in rows:
        if not prior:continue
        targets=series[family,prior].copy()
        if (not targets and ('/' in prior or '.' in prior or prior.startswith('D-'))):targets.update(refs[prior])
        if len(targets)!=1 or did in targets or len(series[family,ver])>1:
            issues.append({'reason':'ambiguous_or_self_reference','evidence':ev});continue
        edges.append({'from':next(iter(targets)),'to':did,'kind':'supersedes','confidence':'explicit','evidence':[ev]+proof[family,prior]})
    return edges,issues

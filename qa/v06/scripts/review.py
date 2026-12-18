"""Offline final handoff check. Read only derived artifacts and the work order."""
from pathlib import Path
import json,sys,hashlib,re
def read(p):
    return json.loads(p.read_text(encoding='utf-8-sig'))
def fields(contract):
    if isinstance(contract,list):
        for item in contract:
            if isinstance(item,str): yield item,None
            elif isinstance(item,dict):
                yield item.get('field') or item.get('name') or item.get('key'),item.get('type')
    elif isinstance(contract,dict):
        if isinstance(contract.get('required'),list):
            yield from fields(contract['required'])
        if isinstance(contract.get('properties'),dict): contract=contract['properties']
        for key,val in contract.items():
            if key not in ('$schema','required','title','description','type','additionalProperties'):
                yield key,val.get('type') if isinstance(val,dict) else val
def inspect(case,work,out):
    r=read(out/'result.json')
    issues=[]
    if not r.get('case_id') or r['case_id']!=case.get('case_id',r['case_id']):issues.append('case_id')
    if not r.get('status'):issues.append('status')
    types={'array':list,'object':dict,'string':str,'integer':int,'boolean':bool,'number':(int,float)}
    for key,typ in fields(case.get('output_contract')):
        if key and (key not in r or r[key] is None):issues.append('missing '+key)
        elif key and isinstance(typ,str) and typ in types and not isinstance(r[key],types[typ]):issues.append('type '+key)
    index=work/'index/index.json'
    entries=out/'manifests/entries.jsonl'
    if entries.is_file():
        verified=set()
        for line in entries.read_text(encoding='utf8').splitlines():
            e=json.loads(line)
            path=e.get('library_relpath')
            if not path:continue
            f=((out if Path(path).parts[0]=='library' else out/'library')/path).resolve()
            if not f.is_relative_to((out/'library').resolve()) or not f.is_file():
                issues.append('missing copy '+path);continue
            if (f,e['source_sha256']) in verified: continue
            h=hashlib.sha256()
            with f.open('rb') as src:
                for chunk in iter(lambda:src.read(1048576),b''):h.update(chunk)
            if h.hexdigest()!=e['source_sha256']:issues.append('hash '+path)
            else:verified.add((f,e['source_sha256']))
        print('verified copies',len(verified))
    elif index.is_file():
        idx=read(index)
        docs={d['doc_id']:d for d in r['documents'] if d.get('access')=='allowed'}
        lines={}
        for unit in idx['records']:
            doc=docs.get(unit['doc_id'])
            if not doc:continue
            lines.setdefault((unit['doc_id'],unit['locator']),[]).append(unit['text'])
            if '--context' in sys.argv:
                print(json.dumps([doc.get('relative_path'),doc.get('version'),unit['locator'],unit['text']],ensure_ascii=False))
        for a in r.get('answers',[]):
            if a.get('status')=='answered' and not a.get('citations'):issues.append('uncited '+str(a.get('id')))
            for c in a.get('citations',[]):
                doc=docs.get(c.get('doc_id'))
                loc=(c.get('doc_id'),c.get('locator'))
                if not doc or not c.get('quote') or not any(c['quote'] in t for t in lines.get(loc,[])) or c.get('sha256')!=doc.get('sha256') or c.get('version')!=doc.get('version'):
                    issues.append('citation '+str(loc))
    else:issues.append('no manifest/index')
    print(json.dumps({'review':issues,'scope':'structural checks only'},ensure_ascii=False))
    return bool(issues)
if __name__=='__main__':
    args=[s for s in sys.argv[1:] if s!='--context']
    case,work,out=map(Path,args or ['/input/case.json','/app/work','/app/output'])
    sys.exit(inspect(read(case),work,out))

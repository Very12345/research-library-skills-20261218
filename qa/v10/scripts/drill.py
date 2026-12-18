"""Isolated corruption and search parity drill. Use after run and before final review."""
from pathlib import Path
import hashlib,sys,tempfile,shutil,json
import kbctl as kb

def main(case,task,work,out):
    before=work/'index'
    if before.is_symlink() or any(p.is_symlink() for p in before.rglob('*')):
        raise ValueError('symlinks in index')
    if not kb.check_index(work,case,task).get('valid'):
        raise ValueError('original index invalid; use recover-index on the primary workspace first')
    def snapshot(p):
        return {str(f.relative_to(p)):hashlib.sha256(f.read_bytes()).hexdigest() for f in p.rglob('*') if f.is_file()}
    source=snapshot(before)
    result=kb.read_json(out/'result.json')
    queries=[s.get('query') for s in result.get('searches',[]) if isinstance(s,dict)]
    queries.extend(a.get('alias') for a in result.get('versions',{}).get('aliases',[]))
    queries.extend(a.get('question') for a in result.get('answers',[]) if isinstance(a,dict))
    queries=list(dict.fromkeys(q for q in queries if isinstance(q,str) and q.strip()))
    if not queries:raise ValueError('no query supplied')
    def search(w,q):
        hit=kb.index_search_work(w,q,include_inactive=False,top_k=10)
        if hit.get('error'):raise ValueError(hit['error'])
        return {'aliases':hit.get('alias_target_doc_ids',[]),'matches':[[r.get(x) for x in ('sha256','version','locator','evidence_id')] for r in hit.get('hits',[])]}
    replica=Path(tempfile.mkdtemp(dir=work,prefix='drill-'))
    shutil.copytree(before,replica/'index')
    if snapshot(replica/'index')!=source:raise ValueError('copy mismatch')
    copied=replica/'index/index.json'
    copied.write_bytes(b'invalid index copy for recovery drill')
    check=kb.check_index(replica,case,task)
    if check.get('valid'):raise ValueError('copy corruption not detected')
    kb.recover_index(case,replica,mode='full',task_path=task)
    valid=kb.check_index(replica,case,task).get('valid')
    pairs=[dict(query=q,before=search(work,q),after=search(replica,q)) for q in queries]
    unchanged=source==snapshot(before)
    equal=all(row['before']==row['after'] for row in pairs)
    ok=bool(valid and equal and unchanged)
    entry=dict(action='isolated_copy_recovery',time=kb.now(),corruption_detected=True,
               recovered_index_valid=valid,source_unchanged=unchanged,search_parity=equal,
               query_count=len(queries),status='verified' if ok else 'failed',report='recovery_drill_report.json')
    kb.atomic_write_json(out/entry['report'],dict(summary=entry,original_hashes=source,restored_hashes=snapshot(replica/'index'),queries=pairs))
    ledger=result.setdefault('recovery_log',[])
    if not isinstance(ledger,list):raise ValueError('workorder requires different recovery_log structure')
    ledger.append(entry)
    if not ok:result['status']='partial'
    result['core_digest']=kb.compute_core_digest(result)
    kb.atomic_write_json(out/'recovery_log.json',ledger)
    kb.atomic_write_json(out/'result.json',result)
    print(json.dumps(entry,ensure_ascii=False))
    return 0 if ok else 1
if __name__=='__main__':
    files=sys.argv[1:] or ['/input/case.json','/input/task.md','/app/work','/app/output']
    sys.exit(main(*(Path(s).resolve() for s in files)))

"""Local read-only adapter for the optional shared episodic index."""
import json
import os
from pathlib import Path
import subprocess



def _query(config, scene, text):
    cfg=json.loads(Path(config).read_text('utf-8-sig'))
    if not isinstance(cfg,dict) or not isinstance(cfg.get("python"),str):return []
    modules=Path(config).parent.parent/"profiles/web/node_modules"
    scoped=modules/"@xiaozhebrother/dsh-bilibili-dafeiyu/lib/episodic.py"
    proc=subprocess.run([cfg["python"],cfg.get("entry") or str(scoped if scoped.is_file() else modules/"dsh-bilibili-dafeiyu/lib/episodic.py"),"query"],input=json.dumps(dict(query=text,scene=scene)),text=True,encoding="utf8",
        capture_output=True,timeout=12,check=True,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),
        env={**os.environ,"DSH_EPISODIC_ROOT":str(Path(config).resolve().parent),"HF_HUB_OFFLINE":"1","PYTHONUTF8":"1"})
    result=json.loads(proc.stdout)
    return result if isinstance(result,list) else []


def optional_recollections(home,scene,text):
    if not isinstance(text,str) or not text.strip():return []
    root=Path(home)/'feiyu-runtime'
    config=root/'episodic-config.json'
    try:
        return _query(str(config),scene,text[:500])
    except (OSError,TypeError,KeyError,ValueError,subprocess.SubprocessError):
        return []

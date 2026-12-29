"""Offline blind review of actual, hash-checked QC clips."""
import hashlib
import json
from pathlib import Path
import subprocess

from .store import atomic, digest, encode, event, read, uid


def variants(db, pair):
    data = json.loads(pair["detail"])
    return [db.execute("SELECT * FROM feedback_event WHERE id=?", (data[k],)).fetchone()
            for k in ("left", "right")]


def materialize(row, directory):
    report = Path(row["origin"])
    detail = json.loads(row["detail"])
    sha = digest(detail["video_sha256"])
    unit = next(s for s in read(report)["sentences"] if s["scope"]["indices"] == [row["idx"]]
                and s.get("video_sha256") == sha)
    name = unit["video_file"]
    if name not in ("actual-cut.mp4", "actual-cut-30.mp4", "actual-cut-aligned.mp4"):
        raise ValueError("CUT_FILENAME")
    cache = report.parents[2] / "catalog_cut_cache"
    cut = cache / digest(unit["key"]) / name
    if not cut.resolve().is_relative_to(cache.resolve()):
        raise ValueError("CUT_LOCATION")
    with cut.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != sha:
            raise ValueError("CUT_CHANGED")
    dest = directory / (sha + ".mp4")
    from .release import checksum
    marker = dest.with_suffix(".sha256")
    if not (dest.is_file() and marker.is_file() and checksum(dest) == marker.read_text().strip()):
        # 审核只看现有视频流，不复制原声。
        tmp = dest.with_suffix(".tmp.mp4")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(cut), "-map", "0:v:0",
                        "-c:v", "copy", "-an", "-movflags", "+faststart", str(tmp)], check=True)
        tmp.replace(dest)
        marker.write_text(checksum(dest))
    return "media/" + dest.name


def build(db, home):
    base = Path(home) / "blind"
    directory = base / "media"
    directory.mkdir(parents=True, exist_ok=True)
    cases, evidence, skipped = [], {}, []
    for pair in db.execute("SELECT * FROM feedback_event WHERE kind='revision' ORDER BY verdict DESC,id"):
        rows = variants(db, pair)
        if not all(rows):
            continue
        # A/B placement is blinded, reproducible per pair within an export.
        if int(pair["id"][:8], 16) % 2:
            rows.reverse()
        identical = json.loads(rows[0]["detail"]).get("video_sha256") == json.loads(rows[1]["detail"]).get("video_sha256")
        if identical and rows[0]["verdict"] == rows[1]["verdict"]:
            continue
        try:
            clips = [materialize(r, directory) for r in (rows[:1] if identical else rows)]
        except (KeyError, OSError, StopIteration, ValueError, subprocess.CalledProcessError) as exc:
            skipped.append([pair["id"], type(exc).__name__])
            continue
        key = uid(pair["id"], clips)
        cases.append({"id": key, "text": pair["sentence"], "clips": clips,
                      "product": json.loads(rows[0]["detail"])["key"][1]})
        evidence[key] = {"pair": pair["id"], "events": [r["id"] for r in rows], "clips": clips,
                         "hashes": [(base / c).with_suffix(".sha256").read_text().strip() for c in clips]}
    batch = uid(evidence)
    atomic(base / (batch + ".json"), evidence)
    html = TEMPLATE.replace("__DATA__", encode(cases).replace("<", "\\u003c")).replace("__BATCH__", batch)
    (base / "index.html").write_text(html, encoding="utf8")
    return {"cases": len(cases), "single": sum(len(c["clips"]) == 1 for c in cases), "skipped": skipped,
            "batch": batch, "page": str(base / "index.html")}


def feedback(db, home, path):
    votes = read(path)
    reviewer = votes["reviewer"].strip()
    if not reviewer or len(reviewer) > 50:
        raise ValueError("REVIEWER_REQUIRED")
    manifest = read(Path(home) / "blind" / (digest(votes["batch"]) + ".json"))
    if uid(manifest) != votes["batch"]:
        raise ValueError("BATCH_CHANGED")
    for key, choice in votes["votes"].items():
        data = manifest[key]
        from .release import checksum
        if len(data["clips"]) != len(data["hashes"]):
            raise ValueError("INVALID_CLIP_COUNT")
        for clip, sha in zip(data["clips"], data["hashes"]):
            if checksum(Path(home) / "blind" / clip) != sha:
                raise ValueError("REVIEW_MEDIA_CHANGED")
        single = len(data["clips"]) == 1
        if choice["pick"] not in (("支持", "不支持", "看不清") if single else ("A", "B", "都可以", "都不行", "看不清")):
            raise ValueError("INVALID_PICK")
        rows = [db.execute("SELECT * FROM feedback_event WHERE id=?", (i,)).fetchone() for i in data["events"]]
        if not all(rows):
            raise ValueError("STALE_BATCH")
        if any(json.loads(r["detail"])["video_sha256"] not in c for r, c in
               zip(rows, data["clips"] * (2 if single else 1))):
            raise ValueError("VIDEO_BINDING_CHANGED")
        r = rows[0]
        event(db, "human", r["record"], key, r["idx"], r["sentence"], choice["pick"],
              {"events": data["events"], "reviewer": reviewer, "file_revision": Path(path).stat().st_mtime_ns,
               "note": str(choice.get("note", ""))[:500],
               "single": single}, str(path), Path(path).stat().st_mtime)
    return len(votes["votes"])


TEMPLATE = """<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>剪辑盲审 · 逐句证据</title><style>
*{box-sizing:border-box}body{margin:0;background:#f5f4ef;color:#142826;font:16px/1.6 system-ui}
main{width:min(1050px,94%);margin:auto;padding:18px 0}header,.bar,.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
header{justify-content:space-between}small,#pos{color:#476960}button,input,select,textarea{border:1px solid #bfd1ca;border-radius:8px;padding:10px 15px;background:white;font:inherit}
button{cursor:pointer}button:hover,.on,#save{color:white;background:#125b52}button:disabled{opacity:.4}progress{accent-color:#157761;width:100%;height:7px}
h2{margin:6px 0 12px;font-size:clamp(19px,2.8vw,28px)}#videos{display:flex;justify-content:center;gap:12px}
figure{flex:1;margin:0;position:relative;background:#122120;border-radius:10px;overflow:hidden}
video{display:block;width:100%;height:44vh;background:#101f1d}figcaption{position:absolute;top:8px;left:10px;color:white;font-weight:bold;background:#132c28ad;padding:3px 10px}
.row{margin:12px 0}#note{width:100%}#who{width:130px}#caption{margin-top:9px}#status{font-size:14px;color:#715224}
</style><main><header><strong>剪辑盲审　/　画面证据</strong><div class="bar"><select id="filter"><option>全部</option><option>单片复核</option><option>双片比较</option></select><input id="who" placeholder="审核人代号"><button id="save">导出审核记录</button></div></header>
<progress id="progress"></progress><div id="pos"></div><h2 id="line"></h2>
<div id="videos"></div><div id="caption"></div><div class="row" id="picks"></div>
<textarea id="note" rows="2" placeholder="可选 · 哪个动作、结果或字样决定了你的判断？"></textarea>
<div class="row"><button id="prev">上一句</button><button id="play">从头播放</button><button id="next">下一句</button><button id="todo">下一条未审</button><span id="status"></span></div>
<small>先看画面，再做判断。证据不足可选“看不清”。记录仅保存在本机，请在结束前导出。最终发布仍需独立质检。</small></main>
<script>
const all=__DATA__, batch="__BATCH__", el=id=>document.getElementById(id);
let i=0, list=all, votes={};
try{votes=JSON.parse(localStorage.getItem(batch)||'{}')}catch(e){}
function persist(){try{localStorage.setItem(batch,JSON.stringify(votes))}catch(e){el('status').textContent='请立即导出，浏览器暂存不可用'}
el('progress').max=all.length||1;el('progress').value=Object.keys(votes).length}
function show(){const c=list[i];el('videos').replaceChildren();el('picks').replaceChildren();el('line').textContent=c?c.text:'此组暂无可核验片段';
el('prev').disabled=!i;el('next').disabled=i+1>=list.length;if(!c)return;
el('pos').textContent=c.product+'　'+(i+1)+' / '+list.length+'　已审 '+Object.keys(votes).length+' / '+all.length;
const one=c.clips.length===1;
c.clips.forEach((src,j)=>{const f=document.createElement('figure'),v=document.createElement('video'),cap=document.createElement('figcaption');
v.src=src;v.controls=true;v.muted=true;v.loop=true;v.playsInline=true;v.preload='auto';cap.textContent=one?'实际切片':j?'B':'A';f.append(v,cap);el('videos').append(f)});
el('caption').textContent=one?'这个片段能支持本句的关键卖点吗？':'哪一版更符合口播，且在实际时长内能看清？';
el('note').value=votes[c.id]?.note||'';
(one?['支持','不支持','看不清']:['A','B','都可以','都不行','看不清']).forEach(p=>{let b=document.createElement('button');b.textContent=p;
if(votes[c.id]?.pick===p)b.className='on';b.onclick=()=>{votes[c.id]={pick:p,note:el('note').value};persist();show()};el('picks').append(b)});persist()}
el('note').oninput=()=>{let v=votes[list[i]?.id];if(v){v.note=el('note').value;persist()}};
el('prev').onclick=()=>{if(i)i--;show()};el('next').onclick=()=>{if(i+1<list.length)i++;show()};
el('todo').onclick=()=>{let j=list.findIndex(c=>!votes[c.id]);if(j>=0){i=j;show()}};
el('play').onclick=()=>document.querySelectorAll('video').forEach(v=>{v.currentTime=0;v.play()});
el('filter').onchange=()=>{let k=el('filter').selectedIndex;list=all.filter(c=>!k||c.clips.length===k);i=0;show()};
el('save').onclick=()=>{const reviewer=el('who').value.trim();if(!reviewer)return el('who').focus();
const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify({batch,reviewer,votes})],{type:'application/json'}));a.download='review-'+batch.slice(0,10)+'.json';a.click()};
show()</script></html>"""

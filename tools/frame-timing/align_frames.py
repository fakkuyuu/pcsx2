"""PCSX2 FrameTiming + OBS R5.18. Python 3.9+, standard library only.
Time matches are candidates. Do not infer displayed frames from OBS seq.
"""
import argparse
import csv
import sqlite3
import statistics
import tempfile
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict, deque
from pathlib import Path


def records(path, required):
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        absent = set(required.split()) - set(reader.fieldnames or [])
        if absent:
            raise ValueError(f"{path}: missing {sorted(absent)}")
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"{path}:{reader.line_num}: incomplete CSV row")
            yield row


def num(r, key, allow_zero=False):
    s = (r.get(key) or "").strip()
    if not s:
        return None
    n = int(s)
    return n if n > 0 or (allow_zero and n == 0) else None


def delta(a, b):
    return None if a is None or b is None else a - b


def millis(n):
    return "" if n is None else f"{n / 1000000:.6f}"


class Windows:
    """Per-segment intervals in actual measurements, with no nominal FPS assumption."""
    def __init__(self):
        self.times = {}
        self.recent = defaultdict(lambda: deque(maxlen=121))

    def gap(self, key, timestamp):
        prev = self.times.get(key)
        if timestamp is not None:
            self.times[key] = timestamp
        else:
            self.times.pop(key, None)
        return delta(timestamp, prev)

    def flag(self, key, gap):
        if gap is None or gap <= 0:
            return False
        h = self.recent[key]
        delayed = len(h) >= 8 and gap > 1.5 * statistics.median(h)
        h.append(gap)
        return delayed


def run(pc, obs, out, seen=None, source=None, tolerance=1000):
    if tolerance < 0:
        raise ValueError("negative tolerance")
    out.mkdir(parents=True, exist_ok=False)
    counts = Counter()
    visible = defaultdict(list)
    anchors = defaultdict(set)
    hits = defaultdict(list)
    if seen:
        for r in records(seen, "video_frame v p"):
            v, p = num(r, "v"), num(r, "p")
            vf = num(r, "video_frame", True)
            if v is None or p is None or vf is None:
                raise ValueError("seen.csv needs video_frame>=0, V>0 and P>0")
            obs_frame = num(r, "obs_frame", True)
            src = r.get("source") or source or ""
            if obs_frame is not None:
                anchors[src, obs_frame].add((v, p))
            visible[v,p].append((vf, src, obs_frame, r.get("note", "")))
    # Spool the timeline to disk instead of retaining all events in memory.
    with tempfile.TemporaryDirectory(dir=out) as temp:
        db = sqlite3.connect(str(Path(temp)/"events.db"))
        try:
            db.execute("PRAGMA journal_mode=OFF")
            db.execute("PRAGMA synchronous=OFF")
            db.execute("CREATE TABLE t(ns INTEGER,stage,segment,v,p,source,frame,seq,video_frame,detail)")
            def event(ns, stage, seg=None, v=None, p=None, src=None, frame=None, seq=None, vf=None, detail=""):
                if ns:
                    db.execute("INSERT INTO t VALUES (?,?,?,?,?,?,?,?,?,?)",
                               (ns,stage,seg,v,p,src,frame,seq,vf,detail))

            session = None
            seen_end = False
            loss = 0
            pending = {}
            lookup = {}
            starts, ends, ids = [], [], []
            latest_end = []
            win = Windows()
            frame_keys = ["cpu","enqueue","gs","before","after"]
            with (out/"pcsx2.csv").open("x",newline="",encoding="utf8") as fp:
                writer = csv.writer(fp)
                writer.writerow(["segment","source_segment","v","p","event","api","mode","paused","redraw",
                                 "blank","idle","registers_written","sprite_blit","osd","reason","result","lost_total"]
                                +[k+"_ns" for k in frame_keys]+[k+"_gap_ms" for k in frame_keys]
                                +["cpu_to_enqueue_ms","enqueue_to_gs_ms","gs_to_present_ms","present_call_ms","review"])
                for r in records(pc,"session segment v p event event_ns present_before_ns present_after_ns lost_total"):
                    session = session or r["session"]
                    if session != r["session"] or not session:
                        raise ValueError("use one PCSX2 session per run")
                    loss = max(loss, int(r["lost_total"] or 0))
                    name,seg = r["event"],r["segment"]
                    v,p = num(r,"v"),num(r,"p")
                    ns = num(r,"event_ns")
                    if name == "log_end":
                        seen_end = True
                    if name in ("cpu","enqueue","gs") and v:
                        rec = pending.setdefault(v,{})
                        rec[name] = ns
                        if name=="cpu":
                            rec["mode"]=r["mode"]
                    if name not in ("present","maintenance","skip"):
                        event(ns, "pc."+name, seg,v,p,detail=r.get("mode") or r.get("reason"))
                        if name == "abandoned":
                            pending.pop(v,None)
                        continue
                    redraw = r["redraw"]=="1"
                    rec = pending.pop(v,{}) if v and not redraw else {}
                    before,after = num(r,"present_before_ns"),num(r,"present_after_ns")
                    review = []
                    if name == "skip":
                        event(ns,"pc.skip",seg,v,detail=r["reason"])
                        review.append("skip:"+r["reason"])
                    else:
                        if p is None or p in lookup:
                            raise ValueError("duplicate or missing PCSX2 P")
                        lookup[p]=(v,seg,before,after,r["osd"])
                        event(before,"pc.before",seg,v,p,detail=r["api"]+" "+name)
                        event(after,"pc.after",seg,v,p,detail=r["result"])
                        if before and after and after>=before:
                            if starts and before<starts[-1]:
                                raise ValueError("nonmonotonic Present calls")
                            if starts and p!=ids[-1]+1:
                                review.append("P_gap")
                            starts.append(before)
                            ends.append(after)
                            ids.append(p)
                            latest_end.append(max(after, latest_end[-1] if latest_end else 0))
                        else:
                            review.append("incomplete_call")
                        if r["result"] not in ("","0"):
                            review.append("api_status")
                    if redraw or name=="maintenance":
                        review.append("redraw" if redraw else "maintenance")
                    elif not all(rec.get(k) for k in frame_keys[:3]):
                        review.append("missing_stage")
                    stamps = [rec.get(k) for k in frame_keys[:3]]+[before,after]
                    gaps = []
                    for k,t in zip(frame_keys,stamps):
                        g=None
                        if not redraw and name!="maintenance" or k in ("before","after"):
                            g=win.gap((seg,k),t)
                            if win.flag((seg,k),g):
                                review.append(k+"_gap")
                        gaps.append(g)
                    durations = [delta(b,a) for a,b in zip(stamps,stamps[1:])]
                    if any(x is not None and x<0 for x in durations):
                        review.append("order_conflict")
                    writer.writerow([seg,r["source_segment"],v,p,name,r["api"],rec.get("mode"),r["paused"],
                                    r["redraw"],r["blank"],r["idle"],r["registers_written"],r["sprite_blit"],
                                    r["osd"],r["reason"],r["result"],r["lost_total"]]+stamps+
                                    list(map(millis,gaps+durations))+["|".join(review)])
            if not session:
                raise ValueError("empty PCSX2 data")
            if not starts:
                counts["no_complete_present_intervals"]+=1
            counts["pc_rows_without_terminal_event"]=len(pending)
            counts["lost_total"]=loss
            counts["missing_log_end"]=int(not seen_end)
            counts["present_intervals"]=len(starts)

            def candidates(t):
                if not t:
                    return []
                lo=bisect_left(latest_end,t-tolerance)
                hi=bisect_right(starts,t+tolerance)
                return [ids[i] for i in range(lo,hi) if ends[i]>=t-tolerance]

            last = {}
            with (out/"obs_matches.csv").open("x",newline="",encoding="utf8") as fp:
                writer=csv.writer(fp)
                writer.writerow("source kind frame seq cts_ns hook_ns publish_ns acquired_ns candidate_P V P video_frame status frame_step seq_step cts_gap_ms hook_gap_ms publish_minus_hook_ms acquired_minus_publish_ms early_result retry_result hook_reason hook_lost".split())
                for r in records(obs,"kind cts_ns source frame seq hook_ns publish_ns"):
                    src,kind=r["source"],r["kind"]
                    if source is not None and src!=source:
                        continue
                    if kind not in ("frame","miss","hook_drop","hook_catchup"):
                        continue
                    obs_frame,seq=num(r,"frame",True),num(r,"seq",True)
                    tick,hook,pub,acq=[num(r,k) for k in ("cts_ns","hook_ns","publish_ns","acquired_ns")]
                    c=candidates(hook)
                    status=[]; v=p=seg=None
                    frame_row=kind in ("frame","miss")
                    if not hook:
                        status.append("missing_hook")
                    elif not c:
                        status.append("outside")
                    elif len(c)>1:
                        status.append("ambiguous")
                    else:
                        p=c[0]
                        v,seg,b,e,label=lookup[p]
                        status.append("interval" if b<=hook<=e else "tolerance_only")
                        if pub and not b-tolerance<=pub<=e+tolerance:
                            status.append("publish_outside")
                    vf=""
                    if frame_row:
                        marked=anchors.get((src,obs_frame),set()) | anchors.get(("",obs_frame),set())
                        if marked:
                            if len(marked)>1 or (v,p) not in marked:
                                status.append("anchor_conflict" if c else "anchor_unmatched")
                            else:
                                status.append("anchor_agrees")
                        if (v,p) in visible:
                            fs=[f for f,s,a,n in visible[v,p] if (not s or s==src) and a in (None,obs_frame)]
                            if fs:
                                vf="|".join(map(str,fs))
                                status.append("video_id" if label=="1" else "osd_conflict")
                                hits[v,p].append((src,obs_frame,seq,tick))
                                if len(fs)>1:
                                    status.append("multiple_video_frames")
                    else:
                        status.append("hook_event_only")
                    fstep=sstep=gap=hook_gap=None
                    if frame_row:
                        if src in last:
                            f0,s0,t0,h0,p0=last[src]
                            fstep,sstep=delta(obs_frame,f0),delta(seq,s0)
                            gap=delta(tick,t0)
                            hook_gap=delta(hook,h0)
                            if fstep is not None and fstep!=1:
                                status.append("frame_step")
                            if sstep is not None and sstep!=1:
                                status.append("seq_step")
                            if p and p0 and p<=p0:
                                status.append("repeat_or_out_of_order")
                            if win.flag(("obs",src),gap):
                                status.append("cts_gap")
                        last[src]=(obs_frame,seq,tick,hook,p)
                    if pub and hook and pub<hook or acq and pub and acq+tolerance<pub:
                        status.append("order_conflict")
                    if num(r,"hook_lost"):
                        status.append("hook_lost")
                    if loss or not seen_end:
                        status.append("pc_log_incomplete")
                    counts.update(status)
                    detail="|".join(status)
                    writer.writerow([src,kind,obs_frame,seq,tick,hook,pub,acq,"|".join(map(str,c)),v,p,vf,detail,
                                     fstep,sstep,millis(gap),millis(hook_gap),millis(delta(pub,hook)),millis(delta(acq,pub)),
                                     r.get("early_result"),r.get("retry_result"),r.get("hook_reason"),r.get("hook_lost")])
                    for stage,t in (("hook",hook),("publish",pub),("acquired",acq),("cts",tick)):
                        event(t,"obs."+stage,seg,v,p,src,obs_frame,seq,vf,kind+"|"+detail)
            with (out/"video_ids.csv").open("x",newline="",encoding="utf-8-sig") as fp:
                writer=csv.writer(fp)
                writer.writerow("video_frame V P before_ns source obs_frame seq cts_ns status note".split())
                for (v,p),entries in visible.items():
                    ref=lookup.get(p)
                    for vf,src,anchor,note in entries:
                        h=[x for x in hits[v,p] if (not src or src==x[0]) and anchor in (None,x[1])]
                        if not ref or v!=ref[0] or ref[4]!="1":
                            tag="pc_or_osd_conflict"
                        elif len(h)==0:
                            tag="no_obs_match"
                        elif len(h)>1 or len(entries)>1:
                            tag="ambiguous_or_repeat"
                        else:
                            tag="candidate"
                        for item in h or [(src,anchor,None,None)]:
                            writer.writerow([vf,v,p,ref[2] if ref and ref[0]==v else None,*item,tag,note])
            db.commit()
            with (out/"timeline.csv").open("x",encoding="utf8",newline="") as fp:
                writer=csv.writer(fp)
                writer.writerow("ns stage segment v p source obs_frame seq video_frame detail".split())
                writer.writerows(db.execute("SELECT * FROM t ORDER BY ns,rowid"))
        finally:
            db.close()
    summary=[f"session={session}",f"tolerance_ns={tolerance}"]+[f"{k}={v}" for k,v in sorted(counts.items())]
    (out/"summary.txt").write_text("\n".join(summary)+"\n",encoding="utf8")
    print("\n".join(summary))


if __name__=="__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("pc",type=Path)
    ap.add_argument("obs",type=Path)
    ap.add_argument("--seen",type=Path,help="video_frame,v,p,source,obs_frame,note")
    ap.add_argument("--source",help="OBS source ID")
    ap.add_argument("--out",type=Path,default=Path("aligned"))
    ap.add_argument("--tolerance-ns",type=int,default=1000)
    a=ap.parse_args()
    run(a.pc,a.obs,a.out,a.seen,a.source,a.tolerance_ns)

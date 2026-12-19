"""Synthetic timing streams only. No prior game recordings are required."""
import csv
from pathlib import Path
import sys
import tempfile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from align_frames import run

def rows(file):
    with file.open(encoding="utf-8-sig",newline="") as f:
        return list(csv.DictReader(f))

def write(path,items):
    with path.open("w",encoding="utf8",newline="") as f:
        w=csv.DictWriter(f,fieldnames=items[0].keys())
        w.writeheader()
        w.writerows(items)

def test(root,scale):
    root.mkdir()
    pc=[]
    obs=[]
    # Include high absolute QPC values which are not exactly representable by a double.
    origin=12345678901234567
    for i in range(16):
        t=origin+i*scale
        pre=t+700000
        end=pre+200000
        if i==14: end+=scale # deliberate overlap with the following call
        for kind,ns in [("cpu",t),("enqueue",t+100000),("gs",t+500000),("present",pre)]:
            pc.append(dict(session="S1",segment="4",source_segment="4",event=kind,v=77+i,
                 p=4+i if kind=="present" else "",api="DX11",mode="normal",paused=0,redraw=0,blank=0,
                 idle=0,registers_written=1,sprite_blit=1,osd=1,reason="",event_ns=ns,
                 present_before_ns=pre if kind=="present" else "",present_after_ns=end if kind=="present" else "",
                 result=0,lost_total=0))
        obs.append(dict(kind="frame",source=20,frame=500+i+(i>=10),seq=920+i,cts_ns=t+scale,
                 hook_ns=pre+30000 if i!=8 else 0,publish_ns=pre+40000 if i!=8 else 0,acquired_ns=pre+400000))
    pc.append({**pc[-1],"event":"log_end","v":"","p":"","event_ns":end+1})
    obs[11]["hook_ns"]=origin+11*scale+40000
    obs[12]["hook_ns"]-=30500  # tolerance only
    write(root/"pc.csv",pc)
    write(root/"obs.csv",obs)
    (root/"seen.csv").write_text("video_frame,v,p,source,obs_frame,note\n0,77,4,20,500,start\n1,78,5,20,501,ok\n2,79,6,20,503,conflict\n")
    run(root/"pc.csv",root/"obs.csv",root/"out",root/"seen.csv")
    m=rows(root/"out/obs_matches.csv")
    assert m[0]["V"]=="77" and m[0]["P"]=="4" and m[0]["seq"]=="920" and m[0]["video_frame"]=="0"
    assert "anchor_conflict" in m[3]["status"]
    assert m[8]["P"]=="" and m[8]["hook_gap_ms"]=="" and m[9]["hook_gap_ms"]==""
    assert m[10]["frame_step"]=="2" and m[10]["seq_step"]=="1"
    assert "outside" in m[11]["status"] and "tolerance_only" in m[12]["status"]
    assert "ambiguous" in m[-1]["status"] and m[-1]["P"]==""
    assert m[1]["hook_gap_ms"]==f"{scale/1000000:.6f}"
    assert all("cts_gap" not in x["status"] for x in m)
    timeline=rows(root/"out/timeline.csv")
    times=[int(x["ns"]) for x in timeline]
    assert times==sorted(times) and times[0]==origin
    by_id=rows(root/"out/video_ids.csv")
    assert by_id[0]["status"]=="candidate" and by_id[2]["status"]=="no_obs_match"
    out=rows(root/"out/pcsx2.csv")
    assert out[0]["cpu_gap_ms"]=="" and out[0]["gs_to_present_ms"]=="0.200000"
    assert out[0]["present_call_ms"]=="0.200000"
    assert all("cpu_gap" not in x["review"] for x in out)
    try: run(root/"pc.csv",root/"obs.csv",root/"out")
    except FileExistsError: pass
    else: raise AssertionError("output directory reused")

with tempfile.TemporaryDirectory() as td:
    for scale in (16666667,16683333):
        test(Path(td)/str(scale),scale)
print("PASS 60 Hz / 60000:1001, ambiguous, missing, clock precision, visual anchors, frame skip and seq")

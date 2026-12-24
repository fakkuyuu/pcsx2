"""Build the actual logger + extracted instrumentation with fake ImGui/GPU calls.
Usage: python test_core.py path_to_patched_pcsx2_checkout"""
import csv
import os
import pathlib
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

base = pathlib.Path(sys.argv[1]).resolve()
p = base / "pcsx2"
for file in ("pcsx2.vcxproj", "pcsx2.vcxproj.filters"):
    root = ET.parse(p / file)
    assert sum(x.get("Include", "").startswith("FrameTiming.") for x in root.iter()) == 2
ui = ET.parse(base / "pcsx2-qt/Settings/OSDSettingsWidget.ui")
for key in ("showFrameIDs", "showFramePacing", "logFrameTiming"):
    assert sum(x.get("name") == key for x in ui.iter("widget")) == 1
    assert "m_ui." + key in (base / "pcsx2-qt/Settings/OSDSettingsWidget.cpp").read_text(encoding="utf8")
config = (p / "Pcsx2Config.cpp").read_text(encoding="utf8")
for key in ("OsdShowFrameIDs", "OsdShowFramePacing", "LogFrameTiming"):
    assert key + " = false;" in config and "SettingsWrapBitBool(" + key + ");" in config

def part(path, start, end):
    s = (p / path).read_text(encoding="utf8")
    i = s.index(start)
    return s[i:s.index(end, i)]

# Generate the test translation unit directly from the patched tree so the
# label, wraparound paths and the real Present call sites cannot drift.
code = r"""
#include "FrameTiming.cpp"
#include <algorithm>
#include <cassert>
#include <cstring>
#include <cmath>
#include <filesystem>
#include <iostream>
#include <vector>
using u32 = uint32_t;
using u64 = uint64_t;
using HRESULT = int32_t;
struct ImVec2 {float x,y; ImVec2(float a,float b):x(a),y(b){} };
struct ImFont {
    ImVec2 CalcTextSizeA(float size,float,float,const char* txt) {return {size*0.62f*strlen(txt),size};}
};
static std::string label, alert;
static int marker_x=-1, marker_y=-1;
#define IM_COL32(r,g,b,a) (((r) << 16u) | ((g) << 8u) | (b))
struct ImDrawList {
    void AddText(ImFont*,float size,ImVec2 xy,unsigned color,const char* t) {
        if (xy.x>30) {alert=t; assert(size>0 && size<=24);}
        else if(color==0xffffff) {label=t; assert(size==24 && xy.x==12 && xy.y==12);}
    }
    void AddRectFilled(ImVec2 xy,ImVec2 end,unsigned color) {
        assert(xy.x>=0 && xy.y>=0 && end.x<=1920 && end.y<=76);
        if(color==IM_COL32(45,244,255,255)){marker_x=int(xy.x); marker_y=int(xy.y);}
    }
};
namespace ImGui {
struct IO {ImVec2 DisplaySize{1920,1080};};
IO GetIO(){return {};}
ImDrawList* GetForegroundDrawList() {static ImDrawList dl; return &dl;}
}
struct { bool OsdShowFrameIDs=false, OsdShowFramePacing=false; } GSConfig;
namespace ImGuiManager {
ImFont* GetFixedFont() {static ImFont font; return &font;}
float DrawFrameIDs();
}
""" + part("ImGui/ImGuiOverlays.cpp", "float ImGuiManager::DrawFrameIDs()", "void ImGuiManager::RenderOverlays") + r"""
using namespace FrameTiming;
struct alignas(16) Quad { u32 w[4]; };
Quad RingBuffer[32];
constexpr unsigned RingBufferMask=31, qsize=17;
void pack(unsigned i, bool registers_written) {
    unsigned s_packet_writepos=(i+16)&RingBufferMask;
""" + part("MTGS.cpp", "u32* const meta =", "s_packet_writepos = (s_packet_writepos + 2)") + r"""
}
void unpack(unsigned local_ReadPos) {
""" + part("MTGS.cpp", "const u32* const meta =", "// Mail in the important") + r"""
}
struct Swap { HRESULT Present(int,int){return 0;} } swap1;
int32_t vkQueuePresentKHR(int,int*) {return -1000001004;}
void dx() {
    Swap* m_swap_chain=&swap1; int sync_interval=1,flags=0;
""" + part("GS/Renderers/DX11/GSDevice11.cpp", "const auto timing = FrameTiming::Current();", "if (m_gpu_timing_enabled)") + r"""
}
void vk(Ticket timing) {
    int m_present_queue=0, present_info=0;
    int32_t res;
""" + part("GS/Renderers/Vulkan/GSDeviceVK.cpp", "const auto before = FrameTiming::Before(timing);", "if (res != VK_SUCCESS") + r"""
}
void draw(API api, bool show, const std::string& expected, bool submit_ok=true) {
    SetAPI(api); Prepare();
    GSConfig.OsdShowFrameIDs=show;
    label.clear();
    ImGuiManager::DrawFrameIDs();
    assert(label==expected);
    if(!submit_ok) SubmissionFailed(Current(),-4);
    else if (api==API::DX11) dx();
    else vk(Current());
    Finish();
}
void test_pacing() {
    constexpr U64 hz=10000000;
    for (U64 cycle : {166667ULL,166833ULL,200000ULL,333667ULL}) {
        PacingHistory h{};
        Ticket t{};
        t.flags=Pacing; t.api=API::DX11; t.segment=t.source.segment=3;
        U64 now=1;
        auto next=[&](U64 gap, U64 step=1) {
            now+=gap; ++t.p; t.source.v+=step;
            h.Observe(t,now,hz);
        };
        for(int j=0;j<40;++j) next(cycle+j%3);
        assert(!h.notice.p);
        next(cycle*2);
        const U64 delayed=t.p;
        assert(h.notice.p==delayed && h.notice.v_step==1);
        auto pending=t; ++pending.p; ++pending.source.v;
        assert(h.Visible(pending,now+hz-1,hz).p==delayed);
        assert(!h.Visible(pending,now+hz,hz).p);
        next(cycle,2); // a skip does not immediately replace the held GAP
        assert(h.notice.p==delayed);
        for(int j=0;j<63;++j) next(cycle);
        next(cycle*2,2);
        assert(h.notice.v_step==2 && h.notice.p==t.p);
        ++t.segment; next(hz*5);
        assert(!h.notice.p && h.count==0);
        t.flags|=Redraw; next(hz,0); t.flags=Pacing; next(hz);
        assert(!h.notice.p && h.count==0);
        t.paused=true; next(hz); t.paused=false; next(hz);
        assert(!h.notice.p && h.count==0);
        ++t.p; next(hz);
        assert(!h.notice.p && h.count==0);
        t.api=API::Vulkan; next(hz);
        assert(!h.notice.p && h.count==0);
    }
    GSConfig.OsdShowFramePacing=true;
    const auto saved_p=s_p;
    for (U64 i=1;i<=25;i++) {
        GSStart({i,1},true); SetAPI(API::DX11); Prepare();
        GSConfig.OsdShowFrameIDs=(i==25);
        if(i==24 || i==25) {
            s_pacing.notice={i-1,i-23,48.214};
            s_pacing.notice_start=Counter();
        }
        marker_x=-1; alert.clear(); label.clear();
        const auto reserved=ImGuiManager::DrawFrameIDs();
        assert(reserved==(i==25?76:44));
        assert(marker_x==12+15*int((i-1)%24) && marker_y==(i==25?44:12));
        assert((Current().flags & Pacing) && bool(Current().flags & Label)==(i==25));
        if(i==24) assert(alert=="GAP 48.2ms  P 000000023" && label.empty());
        if(i==25) assert(alert=="V+2 48.2ms  P 000000024" && label=="V 000000025   P 000000025");
        assert(!Current().session); dx(); assert(s_pacing.last_start); Finish();
    }
    assert(!s_worker.joinable());
    GSConfig.OsdShowFramePacing=false;
    GSConfig.OsdShowFrameIDs=false;
    s_p=saved_p; s_pacing={};
}
int main() {
    for (U64 hz: {10000000ULL, 3579545ULL, 24000000ULL, 1000000000ULL})
        for(U64 ticks: {1ULL, 99999999ULL, 9832143345321ULL, 45199345123872ULL})
            assert(Nanoseconds(ticks,hz)==(U64)(((__uint128_t)ticks*1000000000)/hz));
    StartVM();
    Configure(false,".");
    Mark(Event::Resume);
    test_pacing();
    VSync(Mode::Normal);pack(1,true);unpack(1);Image(false,false,false);
    draw(API::DX11,false,"");
    VSync(Mode::Normal);pack(2,true);unpack(2);Image(false,false,false);
    draw(API::DX11,true,"V 000000002   P 000000002");
    assert(!s_worker.joinable());
    for(auto const& item:std::filesystem::directory_iterator("."))
        assert(item.path().extension()!=".csv");
    assert(Configure(true,"./missing_dir").empty());
    assert(!s_worker.joinable());
    auto first=Configure(true,".");assert(!first.empty());
    VSync(Mode::Normal);pack(15,true); // CSR last, metadata in slot zero
    VSync(Mode::Recording); // CPU is already one V ahead of the GS
    unpack(15);auto image=Image(false,false,true);
    assert(image.v==3 && (Current().flags & RegistersWritten));
    draw(API::DX11,true,"V 000000003   P 000000003");
    pack(21,false);unpack(21); Image(false,true,false);
    SetAPI(API::DX11);SetSkip(Reason::Duplicate);Skip(Reason::BackendSkip);
    Mark(Event::Pause);
    BeginRedraw(image,false);draw(API::DX11,true,"V 000000003   P 000000004");
    Mark(Event::Loop);Mark(Event::LoadBegin);Mark(Event::LoadDone);Mark(Event::Resume);
    VSync(Mode::Replay);pack(5,true);unpack(5);image=Image(false,false,true);
    draw(API::Vulkan,true,"V 000000005   P 000000005",false);
    BeginRedraw(image,false);draw(API::Vulkan,true,"V 000000005   P 000000005");
    Mark(Event::Reset);VSync(Mode::Normal);pack(16,true);unpack(16);
    Image(false,false,false);draw(API::DX11,false,"");
    VSync(Mode::Normal);pack(17,true);unpack(17);
    Image(true,false,false);SetAPI(API::Vulkan);SetSkip(Reason::Throttle);Skip(Reason::BackendSkip);
    auto maintenance=Maintenance(API::Vulkan);vk(maintenance);
    VSync(Mode::Normal);Mark(Event::LoadBegin);Mark(Event::LoadDone);
    Configure(false,".");
    assert(!s_worker.joinable());
    auto second=Configure(true,".");assert(!second.empty() && first!=second);
    VSync(Mode::Normal);pack(19,true);unpack(19);Image(false,false,false);
    draw(API::DX11,false,"");StopVM();
    // Force saturation deterministically with the real queue and no consumer.
    s_session.store(999); s_lost.store(0);
    auto producer=[](){auto token=MakeTicket();for(int i=0;i<50000;i++) Emit(token,Event::CPU);};
    std::thread a(producer),b(producer);a.join();b.join();
    Row r{}; int count=0;while(Pop(r)) count++;
    assert(count==Capacity && count+s_lost.load()==100000);
    s_session.store(0);
    std::cout<<"QPC conversion, off/display-only, wrap, async V, redraw, logging, API paths, saturation OK\n";
}
"""
with tempfile.TemporaryDirectory() as d:
    path = pathlib.Path(d)
    (path/"mock.cpp").write_text(code,encoding="utf8")
    flags=os.getenv("TEST_CXXFLAGS","-O2").split()
    subprocess.run([os.getenv("CXX","g++"),"-std=c++20","-pthread","-Wall","-Wextra","-Werror",*flags,
                    "-I"+str(p),"mock.cpp","-o","timing-test"],check=True,cwd=d)
    subprocess.run([str(path/"timing-test")],check=True,cwd=d)
    files=sorted(path.glob("*.csv"))
    assert len(files)==2
    def read(file):
        with file.open(encoding="utf8",newline="") as fp:
            rows=list(csv.DictReader(fp))
        for x in rows:
            assert None not in x and x["session"]==file.stem and x["lost_total"]=="0"
            assert int(x["event_ns"])==int(x["event_qpc"])*10**9//int(x["qpc_hz"])
            if x["event"]=="skip":
                assert all(not x[k] for k in ("p","present_before_qpc","present_after_ns"))
        assert rows[0]["event"]=="log_start" and rows[-1]["event"]=="log_end"
        return rows
    rows=read(files[0])
    calls=[r for r in rows if r["event"]=="present"]
    assert [r["v"] for r in calls]==["3","3","5","6"]
    assert [r["p"] for r in calls]==["3","4","5","6"]
    assert [r["api"] for r in calls]==["DX11","DX11","Vulkan","DX11"]
    assert [r["osd"] for r in calls]==["1","1","1","0"]
    assert calls[1]["paused"]==calls[1]["redraw"]=="1"
    assert calls[2]["result"]=="-1000001004"
    assert calls[0]["segment"]!=calls[1]["segment"]!=calls[2]["segment"]
    assert {"pause","resume","loop","load_begin","load_done","reset","abandoned","maintenance"} <= {r["event"] for r in rows}
    assert {"normal","record","replay"} <= {r["mode"] for r in rows}
    assert {"duplicate","throttle","submit_failed"}=={r["reason"] for r in rows if r["event"]=="skip"}
    assert [r["p"] for r in read(files[1]) if r["event"]=="present"]==["8"]
    # Pipe actual logger output into the joiner. Only the OBS rows are synthetic.
    sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
    from align_frames import run
    with (path/"mock-obs.csv").open("w",newline="") as fp:
        out=csv.writer(fp)
        out.writerow(["kind","source","frame","seq","cts_ns","hook_ns","publish_ns"])
        for idx,call in enumerate(calls):
            a,b=int(call["present_before_ns"]),int(call["present_after_ns"])
            out.writerow(["frame",1,600+idx,100+idx,b+100000,(a+b)//2,b])
    (path/"seen.csv").write_text("video_frame,v,p,source,obs_frame,note\n0,3,3,1,600,first\n")
    run(files[0],path/"mock-obs.csv",path/"out",path/"seen.csv",tolerance=0)
    with (path/"out/obs_matches.csv").open() as fp:
        pairs=list(csv.DictReader(fp))
    assert [x["P"] for x in pairs]==["3","4","5","6"]
    assert pairs[0]["video_frame"]=="0" and "anchor_agrees" in pairs[0]["status"]
print("End-to-end logger to OBS matcher OK")
print("CSV fields, independent modes, result, segments, file rotation, UI and project XML OK")

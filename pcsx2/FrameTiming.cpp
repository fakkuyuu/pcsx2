// SPDX-License-Identifier: GPL-3.0+
#include "FrameTiming.h"

#ifdef _WIN32
#include "common/RedtapeWindows.h"
#include "common/FileSystem.h"
#include "common/Path.h"
#else
#include <unistd.h>
#endif

#include <algorithm>
#include <array>
#include <atomic>
#include <cerrno>
#include <charconv>
#include <chrono>
#include <cstdio>
#include <ctime>
#include <thread>

namespace FrameTiming
{
namespace
{
	using U64 = uint64_t;

	U64 Counter()
	{
#ifdef _WIN32
		LARGE_INTEGER value;
		return QueryPerformanceCounter(&value) ? static_cast<U64>(value.QuadPart) : 0;
#else
		using namespace std::chrono;
		return duration_cast<nanoseconds>(steady_clock::now().time_since_epoch()).count();
#endif
	}

	U64 Frequency()
	{
#ifdef _WIN32
		LARGE_INTEGER value;
		return QueryPerformanceFrequency(&value) ? static_cast<U64>(value.QuadPart) : 0;
#else
		return 1000000000;
#endif
	}

	struct Row
	{
		Ticket ticket;
		Event event;
		U64 at;
		U64 after = 0;
		int32_t result = 0;
		Mode mode = Mode::Normal;
		U64 lost = 0;
	};

	// Multiple producers, one consumer. Each slot is released only after its
	// previous row has been copied out. Bounded CAS retries, never wait for I/O.
	struct Slot
	{
		std::atomic_bool ready{false};
		Row row{};
	};
	static constexpr size_t Capacity = 8192;
	static std::array<Slot, Capacity> s_ring;
	alignas(64) static std::atomic<U64> s_tail{0};
	alignas(64) static std::atomic<U64> s_head{0};
	static std::atomic<U64> s_session{0}, s_lost{0};
	static std::atomic<uint32_t> s_writers{0}, s_segment{0};
	static std::atomic_bool s_closing{false}, s_paused{false}, s_live{false};
	static std::thread s_worker;
	static U64 s_file_serial = 0;
	static U64 s_v = 0;
	static ID s_pending;
	// Both backends call Present serially on the GS thread in 3333b2f.
	static U64 s_p = 0;
	static thread_local Ticket s_frame;

	// GS thread only. Compare actual API entry times after the call, so the
	// diagnostic work does not become part of the measured Present duration.
	struct PacingHistory
	{
		Ticket last{};
		U64 last_start = 0;
		std::array<U64, 31> intervals{};
		size_t count = 0;
		size_t cursor = 0;
		PacingNotice notice{};
		U64 notice_start = 0;

		bool Continues(const Ticket& t) const
		{
			return last_start && !t.paused && !(t.flags & Redraw) && t.p == last.p + 1 &&
				t.segment == last.segment && t.source.segment == last.source.segment &&
				t.api == last.api && t.source.v > last.source.v;
		}

		PacingNotice Visible(const Ticket& t, U64 now, U64 hz) const
		{
			if (notice.p && Continues(t) && now >= notice_start && now - notice_start < hz)
				return notice;
			return {};
		}

		void Observe(const Ticket& t, U64 start, U64 hz)
		{
			if (!Continues(t) || start <= last_start)
			{
				count = cursor = 0;
				notice = {};
			}
			else
			{
				const U64 interval = start - last_start;
				const U64 step = t.source.v - last.source.v;
				bool late = false;
				if (count >= 8)
				{
					auto sorted = intervals;
					auto median = sorted.begin() + count / 2;
					std::nth_element(sorted.begin(), median, sorted.begin() + count);
					late = interval > *median + *median / 2;
				}
				// A V jump can be intentional. Keep the more informative
				// single-step timing warning visible if a skip follows it.
				if ((step == 1 && late) || (step > 1 &&
					(notice.v_step != 1 || start - notice_start >= hz)))
				{
					notice = {t.p, step, static_cast<double>(interval) * 1000.0 / static_cast<double>(hz)};
					notice_start = start;
				}
				intervals[cursor] = interval;
				cursor = (cursor + 1) % intervals.size();
				count = std::min(count + 1, intervals.size());
			}
			last = t;
			last_start = (!t.paused && !(t.flags & Redraw) && t.source.v && hz) ? start : 0;
		}
	};
	static thread_local PacingHistory s_pacing;

	U64 PacingFrequency()
	{
		static const U64 hz = Frequency();
		return hz;
	}

	Ticket MakeTicket(ID id = {})
	{
		Ticket t;
		t.source = id;
		t.session = s_session.load();
		t.segment = s_segment.load();
		t.paused = s_paused.load();
		return t;
	}

	void Push(const Row& row)
	{
		if (!row.ticket.session)
			return;
		s_writers.fetch_add(1);
		if (row.ticket.session == s_session.load())
		{
			bool queued = false;
			U64 pos = s_tail.load(std::memory_order_relaxed);
			for (int retry = 0; retry < 4; retry++)
			{
				if (pos - s_head.load(std::memory_order_acquire) >= Capacity)
					break;
				if (!s_tail.compare_exchange_weak(pos, pos + 1, std::memory_order_relaxed))
					continue;
				Slot& slot = s_ring[pos % Capacity];
				slot.row = row;
				slot.row.lost = s_lost.load(std::memory_order_relaxed);
				slot.ready.store(true, std::memory_order_release);
				queued = true;
				break;
			}
			if (!queued)
				s_lost.fetch_add(1, std::memory_order_relaxed);
		}
		s_writers.fetch_sub(1);
	}

	void Emit(const Ticket& ticket, Event event, Mode mode = Mode::Normal)
	{
		if (ticket.session)
			Push({ticket, event, Counter(), 0, 0, mode});
	}

	bool Pop(Row& row)
	{
		const U64 head = s_head.load(std::memory_order_relaxed);
		Slot& slot = s_ring[head % Capacity];
		if (!slot.ready.load(std::memory_order_acquire))
			return false;
		row = slot.row;
		slot.ready.store(false, std::memory_order_relaxed);
		s_head.store(head + 1, std::memory_order_release);
		return true;
	}

	constexpr const char* Header =
		"session,segment,source_segment,event,v,p,api,mode,paused,redraw,blank,idle,registers_written,sprite_blit,"
		"osd,reason,qpc_hz,event_qpc,event_ns,cpu_qpc,cpu_ns,gs_qpc,gs_ns,present_before_qpc,present_before_ns,"
		"present_after_qpc,present_after_ns,result,lost_total\n";

	void Append(std::string& line, const std::string& name, const Row& row, U64 hz)
	{
		static constexpr const char* events[] = {"log_start", "log_end", "pause", "resume", "reset", "load_begin",
			"load_done", "load_failed", "loop", "cpu", "enqueue", "gs", "present", "skip", "maintenance", "abandoned"};
		static constexpr const char* reasons[] = {"", "duplicate", "throttle", "no_surface", "fullscreen_lost",
			"surface_lost", "acquire_failed", "device_lost", "backend_skip", "submit_failed", "unsupported_api",
			"missing_cpu_vsync", "interrupted", "render_pass_failed"};
		static constexpr const char* apis[] = {"", "DX11", "Vulkan", "other"};
		static constexpr const char* modes[] = {"normal", "record", "replay"};
		const Ticket& t = row.ticket;
		const bool api_call = row.event == Event::Present || row.event == Event::Maintenance;
		const bool image = row.event == Event::Present || row.event == Event::Skip;
		auto number = [&line](auto value, bool valid = true) {
			line += ',';
			if (valid)
			{
				char digits[32];
				line.append(digits, std::to_chars(digits, digits + sizeof(digits), value).ptr);
			}
		};
		auto word = [&line](const char* text) { line += ','; line += text; };
		auto time = [&](U64 ticks) {
			number(ticks, ticks != 0);
			number(Nanoseconds(ticks, hz), ticks != 0);
		};

		line += name;
		number(t.segment);
		number(t.source.segment, t.source.segment != 0);
		word(events[static_cast<unsigned>(row.event)]);
		number(t.source.v, t.source.v != 0);
		number(t.p, api_call && t.p != 0);
		word(apis[static_cast<unsigned>(t.api)]);
		word(row.event == Event::CPU ? modes[static_cast<unsigned>(row.mode)] : "");
		number(static_cast<int>(t.paused));
		for (uint32_t bit = Redraw; bit <= Label; bit <<= 1)
			number(static_cast<int>((t.flags & bit) != 0), image && (!(t.flags & Redraw) || bit <= Blank || bit == Label));
		word(reasons[static_cast<unsigned>(t.reason)]);
		number(hz);
		time(row.at);
		time(row.event == Event::CPU ? row.at : 0);
		time(row.event == Event::GS ? row.at : 0);
		time(api_call ? row.at : 0);
		time(row.after);
		number(row.result, api_call || t.reason == Reason::SubmitFailed);
		number(row.event == Event::LogEnd ? s_lost.load() : row.lost);
		line += '\n';
	}

	static std::atomic_bool s_io_error{false};

	void WriteRows(std::FILE* fp, std::string name, U64 hz)
	{
		std::string batch;
		batch.reserve(65536);
		batch += Header;
		for (;;)
		{
			const bool closing = s_closing.load();
			Row row{};
			while (batch.size() < 60000 && Pop(row))
				Append(batch, name, row, hz);
			const bool done = closing && s_head.load() == s_tail.load();
			if (done)
				Append(batch, name, {MakeTicket(), Event::LogEnd, Counter()}, hz);
			if (!batch.empty())
			{
				if (std::fwrite(batch.data(), 1, batch.size(), fp) != batch.size() || std::fflush(fp) != 0)
					s_io_error.store(true);
				batch.clear();
			}
			if (done)
				break;
			if (s_head.load() == s_tail.load())
				std::this_thread::sleep_for(std::chrono::milliseconds(40));
			else if (!s_ring[s_head.load() % Capacity].ready.load())
				std::this_thread::sleep_for(std::chrono::milliseconds(1));
		}
		if (std::fclose(fp) != 0)
			s_io_error.store(true);
	}

	void Close()
	{
		if (!s_session.exchange(0))
			return;
		while (s_writers.load() != 0)
			std::this_thread::yield();
		s_closing.store(true);
		s_worker.join();
		if (s_io_error.load())
			std::fputs("FrameTiming: CSV write error, incomplete log.\n", stderr);
	}

	void Abandon()
	{
		if (!s_pending.v)
			return;
		Ticket ticket = MakeTicket(s_pending);
		ticket.reason = Reason::Interrupted;
		Emit(ticket, Event::Abandoned);
		s_pending = {};
	}
} // namespace

uint64_t Nanoseconds(uint64_t ticks, uint64_t hz)
{
	// Same QPC origin and integer truncation as libobs. Avoid multiplying
	// the full uptime counter by 10^9. Remainder is below the QPC frequency.
	constexpr U64 billion = 1000000000;
	if (!hz)
		return 0;
	return (ticks / hz) * billion + ((ticks % hz) * billion) / hz;
}

void StartVM()
{
	s_pending = {};
	s_segment.fetch_add(1);
	s_paused.store(true);
	s_live.store(true);
}

void StopVM()
{
	s_live.store(false);
	Abandon();
	Close();
}

std::string Configure(bool logging, const std::string& directory)
{
	if (!logging)
	{
		Close();
		return {};
	}
	if (s_session.load() || !s_live.load())
		return {};
	const U64 hz = Frequency();
	if (!hz || hz > UINT64_MAX / 1000000000ULL)
		return {};
	const auto now = std::chrono::system_clock::now();
	const auto ms = std::chrono::duration_cast<std::chrono::milliseconds>(now.time_since_epoch()).count();
	const std::time_t seconds = static_cast<std::time_t>(ms / 1000);
	std::tm tm{};
#ifdef _WIN32
	localtime_s(&tm, &seconds);
	const unsigned pid = GetCurrentProcessId();
#else
	localtime_r(&seconds, &tm);
	const unsigned pid = static_cast<unsigned>(getpid());
#endif
	for (int i = 0; i < 1024; i++)
	{
		char name[112];
		std::snprintf(name, sizeof(name), "FrameTiming-%04d%02d%02d-%02d%02d%02d-%03d-%u-%llu",
			tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday, tm.tm_hour, tm.tm_min, tm.tm_sec,
			static_cast<int>(ms % 1000), pid, static_cast<unsigned long long>(++s_file_serial));
#ifdef _WIN32
		// Extended-length Win32 paths do not translate forward slashes.
		const std::string path = Path::Combine(directory, std::string(name) + ".csv");
		std::FILE* fp = FileSystem::OpenCFile(path.c_str(), "wbx");
#else
		const std::string path = directory + "/" + name + ".csv";
		std::FILE* fp = std::fopen(path.c_str(), "wbx");
#endif
		if (!fp)
		{
			if (errno == EEXIST)
				continue;
			return {};
		}
		s_closing.store(false);
		s_lost.store(0);
		s_io_error.store(false);
		s_worker = std::thread(WriteRows, fp, std::string(name), hz);
		s_session.store(s_file_serial);
		Emit(MakeTicket(), Event::LogStart);
		return path;
	}
	return {};
}

void Mark(Event event)
{
	if (event == Event::Pause || event == Event::Resume)
		s_paused.store(event == Event::Pause);
	if (event == Event::Reset || event == Event::LoadDone)
		Abandon();
	s_segment.fetch_add(1);
	Emit(MakeTicket(), event);
}

void VSync(Mode mode)
{
	Abandon();
	s_pending = {++s_v, s_segment.load()};
	Emit(MakeTicket(s_pending), Event::CPU, mode);
}

ID TakePacket()
{
	const ID id = s_pending;
	s_pending = {};
	Ticket t = MakeTicket(id);
	if (!id.v)
		t.reason = Reason::NoPacket;
	Emit(t, Event::Enqueue);
	return id;
}

void GSStart(ID id, bool registers_written)
{
	s_frame = MakeTicket(id);
	if (!id.v)
		s_frame.reason = Reason::NoPacket;
	if (registers_written)
		s_frame.flags |= RegistersWritten;
	Emit(s_frame, Event::GS);
}

ID Image(bool blank, bool idle, bool sprite)
{
	if (blank)
		s_frame.flags |= Blank;
	if (idle)
		s_frame.flags |= Idle;
	if (sprite)
		s_frame.flags |= SpriteBlit;
	return s_frame.source;
}

void BeginRedraw(ID id, bool blank)
{
	s_frame = MakeTicket(id);
	s_frame.flags = Redraw;
	if (blank)
		s_frame.flags |= Blank;
}

void SetSkip(Reason reason)
{
	s_frame.reason = reason;
}

void Skip(Reason fallback)
{
	if (s_frame.reason == Reason::None || s_frame.reason == Reason::NoPacket)
		s_frame.reason = fallback;
	s_frame.p = 0;
	Emit(s_frame, Event::Skip);
	Finish();
}

void SetAPI(API api)
{
	s_frame.api = api;
}

void Prepare()
{
	if (!s_live.load())
		return;
	if (s_frame.api == API::Other)
	{
		Skip(Reason::UnsupportedAPI);
		return;
	}
	// Provisional until the actual API call. A failed Vulkan submit cannot
	// consume a presentation number, even though ImGui already built the label.
	s_frame.p = s_p + 1;
}

const Ticket& Current()
{
	return s_frame;
}

void MarkLabel()
{
	s_frame.flags |= Label;
}

PacingNotice MarkPacing()
{
	s_frame.flags |= Pacing;
	return s_pacing.notice.p ? s_pacing.Visible(s_frame, Counter(), PacingFrequency()) : PacingNotice{};
}

void Finish()
{
	s_frame = {};
}

Ticket Maintenance(API api)
{
	Ticket t = MakeTicket();
	t.api = api;
	if (s_live.load())
		t.p = s_p + 1;
	return t;
}

void SubmissionFailed(const Ticket& ticket, int32_t result)
{
	Ticket t = ticket;
	t.p = 0;
	t.flags &= ~Label;
	t.reason = Reason::SubmitFailed;
	if (t.session)
		Push({t, Event::Skip, Counter(), 0, result});
}

uint64_t Before(const Ticket& ticket)
{
	if (ticket.p)
		s_p = ticket.p;
	return (ticket.session || (ticket.flags & Pacing)) ? Counter() : 0;
}

void After(const Ticket& ticket, uint64_t before, int32_t result)
{
	const U64 after = ticket.session ? Counter() : 0;
	if (ticket.flags & Pacing)
		s_pacing.Observe(ticket, before, PacingFrequency());
	if (!ticket.session)
		return;
	const bool image = ticket.reason == Reason::NoPacket || ticket.source.v || (ticket.flags & Redraw);
	Push({ticket, image ? Event::Present : Event::Maintenance, before, after, result});
}
} // namespace FrameTiming

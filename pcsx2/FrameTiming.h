// SPDX-License-Identifier: GPL-3.0+
#pragma once

#include <cstdint>
#include <string>

namespace FrameTiming
{
	// Diagnostic state is never serialized. V and P remain monotonic across VM resets.
	struct ID
	{
		uint64_t v = 0;
		uint32_t segment = 0;
	};

	enum class API : uint8_t { Unknown, DX11, Vulkan, Other };
	enum class Mode : uint8_t { Normal, Recording, Replay };
	enum class Event : uint8_t
	{
		LogStart, LogEnd, Pause, Resume, Reset, LoadBegin, LoadDone, LoadFailed, Loop,
		CPU, Enqueue, GS, Present, Skip, Maintenance, Abandoned
	};
	enum class Reason : uint8_t
	{
		None, Duplicate, Throttle, NoSurface, FullscreenLost, SurfaceLost, AcquireFailed,
		DeviceLost, BackendSkip, SubmitFailed, UnsupportedAPI, NoPacket, Interrupted, RenderPassFailed
	};
	enum Flag : uint32_t
	{
		Redraw = 1, Blank = 2, Idle = 4, RegistersWritten = 8, SpriteBlit = 16, Label = 32, Pacing = 64
	};

	struct PacingNotice
	{
		uint64_t p = 0;
		uint64_t v_step = 0;
		double interval_ms = 0;
	};

	struct Ticket
	{
		ID source;
		uint64_t p = 0;
		uint64_t session = 0;
		uint32_t segment = 0;
		uint32_t flags = 0;
		API api = API::Unknown;
		Reason reason = Reason::None;
		bool paused = false;
	};

	// VM/CPU thread. A new file is opened for every logging interval.
	void StartVM();
	void StopVM();
	std::string Configure(bool logging, const std::string& directory);
	void Mark(Event event);
	void VSync(Mode mode);
	ID TakePacket();

	// GS thread. The MTGS packet, never the latest EE state, identifies the image.
	void GSStart(ID id, bool registers_written);
	ID Image(bool blank, bool idle, bool sprite);
	void BeginRedraw(ID id, bool blank);
	void SetSkip(Reason reason);
	void Skip(Reason fallback);
	void SetAPI(API api);
	void Prepare();
	const Ticket& Current();
	void MarkLabel();
	PacingNotice MarkPacing();
	void Finish();
	Ticket Maintenance(API api);
	void SubmissionFailed(const Ticket& ticket, int32_t result);
	uint64_t Before(const Ticket& ticket);
	void After(const Ticket& ticket, uint64_t before, int32_t result);
	uint64_t Nanoseconds(uint64_t ticks, uint64_t frequency);
}

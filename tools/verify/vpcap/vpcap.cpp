// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * vpcap - record what arrives at a DeckLink card's inputs, exactly as the
 * card hands it over, with what the card says about every frame.
 *
 *   vpcap list
 *       the card's inputs, as JSON
 *   vpcap capture -d 0,1 -o DIR (-n FRAMES | -t SECONDS) [options]
 *       record those inputs at once; for input N it writes
 *         DIR/inN.json      what was recorded (below)
 *         DIR/inN.sK.raw    the frames of segment K, one after another
 *
 *   options:
 *     --wait SECONDS   give up when an input has no picture for this long
 *                      before its first frame (default 20)
 *     --rows A:B       keep only lines A to B-1 of every frame (a long run
 *                      that only reads the frame stamp need not keep 4K frames)
 *     --edid LIST      what the input's EDID offers while recording: any of
 *                      sdr,pq,hlg (default: the card's own EDID, untouched)
 *     --buffer-mb N    memory for frames waiting to be written (default 6000);
 *                      a frame that finds it full is not stored, and counted
 *
 * The card follows the signal: the mode and the pixel format are whatever the
 * source sends (YCbCr 4:2:2 is stored as v210, 10-bit; RGB as R12B, r210 or
 * BGRA by its depth). A segment is a run of frames of one size and format; a
 * mode change starts the next segment.
 *
 * inN.json: {"input", "device", "segments": [{file, width, height, row_bytes,
 * row_first, rows, pixel_format, mode, frame_bytes}], "frames": [[segment,
 * hardware_ns, duration_ns, stream_ns, flags, colorspace, hdr]], "hdr": [...],
 * "events": [...], "not_stored", "no_signal_frames"}. hardware_ns is the
 * card's reference clock at the frame; hdr indexes the "hdr" list (-1 = the
 * frame carried no HDR metadata).
 */
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <csignal>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "DeckLinkAPI.h"
#include "DeckLinkAPIVersion.h"

static std::atomic<bool> g_stop{false};
static void on_signal(int) { g_stop = true; }

static std::string fourcc(uint32_t v)
{
	char s[5] = {char(v >> 24), char(v >> 16), char(v >> 8), char(v), 0};
	for (int i = 0; i < 4; i++)
		if (s[i] < 32 || s[i] > 126) s[i] = '?';
	return s;
}

static std::string json_str(const char *s)
{
	std::string o = "\"";
	for (; s && *s; s++) {
		if (*s == '"' || *s == '\\') { o += '\\'; o += *s; }
		else if ((unsigned char)*s < 32) o += ' ';
		else o += *s;
	}
	return o + "\"";
}

static std::string fmt(const char *f, ...)
{
	char b[1024];
	va_list ap;
	va_start(ap, f);
	vsnprintf(b, sizeof b, f, ap);
	va_end(ap);
	return b;
}

struct Device {
	IDeckLink *dl = nullptr;
	std::string name, model;
	int64_t persistent_id = 0, sub_index = 0;
	bool has_input = false, hdr_metadata = false, format_detection = false;
};

static std::vector<Device> find_devices()
{
	std::vector<Device> out;
	IDeckLinkIterator *it = CreateDeckLinkIteratorInstance();
	if (!it) {
		fprintf(stderr, "vpcap: no DeckLink driver (libDeckLinkAPI.so from Blackmagic's Desktop Video is not installed)\n");
		exit(2);
	}
	IDeckLink *dl;
	while (it->Next(&dl) == S_OK) {
		Device d;
		d.dl = dl;
		const char *s = nullptr;
		if (dl->GetDisplayName(&s) == S_OK && s) { d.name = s; free((void *)s); }
		s = nullptr;
		if (dl->GetModelName(&s) == S_OK && s) { d.model = s; free((void *)s); }
		IDeckLinkProfileAttributes *at = nullptr;
		if (dl->QueryInterface(IID_IDeckLinkProfileAttributes, (void **)&at) == S_OK) {
			at->GetInt(BMDDeckLinkPersistentID, &d.persistent_id);
			at->GetInt(BMDDeckLinkSubDeviceIndex, &d.sub_index);
			at->GetFlag(BMDDeckLinkSupportsHDRMetadata, &d.hdr_metadata);
			at->GetFlag(BMDDeckLinkSupportsInputFormatDetection, &d.format_detection);
			at->Release();
		}
		IDeckLinkInput *in = nullptr;
		if (dl->QueryInterface(IID_IDeckLinkInput, (void **)&in) == S_OK) { d.has_input = true; in->Release(); }
		out.push_back(d);
	}
	it->Release();
	return out;
}

static std::string device_json(const Device &d, int index)
{
	return fmt("{\"index\": %d, \"name\": %s, \"model\": %s, \"persistent_id\": %lld, \"sub_device\": %lld, "
	           "\"input\": %s, \"hdr_metadata\": %s, \"format_detection\": %s}",
	           index, json_str(d.name.c_str()).c_str(), json_str(d.model.c_str()).c_str(),
	           (long long)d.persistent_id, (long long)d.sub_index, d.has_input ? "true" : "false",
	           d.hdr_metadata ? "true" : "false", d.format_detection ? "true" : "false");
}

static int cmd_list()
{
	auto devs = find_devices();
	printf("{\"api\": %s, \"devices\": [", json_str(BLACKMAGIC_DECKLINK_API_VERSION_STRING).c_str());
	for (size_t i = 0; i < devs.size(); i++) {
		std::string extra;
		IDeckLinkStatus *st = nullptr;
		if (devs[i].dl->QueryInterface(IID_IDeckLinkStatus, (void **)&st) == S_OK) {
			bool locked = false;
			int64_t mode = 0;
			if (st->GetFlag(bmdDeckLinkStatusVideoInputSignalLocked, &locked) == S_OK)
				extra += fmt(", \"signal_locked\": %s", locked ? "true" : "false");
			if (st->GetInt(bmdDeckLinkStatusDetectedVideoInputMode, &mode) == S_OK)
				extra += fmt(", \"detected_mode\": %s", json_str(fourcc((uint32_t)mode).c_str()).c_str());
			st->Release();
		}
		std::string j = device_json(devs[i], (int)i);
		j.insert(j.size() - 1, extra);
		printf("%s%s", i ? ", " : "", j.c_str());
	}
	printf("]}\n");
	return 0;
}

struct FrameRec {
	int segment;
	long long hw_ns, dur_ns, stream_ns;
	uint32_t flags, colorspace;
	int hdr;
};

struct Segment {
	std::string file, mode;
	long width, height, row_bytes, row_first, rows;
	uint32_t pixel_format;
	FILE *f = nullptr;
};

struct Pending {
	int segment;
	std::vector<uint8_t> data;
};

struct Options {
	std::string dir;
	long long frames = 0;
	double seconds = 0, wait = 20;
	long row_a = 0, row_b = -1;
	long long edid = -1;
	long long buffer_bytes = 6000LL << 20;
};

static std::atomic<long long> g_buffered{0};

class Input : public IDeckLinkInputCallback {
public:
	Input(const Device &d, int index, const Options &o) : dev(d), index(index), opt(o) {}

	bool open()
	{
		if (dev.dl->QueryInterface(IID_IDeckLinkInput, (void **)&in) != S_OK) {
			fprintf(stderr, "vpcap: device %d (%s) has no input\n", index, dev.name.c_str());
			return false;
		}
		if (opt.edid >= 0) {
			if (dev.dl->QueryInterface(IID_IDeckLinkHDMIInputEDID, (void **)&edid) != S_OK) {
				fprintf(stderr, "vpcap: device %d: its EDID cannot be set\n", index);
				return false;
			}
			if (edid->SetInt(bmdDeckLinkHDMIInputEDIDDynamicRange, opt.edid) != S_OK || edid->WriteToEDID() != S_OK) {
				fprintf(stderr, "vpcap: device %d: writing the EDID failed\n", index);
				return false;
			}
			event(fmt("{\"kind\": \"edid\", \"dynamic_range\": %lld}", opt.edid));
		}
		in->SetCallback(this);
		// any mode to begin with: format detection moves the input to what arrives
		HRESULT r = in->EnableVideoInput(bmdModeHD1080p5994, bmdFormat10BitYUV, bmdVideoInputEnableFormatDetection);
		if (r != S_OK) {
			fprintf(stderr, "vpcap: device %d: EnableVideoInput failed (0x%08x); is another program using it?\n", index, (unsigned)r);
			return false;
		}
		writer = std::thread([this] { write_loop(); });
		if (in->StartStreams() != S_OK) {
			fprintf(stderr, "vpcap: device %d: StartStreams failed\n", index);
			return false;
		}
		started = std::chrono::steady_clock::now();
		return true;
	}

	void close()
	{
		if (in) {
			in->StopStreams();
			in->DisableVideoInput();
			in->SetCallback(nullptr);
		}
		{
			std::lock_guard<std::mutex> l(mu);
			done = true;
		}
		cv.notify_all();
		if (writer.joinable()) writer.join();
		for (auto &s : segments)
			if (s.f) fclose(s.f);
		if (edid) edid->Release();
		if (in) in->Release();
		in = nullptr;
	}

	bool finished() const { return opt.frames > 0 && stored.load() >= opt.frames; }
	bool write_failed() const { return failed.load(); }
	long long stored_frames() const { return stored.load(); }
	bool timed_out() const
	{
		if (stored.load() > 0) return false;
		std::chrono::duration<double> d = std::chrono::steady_clock::now() - started;
		return d.count() > opt.wait;
	}

	bool write_sidecar()
	{
		std::string path = opt.dir + fmt("/in%d.json", index);
		FILE *f = fopen(path.c_str(), "w");
		if (!f) { perror(path.c_str()); return false; }
		std::lock_guard<std::mutex> l(mu);
		fprintf(f, "{\"input\": %d,\n \"device\": %s,\n \"time_scale\": 1000000000,\n \"segments\": [", index, device_json(dev, index).c_str());
		for (size_t i = 0; i < segments.size(); i++) {
			const Segment &s = segments[i];
			fprintf(f, "%s\n  {\"file\": %s, \"width\": %ld, \"height\": %ld, \"row_bytes\": %ld, \"row_first\": %ld, \"rows\": %ld, "
			        "\"pixel_format\": %s, \"mode\": %s, \"frame_bytes\": %ld}",
			        i ? "," : "", json_str(s.file.c_str()).c_str(), s.width, s.height, s.row_bytes, s.row_first, s.rows,
			        json_str(fourcc(s.pixel_format).c_str()).c_str(), json_str(s.mode.c_str()).c_str(), s.rows * s.row_bytes);
		}
		fprintf(f, "],\n \"hdr\": [");
		for (size_t i = 0; i < hdr.size(); i++) fprintf(f, "%s\n  %s", i ? "," : "", hdr[i].c_str());
		fprintf(f, "],\n \"events\": [");
		for (size_t i = 0; i < events.size(); i++) fprintf(f, "%s\n  %s", i ? "," : "", events[i].c_str());
		fprintf(f, "],\n \"not_stored\": %lld,\n \"no_signal_frames\": %lld,\n \"frames\": [", not_stored, no_signal);
		for (size_t i = 0; i < frames.size(); i++) {
			const FrameRec &r = frames[i];
			fprintf(f, "%s\n  [%d, %lld, %lld, %lld, %u, %s, %d]", i ? "," : "", r.segment, r.hw_ns, r.dur_ns, r.stream_ns,
			        r.flags, json_str(r.colorspace ? fourcc(r.colorspace).c_str() : "").c_str(), r.hdr);
		}
		fprintf(f, "]}\n");
		return fclose(f) == 0;
	}

	// IUnknown
	HRESULT QueryInterface(REFIID, LPVOID *ppv) override { *ppv = nullptr; return E_NOINTERFACE; }
	ULONG AddRef() override { return ++refs; }
	ULONG Release() override { return --refs; }

	HRESULT VideoInputFormatChanged(BMDVideoInputFormatChangedEvents ev, IDeckLinkDisplayMode *mode,
	                                BMDDetectedVideoInputFormatFlags flags) override
	{
		BMDPixelFormat pf = bmdFormat10BitYUV;
		if (flags & bmdDetectedVideoInputRGB444) {
			if (flags & bmdDetectedVideoInput12BitDepth) pf = bmdFormat12BitRGB;
			else if (flags & bmdDetectedVideoInput10BitDepth) pf = bmdFormat10BitRGB;
			else pf = bmdFormat8BitBGRA;
		}
		const char *n = nullptr;
		std::string name;
		if (mode->GetName(&n) == S_OK && n) { name = n; free((void *)n); }
		BMDTimeValue dur = 0;
		BMDTimeScale scale = 0;
		mode->GetFrameRate(&dur, &scale);
		{
			std::lock_guard<std::mutex> l(mu);
			mode_name = name;
			events.push_back(fmt("{\"kind\": \"format\", \"after_frames\": %zu, \"mode\": %s, \"mode_id\": %s, \"width\": %ld, \"height\": %ld, "
			                     "\"frame_duration\": %lld, \"time_scale\": %lld, \"changed\": %u, \"detected\": %u, \"pixel_format\": %s}",
			                     frames.size(), json_str(name.c_str()).c_str(), json_str(fourcc(mode->GetDisplayMode()).c_str()).c_str(),
			                     mode->GetWidth(), mode->GetHeight(), (long long)dur, (long long)scale, (unsigned)ev, (unsigned)flags,
			                     json_str(fourcc(pf).c_str()).c_str()));
		}
		in->StopStreams();
		HRESULT r = in->EnableVideoInput(mode->GetDisplayMode(), pf, bmdVideoInputEnableFormatDetection);
		if (r != S_OK) event(fmt("{\"kind\": \"error\", \"what\": \"EnableVideoInput\", \"result\": %u}", (unsigned)r));
		in->FlushStreams();
		in->StartStreams();
		return S_OK;
	}

	HRESULT VideoInputFrameArrived(IDeckLinkVideoInputFrame *frame, IDeckLinkAudioInputPacket *) override
	{
		if (!frame || g_stop || finished()) return S_OK;
		uint32_t flags = frame->GetFlags();
		if (flags & bmdFrameHasNoInputSource) {
			std::lock_guard<std::mutex> l(mu);
			no_signal++;
			return S_OK;
		}
		void *bytes = nullptr;
		if (frame->GetBytes(&bytes) != S_OK || !bytes) return S_OK;
		long w = frame->GetWidth(), h = frame->GetHeight(), rb = frame->GetRowBytes();
		uint32_t pf = frame->GetPixelFormat();
		long a = opt.row_a < h ? opt.row_a : 0;
		long b = (opt.row_b < 0 || opt.row_b > h) ? h : opt.row_b;
		if (b <= a) { a = 0; b = h; }

		FrameRec rec{};
		BMDTimeValue t = 0, d = 0;
		if (frame->GetHardwareReferenceTimestamp(1000000000, &t, &d) == S_OK) { rec.hw_ns = t; rec.dur_ns = d; }
		if (frame->GetStreamTime(&t, &d, 1000000000) == S_OK) rec.stream_ns = t;
		rec.flags = flags;
		rec.hdr = -1;
		std::string meta;
		IDeckLinkVideoFrameMetadataExtensions *mx = nullptr;
		if (frame->QueryInterface(IID_IDeckLinkVideoFrameMetadataExtensions, (void **)&mx) == S_OK) {
			int64_t v = 0;
			if (mx->GetInt(bmdDeckLinkFrameMetadataColorspace, &v) == S_OK) rec.colorspace = (uint32_t)v;
			if (flags & bmdFrameContainsHDRMetadata) {
				static const struct { BMDDeckLinkFrameMetadataID id; const char *name; } fl[] = {
					{bmdDeckLinkFrameMetadataHDRDisplayPrimariesRedX, "red_x"}, {bmdDeckLinkFrameMetadataHDRDisplayPrimariesRedY, "red_y"},
					{bmdDeckLinkFrameMetadataHDRDisplayPrimariesGreenX, "green_x"}, {bmdDeckLinkFrameMetadataHDRDisplayPrimariesGreenY, "green_y"},
					{bmdDeckLinkFrameMetadataHDRDisplayPrimariesBlueX, "blue_x"}, {bmdDeckLinkFrameMetadataHDRDisplayPrimariesBlueY, "blue_y"},
					{bmdDeckLinkFrameMetadataHDRWhitePointX, "white_x"}, {bmdDeckLinkFrameMetadataHDRWhitePointY, "white_y"},
					{bmdDeckLinkFrameMetadataHDRMaxDisplayMasteringLuminance, "max_mastering"},
					{bmdDeckLinkFrameMetadataHDRMinDisplayMasteringLuminance, "min_mastering"},
					{bmdDeckLinkFrameMetadataHDRMaximumContentLightLevel, "max_cll"},
					{bmdDeckLinkFrameMetadataHDRMaximumFrameAverageLightLevel, "max_fall"}};
				meta = "{";
				if (mx->GetInt(bmdDeckLinkFrameMetadataHDRElectroOpticalTransferFunc, &v) == S_OK) meta += fmt("\"eotf\": %lld", (long long)v);
				for (auto &e : fl) {
					double x = 0;
					if (mx->GetFloat(e.id, &x) == S_OK) meta += fmt("%s\"%s\": %.6g", meta.size() > 1 ? ", " : "", e.name, x);
				}
				meta += "}";
			}
			mx->Release();
		}

		size_t n = (size_t)(b - a) * rb;
		Pending p;
		{
			std::lock_guard<std::mutex> l(mu);
			if (g_buffered.load() + (long long)n > opt.buffer_bytes) { not_stored++; return S_OK; }
			if (segments.empty() || segments.back().width != w || segments.back().height != h ||
			    segments.back().row_bytes != rb || segments.back().pixel_format != pf) {
				Segment s;
				s.file = fmt("in%d.s%zu.raw", index, segments.size());
				s.mode = mode_name;
				s.width = w; s.height = h; s.row_bytes = rb; s.row_first = a; s.rows = b - a; s.pixel_format = pf;
				segments.push_back(s);
			}
			rec.segment = (int)segments.size() - 1;
			if (!meta.empty()) {
				if (hdr.empty() || hdr.back() != meta) hdr.push_back(meta);
				rec.hdr = (int)hdr.size() - 1;
			}
			frames.push_back(rec);
		}
		p.segment = rec.segment;
		p.data.assign((uint8_t *)bytes + a * rb, (uint8_t *)bytes + a * rb + n);
		g_buffered += (long long)n;
		{
			std::lock_guard<std::mutex> l(mu);
			queue.push_back(std::move(p));
		}
		stored++;
		cv.notify_one();
		return S_OK;
	}

private:
	void event(const std::string &e)
	{
		std::lock_guard<std::mutex> l(mu);
		events.push_back(e);
	}

	void write_loop()
	{
		for (;;) {
			Pending p;
			FILE *f;
			{
				std::unique_lock<std::mutex> l(mu);
				cv.wait(l, [this] { return done || !queue.empty(); });
				if (queue.empty()) return;
				p = std::move(queue.front());
				queue.pop_front();
				Segment &s = segments[p.segment];
				if (!s.f) {
					s.f = fopen((opt.dir + "/" + s.file).c_str(), "wb");
					if (!s.f) { perror(s.file.c_str()); failed = true; }
				}
				f = s.f;
			}
			if (f && fwrite(p.data.data(), 1, p.data.size(), f) != p.data.size()) {
				if (!failed.exchange(true)) perror("vpcap: write");
			}
			g_buffered -= (long long)p.data.size();
		}
	}

	Device dev;
	int index;
	Options opt;
	IDeckLinkInput *in = nullptr;
	IDeckLinkHDMIInputEDID *edid = nullptr;
	std::atomic<ULONG> refs{1};
	std::mutex mu;
	std::condition_variable cv;
	std::deque<Pending> queue;
	std::thread writer;
	bool done = false;
	std::atomic<bool> failed{false};
	std::atomic<long long> stored{0};
	long long not_stored = 0, no_signal = 0;
	std::string mode_name;
	std::vector<Segment> segments;
	std::vector<FrameRec> frames;
	std::vector<std::string> hdr, events;
	std::chrono::steady_clock::time_point started;
};

static int usage()
{
	fprintf(stderr,
	        "usage: vpcap list\n"
	        "       vpcap capture -d INPUT[,INPUT...] -o DIR (-n FRAMES | -t SECONDS)\n"
	        "                     [--wait SECONDS] [--rows A:B] [--edid sdr,pq,hlg] [--buffer-mb N]\n");
	return 64;
}

static int cmd_capture(int argc, char **argv)
{
	Options opt;
	std::vector<int> want;
	for (int i = 0; i < argc; i++) {
		std::string a = argv[i];
		const char *v = i + 1 < argc ? argv[i + 1] : nullptr;
		if (a == "-d" && v) {
			for (char *t = strtok(argv[++i], ","); t; t = strtok(nullptr, ",")) want.push_back(atoi(t));
		} else if (a == "-o" && v) { opt.dir = argv[++i]; }
		else if (a == "-n" && v) { opt.frames = atoll(argv[++i]); }
		else if (a == "-t" && v) { opt.seconds = atof(argv[++i]); }
		else if (a == "--wait" && v) { opt.wait = atof(argv[++i]); }
		else if (a == "--buffer-mb" && v) { opt.buffer_bytes = atoll(argv[++i]) << 20; }
		else if (a == "--rows" && v) {
			if (sscanf(argv[++i], "%ld:%ld", &opt.row_a, &opt.row_b) != 2 || opt.row_a < 0 || opt.row_b <= opt.row_a) return usage();
		} else if (a == "--edid" && v) {
			opt.edid = 0;
			for (char *t = strtok(argv[++i], ","); t; t = strtok(nullptr, ",")) {
				if (!strcmp(t, "sdr")) opt.edid |= bmdDynamicRangeSDR;
				else if (!strcmp(t, "pq")) opt.edid |= bmdDynamicRangeHDRStaticPQ;
				else if (!strcmp(t, "hlg")) opt.edid |= bmdDynamicRangeHDRStaticHLG;
				else return usage();
			}
		} else return usage();
	}
	if (want.empty() || opt.dir.empty() || (opt.frames <= 0 && opt.seconds <= 0)) return usage();

	auto devs = find_devices();
	std::vector<std::unique_ptr<Input>> inputs;
	for (int w : want) {
		if (w < 0 || w >= (int)devs.size()) {
			fprintf(stderr, "vpcap: no input %d (the card has %zu)\n", w, devs.size());
			return 2;
		}
		inputs.emplace_back(new Input(devs[w], w, opt));
	}
	signal(SIGINT, on_signal);
	signal(SIGTERM, on_signal);
	int rc = 0;
	for (auto &in : inputs)
		if (!in->open()) { rc = 2; g_stop = true; }

	auto t0 = std::chrono::steady_clock::now();
	while (!g_stop) {
		std::this_thread::sleep_for(std::chrono::milliseconds(20));
		bool all = opt.frames > 0;
		for (auto &in : inputs) {
			if (!in->finished()) all = false;
			if (in->write_failed()) { rc = 3; g_stop = true; }
			if (in->timed_out()) {
				fprintf(stderr, "vpcap: an input had no picture for %.0f s\n", opt.wait);
				rc = 4;
				g_stop = true;
			}
		}
		if (all) break;
		std::chrono::duration<double> el = std::chrono::steady_clock::now() - t0;
		if (opt.seconds > 0 && el.count() >= opt.seconds) break;
	}
	for (auto &in : inputs) in->close();
	for (auto &in : inputs) {
		if (!in->write_sidecar()) rc = rc ? rc : 3;
		if (in->write_failed()) rc = rc ? rc : 3;
	}
	printf("{\"result\": %d, \"frames\": [", rc);
	for (size_t i = 0; i < inputs.size(); i++) printf("%s%lld", i ? ", " : "", inputs[i]->stored_frames());
	printf("]}\n");
	return rc;
}

int main(int argc, char **argv)
{
	if (argc >= 2 && !strcmp(argv[1], "list")) return cmd_list();
	if (argc >= 2 && !strcmp(argv[1], "capture")) return cmd_capture(argc - 2, argv + 2);
	return usage();
}

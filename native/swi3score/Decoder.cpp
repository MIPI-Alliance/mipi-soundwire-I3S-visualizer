// SWI3S streaming decoder (PHY1, PHY2, PHY3). See Decoder.h.

#include "Decoder.h"
#include "CColumnDetector.h"
#include "CDataPort.h"
#include "CFlowControlPort.h"
#include "C8b10bDecoder.h"
#include "CNrzsDecoder.h"
#include "CRegisterModel.h"
#include "CCommandTransportParser.h"
#include "SwI3sProtocolDefs.h"
#include "TransitionSampleSource.h"   // concrete source: de-virtualize the hot stream loop
#include "DlvSampleSource.h"          // concrete DLV source: de-virtualize its stream loop too

#include <algorithm>   // std::upper_bound (windowed checkpoint lookup), std::any_of,
                       // std::stable_sort / std::min (restart points)
#include <climits>   // LLONG_MAX (manual-SSP period cap)
#include <cstdio>    // std::snprintf (the low-rate guess)
#include <cmath>
#include <stdexcept>

namespace swi3score {

// Rows without a CRC-valid command phase before command confidence is lost and we
// declare the framing stale (re-hunt the comma, see resync()). This is
// the spec's device command-confidence limit: a peripheral falls off the bus after
// 8192 Rows with no valid command addressed to it, and the Manager must issue a Ping
// at least every 4096 Rows ({ASW2601}) to hold it. Counted in Rows (not UIs), so the
// limit is geometry-independent. Below this, a command-sparse audio stretch is healthy,
// not stale, so we must NOT re-hunt (which would disturb the continuously-anchored
// payload engine).
static const std::int64_t kCommandConfidenceRows = 8192;
// The Manager's Ping interval ({ASW2601}: a Ping at least every 4096 Rows), from the start
// Row of one command to the next's (mPingWatch).
static const std::int64_t kPingIntervalRows = 4096;

// UIs buffered to measure the UI rate and auto-detect the column count. Must be
// large enough to contain >= 2 command phases even when traffic is sparse and
// the column count is high (few rows per UI): a high-rate 8-column capture can
// space commands ~30k UIs apart. The buffer is a few MB.
static const int kDetectWindow = 262144;
// The fewest rows a window after a clock pause needs to say whether the bus carried on in
// phase (Decoder::resumeAt): fewer, and it decodes on in the current framing.
static const int kResumeMinRows = 64;

// DLV uses a MUCH smaller leading window: its column count is snoop-driven (forced
// from the Safe-Lock geometry, then pushed by each commit), so it needs no blind
// column detection — only a brief window to seed the UI-rate measurement. The
// recovered-clock source changes its UI spacing at a commit (the PLL divider changes
// while the row reference stays constant), applied via SetColumns DURING the feed, so
// the commit must stay in the LIVE stream, where SetColumns takes effect on the very
// next UI: a window buffered past it would replay the operational region at the
// Safe-Lock cadence. Sized well under the Safe-Lock region (thousands of rows).
static const int kDlvDetectWindow = 1024;

// Sliding window (in UIs) over which the UI/clock rate is continuously re-measured
// in feed(). The clock rate can change mid-capture without a column-count change
// (a cold-start slow preamble speeding up to operational rate), which the resync
// watchdog won't catch — so re-derive the reported rate every window and adopt it
// when it drifts >kRateDriftFrac. Small enough to track a change within a few k
// UIs, large enough to average out per-UI jitter.
static const std::int64_t kRateWindowUis  = 8192;
static const double kRateDriftFrac  = 0.02;   // 2% change -> adopt the new rate

// Enabled bus rows between payload-engine transport-phase checkpoints (see
// bitSamplesInWindow). A checkpoint is also taken at every transport event, enabled or
// not, so a windowed re-decode fast-forwards the schedule at most this many rows
// regardless of how far the window is from the last commit/SSP. Small enough that the fast-forward is a few
// hundred k cheap integer clock_ticks; large enough that the checkpoints stay a few MB
// even on a 300M-UI capture (one snapshot per port is ~15 ints).
static const std::int64_t kCheckpointRows = 4096;

// Upper bound on the audio-output capacity run() reserves up front, in bytes. The
// reservation is one record per bus row capped here; a stream that decodes more grows
// the vector geometrically past it.
static const std::size_t kAudioReserveBytes = std::size_t(64) << 20;

void classifySymbol(const C8b10bDecoder::Symbol& sym, int& kind, int& value)
{
    const int tok = C8b10bDecoder::RobustToken(sym.raw);
    if (sym.raw == 0x3FF)                { kind = 5; value = -1; }   // NO_RESPONSE (undriven all-ones)
    else if (sym.isComma)                { kind = 1; value = -1; }
    else if (tok >= 0)                   { kind = 2; value = tok; }
    else if (sym.valid && sym.isControl) { kind = 4; value = sym.byte; }
    else if (sym.valid)                  { kind = 3; value = sym.byte; }
    else                                 { kind = 0; value = -1; }
}

std::vector<SymbolRec> decodeSymbols(ISampleSource& src, int columnCount,
                                     int maxSymbols, std::uint64_t startUi,
                                     std::uint64_t rowOriginUi, std::int64_t rowBase,
                                     std::uint64_t endUi, bool dlv, int cdsColumn,
                                     const std::vector<int>& hubDepths)
{
    std::vector<SymbolRec> out;
    // A command parser carrying the depths runs beside the symbol decoder and drives its
    // framing as the decode frames the bits: a hub-delay gap bit frames no symbol and the
    // next symbol starts after the gap, and inside a Manager Packet or a ReadData delivery
    // a K.28.7 bit pattern does not re-frame. Between phases the symbol decoder keeps its
    // framing, so the idle symbols show. Only the first kMaxPeripherals depths reach the
    // parser, which reads a negative one as 0.
    int depths[swi3s::kMaxPeripherals] = {0};
    for (int i = 0; i < swi3s::kMaxPeripherals && i < (int)hubDepths.size(); ++i)
        depths[i] = hubDepths[i];
    CCommandTransportParser parser;
    parser.SetHubDepths(depths);
    if (columnCount < swi3s::kMinColumnCount) columnCount = swi3s::kColdStartColumnCount;
    const bool segMode = (rowOriginUi != ~0ull);   // explicit segment row origin
    // DLV reads the CDS at Column `cdsColumn` (§12.1.10.1) as a PLAIN-NRZ bit — the sampled
    // level IS the bit; there is no NRZS reference to maintain. FBCSE reads NRZS at Column 0.
    const int cdsCol = dlv ? cdsColumn : swi3s::kCdsColumn;

    bool rising = false, dataHigh = false;
    std::uint64_t sn = 0;
    CNrzsDecoder nrzs;
    int column = 0;
    std::uint64_t curUi = 0;          // absolute source UI of the UI fetched below

    if (startUi > 0 && src.CanSeek()) {
        // Windowed re-decode: seek to the UI before the window so its level
        // seeds the NRZS reference, then decode from `startUi` (Column 0).
        src.Seek(startUi - 1);
        if (!src.NextUi(rising, dataHigh, sn)) return out;
        nrzs.Observe(dataHigh ? BIT_HIGH : BIT_LOW);
        curUi = startUi;              // the next NextUi() returns UI `startUi`
    } else {
        // From the start: align to the first rising edge; next UI is Column 0.
        bool aligned = false;
        while (src.NextUi(rising, dataHigh, sn)) {
            if (rising) { aligned = true; break; }
        }
        if (!aligned) return out;
        nrzs.Reset(BIT_LOW);
        curUi = src.UiIndex();        // Column 0 of Row 0 = the next UI's index
    }

    // Row origin: a symbol's row = rowBase + (symbolFirstBitUi - originUi)/columns.
    // In segment mode this anchors to the streaming decoder's Column 0; otherwise
    // rows count from this decode's own first Column 0 (== curUi here).
    const std::uint64_t originUi = segMode ? rowOriginUi : curUi;

    C8b10bDecoder dec;
    // Ring of the last <=10 CDS bits (sample, ui). A symbol always occupies the 10
    // bits ENDING at the bit that completes it, so its first bit is the oldest one
    // here — NOT wherever the previous symbol left off.
    std::deque<std::pair<std::uint64_t, std::uint64_t>> ring;

    while (src.NextUi(rising, dataHigh, sn)) {
        // Stop at the segment boundary: past it the bus may run at a different
        // width, and continuing with THIS segment's framing would mis-decode (and
        // send the comma hunt racing far into the next region, reporting runaway
        // rows). endUi == 0 means "no cap" (the last/only segment).
        if (endUi && curUi >= endUi) break;
        BitState level = dataHigh ? BIT_HIGH : BIT_LOW;
        if (column == cdsCol) {
            bool bit = dlv ? (level == BIT_HIGH) : nrzs.Decode(level);   // DLV: level IS the bit
            // A hub-delay gap bit belongs to no symbol: the next symbol starts after it.
            const bool gap = parser.InHubGap();
            if (gap) ring.clear();
            else ring.emplace_back(sn, curUi);
            if (static_cast<int>(ring.size()) > swi3s::kSymbolBits) ring.pop_front();
            dec.SetFramingLocked(parser.FramingLocked());
            parser.PushCdsBit(bit, sn);
            C8b10bDecoder::Symbol sym;
            bool got = false;
            if (!gap) got = dec.PushBit(bit, sym);
            else if (!parser.InHubGap()) dec.ResyncSymbolPhase();
            // Require a FULL ring before stamping a symbol: it occupies kSymbolBits
            // real CDS bits, so its first bit is ring.front(). Right after a fresh or
            // seeked start the ring (and the 8b10b shift window) isn't full yet, so the
            // first "comma" can be matched partly against the decoder's zero-init
            // padding -- emitting it would both invent a spurious comma and back-date
            // its start/row to a bit too new. Skip it; the next real symbol arrives
            // with a full ring and a correct front().
            if (got && static_cast<int>(ring.size()) == swi3s::kSymbolBits) {
                SymbolRec r;
                r.startSample = ring.front().first;     // first of the symbol's 10 bits
                r.endSample = sn;
                std::uint64_t symUi = ring.front().second;
                // Signed floor division: on a windowed/seeked re-decode a symbol's
                // first-bit UI can precede originUi, and that symbol's row is the one
                // before rowBase it starts in (an unsigned difference would wrap).
                std::int64_t dRow = (symUi >= originUi)
                    ? static_cast<std::int64_t>((symUi - originUi) / columnCount)
                    : -static_cast<std::int64_t>((originUi - symUi + columnCount - 1) / columnCount);
                r.row = rowBase + dRow;
                r.raw = sym.raw;
                r.aligned = sym.aligned;
                classifySymbol(sym, r.kind, r.value);
                out.push_back(r);
                if (maxSymbols > 0 && static_cast<int>(out.size()) >= maxSymbols) break;
            }
        } else {
            if (!dlv) nrzs.Observe(level);            // FBCSE keeps the NRZS reference; DLV has none
        }
        ++curUi;
        if (++column == columnCount) column = 0;
    }
    return out;
}

bool Decoder::changesRunningPortControl(const SwI3sCommand& cmd) const
{
    if (cmd.phase != swi3s::kPhaseWrite || cmd.opcode != swi3s::kOpWriteA32 ||
        !cmd.hasAddress || !cmd.DeviceMaskValid())
        return false;
    namespace r = swi3s::reg;
    const CRegisterModel& regs = sectionRegisters();
    for (std::size_t bi = 0; bi < cmd.data.size(); ++bi) {
        const U32 a = cmd.address + static_cast<U32>(bi);   // a write spans consecutive bytes
        if (!r::InDpBlock(a)) continue;
        const U32 off = r::DpOffsetOf(a);
        if (off != r::kDpSampleSizeGrouping && off != r::kDpScramDirMode &&
            off != r::kDpSkipNumLo && off != r::kDpSkipNumHi && off != r::kDpFlowMode)
            continue;
        const int dp = r::DpIndexOf(a);
        for (int dev = 0; dev < swi3s::kMaxPeripherals; ++dev) {
            if (!(cmd.deviceMask & (1u << dev))) continue;
            if (regs.PortRunning(dev, dp) && regs.Current(dev, a) != cmd.data[bi])
                return true;
        }
    }
    return false;
}

bool Decoder::writesReadOnly(const SwI3sCommand& cmd)
{
    if (cmd.phase != swi3s::kPhaseWrite || cmd.opcode != swi3s::kOpWriteA32 ||
        !cmd.hasAddress || !cmd.DeviceMaskValid())
        return false;
    for (std::size_t bi = 0; bi < cmd.data.size(); ++bi)
        if (CRegisterModel::IsReadOnly(cmd.address + static_cast<U32>(bi))) return true;
    return false;
}

int Decoder::firstSelectedDevice(std::uint16_t mask)
{
    for (int i = 0; i < swi3s::kMaxPeripherals; ++i)
        if (mask & (1u << i)) return i;
    return 0;
}

// ---- windowed bit-sample reconstruction (see bitSamplesInWindow / Decoder.h) ----

void Decoder::recordReconfig(std::uint64_t ui, int startColumn, bool preservePhase)
{
    // A new config epoch (a copy of the config the engine was just Configure()d with)
    // + the event that re-applies it. Kept per-Configure (not deduped): reconfigures
    // are rare (one per confirmed commit / CSV start), so the extra copies are cheap.
    mConfigEpochs.push_back(mConfig);
    mCurrentEpoch = static_cast<int>(mConfigEpochs.size()) - 1;
    TransportEvent e;
    e.ui = ui; e.reconfigure = true; e.sync = false;
    e.epoch = mCurrentEpoch; e.startColumn = startColumn;
    e.preservePhase = preservePhase;   // replay via Reconfigure (keep survivor phase), not Configure
    mTransportEvents.push_back(e);
}

void Decoder::recordSync(std::uint64_t ui)
{
    TransportEvent e;
    e.ui = ui; e.reconfigure = false; e.sync = true;
    mTransportEvents.push_back(e);
}

void Decoder::snapshotCheckpoint(std::uint64_t ui)
{
    if (mCurrentEpoch < 0) return;
    Checkpoint cp;
    cp.ui = ui;
    cp.epoch = mCurrentEpoch;
    cp.startColumn = mEngine.StartColumn();
    cp.ports = mEngine.SaveState();
    cp.descramblers = mEngine.SaveDescramblers();
    mCheckpoints.push_back(std::move(cp));
}

std::vector<std::pair<std::uint64_t, std::vector<CPayloadEngine::PortDescramblers>>>
Decoder::checkpointDescramblers() const
{
    std::vector<std::pair<std::uint64_t, std::vector<CPayloadEngine::PortDescramblers>>> out;
    for (const Checkpoint& cp : mCheckpoints) {
        if (cp.epoch < 0 || cp.epoch >= static_cast<int>(mConfigEpochs.size())) continue;
        CPayloadEngine engine;
        engine.RestoreState(mConfigEpochs[cp.epoch], cp.startColumn, cp.ports, &cp.descramblers);
        out.emplace_back(cp.ui, engine.SaveDescramblers());
    }
    return out;
}

void Decoder::applyTransportEvent(CPayloadEngine& engine, const TransportEvent& e,
                                  const std::vector<SwI3sConfig>& epochs)
{
    if (e.reconfigure && e.epoch >= 0 && e.epoch < static_cast<int>(epochs.size())) {
        if (e.preservePhase) {
            // DSCR / immediate single-ranked write: the live decode kept the surviving
            // ports' interval phase via Reconfigure (no start-column re-anchor), so the
            // replay must too — a full Configure here would reset row_in_interval to 0
            // and misplace an Interval>1 survivor's sample-point markers for the window.
            engine.Reconfigure(epochs[e.epoch]);
        } else {
            engine.SetStartColumn(e.startColumn);
            engine.Configure(epochs[e.epoch]);
        }
    }
    if (e.sync && engine.Enabled()) engine.SyncToSSP();
}

std::vector<BitSample> Decoder::bitSamplesInWindow(std::uint64_t startUi, std::uint64_t endUi)
{
    std::vector<BitSample> out;
    if (endUi < startUi || mTransportEvents.empty() || !mSrc.CanSeek()) return out;
    // A window that starts past the capture's last UI holds no bit.
    if (startUi > std::max<std::uint64_t>(mTotalUis, mProgressUis)) return out;

    // The replay starts from the latest checkpoint at or before startUi; with none, from an
    // idle engine at the first transport event.
    CPayloadEngine engine;
    std::uint64_t ui = std::min(startUi, mTransportEvents.front().ui);
    std::size_t nextEv = 0;
    auto it = std::upper_bound(mCheckpoints.begin(), mCheckpoints.end(), startUi,
        [](std::uint64_t v, const Checkpoint& c) { return v < c.ui; });
    if (it != mCheckpoints.begin()) {
        const Checkpoint& cp = *(it - 1);
        engine.RestoreState(mConfigEpochs[cp.epoch], cp.startColumn, cp.ports, &cp.descramblers);
        ui = cp.ui;
        // Events at or before the checkpoint's UI are already in the restored state.
        while (nextEv < mTransportEvents.size() && mTransportEvents[nextEv].ui <= cp.ui) ++nextEv;
    }

    std::vector<AudioSample> scratch;   // discarded (schedule-only fast-forward)

    // Fast-forward the schedule (no wire read) to the window start; an idle engine moves
    // straight to the next transport event.
    while (ui < startUi) {
        while (nextEv < mTransportEvents.size() && mTransportEvents[nextEv].ui == ui) {
            applyTransportEvent(engine, mTransportEvents[nextEv], mConfigEpochs);
            ++nextEv;
        }
        if (!engine.Enabled()) {
            ui = nextEv < mTransportEvents.size() ? std::min(startUi, mTransportEvents[nextEv].ui)
                                                  : startUi;
            continue;
        }
        engine.TickScheduleOnly();
        ++ui;
    }

    // Window: seek so the next NextUi() returns UI `startUi`, then tick reading the
    // wire and collecting each sampled data bit's position.
    mSrc.Seek(startUi);
    engine.SetCollectBits(true);
    bool rising = false, dataHigh = false;
    std::uint64_t sn = 0;
    while (ui <= endUi && mSrc.NextUi(rising, dataHigh, sn)) {
        while (nextEv < mTransportEvents.size() && mTransportEvents[nextEv].ui == ui) {
            applyTransportEvent(engine, mTransportEvents[nextEv], mConfigEpochs);
            ++nextEv;
        }
        engine.Tick(dataHigh, sn, scratch);
        ++ui;
    }
    return engine.bitSamples();
}

void Decoder::updateRowRateFromCapture(int columnCount)
{
    if (mMeasuredUiRateHz > 0.0 && columnCount > 0)
        mConfig.RowRateKHz = (mMeasuredUiRateHz / columnCount) / 1000.0;
}

void Decoder::closeUiRateWindow()
{
    // Called once per closed window (kRateWindowUis UIs) from feed()'s inlined
    // accumulator. Compare the window's measured UI rate to the current one and
    // adopt it if it drifted (a real clock-rate change) — this catches a rate change
    // the column-count resync watchdog misses (rate changed, column count didn't),
    // e.g. a cold-start preamble at 1/4 the operational clock. Reporting-only.
    if (mRateWinLastSample > mRateWinFirstSample) {
        double avgUiSamples = static_cast<double>(mRateWinLastSample - mRateWinFirstSample)
                              / (mRateWinUiCount - 1);
        if (avgUiSamples > 0.0) {
            double rate = static_cast<double>(mSrc.SampleRateHz()) / avgUiSamples;
            if (mMeasuredUiRateHz <= 0.0 ||
                std::abs(rate - mMeasuredUiRateHz) > kRateDriftFrac * mMeasuredUiRateHz) {
                mMeasuredUiRateHz = rate;
                updateRowRateFromCapture(mColumnCount);   // keep reported row rate in step
            }
        }
    }
    mRateWinUiCount = 0;   // start a fresh window
}

void Decoder::applyScramblerOverrides()
{
    if (mSettings.scramblerOverrides.empty()) return;
    for (SwI3sDpConfig& d : mConfig.dps) {
        for (const auto& ov : mSettings.scramblerOverrides) {
            if (std::get<0>(ov) == d.deviceNum && std::get<1>(ov) == d.dpNumber)
                d.ScramblerEn = (std::get<2>(ov) != 0);
        }
    }
}

void Decoder::applyRegisterOverrides(CRegisterModel& regs, int sectionIndex) const
{
    if (mSettings.registerOverrides.empty()) return;
    for (const auto& ov : mSettings.registerOverrides) {
        if (std::get<0>(ov) != sectionIndex) continue;
        // Force only the addressed rank of this one register — never commit every
        // group (which would promote all OTHER staged _NEXT values to _CURR).
        regs.ForceOverride(std::get<1>(ov), std::get<2>(ov),
                           static_cast<U8>(std::get<3>(ov) & 0xFF));
    }
}

int Decoder::forcedColumnCount() const
{
    // The same bounds as forcedColumnsForSection, for the same reason: the count is a
    // modulus in the per-UI framing. Out of range reads as auto-detect (0).
    const int c = mSettings.forcedColumnCount;
    return (c >= swi3s::kMinColumnCount && c <= swi3s::kMaxColumnCount) ? c : 0;
}

int Decoder::forcedColumnsForSection(int sectionIndex) const
{
    // Bounds-check here rather than trusting the caller: the count reaches us from an
    // imported (unvalidated) config CSV via the UI, and an out-of-range width would be
    // used as a modulus in the per-UI framing (mColumn == mColumnCount never true for
    // <= 0 — the row would never wrap). Odd counts are NOT rejected: an even count is a
    // PHY2 rule, and this override also serves PHY1/PHY3.
    for (const auto& fc : mSettings.forcedColumnSections)
        if (fc.first == sectionIndex &&
            fc.second >= swi3s::kMinColumnCount && fc.second <= swi3s::kMaxColumnCount)
            return fc.second;
    return 0;
}

// The DLV CDS column at the start of a capture and after a Cold Start: the settings'
// CDS_HorizontalStart when it lies between Sync1 and Sync0 (1..columns-2), else the
// register's reset value.
static int dlvResetCdsColumn(int cdsHorizontalStart, int columns)
{
    SwI3sConfig at;
    at.CdsHorizontalStart = cdsHorizontalStart;
    return at.cdsColumn(columns, swi3s::kDlvCdsColumn);
}

// Do two configs have the same ENABLED-port set + geometry the payload engine cares
// about? Used to skip a reconfigure (and its config epoch) when a write didn't actually
// change anything — e.g. a single-ranked register rewritten with the same value.
static bool sameEnabledConfig(const SwI3sConfig& a, const SwI3sConfig& b)
{
    if (a.columnCount() != b.columnCount()) return false;
    if (a.SkippingDenominator != b.SkippingDenominator) return false;
    auto enabled = [](const SwI3sConfig& c) {
        std::vector<const SwI3sDpConfig*> v;
        for (const SwI3sDpConfig& d : c.dps)
            if (d.Enabled && d.numChannels() > 0) v.push_back(&d);
        return v;
    };
    std::vector<const SwI3sDpConfig*> va = enabled(a), vb = enabled(b);
    if (va.size() != vb.size()) return false;
    for (size_t i = 0; i < va.size(); ++i)
        if (!va[i]->sameTransport(*vb[i])) return false;
    return true;
}

bool Decoder::configureSection(int columnCount, int sectionIndex, bool preservePhase,
                               bool force, bool atCommit)
{
    SwI3sConfig candidate;
    bool buildOk = false;
    const ConfigSource source = sourceOf(sectionIndex, columnCount);
    const CRegisterModel& state = registersOf(source);
    if (source != ConfigSource::RegionCsv && mSettings.registerOverrides.empty()) {
        buildOk = state.BuildConfig(candidate);
    } else {
        // Fold section-scoped what-if overrides into a COPY of the section's register
        // state (never the live one — force-committing it would taint later real
        // commits). CRegisterModel holds only std::maps, so this is cheap
        // and only happens at (infrequent) reconfigure points. A RegionCsv section
        // starts from an empty model instead (see importedConfigSections).
        CRegisterModel snoop = source == ConfigSource::RegionCsv ? CRegisterModel() : state;
        applyRegisterOverrides(snoop, sectionIndex);
        buildOk = snoop.BuildConfig(candidate);
    }
    if (source == ConfigSource::WholeCsv) {
        // The manager's own ports are held in no bus register, so they run as the CSV states.
        for (const SwI3sDpConfig& d : mWholeCsv->dps)
            if (d.deviceNum < 0 && d.Enabled && d.numChannels() > 0) {
                candidate.dps.push_back(d);
                buildOk = true;
            }
    }
    if (source != ConfigSource::Wire) {
        candidate.markFromConfigCsv();
        // A whole CSV's state carries the capture's writes: a port whose FlowControl register
        // the capture writes holds its FlowControlDelay and FCP_ScramblerEn.
        if (source == ConfigSource::WholeCsv)
            for (SwI3sDpConfig& d : candidate.dps)
                if (d.deviceNum >= 0 &&
                    mRegisters.Written(d.deviceNum, swi3s::reg::DpAddr(d.dpNumber, swi3s::reg::kDpFlowMode)))
                    d.fcpUnknown = false;
        nameUncheckedPorts(candidate);
        const bool csvEnablesNone =
            source == ConfigSource::WholeCsv ? !mWholeCsv->anyAudioEnabled() : !buildOk;
        if (csvEnablesNone && !std::any_of(mGuesses.begin(), mGuesses.end(), [](const Guess& g) {
                return g.site == "csv-enables-no-port"; }))
            mGuesses.push_back({"csv-enables-no-port", 0, "the config CSV enables no data port",
                                ""});
    }
    // BuildConfig returns false when NO dataport is enabled. Before the engine is up that
    // just means "nothing to configure yet" — bail. But once ports are running, a false
    // result means the LAST enabled port was just disabled: reconfigure to an EMPTY port
    // set (drop it) rather than keeping the stale config.
    if (source == ConfigSource::Wire && buildOk) nameUnknownFields(candidate);
    if (!buildOk && !mEngine.Enabled()) { groundPorts(nullptr, candidate); return false; }
    candidate.NumColumns = columnCount - 1;
    candidate.RowRateKHz = mConfig.RowRateKHz;   // preserve capture-derived rate
    // The candidate is compared with the scrambler overrides applied, as mConfig holds
    // them. Skip if the effective config is unchanged — a single-ranked write that rewrote
    // a register with the same value, or a commit that changed no data port, must NOT
    // rebuild the ports or record a config epoch (which would desync the windowed
    // re-decode from the full collect).
    SwI3sConfig previous = std::move(mConfig);
    mConfig = std::move(candidate);
    applyScramblerOverrides();
    if (!force && mEngine.Enabled() && sameEnabledConfig(previous, mConfig)) {
        mConfig = std::move(previous);
        groundPorts(nullptr, mConfig);
        return false;
    }
    // A config CSV's port of more than one row per interval, configured before any Stream
    // Sync Point: a candidate for `ssp-phase`, which rowBoundary records if a row runs
    // before one.
    if (source != ConfigSource::Wire && !mSspSeen && !mSspPhaseSample &&
        std::any_of(mConfig.dps.begin(), mConfig.dps.end(), [this](const SwI3sDpConfig& d) {
            return d.Enabled && d.numChannels() > 0 && mConfig.patternRows(d) > 1; }))
        mSspPhaseCandidate = mLastFedSample;
    if (preservePhase) mEngine.Reconfigure(mConfig);   // DSCR: keep survivors' timing
    else               mEngine.Configure(mConfig, /*keepDrqHistory=*/atCommit);
    for (const SwI3sDpConfig& d : mConfig.dps)
        if (d.Enabled && d.numChannels() > 0)
            mRanEnabled.emplace(std::make_pair(d.deviceNum, d.dpNumber), mLastFedSample);
    groundPorts(&previous, mConfig);
    return true;
}

bool Decoder::importedSection(int section) const
{
    const auto& imported = mSettings.importedConfigSections;
    return std::find(imported.begin(), imported.end(), section) != imported.end();
}

const CRegisterModel& Decoder::registersOf(ConfigSource source) const
{
    return source == ConfigSource::WholeCsv ? mWholeCsvRegisters : mRegisters;
}

const CRegisterModel& Decoder::sectionRegisters() const
{
    return registersOf(sourceOf(static_cast<int>(mSegments.size()) - 1, mColumnCount));
}

ConfigSource Decoder::sourceOf(int section, int columns) const
{
    if (importedSection(section)) return ConfigSource::RegionCsv;
    if (mWholeCsv && columns == mWholeCsv->columnCount()) return ConfigSource::WholeCsv;
    return ConfigSource::Wire;
}

void Decoder::nameUncheckedPorts(const SwI3sConfig& cfg)
{
    for (const SwI3sDpConfig& d : cfg.dps)
        if (d.Enabled && d.numChannels() > 0 && d.drqEnabled() && d.fcpUnknown)
            nameUnknown(d, "a config CSV cannot carry its FlowControlDelay or FCP_ScramblerEn, so "
                           "its flow-control handshakes are not checked");
}

void Decoder::recordCommand(const SwI3sCommand& cmd)
{
    CommandRec r;
    r.command = cmd.CommandName();
    r.phase = cmd.PhaseName();
    r.headerValid = cmd.headerValid;
    r.deviceMask = cmd.deviceMask;
    r.hasManagerPacket = cmd.hasManagerPacket;
    r.packetLength = cmd.packetLength;
    r.opcode = cmd.opcode;
    r.hasAddress = cmd.hasAddress;
    r.address = cmd.address;
    r.data.assign(cmd.data.begin(), cmd.data.end());
    r.crcValid = cmd.crcValid;
    r.peripheralResponse = cmd.peripheralResponse;
    r.managerResponse = cmd.managerResponse;
    r.isCommit = cmd.isCommit;
    r.commitConfirmed = cmd.commitConfirmed;
    r.hasSyncPoint = cmd.hasSyncPoint;
    r.rowDelay = cmd.rowDelay;
    r.groupMask = cmd.groupMask;
    r.hasPingStatus = cmd.hasPingStatus;
    for (int i = 0; i < swi3s::kMaxPeripherals; ++i) {
        r.pingStatus[i] = cmd.pingStatus[i];
        if (cmd.crcValid && cmd.hasPingStatus && cmd.pingStatus[i] >= 0) mPinged.insert(i);
    }
    r.hasReadData = cmd.hasReadData;
    r.readData.assign(cmd.readData.begin(), cmd.readData.end());
    r.readDataCrcValid = cmd.readDataCrcValid;
    // Bus row + start sample of the command's SPM comma — the SAME row the CDS
    // symbol viewer shows for that comma, so the command table and symbol table
    // line up. The trail records (sample -> row) for every CDS bit; cmd.startSample
    // is the comma's LAST bit, and the comma (a kSymbolBits-long K.28.7) begins
    // kSymbolBits-1 CDS bits earlier. That earlier bit is the Row Sync Point (the
    // rising edge at the start of the row / Column 0), so report THAT as the
    // command's start — the cursor then lands on the row-sync rising edge and
    // start_sample matches the comma symbol's start_sample. Remember the bits we
    // pop so we can recover the first bit's sample. Falls back to the completion
    // row / last-bit sample if the start bit isn't in the trail (e.g. after resync).
    std::int64_t startRow = static_cast<std::int64_t>(mRowCounter);
    std::uint64_t startSample = cmd.startSample;
    std::deque<std::pair<std::uint64_t, std::int64_t>> popped;       // recent bits before the last
    while (!mCdsBitRows.empty() && mCdsBitRows.front().first < cmd.startSample) {
        popped.push_back(mCdsBitRows.front());
        if (static_cast<int>(popped.size()) > swi3s::kSymbolBits) popped.pop_front();
        mCdsBitRows.pop_front();
    }
    if (!mCdsBitRows.empty() && mCdsBitRows.front().first == cmd.startSample) {
        startRow = mCdsBitRows.front().second - (swi3s::kSymbolBits - 1);
        if (startRow < 0) startRow = 0;
        for (const auto& e : popped)                          // comma's first bit == the RSP
            if (e.second == startRow) { startSample = e.first; break; }
    }
    r.busRow = startRow;
    r.startSample = startSample;
    r.endSample = cmd.endSample;
    mCommands.push_back(std::move(r));
}

std::vector<GridCell> layoutGrid(const SwI3sConfig& cfg, int columnCount, int rows,
                                 bool dlv, int cdsColumn, int s0Width)
{
    std::vector<GridCell> out;
    if (rows <= 0) return out;   // no rows to lay out
    if (rows > kMaxGridRows) rows = kMaxGridRows;
    int cols = (columnCount > 0) ? columnCount : swi3s::kColdStartColumnCount;
    if (cols < swi3s::kMinColumnCount) cols = swi3s::kMinColumnCount;
    if (cols > swi3s::kMaxColumnCount) cols = swi3s::kMaxColumnCount;
    // CDS column: Column 0 for FBCSE; for DLV, whose Column 0 is Sync1 (S1) and last
    // column Sync0 (S0), the config's CDS_HorizontalStart, else `cdsColumn`. S0/S1 use the
    // grid-only system slot ints shared with grid_view.py (_S0=7, _S1=8).
    const int cdsCol = dlv ? cfg.cdsColumn(cols, cdsColumn) : swi3s::kCdsColumn;
    constexpr int kGridSlotS0 = 7, kGridSlotS1 = 8;
    // DLV: Sync0 is the last s0Cols columns, Sync1 Column 0 (see the header).
    const int s0Cols = std::clamp(s0Width, 1, std::max(1, cols - 2));
    auto isSync0 = [&](int c) { return dlv && c >= cols - s0Cols; };

    // Build a placement port per enabled data port.
    std::vector<CDataPort> ports;
    std::vector<int> portDp;
    std::vector<int> portDev;
    std::vector<bool> portScram;
    std::vector<int> portMode;
    // Parallel Flow Control Port per data port: the FCP places the DRQ slot (plus
    // its guard/tail) for RxControlled / Async ports, an independent bus source. Only
    // ticked for drq-enabled ports; the rest carry a default (never-emitting) FCP so
    // the vectors stay index-aligned with `ports`.
    std::vector<CFlowControlPort> fcps;
    std::vector<bool> portHasFcp;
    for (const SwI3sDpConfig& dc : cfg.dps) {
        if (dc.Enabled && dc.numChannels() > 0) {
            CDataPort p;
            p.Configure(dc, cols, cfg.SkippingDenominator);
            p.Initialize();
            // NOTE: do NOT call SyncToSSP() here. This is a config→grid layout
            // from row 0; SyncToSSP re-anchors a port to a mid-capture SSP and
            // resets the skipping accumulator, which shifts the skip phase away
            // from the visualizer model. Configure+Initialize is what the
            // placement cross-check harness uses.
            ports.push_back(p);
            portDp.push_back(dc.dpNumber >= 0 ? dc.dpNumber : (int)portDp.size());
            portDev.push_back(dc.deviceNum);
            portScram.push_back(dc.ScramblerEn);
            portMode.push_back(dc.PortMode);
            CFlowControlPort fcp;
            if (dc.drqEnabled()) {
                fcp.Configure(dc, cols);
                fcp.Initialize();
            }
            fcps.push_back(fcp);
            portHasFcp.push_back(dc.drqEnabled());
        }
    }

    // Per-port last data-bit identity, so wide-bit *held* replay columns (which
    // clock_tick reports with channel = -1, the held value being re-driven, not
    // re-sampled) carry the same channel/sample/bit as the bit they hold — the
    // grid renderer then merges and labels them like the visualizer.
    std::vector<int> lastCh(ports.size(), -1), lastSamp(ports.size(), 0), lastBit(ports.size(), 0);
    std::vector<DpEmit> emits(ports.size());   // reused each UI (fully overwritten below), not
    //                                            re-allocated per (row, col) — see the tick loop.
    // Each port's IntervalSkipped() read before its tick: the FCP's DRQ gate takes the skip of
    // the interval the UI is in, which the port's tick in an interval's last UI already
    // advances to the next interval's.
    std::vector<char> skipped(ports.size(), 0);
    out.reserve((size_t)rows * cols);
    for (int r = 0; r < rows; ++r) {
        for (int c = 0; c < cols; ++c) {
            bool isCds = (c == cdsCol);
            // Tick EVERY port each UI (incl. Column 0) to keep them in lockstep.
            for (size_t i = 0; i < ports.size(); ++i) {
                skipped[i] = ports[i].IntervalSkipped();
                emits[i] = ports[i].clock_tick();
            }
            if (dlv && (c == 0 || isSync0(c))) {
                // DLV framing: Sync1 opens the row at Column 0, Sync0 closes it at the
                // last column — full-height system cells (Manager-owned, device = -1).
                GridCell sc;
                sc.row = r; sc.col = c;
                sc.slot = (c == 0) ? kGridSlotS1 : kGridSlotS0;
                sc.isSource = true;
                out.push_back(sc);
            }
            if (isCds) {
                // Column 0 is the Control Data Stream — one full-height cell that
                // anchors the row count. We still run the data-emit loop below so
                // a misconfigured data port writing into Column 0 surfaces as an
                // overlapping cell (the clash detector flags it against the CDS,
                // matching the visualizer). Data ports normally start after it.
                GridCell cell;
                cell.row = r; cell.col = c; cell.isCds = true;
                out.push_back(cell);
            }
            // Multi-emit: push a cell for EVERY port that drives/samples this UI
            // (so a source + sink sharing the slot both appear). Empty UIs emit
            // nothing, keeping the grid sparse. Wide-bit occupancy follows direction: a
            // SOURCE drives every UI of a wide bit, a SINK samples only its last UI, so a
            // sink's DATA or TX_PRESENT bit has a cell on its sample point alone (as the
            // DRQ below, and as the visualizer places them).
            for (size_t i = 0; i < ports.size(); ++i) {
                const DpEmit& e = emits[i];
                if (e.slot == SwI3sSlot::Empty) continue;
                if (e.slot == SwI3sSlot::Tail && isSync0(c)) continue;   // the Manager's UI
                if ((e.slot == SwI3sSlot::Data || e.slot == SwI3sSlot::TxPresent) &&
                    !e.isSource && !e.sampleHere)
                    continue;
                GridCell cell;
                cell.row = r; cell.col = c;
                cell.slot = (int)e.slot;
                cell.dp = portDp[i];
                cell.device = portDev[i];
                int ch = e.channel, samp = e.sampleInGroup, bit = e.bitInChannel;
                if (e.slot == SwI3sSlot::Data && e.channel < 0) {
                    ch = lastCh[i]; samp = lastSamp[i]; bit = lastBit[i];   // wide-bit held column
                } else if (e.slot == SwI3sSlot::Data) {
                    lastCh[i] = ch; lastSamp[i] = samp; lastBit[i] = bit;
                }
                cell.channel = (e.slot == SwI3sSlot::Data) ? ch : e.channel;
                cell.sampleHere = e.sampleHere;
                cell.isSource = e.isSource;
                cell.sample = samp;
                cell.bit = bit;
                cell.scramblerEn = portScram[i];
                cell.portMode = portMode[i];
                out.push_back(cell);
            }
            // Flow Control Port emission: place the DRQ slot (and its guard/tail) for
            // each drq-enabled port, an independent bus source parallel to the data
            // port. Ticked in lockstep every UI. The DRQ column (FCP_HorizontalStart)
            // is disjoint from the data window, so these are distinct cells; the grid
            // renderer draws them like the visualizer's FCP row.
            for (size_t i = 0; i < ports.size(); ++i) {
                if (!portHasFcp[i]) continue;
                FcpEmit fe = fcps[i].clock_tick(skipped[i] != 0);
                if (fe.slot == SwI3sSlot::Empty) continue;
                if (fe.slot == SwI3sSlot::Tail && isSync0(c)) continue;  // the Manager's UI
                // Wide-bit occupancy follows direction, as for data bits: a sink DRQ has a
                // cell on its sample point alone. Guard/Tail (source-only) always place.
                if (fe.slot == SwI3sSlot::Drq && !fe.isSource && !fe.drqSamplePoint)
                    continue;
                GridCell cell;
                cell.row = r; cell.col = c;
                cell.slot = (int)fe.slot;
                cell.dp = portDp[i];
                cell.device = portDev[i];
                cell.channel = -1;                 // DRQ carries no channel
                cell.sampleHere = fe.drqSamplePoint;
                cell.isSource = fe.isSource;
                out.push_back(cell);
            }
        }
    }
    return out;
}

std::vector<GridCell> gridFromRegisters(const std::vector<std::tuple<int, std::uint32_t, std::uint8_t>>& writes,
                                        int fallbackColumns, int rows, int forceColumns,
                                        bool dlv, int cdsColumn)
{
    CRegisterModel regs;
    for (const auto& w : writes) {
        int dev = std::get<0>(w);
        if (dev < 0 || dev >= swi3s::kMaxPeripherals) continue;   // no such Device Mask bit
        SwI3sCommand c;
        c.clear();
        c.phase = swi3s::kPhaseWrite;
        c.opcode = swi3s::kOpWriteA32;
        c.deviceMask = static_cast<std::uint16_t>(1u << dev);
        c.hasAddress = true;
        c.address = std::get<1>(w);
        c.data = { std::get<2>(w) };
        regs.OnCommand(c);
    }
    regs.Commit(0xFF, 0xFFFF);   // what-if: commit every group on every device

    SwI3sConfig cfg;
    regs.BuildConfig(cfg);
    int cols = regs.ColumnCount();
    if (cols < swi3s::kMinColumnCount) cols = fallbackColumns;
    if (cols < swi3s::kMinColumnCount) cols = swi3s::kColdStartColumnCount;
    // A positive forceColumns overrides the register-derived width: a cold-start
    // capture configures its final (e.g. 8-col) registers up front, so to show the
    // grid that was PHYSICALLY on the wire in an earlier (e.g. 2-col) segment the
    // caller passes that segment's column count here.
    if (forceColumns >= swi3s::kMinColumnCount) cols = forceColumns;
    cols = std::min(cols, swi3s::kMaxColumnCount);     // a wider count is no bus
    cfg.NumColumns = cols - 1;
    return layoutGrid(cfg, cols, rows, dlv, cdsColumn);
}

// Replay decoded write/commit commands through the real register model, faithfully
// (dual-ranked _NEXT staging + commit-group promotion), then fold in what-if register
// overrides AFTER the wire's traffic (ForceOverride: each forces only the rank its address
// names — a _CURR alias or a single-ranked register sets _CURR, a _NEXT base stages _NEXT —
// and commits nothing, so only a _CURR override changes the decoded config and no other
// staged value is promoted). This is the single as-of-cursor
// register build shared by the bus grid AND the register-map export, so they can't
// disagree. `overrides` are (device, address, value), pre-filtered to the cursor's
// config section by the caller.
static void replayCommands(CRegisterModel& regs, const std::vector<CommandReplay>& cmds)
{
    for (const auto& c : cmds) {
        if (c.isWrite) {
            SwI3sCommand w;
            w.clear();
            w.phase = swi3s::kPhaseWrite;
            w.opcode = swi3s::kOpWriteA32;
            w.deviceMask = c.deviceMask;
            w.hasAddress = true;
            w.address = c.address;
            w.data = c.data;
            regs.OnCommand(w);
        } else if (c.isCommit && c.commitConfirmed) {
            regs.Commit(static_cast<std::uint8_t>(c.groupMask & 0xFF), c.deviceMask);
        }
    }
}

// `base`, when non-null, is the model a ReplayCheckpoint holds: `cmds` replay on a copy
// of it, which equals replaying the checkpoint's own commands followed by `cmds`.
static CRegisterModel buildModelFromCommands(
    const std::vector<CommandReplay>& cmds,
    const std::vector<std::tuple<int, std::uint32_t, int>>& overrides,
    const CRegisterModel* base = nullptr)
{
    CRegisterModel regs = base ? *base : CRegisterModel();
    replayCommands(regs, cmds);
    if (!overrides.empty()) {
        for (const auto& ov : overrides)
            regs.ForceOverride(std::get<0>(ov), std::get<1>(ov),
                               static_cast<std::uint8_t>(std::get<2>(ov) & 0xFF));
    }
    return regs;
}

std::vector<GridCell> gridFromCommands(const std::vector<CommandReplay>& cmds,
                                       int rows, int forceColumns,
                                       const std::vector<std::tuple<int, std::uint32_t, int>>& overrides,
                                       bool dlv, int cdsColumn, const CRegisterModel* base)
{
    CRegisterModel regs = buildModelFromCommands(cmds, overrides, base);
    SwI3sConfig cfg;
    regs.BuildConfig(cfg);
    int cols = regs.ColumnCount();
    if (cols < swi3s::kMinColumnCount) cols = swi3s::kColdStartColumnCount;
    if (forceColumns >= swi3s::kMinColumnCount) cols = forceColumns;
    cols = std::min(cols, swi3s::kMaxColumnCount);
    cfg.NumColumns = cols - 1;
    return layoutGrid(cfg, cols, rows, dlv, cdsColumn);
}

// The decoded CONFIG as-of a command replay (same model build as gridFromCommands, minus
// the layout) — so the visualizer-CSV export can reflect the geometry in effect at the
// cursor's segment, not always the final operational config.
CRegisterModel modelFromCommands(const std::vector<CommandReplay>& cmds)
{
    CRegisterModel regs;
    replayCommands(regs, cmds);
    return regs;
}

SwI3sConfig configFromCommands(const std::vector<CommandReplay>& cmds, int forceColumns,
                               const std::vector<std::tuple<int, std::uint32_t, int>>& overrides)
{
    CRegisterModel regs = buildModelFromCommands(cmds, overrides);
    SwI3sConfig cfg;
    regs.BuildConfig(cfg);
    int cols = regs.ColumnCount();
    if (cols < swi3s::kMinColumnCount) cols = swi3s::kColdStartColumnCount;
    if (forceColumns >= swi3s::kMinColumnCount) cols = forceColumns;
    cols = std::min(cols, swi3s::kMaxColumnCount);
    cfg.NumColumns = cols - 1;
    return cfg;
}

// As-of-cursor register state (device, addr, cur, has_cur, cur_src, next, has_next,
// next_src) from the SAME model build the grid uses, PLUS bus reads overlaid — the
// register map's value + provenance source, so register map, grid, and audio share one
// decode authority. Writes, commits and reads apply in command order (the last access to a
// register wins), then the overrides are forced, so an override wins over any read. Reads
// apply ONLY here — gridFromCommands never applies reads, so a read colours the register
// map without perturbing the grid/audio config.
RegisterSnapshot
registersFromCommands(const std::vector<CommandReplay>& cmds,
                      const std::vector<std::tuple<int, std::uint32_t, int>>& overrides,
                      const RegisterSnapshot& start)
{
    // Single CHRONOLOGICAL pass so the LAST access to a register wins (a write after a
    // read reads WRITTEN, a read after a write reads READ). ApplyRead lands in the banks
    // get() and BuildConfig read, so reads are applied only to this model, which is
    // separate from the grid/audio one (gridFromCommands): they cannot perturb the
    // decoded config.
    CRegisterModel regs;
    if (!start.empty()) regs.Restore(start);
    for (const auto& c : cmds) {
        if (c.isWrite) {
            SwI3sCommand w;
            w.clear();
            w.phase = swi3s::kPhaseWrite;
            w.opcode = swi3s::kOpWriteA32;
            w.deviceMask = c.deviceMask;
            w.hasAddress = true;
            w.address = c.address;
            w.data = c.data;
            regs.OnCommand(w);
        } else if (c.isCommit && c.commitConfirmed) {
            regs.Commit(static_cast<std::uint8_t>(c.groupMask & 0xFF), c.deviceMask);
        } else if (c.isRead) {
            std::uint32_t addr = c.address;
            for (std::uint8_t value : c.data) {
                for (int dev = 0; dev < swi3s::kMaxPeripherals; ++dev)
                    if (c.deviceMask & (1u << dev))
                        regs.ApplyRead(dev, addr, value);
                ++addr;
            }
        }
    }
    if (!overrides.empty()) {
        for (const auto& ov : overrides)
            regs.ForceOverride(std::get<0>(ov), std::get<1>(ov),
                               static_cast<std::uint8_t>(std::get<2>(ov) & 0xFF));
    }
    return regs.Snapshot();
}

std::vector<GridCell> gridFromCsvText(const std::string& text, int rows)
{
    SwI3sConfig cfg;
    cfg.LoadCsvText(text);
    // Mirror the decode path's frame geometry so an AUTHORED CSV places like a decoded
    // capture: a PHY3 (DLV) config frames S1 at column 0 and the CDS after S1's tail and
    // handover (SwI3sConfig::CdsHorizontalStart, from LoadCsvText), and closes each row with
    // the Manager's S0Width-UI Sync0; FBCSE keeps the CDS at column 0.
    const bool dlv = cfg.PHY3Enabled;
    const int cdsColumn = dlv ? swi3s::kDlvCdsColumn : swi3s::kCdsColumn;
    return layoutGrid(cfg, cfg.columnCount(), rows, dlv, cdsColumn, cfg.S0Width);
}

std::vector<std::tuple<int, std::uint32_t, int>> registersFromConfig(const SwI3sConfig& cfg)
{
    using swi3s::reg::DpAddr;
    namespace r = swi3s::reg;
    std::vector<std::tuple<int, std::uint32_t, int>> out;

    auto emit = [&](int dev, std::uint32_t addr, int val) {
        out.emplace_back(dev, addr, val & 0xFF);
    };

    // Bus geometry lives on each device that owns an enabled dataport (it is
    // identical across the link; BuildConfig reads it from a representative).
    bool deviceSeen[swi3s::kMaxPeripherals] = {false};
    for (const SwI3sDpConfig& d : cfg.dps) {
        if (d.Enabled && d.numChannels() > 0 && d.deviceNum >= 0 &&
            d.deviceNum < swi3s::kMaxPeripherals)
            deviceSeen[d.deviceNum] = true;
    }
    for (int dev = 0; dev < swi3s::kMaxPeripherals; ++dev) {
        if (!deviceSeen[dev]) continue;
        emit(dev, r::kNumColumns_Next, cfg.NumColumns & 0x1F);
        // PHY3: the CDS column, when it is not the register's reset value.
        if (cfg.PHY3Enabled && cfg.CdsHorizontalStart >= 0 &&
            cfg.CdsHorizontalStart != swi3s::kDlvCdsColumn)
            emit(dev, r::kCdsHorizontalStart_N, cfg.CdsHorizontalStart & 0x1F);
        if (cfg.SkippingDenominator != 1) {
            emit(dev, r::kSkippingDenomLo, cfg.SkippingDenominator & 0xFF);
            emit(dev, r::kSkippingDenomHi, (cfg.SkippingDenominator >> 8) & 0xF);
        }

        // --- Control Data Stream, per source ---
        //
        // Each source drives the time-multiplexed CDS under its OWN copy of these
        // registers, so the value written to device d comes from per-source slot d+1.
        //
        // THE MANAGER'S SLOT (index 0) IS NOT EMITTED, and cannot be: only peripherals
        // have an addressable register block, so how the Manager itself drives the CDS is
        // not expressible as a register write. It round-trips through the CSV and is
        // invisible here.
        //
        // Emitted for every device that owns an enabled dataport, matching the geometry
        // registers above. A device may legally use the CDS with no data port of its own,
        // and such a device gets no CDS write here — the same conservative rule the
        // geometry already follows, since `deviceSeen` is the only roster available.
        const int src = dev + 1;
        emit(dev, r::kCdsDriveType_N, (cfg.CdsDriveType[src] & 0x1) << 7);
        emit(dev, r::kCdsBitWidthGuardTail_N,
             ((cfg.CdsBitWidth & 0x7) << 5) |
             ((cfg.CdsEndDriveEarly[src] & 0x1) << 4) |
             ((cfg.CdsGuardEnable[src] & 0x1) << 3) |
             ((cfg.CdsGuardPolarity[src] & 0x1) << 2) |
             (cfg.CdsTailWidth[src] & 0x3));
    }

    // Per dataport: invert decodeDp's exact bit packing (see CRegisterModel.cpp).
    for (const SwI3sDpConfig& d : cfg.dps) {
        if (!(d.Enabled && d.numChannels() > 0 && d.deviceNum >= 0 &&
              d.deviceNum < swi3s::kMaxPeripherals)) continue;
        int dev = d.deviceNum;
        int n = d.dpNumber >= 0 ? d.dpNumber : 0;
        emit(dev, DpAddr(n, r::kDpSampleSizeGrouping),
             ((d.SampleGrouping & 0x7) << 5) | (d.SampleSize & 0x1F));
        emit(dev, DpAddr(n, r::kDpScramDirMode),
             ((d.ScramblerEn ? 1 : 0) << 3) | ((d.PortDirection ? 1 : 0) << 2) | (d.PortMode & 0x3));
        emit(dev, DpAddr(n, r::kDpSkipNumLo), d.SkippingNumerator & 0xFF);
        emit(dev, DpAddr(n, r::kDpSkipNumHi), (d.SkippingNumerator >> 8) & 0xF);
        emit(dev, DpAddr(n, r::kDpFlowMode),
             (d.FlowMode & 0x3) | ((d.FCP_ScramblerEn ? 1 : 0) << 3) |
             ((d.FlowControlDelay & 0x1) << 7));   // 0x0E: [1:0] mode, [3] FCP scrambler, [7] FCP delay
        emit(dev, DpAddr(n, r::kDpBitWidthHStart_N),
             ((d.BitWidth & 0x3) << 6) | (d.HorizontalStart & 0x1F));
        emit(dev, DpAddr(n, r::kDpEnableCh0HCount_N),
             ((d.EnableCh & 0x1) ? 0x80 : 0) | (d.HorizontalCount & 0x1F));
        emit(dev, DpAddr(n, r::kDpTailSubSpacing_N),
             ((d.TailWidth & 0x3) << 6) | ((d.SubRowInterval ? 1 : 0) << 5) | (d.Spacing & 0xF));
        emit(dev, DpAddr(n, r::kDpOffIntLo_N),
             ((d.Offset & 0xF) << 4) | (d.Interval & 0xF));
        emit(dev, DpAddr(n, r::kDpIntHi_N), (d.Interval >> 4) & 0xFF);
        emit(dev, DpAddr(n, r::kDpOffHi_N), (d.Offset >> 4) & 0xFF);
        emit(dev, DpAddr(n, r::kDpChannelGrouping_N), d.ChannelGrouping & 0xF);
        emit(dev, DpAddr(n, r::kDpGuard_N),
             ((d.GuardEnable ? 1 : 0) << 1) | (d.GuardPolarity ? 1 : 0));
        emit(dev, DpAddr(n, r::kDpEnableCh1_7_N), d.EnableCh & 0xFE);     // ch1..7 at bits 1..7
        emit(dev, DpAddr(n, r::kDpEnableCh8_15_N), (d.EnableCh >> 8) & 0xFF);
        emit(dev, DpAddr(n, r::kDpFcpBwHStart_N),
             ((d.FCP_BitWidth & 0x3) << 6) | (d.FCP_HorizontalStart & 0x1F));
        emit(dev, DpAddr(n, r::kDpFcpTail_N), (d.FCP_TailWidth & 0x3) << 6);
        emit(dev, DpAddr(n, r::kDpFcpOffLo_N), (d.FCP_Offset & 0xF) << 4);
        emit(dev, DpAddr(n, r::kDpFcpOffHi_N), (d.FCP_Offset >> 4) & 0xFF);
        emit(dev, DpAddr(n, r::kDpFcpGuard_N),
             ((d.FCP_GuardEnable ? 1 : 0) << 1) | (d.FCP_GuardPolarity ? 1 : 0));
    }
    return out;
}

std::vector<std::tuple<int, std::uint32_t, int>> registersFromCsvText(const std::string& text)
{
    SwI3sConfig cfg;
    cfg.LoadCsvText(text);
    return registersFromConfig(cfg);
}

CRegisterModel modelFromConfig(const SwI3sConfig& cfg)
{
    std::vector<CommandReplay> cmds;
    std::uint16_t devices = 0;
    for (const auto& [dev, addr, value] : registersFromConfig(cfg)) {
        CommandReplay w;
        w.isWrite = true;
        w.deviceMask = static_cast<std::uint16_t>(1u << dev);
        w.address = addr;
        w.data = {static_cast<std::uint8_t>(value & 0xFF)};
        devices |= w.deviceMask;
        cmds.push_back(std::move(w));
    }
    if (!cmds.empty()) {
        CommandReplay c;
        c.isCommit = c.commitConfirmed = true;
        c.groupMask = 0xFF;
        c.deviceMask = devices;
        cmds.push_back(c);
    }
    return modelFromCommands(cmds);
}

std::vector<std::tuple<int, std::uint32_t, int>> Decoder::configRegisters() const
{
    return registersFromConfig(mConfig);
}

std::vector<GridCell> Decoder::gridLayout(int rows) const
{
    return layoutGrid(mConfig, (mColumnCount > 0) ? mColumnCount : swi3s::kColdStartColumnCount, rows,
                      mSettings.dlv, mCdsColumn);
}

std::vector<std::tuple<int, int, double>> Decoder::audioSampleRates() const
{
    std::vector<std::tuple<int, int, double>> out;
    for (const SwI3sDpConfig& dc : mConfig.dps) {
        if (dc.Enabled && dc.numChannels() > 0) {
            int dp = dc.dpNumber >= 0 ? dc.dpNumber : 0;
            out.emplace_back(dc.deviceNum, dp, mConfig.SampleRateHz(dc));
        }
    }
    return out;
}

bool Decoder::pollHalt()
{
    const bool cancel = mCancelRequested.load(std::memory_order_relaxed);
    const bool stop = mStopRequested.load(std::memory_order_relaxed);
    if (!cancel && !stop) return false;
    mCancelled = cancel;
    mStopped = stop;
    mHalted = true;
    return true;
}

void Decoder::run(const std::optional<std::string>& configText)
{
    // Decode progress (see Decoder.h progressUis()/totalUis()): reset the counter and
    // fix the total for THIS run before any feed() call. TotalUiCount() is 0 for a
    // source that can't report one up front (pure streaming) — progress() then reports
    // 0.0 rather than a bogus percentage; progressUis() still counts up for an n-of-N
    // (N unknown) readout.
    mProgressUis = 0;
    mTotalUis = mSrc.TotalUiCount();
    mStopped = false;                // a stop or cancel requested before run() still ends it
    mCancelled = false;
    mHalted = false;
    mPollCountdown = kHaltPollUis;
    if (pollHalt()) return;

    mConfig = SwI3sConfig();
    mWholeCsv.reset();
    if (configText) {
        mWholeCsv.emplace().LoadCsvText(*configText);
        mConfig.RowRateKHz = mWholeCsv->RowRateKHz;
    }
    mGuesses.clear();
    mLeadWithoutEvidence.reset();
    mFramingUnconfirmed.reset();
    mUnevidencedFramings.clear();
    mCommandDecoded = false;
    mPingWatch.reset();
    mUnknownFields.clear();
    mRanEnabled.clear();
    mUnheldColumnsCommits.clear();
    mPinged.clear();
    mSspSeen = false;
    mSspPhaseSample.reset();
    mSspPhaseCandidate.reset();
    mLastFedSample = 0;
    mDecodeAudio = mSettings.decodeAudio;
    mEngine.SetCollectBits(mSettings.collectBitSamples);   // persists across reconfigures
    mEngine.SetBitSampleStart(mSettings.bitSampleStart);   // windowed collection
    mEngine.EnableBitDump();   // the decode's own engine; replay engines write no dump
    // Windowed-decode reconstruction log (transport events + phase checkpoints), rebuilt
    // fresh each run so bitSamplesInWindow replays THIS decode's engine timeline.
    mConfigEpochs.clear();
    mTransportEvents.clear();
    mCheckpoints.clear();
    mCurrentEpoch = -1;

    // Align to Column 0: advance to the first rising clock edge (that UI is the
    // alignment edge; the next UI read is Column 0 of Row 0).
    bool rising = false, dataHigh = false;
    std::uint64_t sn = 0;
    bool aligned = false;
    while (!halted() && mSrc.NextUi(rising, dataHigh, sn)) {
        if (rising) { aligned = true; break; }
    }
    if (!aligned) return;
    std::uint64_t segStartUi = mSrc.UiIndex();   // source UI of this segment's Column 0

    // Later bring-ups, from past this first alignment edge.
    loadRestarts(sn);
    mSegmentRestart = false;
    mSegmentColdStart = false;

    // Collect a bounded leading window to measure the UI rate and auto-detect the
    // column count (memory stays bounded).
    // DLV streams live after a tiny seed window (see kDlvDetectWindow) so a mid-stream
    // divider change (SetColumns) isn't frozen out by a whole-capture buffer.
    // A region-scoped forced width for section 0 outranks every other source (snoop,
    // CSV, blind detect) — it is the user pinning the geometry of the region they are
    // looking at. Sections 1+ are pinned as they're anchored (see feed / resync).
    const int forcedSec0 = forcedColumnsForSection(0);
    // The recovered-clock source subdivides each row by the column count, so a pinned
    // width reaches it before the leading window is read, or the DLL frames that window
    // at the seed count while the decoder counts it at the pinned one.
    // The recovered clock owns the geometry: a pin or forced count reaches it before its
    // first row (its row period held), with the CDS column it scores a row phase at.
    if (mSettings.dlv) {
        const int pushed = forcedSec0 ? forcedSec0 : forcedColumnCount();
        if (pushed) mSrc.SetColumns(pushed);
        const int seed = mSrc.Columns() ? mSrc.Columns() : swi3s::kColdStartColumnCount;
        mSrc.SetCdsColumn(dlvResetCdsColumn(mSettings.cdsHorizontalStart, seed));
    }

    const int kWindow = mSettings.dlv ? kDlvDetectWindow : kDetectWindow;
    std::vector<bool> levels;
    std::vector<std::uint64_t> samples;
    Crossing crossing = readWindow(kWindow, levels, samples);
    if (mHalted) return;
    // An empty window that stopped at a restart point is a decode that begins at that
    // bring-up: set up as usual, then take it (below), as resync() does.
    if (levels.empty() && crossing == Crossing::None) return;
    measureUiRate(samples);

    int phaseOffset = 0;
    bool phaseFound = true;
    if (mSettings.dlv) {
        // DLV: the DlvSampleSource recovers the clock and aligns Column 0 to Sync1, so
        // trust its phase (no blind column detection — that reads FBCSE edge cadence).
        // The count is the source's: its seed, or the pin or forced count pushed to it.
        mColumnCount = mSrc.Columns() ? mSrc.Columns() : swi3s::kColdStartColumnCount;
        phaseOffset = 0;
    } else if (forcedSec0 != 0) {
        mColumnCount = forcedSec0;
        phaseOffset = CColumnDetector::BestOffset(levels, mColumnCount, 1, &phaseFound);
    } else if (forcedColumnCount() != 0) {
        mColumnCount = forcedColumnCount();
        // Count is known, but Column 0's phase still must be found (>2 columns
        // put several columns on rising edges) or the CDS decode misaligns.
        phaseOffset = CColumnDetector::BestOffset(levels, mColumnCount, 1, &phaseFound);
    } else {
        // The capture's own frames, as without a config CSV. A whole CSV's NumColumns frames
        // a window holding no CRC-valid command at any count; a window framed at another
        // count records the disagreement (see ConfigSource).
        const int c = CColumnDetector::Detect(levels, &phaseOffset);
        // A count no CRC-valid command evidences (the cold-start count, or a whole CSV's) is
        // not held: the first resync after it runs the blind detector.
        if (c == 0 && !samples.empty()) mResyncHeld = true;
        if (c == 0 && mWholeCsv) {
            mColumnCount = mWholeCsv->columnCount();
            phaseOffset = CColumnDetector::BestOffset(levels, mColumnCount, 1, &phaseFound);
        } else {
            mColumnCount = (c != 0) ? c : swi3s::kColdStartColumnCount;
            if (c == 0 && !samples.empty())
                mLeadWithoutEvidence = std::make_pair(samples.front(), mColumnCount);
        }
        if (mDecodeAudio && c != 0 && mWholeCsv && c != mWholeCsv->columnCount())
            mGuesses.push_back({"csv-geometry", samples.front(),
                                "the config CSV places its ports in " +
                                    std::to_string(mWholeCsv->columnCount()) + "-column rows",
                                std::to_string(c)});
    }

    // A window with no UIs (a restart point on the first UI) frames nothing, so it records
    // no guess.
    if (!phaseFound && !samples.empty())
        guessPhase("leading-detect", samples.front(), mColumnCount);
    if (mConfig.RowRateKHz <= 0.0) updateRowRateFromCapture(mColumnCount);

    // Seed the audio-output vector's capacity (mAudio is appended to per decoded sample in
    // the feed loop, never cleared): one record per bus row (mTotalUis/mColumnCount),
    // capped at kAudioReserveBytes. The cap bounds the up-front allocation whatever the
    // capture length and the first segment's width; a stream with more samples grows the
    // vector geometrically from there. Skipped when audio is not decoded, and for a
    // streaming source of unknown length.
    if (mDecodeAudio && mTotalUis > 0 && mColumnCount > 0) {
        const std::uint64_t rows = mTotalUis / static_cast<std::uint64_t>(mColumnCount);
        const std::uint64_t cap = kAudioReserveBytes / sizeof(AudioRec);
        mAudio.reserve(static_cast<std::size_t>(std::min(rows, cap)));
    }

    // Align Column 0 to the detected phase offset: with >2 columns, the
    // rising-edge alignment can start mid-row, so step mColumn so that window
    // index `phaseOffset` is treated as Column 0.
    resetFraming((mColumnCount - phaseOffset % mColumnCount) % mColumnCount);
    // Hub depths are config (survive parser Reset), so apply once here.
    {
        int depths[swi3s::kMaxPeripherals] = {0};
        for (const auto& ov : mSettings.hubDepthOverrides) {
            int dev = ov.first, depth = ov.second;
            if (dev >= 0 && dev < swi3s::kMaxPeripherals) depths[dev] = depth;
        }
        mParser.SetHubDepths(depths);
    }
    // The binding refuses a run whose start state is unset.
    resetRegisters(mSettings.startsAtColdStart.value_or(false));
    mCdsColumn = mSettings.dlv ? dlvResetCdsColumn(mSettings.cdsHorizontalStart, mColumnCount)
                               : swi3s::kCdsColumn;
    // The engine is first configured here, at the window's Column-0 phase (mColumn), from
    // section 0's configuration source: a truncated/mid-stream capture
    // starts partway into a row (phaseOffset != 0), and the payload is sampled as an
    // absolute level, so the ports share the CDS's Column-0 phase. Every later
    // configuration happens at a row boundary, where Column 0 is the next UI. Every later
    // section is opened by a reconfigure; section 0 has none unless the wire commits a
    // config inside it, so this is the path by which a config imposed on a capture that
    // starts after its setup commit reaches the payload engine. The register model was just
    // reset, so a Wire section with no override of its own configures nothing here.
    if (mDecodeAudio) {
        mEngine.SetStartColumn(mColumn);
        if (configureSection(mColumnCount, 0))
            recordReconfig(segStartUi, mColumn);   // first config epoch (windowed decode)
    }
    mRowCounter = 0;
    // Manual SSP: SSPs recur every SSP Interval, so the chosen bus row phases every port
    // from the decode start (AnchorBeforeSsp: row 0 is (-sspRow) mod patternRows rows
    // after an SSP). The row reduced modulo the LCM of the ports' pattern periods is the
    // first congruent row, where feed() re-anchors the ports at the phase they hold.
    mSspSyncRow = -1;
    if (mSettings.sspRow >= 0 && mEngine.Enabled()) {
        mEngine.AnchorBeforeSsp(mSettings.sspRow);
        // A period above sspRow leaves the row as it is, so the LCM is capped one past it
        // (patternPeriod never overflows and never returns below 1, and it skips a port
        // with a negative Interval, which an applied config CSV may carry).
        const long long row = mSettings.sspRow;
        const long long period =
            mConfig.patternPeriod(row < LLONG_MAX ? row + 1 : LLONG_MAX);
        // sspRow >= 0, so the reduced row is at most sspRow and fits its type.
        mSspSyncRow = static_cast<std::int64_t>(row % period);
        // A reduced row of 0 is the decode-start row, which AnchorBeforeSsp has phased;
        // the feed() re-anchor fires only on a row wrap (mRowCounter >= 1), so consume it.
        if (mSspSyncRow == 0) mSspSyncRow = -1;
    }
    mRowSyncSamples.clear();   // per-run row-start (RSP) samples; reset with the framing
    mSegments.clear();         // resetFraming set mSegmentPending: Column 0 anchors segment 0
    mRateWinUiCount = 0;
    // Snapshot the initial engine phase (if a CSV config enabled ports) so a window
    // right after the start has a checkpoint to restore from.
    snapshotCheckpoint(segStartUi);

    // Feed the buffered window, then stream the remainder of the capture. If the
    // framing goes stale for a long run, resync() re-hunts the comma on a fresh window
    // (at the current column count, then with the blind detector), then continues.
    // `srcUi` (the absolute source UI of each fed UI) anchors segment row numbering.
    crossing = feedWindow(levels, samples, segStartUi, crossing);
    takeRestarts(crossing);           // the leading window ended at a later bring-up
    // Stream the remainder. Dispatch once to a source-typed drainer: for the concrete
    // TransitionSampleSource (the only source real captures use) this de-virtualizes
    // NextUi() and lets the tight inner loop inline — ~millions of virtual calls
    // otherwise. Any other ISampleSource (MemorySampleSource in tests) uses the
    // base-typed path with identical behaviour.
    if (auto* ts = dynamic_cast<TransitionSampleSource*>(&mSrc))
        streamRemainder(*ts);
    else if (auto* ds = dynamic_cast<DlvSampleSource*>(&mSrc))
        streamRemainder(*ds);            // PHY3: de-virtualize the recovered-clock NextUi too
    else
        streamRemainder(mSrc);
    refreshTotalUis(mSrc);
    if (!mHalted) { confirmPingLapse(); confirmUnevidencedFraming(); }
    // The notes over the whole decode (see ConfigSource): a whole CSV whose NumColumns frames
    // no section, and a capture with bus traffic (a CRC-valid command) that configures no
    // data port with no config CSV to supply one. A CSV that enables no port is named where
    // it is applied (configureSection).
    if (mDecodeAudio && mSspPhaseSample && mSettings.sspRow < 0)
        mGuesses.push_back({"ssp-phase", *mSspPhaseSample,
                            "the capture holds no Stream Sync Point before them", ""});
    // A recovered clock's row phase taken without a command to confirm it.
    for (const auto& [sample, basis] : mSrc.LockGuesses())
        mGuesses.push_back({"dlv-lock", sample, basis, ""});
    // A leading window that framed no CRC-valid command at any count is a guess only in a bus
    // capture: one with a CRC-valid command somewhere.
    const bool anyCommand = std::any_of(mCommands.begin(), mCommands.end(),
                                        [](const CommandRec& c) { return c.crcValid; });
    if (anyCommand && mLeadWithoutEvidence)
        mGuesses.push_back({"leading-detect", mLeadWithoutEvidence->first,
                            "no CRC-valid command at any count",
                            std::to_string(mLeadWithoutEvidence->second)});
    // So is a framing kept with no CRC-valid command decoding after it.
    if (anyCommand)
        for (const auto& [sample, columns] : mUnevidencedFramings)
            guessPhase("resync", sample, columns);
    const auto framedAt = [this](int columns) {
        return std::any_of(mSegments.begin(), mSegments.end(),
                           [columns](const SegmentRec& g) { return g.columnCount == columns; });
    };
    if (mDecodeAudio && mWholeCsv && !framedAt(mWholeCsv->columnCount()))
        mGuesses.push_back({"csv-columns", 0, "the capture frames no row at the config CSV's "
                            "NumColumns", std::to_string(mWholeCsv->columnCount())});
    if (mDecodeAudio && !mWholeCsv &&
        std::all_of(mSegments.begin(), mSegments.end(), [](const SegmentRec& g) {
            return g.configSource == ConfigSource::Wire; }) &&
        !mEngine.ConfiguredPort() && anyCommand)
        mGuesses.push_back({"no-configuration", 0, "the capture configures no data port", ""});
    std::set<std::pair<int, int>> carried;
    if (mDecodeAudio)
        for (const AudioRec& a : mAudio) carried.insert({a.deviceNum, a.dp});
    if (mDecodeAudio && !mUnknownFields.empty()) {
        for (const auto& [key, fields] : mUnknownFields) {
            if (!carried.count(key)) continue;
            std::string names, values;
            std::size_t i = 0;
            for (const auto& [field, value] : fields) {
                names += (i == 0 ? "" : i + 1 == fields.size() ? " and " : ", ") + field;
                values += (i == 0 ? "" : ", ") + field + " " + std::to_string(value);
                ++i;
            }
            SwI3sDpConfig port;
            port.deviceNum = key.first;
            port.dpNumber = key.second;
            nameUnknown(port, "the capture does not hold its " + names + ", so the registers it "
                              "does not write are read at their reset (" + values + "); import "
                              "the Visualizer config CSV if the port differs",
                        {fields.begin(), fields.end()});
        }
    }
    if (mDecodeAudio)
        for (const auto& [key, from] : mRanEnabled) {
            if (carried.count(key)) continue;
            // The latest PHY3 commit of an unheld column count at or before the port's run.
            auto unheld = mUnheldColumnsCommits.upper_bound(from);
            const std::string cause =
                unheld == mUnheldColumnsCommits.begin()
                    ? "the capture may not hold the configuration it runs with (import the "
                      "Visualizer config CSV)"
                    : "the PHY3 column count from the commit at sample " +
                          std::to_string(*std::prev(unheld)) + " is unknown, as the capture "
                          "does not hold the NumColumns_Next it commits";
            mGuesses.push_back({"no-audio", from, "no sample of it is decoded: " + cause,
                                (key.first < 0 ? std::string("Manager")
                                               : "device " + std::to_string(key.first)) +
                                    " DP" + std::to_string(key.second)});
        }
    // A PHY3 port whose samples' rows average fewer than kSampledUiSamples samples per UI.
    if (const auto* ds = dynamic_cast<const DlvSampleSource*>(&mSrc); ds && mDecodeAudio) {
        struct Rate { std::uint64_t first = 0; double sum = 0.0; std::size_t n = 0; };
        std::map<std::pair<int, int>, Rate> rates;
        for (const AudioRec& a : mAudio) {
            const double ui = ds->UiSamplesAt(a.startSample);
            if (!(ui > 0.0)) continue;
            Rate& r = rates[{a.deviceNum, a.dp}];
            if (r.n == 0 || a.startSample < r.first) r.first = a.startSample;
            r.sum += ui;
            ++r.n;
        }
        for (const auto& [key, r] : rates) {
            const double mean = r.sum / static_cast<double>(r.n);
            if (!(mean < DlvSampleSource::kSampledUiSamples)) continue;
            char at[32];
            std::snprintf(at, sizeof at, "%.2f", std::floor(mean * 100.0) / 100.0);
            mGuesses.push_back({"low-rate", r.first, at,
                                (key.first < 0 ? std::string("Manager")
                                               : "device " + std::to_string(key.first)) +
                                    " DP" + std::to_string(key.second)});
        }
    }
    nameUnheldEnables();
    if (mDecodeAudio)
        for (const auto& [key, st] : mEngine.settling())
            mGuesses.push_back({"settling", st.firstSample, std::to_string(st.samples),
                                "device " + std::to_string(std::get<0>(key)) + " DP" +
                                    std::to_string(std::get<1>(key)) + " channel " +
                                    std::to_string(std::get<2>(key))});
}

// Re-read the source's total UI count (see totalUis()). Never below the UIs already
// consumed, so progress() stays within [0, 1]; a source that cannot report one (0) leaves
// the total unchanged.
template <class Src>
void Decoder::refreshTotalUis(const Src& src)
{
    const std::uint64_t t = src.TotalUiCount();
    if (t > 0) mTotalUis = std::max(t, mProgressUis.load());
}

// Templated so the concrete source's NextUi()/UiIndex() inline (no vtable in the
// per-UI loop). Behaviour is identical for every source type. A pending
// restart costs one compare per UI (mNextStop); its inactive stretch and the restart
// itself are taken off the hot path.
template <class Src>
void Decoder::streamRemainder(Src& src)
{
    bool rising = false, dataHigh = false;
    std::uint64_t sn = 0;
    while (!halted() && src.NextUi(rising, dataHigh, sn)) {
        if (sn >= mNextStop && mNextRestart < mRestarts.size()) {
            if (sn < mRestarts[mNextRestart].sample) {   // the Link is inactive
                if (!mInactive) goInactive(src.UiIndex() - 1);
                ++mProgressUis;
                continue;
            }
            mCrossHigh = dataHigh;
            mCrossSample = sn;
            mCrossUi = src.UiIndex() - 1;
            takeRestarts(rising ? Crossing::Rising : Crossing::Falling);
            continue;
        }
        feed(dataHigh ? BIT_HIGH : BIT_LOW, sn, src.UiIndex() - 1);
        if (mRedetectPending) {
            // The commit's SSP waits for the window after it: the UI just fed, then the next
            // kDetectWindow UIs, scored (redetect) and then fed.
            const std::uint64_t next = src.UiIndex();
            std::vector<bool> levels{dataHigh};
            std::vector<std::uint64_t> samples{sn};
            std::vector<bool> ahead;
            std::vector<std::uint64_t> aheadSamples;
            Crossing crossing = readWindow(kDetectWindow, ahead, aheadSamples);
            levels.insert(levels.end(), ahead.begin(), ahead.end());
            samples.insert(samples.end(), aheadSamples.begin(), aheadSamples.end());
            redetect(levels, 0, samples.size() > 1 ? samples[1] : sn);
            crossing = feedWindow(ahead, aheadSamples, next, crossing);
            takeRestarts(crossing);
        }
        if (mNeedResync)
            resync();
        if ((mProgressUis & 0xFFFF) == 0) refreshTotalUis(src);
    }
}

// Re-frame after kCommandConfidenceRows rows with no CRC-valid command. Registers are kept
// (config persists across the gap and the snoop refines it). Column 0 begins on a rising
// clock edge, so the window starts on the UI after one (as run() does). The edge hunt and
// the window both stop at the next restart point (readUi): with no Safe-Lock seed the
// watchdog runs while restart points are pending.
//
// The column count is held first: the first resync re-hunts the comma at the current
// count only, its Column-0 phase searched there (BestOffset). The blind detector runs only
// at a resync that follows a hold with no CRC-valid command in between (mResyncHeld, which
// a CRC-valid command or a restart clears), or one that follows a leading window that
// framed no CRC-valid command at any count, whose count (the cold-start count, or a whole
// CSV's) nothing evidences; a different count it detects is adopted and recorded as a
// `resync` guess. When no CRC-valid command in the window places
// Column 0 at the count kept, the current phase is kept, and is a `resync` guess unless a
// CRC-valid command decodes before the watchdog fires again (mFramingUnconfirmed); a resync
// that moves Column 0 to another count or phase records the stretch before it the same way,
// except inside the stretch a `leading-detect` guess records. A pin on
// the section a resync would open outranks both, and that section is opened.
//
// At an unchanged count the payload engine keeps its configuration and SSP-anchored
// interval counter and ticks every UI the re-hunt consumes, so it stays in step with the
// bus; without a pin, a phase that carries on from the current framing opens no segment.
void Decoder::resync()
{
    // Read to the next rising edge, keeping the UIs read.
    bool aligned = false;
    std::vector<bool> leadLevels;
    std::vector<std::uint64_t> leadSamples;
    Crossing crossing = alignToRising(aligned, &leadLevels, &leadSamples);
    if (!aligned) { mNeedResync = false; takeRestarts(crossing); return; }
    const std::uint64_t leadUi = mSrc.UiIndex() - leadLevels.size();   // first lead UI
    std::uint64_t segStartUi = mSrc.UiIndex();   // source UI of the window's first UI

    const int kWindow = mSettings.dlv ? kDlvDetectWindow : kDetectWindow;
    std::vector<bool> levels;
    std::vector<std::uint64_t> samples;
    crossing = readWindow(kWindow, levels, samples);
    if (mHalted) { mNeedResync = false; return; }
    if (levels.empty()) { mNeedResync = false; takeRestarts(crossing); return; }

    // Re-measure the UI rate from this window: the clock rate can change across a
    // reconfiguration, so reusing the initial rate would mis-report the row rate
    // and audio sample rates for the new phase.
    measureUiRate(samples);

    // The column the window's first UI takes if the framing carries on.
    const int inPhase = static_cast<int>(
        (static_cast<std::uint64_t>(mColumn) + leadLevels.size()) % mColumnCount);
    const int oldCount = mColumnCount;
    int phaseOffset = 0;
    int c = 0;
    bool keepPhase = false;   // no CRC-valid command placed Column 0: carry on in phase
    bool detected = false;    // the blind detector chose the count
    bool pinGuessed = false;  // the pinned section's phase is itself a `resync` guess
    const int pin = forcedColumnsForSection(static_cast<int>(mSegments.size()));
    if (pin) {
        // The pinned count's own Column-0 phase is searched, as run() searches a known
        // count's.
        c = pin;
        bool found = true;
        phaseOffset = CColumnDetector::BestOffset(levels, c, 1, &found);
        pinGuessed = !found;
        if (pinGuessed) guessPhase("resync", samples.front(), c);
    } else if (!mResyncHeld) {
        c = mColumnCount;
        bool found = true;
        phaseOffset = CColumnDetector::BestOffset(levels, c, 1, &found);
        keepPhase = !found;
        mResyncHeld = true;
    } else {
        c = CColumnDetector::Detect(levels, &phaseOffset);
        detected = c >= swi3s::kMinColumnCount;
        if (!detected) { c = mColumnCount; keepPhase = true; }
    }
    const bool reconfigure = c >= swi3s::kMinColumnCount && c != mColumnCount;
    if (reconfigure) {
        // Adopt the new geometry and rebuild the payload engine for it, seeded with this
        // window's Column-0 phase (the window can start mid-row), matching the mColumn
        // resetFraming sets below. A new section is anchored there and takes the next
        // segment index; a configure that took effect records the new config epoch +
        // phase so a windowed re-decode can start here, and an engine left idle records
        // none.
        mColumnCount = c;
        updateRowRateFromCapture(mColumnCount);
        const int seed = (mColumnCount - phaseOffset % mColumnCount) % mColumnCount;
        mEngine.SetStartColumn(seed);
        if (configureSection(mColumnCount, static_cast<int>(mSegments.size()))) {
            recordReconfig(segStartUi, seed);
            snapshotCheckpoint(segStartUi);
        }
        if (detected) {
            const std::size_t at = static_cast<std::size_t>(phaseOffset % mColumnCount);
            mGuesses.push_back({"resync", at < samples.size() ? samples[at] : samples.front(),
                                "no commit sets the column count (it was " +
                                    std::to_string(oldCount) + ")",
                                std::to_string(c), {{"before", oldCount}}});
        }
    }
    const int startColumn =
        keepPhase ? inPhase : (mColumnCount - phaseOffset % mColumnCount) % mColumnCount;
    // A framing kept is unconfirmed from the window on; one moved to another count or phase
    // was wrong over the stretch before, which is confirmed as kept; one re-placed as it was
    // is confirmed by the command placing it. A pinned section whose phase no command places
    // records its own guess there, which covers the stretch before.
    if (keepPhase) mFramingUnconfirmed = std::make_pair(samples.front(), c);
    else if (!pinGuessed && (reconfigure || startColumn != inPhase)) confirmUnevidencedFraming();
    else mFramingUnconfirmed.reset();

    if (!pin && !reconfigure && startColumn == inPhase) {
        // The framing carries on: every UI read is fed in order, and no segment opens. A
        // pinned section is always opened.
        mRowsSinceCommand = 0;
        mNeedResync = false;
        for (std::size_t i = 0; i < leadLevels.size(); ++i)
            feed(leadLevels[i] ? BIT_HIGH : BIT_LOW, leadSamples[i], leadUi + i);
    } else {
        if (!reconfigure && mEngine.Enabled())
            for (std::size_t i = 0; i < leadLevels.size(); ++i)
                mEngine.Tick(leadLevels[i], leadSamples[i], mAudio);
        // Bus rows stay CONTINUOUS across the resync (resetFraming leaves mRowCounter):
        // the new segment's rows carry on from where the old one left off, so the
        // command table and symbol viewer share one monotonic row scale.
        resetFraming(startColumn);
    }

    crossing = feedWindow(levels, samples, segStartUi, crossing);
    takeRestarts(crossing);
}

void Decoder::resetFraming(int startColumn)
{
    mNrzs.Reset(BIT_LOW);
    mParser.Reset();
    mColumn = startColumn;
    mPendingSspRow = -1;
    mPendingSspCommit = false;
    mPendingSspSyncPoint = false;
    mPendingImmediateReconfig = false;
    mPendingSspCmdIndex = -1;
    mRowsSinceCommand = 0;
    mNeedResync = false;
    mCdsBitRows.clear();      // sample->row trail: framing changed, old entries stale
    mSegmentPending = true;   // next Column-0 CDS bit anchors the new segment
}

void Decoder::measureUiRate(const std::vector<std::uint64_t>& samples)
{
    if (samples.size() < 2 || samples.back() <= samples.front()) return;
    const double avgUiSamples =
        static_cast<double>(samples.back() - samples.front()) / (samples.size() - 1);
    if (avgUiSamples > 0.0)
        mMeasuredUiRateHz = static_cast<double>(mSrc.SampleRateHz()) / avgUiSamples;
}

void Decoder::loadRestarts(std::uint64_t after)
{
    mRestarts.clear();
    mNextRestart = 0;
    mInactive = false;
    for (const auto& p : mSettings.restartPoints) {
        Restart r;
        r.sample = std::get<0>(p);
        r.columns = std::get<1>(p);
        r.cold = std::get<2>(p);
        r.inactiveFrom = std::get<3>(p);
        if (r.sample > after) mRestarts.push_back(r);
    }
    if (!mSettings.dlv) {
        for (std::uint64_t sample : mSettings.resumePoints) {
            Restart r;
            r.sample = sample;
            r.inactiveFrom = sample;          // the clock was stopped: no UIs to skip
            r.resume = true;
            if (r.sample > after) mRestarts.push_back(r);
        }
    }
    std::stable_sort(mRestarts.begin(), mRestarts.end(),
                     [](const Restart& a, const Restart& b) { return a.sample < b.sample; });
    // Points at one sample are one bring-up: a Cold Start if either says so, the first
    // usable column count, the earliest inactive stretch.
    std::vector<Restart> merged;
    for (const Restart& r : mRestarts) {
        if (merged.empty() || merged.back().sample != r.sample) {
            merged.push_back(r);
            continue;
        }
        Restart& m = merged.back();
        if (m.resume && !r.resume) {          // a bring-up at a pause's sample is the bring-up
            m = r;
            continue;
        }
        if (r.resume) continue;
        m.cold = m.cold || r.cold;
        if (m.columns < swi3s::kMinColumnCount || m.columns > swi3s::kMaxColumnCount)
            m.columns = r.columns;
        if (r.inactiveFrom != 0 && (m.inactiveFrom == 0 || r.inactiveFrom < m.inactiveFrom))
            m.inactiveFrom = r.inactiveFrom;
    }
    // An inactive stretch lies between the previous restart (or the alignment edge) and
    // its own restart; 0 or out of order means there is none.
    std::uint64_t prev = after;
    for (Restart& r : merged) {
        if (r.inactiveFrom == 0 || r.inactiveFrom > r.sample) r.inactiveFrom = r.sample;
        if (r.inactiveFrom <= prev) r.inactiveFrom = std::min(prev + 1, r.sample);
        prev = r.sample;
    }
    mRestarts.swap(merged);
    updateNextStop();
}

void Decoder::updateNextStop()
{
    if (mNextRestart >= mRestarts.size()) { mNextStop = UINT64_MAX; return; }
    mNextStop = mRestarts[mNextRestart].inactiveFrom;
}

bool Decoder::readUi(bool& rising, bool& dataHigh, std::uint64_t& sn, Crossing& crossing)
{
    crossing = Crossing::None;
    while (!halted() && mSrc.NextUi(rising, dataHigh, sn)) {
        if (sn < mNextStop || mNextRestart >= mRestarts.size()) return true;
        if (sn >= mRestarts[mNextRestart].sample) {
            crossing = rising ? Crossing::Rising : Crossing::Falling;
            mCrossHigh = dataHigh;
            mCrossSample = sn;
            mCrossUi = mSrc.UiIndex() - 1;
            return false;
        }
        if (!mInactive) goInactive(mSrc.UiIndex() - 1);
        ++mProgressUis;               // consumed, not decoded: the Link is inactive
    }
    return false;
}

void Decoder::goInactive(std::uint64_t ui)
{
    mInactive = true;
    mInactiveUi = ui;
    // A recovered clock skips the stretch (DlvSampleSource): its next UI is the restart's.
    if (mSettings.dlv) mSrc.Reacquire(mRestarts[mNextRestart].sample, mColumnCount);
}

void Decoder::stopPorts()
{
    if (!mEngine.Enabled()) return;
    SwI3sConfig idle = mConfig;
    for (SwI3sDpConfig& d : idle.dps) d.Enabled = false;
    mEngine.Configure(idle);
    mConfigEpochs.push_back(idle);
    mCurrentEpoch = static_cast<int>(mConfigEpochs.size()) - 1;
    TransportEvent e;
    e.ui = mInactiveUi; e.reconfigure = true; e.epoch = mCurrentEpoch; e.startColumn = 0;
    mTransportEvents.push_back(e);
}

Decoder::Crossing Decoder::alignToRising(bool& aligned, std::vector<bool>* levels,
                                         std::vector<std::uint64_t>* samples)
{
    bool rising = false, dataHigh = false;
    std::uint64_t sn = 0;
    Crossing crossing = Crossing::None;
    aligned = false;
    while (readUi(rising, dataHigh, sn, crossing)) {
        if (levels) levels->push_back(dataHigh);
        if (samples) samples->push_back(sn);
        if (rising) { aligned = true; break; }
    }
    return crossing;
}

Decoder::Crossing Decoder::readWindow(int n, std::vector<bool>& levels,
                                      std::vector<std::uint64_t>& samples)
{
    levels.clear();
    samples.clear();
    levels.reserve(n);
    samples.reserve(n);
    bool rising = false, dataHigh = false;
    std::uint64_t sn = 0;
    Crossing crossing = Crossing::None;
    while (static_cast<int>(levels.size()) < n) {
        if (!readUi(rising, dataHigh, sn, crossing)) return crossing;
        levels.push_back(dataHigh);
        samples.push_back(sn);
    }
    return Crossing::None;
}

void Decoder::takeRestarts(Crossing crossing)
{
    while (crossing != Crossing::None && mNextRestart < mRestarts.size()) {
        const Restart r = mRestarts[mNextRestart++];
        mResyncHeld = false;   // a restart frames afresh: the next resync holds first
        if (mInactive) stopPorts();   // every UI before the stretch has been fed
        mInactive = false;
        updateNextStop();
        crossing = r.resume ? resumeAt(crossing == Crossing::Rising)
                            : restartAt(r, crossing == Crossing::Rising);
    }
}

// A clock pause with no bring-up after it. A bus whose clock only stopped carries on in
// phase, and is decoded on as if nothing happened, the UIs read to find out included; one
// that lost UIs in the pause (an analyzer dropout, a joined capture) is re-framed on the
// wire's Column-0 phase at the window's column count (detected afresh, as at the start of
// a capture that begins mid-stream), as a resync would, but with the
// payload engine moved to the new phase too (UIs were lost to it as well).
Decoder::Crossing Decoder::resumeAt(bool rising)
{
    mRateWinUiCount = 0;              // no clock-rate window spans the pause
    // The pause's UI and those up to the next rising edge, where Column 0 can open.
    std::vector<bool> lead{mCrossHigh};
    std::vector<std::uint64_t> leadSamples{mCrossSample};
    const std::uint64_t leadUi = mCrossUi;
    Crossing crossing = Crossing::None;
    bool dataHigh = false;
    std::uint64_t sn = 0;
    while (!rising) {
        if (!readUi(rising, dataHigh, sn, crossing)) break;
        lead.push_back(dataHigh);
        leadSamples.push_back(sn);
    }
    if (mHalted) return Crossing::None;
    std::vector<bool> levels;
    std::vector<std::uint64_t> samples;
    const std::uint64_t segStartUi = leadUi + lead.size();   // the UI after the rising one
    if (rising && crossing == Crossing::None)
        crossing = readWindow(mSettings.dlv ? kDlvDetectWindow : kDetectWindow, levels,
                              samples);
    if (mHalted) return Crossing::None;
    // The column the window's first UI takes if the bus carried on in phase, and the one
    // the wire says. A short window cannot tell them apart: it decodes on. The column
    // count is detected afresh, as at the start of a capture that begins mid-stream; a pin
    // on the section a re-frame would open outranks it. A window it cannot read keeps the
    // current count, and a window with
    // no CRC-valid command at the current count keeps the current phase.
    int cols = mColumnCount;
    const int inPhase =
        static_cast<int>((static_cast<std::uint64_t>(mColumn) + (segStartUi - leadUi)) % cols);
    int startColumn = inPhase;
    if (levels.size() >= static_cast<std::size_t>(kResumeMinRows) * cols) {
        int phaseOffset = 0;
        const int pin = forcedColumnsForSection(static_cast<int>(mSegments.size()));
        const int c = pin ? pin : CColumnDetector::Detect(levels, &phaseOffset);
        if (c >= swi3s::kMinColumnCount && c <= swi3s::kMaxColumnCount) cols = c;
        // Detect's phase belongs to the count it detected; any other count (a pin, or the
        // current one) has its own Column-0 phase searched.
        bool found = true;
        if (pin || c != cols)
            phaseOffset = CColumnDetector::BestOffset(levels, cols, 1, &found);
        if (found || cols != mColumnCount)
            startColumn = (cols - phaseOffset % cols) % cols;
        if (!found && cols != mColumnCount) guessPhase("resume", samples.front(), cols);
    }
    if (cols == mColumnCount && startColumn == inPhase) {
        for (std::size_t i = 0; i < lead.size(); ++i)
            feed(lead[i] ? BIT_HIGH : BIT_LOW, leadSamples[i], leadUi + i);
    } else {
        // A framing unconfirmed up to the pause is confirmed as kept, as at a resync that
        // moves Column 0.
        confirmUnevidencedFraming();
        measureUiRate(samples);
        const int section = static_cast<int>(mSegments.size());   // the segment this opens
        if (cols != mColumnCount) {
            mColumnCount = cols;
            updateRowRateFromCapture(mColumnCount);
        }
        if (mDecodeAudio) {
            mEngine.SetStartColumn(startColumn);
            if (configureSection(cols, section, false, /*force=*/true)) {
                recordReconfig(segStartUi, startColumn);
                snapshotCheckpoint(segStartUi);
            }
        }
        resetFraming(startColumn);
    }
    return feedWindow(levels, samples, segStartUi, crossing);
}

// A later link bring-up: the bus restarts, so the decode does what run() does at the start
// of the capture. Column 0 opens on a rising clock edge, the geometry is the Safe-Lock count
// the bring-up selected (its phase found from a fresh window; DLV's recovered clock locks
// again at the bring-up's first Row Sync, which opens Column 0), and a new segment begins.
// A Cold Start resets the bus, so the register model goes back to its reset values and the
// payload engine is reconfigured from them, which stops every port the old configuration
// ran; a Warm Start keeps the registers, and its ports resume on the new phase. The
// section the restart opens takes its ports from its configuration source (ConfigSource).
// Bus rows stay continuous, as across a resync.
Decoder::Crossing Decoder::restartAt(const Restart& r, bool rising)
{
    // The bring-up frames afresh: a framing unconfirmed up to it is confirmed as kept, and so
    // is a lapse of the Ping interval before it.
    confirmUnevidencedFraming();
    confirmPingLapse();
    // The SSCR that entered Sleeping takes effect at the stop, in the restart's first row.
    if (!r.cold && mPendingSspCommit) applyCommit(static_cast<std::int64_t>(mRowCounter) + (mColumn != 0));
    if (r.cold) {
        resetRegisters(true);
        if (!mSettings.dlv) mCdsColumn = swi3s::kCdsColumn;   // DLV: once the count is settled
        mParser.SetShortProtocolSpacer(mRegisters.ShortProtocolSpacer());
        mSegmentColdStart = true;
    }
    mSegmentRestart = true;
    mRateWinUiCount = 0;              // the clock rate is measured afresh from here
    const int section = static_cast<int>(mSegments.size());   // the segment this opens
    const Columns columns = restartColumns(r, section);
    if (columns.guessed)
        mGuesses.push_back({"warm-start", r.sample, "the capture holds no committed NumColumns",
                            std::to_string(columns.count)});
    // A Cold Start sets the bus count whether or not its window holds a UI, so a restart that
    // follows within it frames from that count.
    if (r.cold && !mSettings.dlv) mColumnCount = columns.count;
    // A recovered clock locks again at the bring-up's first Row Sync, framing its geometry
    // from there, so the count is settled first; the next UI is that row's alignment edge.
    if (mSettings.dlv) {
        mColumnCount = columns.count;
        if (r.cold) mCdsColumn = dlvResetCdsColumn(mSettings.cdsHorizontalStart, mColumnCount);
        else mCdsColumn = committedCdsColumn(mColumnCount);
        mSrc.SetCdsColumn(mCdsColumn);
        mSrc.Reacquire(r.sample, mColumnCount);
        rising = false;
    }
    Crossing crossing = Crossing::None;
    if (!rising) {
        bool aligned = false;
        crossing = alignToRising(aligned);
        if (!aligned) return crossing;
    }
    std::uint64_t segStartUi = mSrc.UiIndex();   // source UI of the new segment's Column 0

    const int kWindow = mSettings.dlv ? kDlvDetectWindow : kDetectWindow;
    std::vector<bool> levels;
    std::vector<std::uint64_t> samples;
    crossing = readWindow(kWindow, levels, samples);
    if (mHalted) return Crossing::None;
    if (levels.empty()) return crossing;
    measureUiRate(samples);

    // DLV's Column 0 is the row the source locked on, as in run().
    if (!mSettings.dlv) mColumnCount = columns.count;
    bool phaseFound = true;
    const int phaseOffset =
        mSettings.dlv ? 0 : CColumnDetector::BestOffset(levels, mColumnCount, 1, &phaseFound);
    if (!phaseFound) guessPhase("restart", samples.front(), mColumnCount);
    const int startColumn = (mColumnCount - phaseOffset % mColumnCount) % mColumnCount;
    updateRowRateFromCapture(mColumnCount);
    // A row the stop cut short keeps its number and the restart's first whole row opens
    // the next. DLV numbers its rows by their Row Sync Points (one per Column 0 fed); on
    // FBCSE a window that opens mid-row ends the cut-short row's number at its first
    // Column 0, and one that opens on Column 0 opens the next row at once.
    if (mColumn != 0 && (mSettings.dlv || startColumn == 0)) ++mRowCounter;

    // Every port restarts with the bus, on the new Column-0 phase: always a full
    // Configure, even of a config that did not change (a Warm Start's).
    if (mDecodeAudio) {
        mEngine.SetStartColumn(startColumn);
        if (configureSection(mColumnCount, section, false, /*force=*/true)) {
            recordReconfig(segStartUi, startColumn);
            snapshotCheckpoint(segStartUi);
        }
    }

    resetFraming(startColumn);
    // The Ping interval is watched from the bring-up's first row: commands that fail to decode
    // over it record the bring-up's framing, which a phase no command places records already.
    if (mCommandDecoded && phaseFound)
        mPingWatch = PingWatch{static_cast<std::int64_t>(mRowCounter),
                               std::make_pair(samples.front(), mColumnCount), {}};
    return feedWindow(levels, samples, segStartUi, crossing);
}

Decoder::Columns Decoder::restartColumns(const Restart& r, int section) const
{
    if (!r.cold)
        return committedColumns(section);
    const bool selected = r.columns >= swi3s::kMinColumnCount && r.columns <= swi3s::kMaxColumnCount;
    return pinnedColumns(section, {selected ? r.columns : swi3s::kColdStartColumnCount, false});
}

Decoder::Columns Decoder::committedColumns(int section) const
{
    const int committed = mRegisters.ColumnCount();
    if (committed >= swi3s::kMinColumnCount && committed <= swi3s::kMaxColumnCount)
        return pinnedColumns(section, {committed, false});
    return pinnedColumns(section, {mColumnCount, true});
}

Decoder::Columns Decoder::pinnedColumns(int section, Columns wire) const
{
    if (int pin = forcedColumnsForSection(section))
        return {pin, false};
    return wire;
}

int Decoder::committedCdsColumn(int columns) const
{
    SwI3sConfig at;
    at.CdsHorizontalStart = mRegisters.CdsHorizontalStart();
    return at.cdsColumn(columns, mCdsColumn);
}

void Decoder::applyCommit(std::int64_t row)
{
    if (mPendingSspCmdIndex >= 0 && mPendingSspCmdIndex < static_cast<std::int64_t>(mCommands.size()))
        mCommands[mPendingSspCmdIndex].effectiveRow = row;
    // Under a whole CSV a Commit Group 0 commit takes the CSV's NumColumns_Next for a device
    // whose write the capture does not hold, as the CSV is the state the capture starts from.
    if (mWholeCsv && (mPendingSspGroup & 0x1) != 0)
        for (int dev = 0; dev < swi3s::kMaxPeripherals; ++dev) {
            if (!(mPendingSspDevices & (1u << dev))) continue;
            if (mRegisters.KnownNext(dev, swi3s::reg::kNumColumns_Next)) continue;
            if (auto csv = mWholeCsvRegisters.HeldNext(dev, swi3s::reg::kNumColumns_Next))
                mRegisters.Infer(dev, swi3s::reg::kNumColumns_Next, *csv);
        }
    mRegisters.Commit(mPendingSspGroup, mPendingSspDevices);
    mWholeCsvRegisters.Commit(mPendingSspGroup, mPendingSspDevices);
    mParser.SetShortProtocolSpacer(mRegisters.ShortProtocolSpacer());
}

void Decoder::guessPhase(const char* site, std::uint64_t sample, int columns)
{
    mGuesses.push_back({site, sample, "no CRC-valid command places Column 0",
                        std::to_string(columns)});
}

void Decoder::confirmUnevidencedFraming()
{
    // A stretch with no CRC-valid command before it, in a decode whose leading window framed
    // none at any count, lies in the stretch `leading-detect` records: it is dropped.
    if (mFramingUnconfirmed && (mCommandDecoded || !mLeadWithoutEvidence))
        mUnevidencedFramings.push_back(*mFramingUnconfirmed);
    mFramingUnconfirmed.reset();
}

void Decoder::confirmPingLapse()
{
    if (mPingWatch && mPingWatch->lapse) mUnevidencedFramings.push_back(*mPingWatch->lapse);
    mPingWatch.reset();
}

void Decoder::resetRegisters(bool atColdStart)
{
    if (atColdStart) nameUnheldEnables();
    mRegisters.Reset(atColdStart);
    if (mWholeCsv) mWholeCsvRegisters = modelFromConfig(*mWholeCsv);
    mPortsKnown.clear();
    mAllPortsKnown = atColdStart;
}

void Decoder::groundPorts(const SwI3sConfig* configuredFrom, const SwI3sConfig& cfg)
{
    const auto runs = [](const SwI3sConfig& c, int dev, int dp) {
        return std::any_of(c.dps.begin(), c.dps.end(), [&](const SwI3sDpConfig& d) {
            return d.deviceNum == dev && d.dpNumber == dp && d.Enabled && d.numChannels() > 0;
        });
    };
    for (const SwI3sDpConfig& d : cfg.dps) {
        if (!d.Enabled || d.numChannels() == 0) continue;
        const std::pair<int, int> port{d.deviceNum, d.dpNumber};
        if (configuredFrom && !mAllPortsKnown && !mPortsKnown.count(port) &&
            !runs(*configuredFrom, d.deviceNum, d.dpNumber))
            mEngine.MarkJoinedRunning(d.deviceNum, d.dpNumber);
        mPortsKnown.insert(port);
    }
    for (int dev = 0; dev < swi3s::kMaxPeripherals; ++dev)
        for (int dp = 0; dp < swi3s::reg::kMaxDataPorts; ++dp)
            if (mRegisters.Written(dev, swi3s::reg::DpAddr(dp, swi3s::reg::kDpEnableCh0HCount_N)))
                mPortsKnown.insert({dev, dp});
}

void Decoder::nameUnknown(const SwI3sDpConfig& d, const std::string& basis,
                          std::map<std::string, long long> values)
{
    const std::string port =
        (d.deviceNum < 0 ? std::string("Manager") : "device " + std::to_string(d.deviceNum)) +
        " DP" + std::to_string(d.dpNumber);
    const bool named = std::any_of(mGuesses.begin(), mGuesses.end(), [&](const Guess& g) {
        return g.site == "unknown-field" && g.what == port && g.basis == basis;
    });
    if (!named) mGuesses.push_back({"unknown-field", 0, basis, port, std::move(values)});
}

void Decoder::nameUnheldEnables()
{
    if (!mDecodeAudio || mSegments.empty() || mSegments.back().configSource != ConfigSource::Wire)
        return;
    for (int dev = 0; dev < swi3s::kMaxPeripherals; ++dev) {
        if (!mRegisters.AnyRegister(dev) && !mPinged.count(dev)) continue;
        std::vector<int> held;
        for (int dp = 0; dp < swi3s::reg::kMaxDataPorts; ++dp)
            if (mRegisters.EnableKnown(dev, dp) || mRanEnabled.count({dev, dp})) held.push_back(dp);
        if (static_cast<int>(held.size()) == swi3s::reg::kMaxDataPorts) continue;
        // "DP0, DP1 and DP4 to DP31": a run of three or more ports is written as a range.
        std::vector<std::string> runs;
        for (std::size_t i = 0; i < held.size();) {
            std::size_t j = i;
            while (j + 1 < held.size() && held[j + 1] == held[j] + 1) ++j;
            if (j >= i + 2) {
                runs.push_back("DP" + std::to_string(held[i]) + " to DP" + std::to_string(held[j]));
                i = j + 1;
            } else {
                runs.push_back("DP" + std::to_string(held[i]));
                ++i;
            }
        }
        std::string names;
        for (std::size_t i = 0; i < runs.size(); ++i)
            names += (i == 0 ? "" : i + 1 == runs.size() ? " and " : ", ") + runs[i];
        const std::string what = "device " + std::to_string(dev);
        const std::string basis =
            (held.empty() ? std::string("no data port is run by the decode or has its EnableCh "
                                        "in the capture; any port")
                          : "only " + names +
                                (held.size() == 1 ? " is run by the decode or has its"
                                                  : " are run by the decode or have their") +
                                " EnableCh in the capture; any other port") +
            " may run unseen and is not decoded; import the Visualizer config CSV if one runs";
        const bool named = std::any_of(mGuesses.begin(), mGuesses.end(), [&](const Guess& g) {
            return g.site == "unknown-field" && g.what == what && g.basis == basis;
        });
        if (!named) mGuesses.push_back({"unknown-field", 0, basis, what});
    }
}

void Decoder::nameUnknownFields(const SwI3sConfig& cfg)
{
    for (const SwI3sDpConfig& d : cfg.dps) {
        if (!d.Enabled || d.numChannels() == 0 || d.deviceNum < 0) continue;
        // Held by the capture, or set by a what-if register override.
        const auto known = [&](int dev, U32 addr) {
            return mRegisters.Known(dev, addr) ||
                   std::any_of(mSettings.registerOverrides.begin(),
                               mSettings.registerOverrides.end(),
                               [&](const std::tuple<int, int, std::uint32_t, int>& o) {
                                   return std::get<1>(o) == dev && std::get<2>(o) == addr;
                               });
        };
        const bool scramblerSet = std::any_of(
            mSettings.scramblerOverrides.begin(), mSettings.scramblerOverrides.end(),
            [&](const std::tuple<int, int, int>& o) {
                return std::get<0>(o) == d.deviceNum && std::get<1>(o) == d.dpNumber;
            });
        for (const CRegisterModel::FieldRead& f : mRegisters.PortFieldReads(d.deviceNum, d.dpNumber)) {
            if (scramblerSet && f.name == "ScramblerEn") continue;
            if (!std::all_of(f.addrs.begin(), f.addrs.end(),
                             [&](U32 a) { return known(f.dev, a); }))
                mUnknownFields[{d.deviceNum, d.dpNumber}].emplace(f.name, f.value);
        }
    }
}

void Decoder::feed(BitState level, std::uint64_t sampleNumber, std::uint64_t srcUi)
{
    // Decode progress (see Decoder.h progressUis()): one UI, one increment of a relaxed
    // single-writer counter.
    ++mProgressUis;
    mLastFedSample = sampleNumber;

    // DLV: record every Column-0 UI's sample as a Row Sync Point, from the decoder's
    // OWN framing (mColumn is re-aligned on resync), so the recovered-clock RSP marks
    // sit on the true S0→S1 row boundaries — the sample source's internal row counter
    // can diverge after a re-hunt and drift off the real edges. FBCSE marks come from
    // clock_edges (one edge per UI), so it doesn't need this.
    if (mSettings.dlv && mColumn == 0)
        mRowSyncSamples.push_back(sampleNumber);

    // Continuously track the forwarded-clock rate so a mid-capture clock-rate
    // change (without a column-count change) is reflected in the reported row /
    // audio sample rates — the resync watchdog only fires on framing loss. The
    // accumulate fast-path is inlined here (2 stores per edge); only the once-per-
    // window measurement calls out to closeUiRateWindow().
    if (mRateWinUiCount == 0) {
        mRateWinFirstSample = sampleNumber;
        mRateWinLastSample = sampleNumber;
        mRateWinUiCount = 1;
    } else {
        mRateWinLastSample = sampleNumber;
        if (++mRateWinUiCount >= kRateWindowUis)
            closeUiRateWindow();
    }

    // Framing-health tracking for auto re-sync runs per Row at the row wrap
    // below (command confidence is a Row count), so nothing to do per-UI here.

    // CDS column: FBCSE = Column 0 (NRZS-coded); DLV = CDS_HorizontalStart (plain NRZ,
    // the mid-UI level IS the bit — no NRZS). Sync1 (Col 0) / Sync0 (last col) framing in
    // DLV carries no CDS and no port, so it's simply not the CDS column and no port claims it.
    if (mColumn == mCdsColumn) {
        bool bit = mSettings.dlv ? (level == BIT_HIGH) : mNrzs.Decode(level);
        // Anchor the current segment at its first real Column-0 CDS bit: record
        // (source UI, sample, column count, cumulative row base) so the symbol
        // viewer can window into this segment and compute matching row numbers as
        // rowBase + (symbolUi - startUi) / columnCount. Anchoring at an actual
        // Column-0 bit makes that exact regardless of the phase-offset alignment.
        if (mSegmentPending) {
            mSegments.push_back({srcUi, sampleNumber, mColumnCount,
                                 static_cast<std::int64_t>(mRowCounter), mSegmentRestart,
                                 mSegmentColdStart, mCdsColumn,
                                 sourceOf(static_cast<int>(mSegments.size()), mColumnCount)});
            mSegmentPending = false;
            mSegmentRestart = false;
            mSegmentColdStart = false;
        }
        // Record this CDS bit's row so a completed command can be back-dated to
        // its starting comma's row (see recordCommand). Bounded: the interior +
        // spacer bits are popped as each command resolves, but cap it anyway so a
        // command that never completes (garbled stretch) can't grow it forever.
        mCdsBitRows.emplace_back(sampleNumber, static_cast<std::int64_t>(mRowCounter));
        if (mCdsBitRows.size() > 1u << 20) mCdsBitRows.pop_front();
        if (mParser.PushCdsBit(bit, sampleNumber)) {
            const SwI3sCommand& cmd = mParser.Command();
            // Record every completed phase for the command table (r.crcValid lets
            // the UI flag a bad phase); but only MUTATE snooped state on a good CRC.
            recordCommand(cmd);

            // Only a CRC-valid phase proves both that the framing is healthy and
            // that the decoded fields are trustworthy. A phase decoded at the wrong
            // column count still parses, but with a bad CRC -- applying its
            // (garbled) writes or commit would corrupt the snooped register /
            // geometry state, and letting a bad CRC reset the watchdog would stop a
            // reconfiguration (e.g. 2 -> 8 columns) from ever triggering a re-sync.
            // So gate every state mutation on crcValid; a run of bad CRCs is exactly
            // what the watchdog needs to see to re-sync.
            if (cmd.crcValid) {
                mRowsSinceCommand = 0;
                mResyncHeld = false;
                mFramingUnconfirmed.reset();
                mCommandDecoded = true;
                // A lapse stands when this command started after the interval; one that
                // started inside it was in flight where the interval ran out.
                const std::int64_t row = mCommands.back().busRow;
                if (mPingWatch && row - mPingWatch->fromRow > kPingIntervalRows)
                    confirmPingLapse();
                mPingWatch.reset();
                if (mSettings.dlv && forcedColumnCount() != 0) mPingWatch = PingWatch{row, {}, {}};
                const bool runningWrite = changesRunningPortControl(cmd);
                mRegisters.OnCommand(cmd);
                mWholeCsvRegisters.OnCommand(cmd);
                if (runningWrite) mCommands.back().runningPortWriteError = true;
                if (writesReadOnly(cmd)) mCommands.back().readOnlyWriteError = true;

                // A single-ranked WriteA32 to a register BuildConfig reads takes committed
                // effect IMMEDIATELY (no commit) — a data-port register (PortControl, FlowMode,
                // SampleSizeGrouping, ...) or the SLC SkippingDenominator. Reconfigure the
                // engine at the next row boundary so the decode tracks the register state
                // however it was set, not only at a commit. (Dual-ranked writes stage and take
                // effect at their commit.) Every byte the write covers is asked: a write may
                // start on a byte that is not immediate and cover one that is.
                if (cmd.phase == swi3s::kPhaseWrite && cmd.opcode == swi3s::kOpWriteA32 &&
                    cmd.hasAddress) {
                    for (std::size_t bi = 0; bi < cmd.data.size(); ++bi) {
                        const U32 a = cmd.address + static_cast<U32>(bi);
                        const bool configReg = a >= swi3s::reg::kDpBase ||
                                               a == swi3s::reg::kSkippingDenomHi ||
                                               a == swi3s::reg::kSkippingDenomLo;
                        if (configReg && mRegisters.WriteIsImmediate(a)) {
                            mPendingImmediateReconfig = true;
                            break;
                        }
                    }
                }

                // ERROR CHECK (see CommandRec::enablechCurrError): a WriteA32 that touches an
                // EnableCh _CURR byte (0xC1/0xD0/0xD1 within a DP block) writes the channel-
                // enable register's committed rank directly, bypassing the normal _NEXT ->
                // _CURR promotion at an SSP/Commit. Per the SWI3S specification, EnableCh is dual-ranked
                // for exactly this reason: an immediate change to which channels transport is
                // only safe when the port's Interval is 1 Row (every row transports, so there
                // is no mid-interval phase for the channel set to change under). Flag it
                // whenever the addressed port's (committed) Interval register != 0. A single
                // WriteA32 can span several consecutive registers (CRegisterModel::OnCommand
                // increments the address per byte), so check every byte's address, not just
                // the command's base address. Mirrors OnCommand's own DeviceMaskValid() guard —
                // a malformed multicast Write can't be attributed to one device's Interval.
                if (cmd.phase == swi3s::kPhaseWrite && cmd.opcode == swi3s::kOpWriteA32 &&
                    cmd.hasAddress && cmd.DeviceMaskValid()) {
                    int dev = firstSelectedDevice(cmd.deviceMask);
                    for (std::size_t bi = 0; bi < cmd.data.size(); ++bi) {
                        U32 a = cmd.address + static_cast<U32>(bi);
                        if (!swi3s::reg::InDpBlock(a)) continue;
                        U32 off = swi3s::reg::DpOffsetOf(a);
                        if (!swi3s::reg::IsEnableChCurrOffset(off)) continue;
                        int dp = swi3s::reg::DpIndexOf(a);
                        if (sectionRegisters().CurrentInterval(dev, dp) != 0) {
                            mCommands.back().enablechCurrError = true;
                            break;   // flagged; no need to scan the rest of the write
                        }
                        // This byte's port has Interval == 1 Row (safe), but a LATER
                        // byte can span a DIFFERENT port's EnableCh_CURR whose Interval
                        // != 0 — so keep scanning rather than breaking on the first hit.
                    }
                }

                // A confirmed commit (SSCR or DSCR) is SYNCED: it takes effect at its
                // Row_Delay row, not immediately — so defer the register commit + engine
                // reconfigure to that row (below), the same as an SSP. The only
                // difference is a DSCR does NOT re-anchor the SSP (see mPendingSspSyncPoint).
                // An SSPA (Announce with sync point, not a commit) re-anchors only.
                // A Row_Delay outside 14..15 (Section 9.1.13) names no SSP row: the
                // command schedules nothing and carries CommandRec::rowDelayError.
                bool willCommit = cmd.isCommit && cmd.commitConfirmed;
                bool sspaReanchor = cmd.hasSyncPoint && !cmd.isCommit;
                const bool rowDelayValid = cmd.rowDelay >= swi3s::kSspRowDelayMin &&
                                           cmd.rowDelay <= swi3s::kSspRowDelayMax;
                if ((willCommit || sspaReanchor) && !rowDelayValid)
                    mCommands.back().rowDelayError = true;
                if ((willCommit || sspaReanchor) && rowDelayValid) {
                    int spo = mRegisters.SyncPointOffset(firstSelectedDevice(cmd.deviceMask));
                    int delay = static_cast<int>(cmd.rowDelay) - spo;
                    if (delay < 0) delay = 0;
                    mPendingSspRow = static_cast<std::int64_t>(mRowCounter) + 1 + delay;
                    mPendingSspCommit = willCommit;
                    mPendingSspSyncPoint = cmd.hasSyncPoint;   // DSCR (false) commits but no re-anchor
                    mPendingSspGroup = cmd.groupMask;
                    mPendingSspDevices = cmd.deviceMask;
                    // Remember the command that generated this SSP. A commit uses it to
                    // record effectiveRow (the authoritative commit point, written only in
                    // the commit branch below); either kind uses it to carry an
                    // unexpected-SSP flag, so an SSPA needs the marker too. recordCommand
                    // just appended it, so it's the last element.
                    mPendingSspCmdIndex = static_cast<std::int64_t>(mCommands.size()) - 1;
                }
            }
        }
    } else {
        if (!mSettings.dlv) mNrzs.Observe(level);   // DLV has no NRZS reference to maintain
    }

    if (mEngine.Enabled()) {
        bool payloadBit = (level == BIT_HIGH);
        // Append decoded samples straight into mAudio (Tick appends, never clears) —
        // no per-sample scratch→AudioRec copy.
        mEngine.SetBusRow(static_cast<long long>(mRowCounter));
        mEngine.Tick(payloadBit, sampleNumber, mAudio);
    }

    if (++mColumn == mColumnCount) {
        mColumn = 0;
        ++mRowCounter;
        // Framing health for auto re-sync (see header). Command confidence is lost after
        // kCommandConfidenceRows Rows with no CRC-valid command, so count Rows here (reset
        // on a good command below). Auto mode only: a forced column count is authoritative
        // and must not be overridden. A DLV decode at a forced count keeps its framing over
        // each such stretch, as the resync it does not run. The Ping interval lapses at the
        // first Row more than kPingIntervalRows after the Row it is watched from.
        if (mPingWatch && !mPingWatch->lapse &&
            static_cast<std::int64_t>(mRowCounter) - mPingWatch->fromRow > kPingIntervalRows)
            mPingWatch->lapse =
                mPingWatch->framing.value_or(std::make_pair(sampleNumber, mColumnCount));
        const bool watched = forcedColumnCount() == 0 || mSettings.dlv;
        if (watched && ++mRowsSinceCommand > kCommandConfidenceRows) {
            if (mRowsSinceCommand == kCommandConfidenceRows + 1) {
                // The framing is kept from here until the resync runs, and after it if the
                // capture ends first.
                confirmUnevidencedFraming();
                mFramingUnconfirmed = std::make_pair(sampleNumber, mColumnCount);
            }
            if (forcedColumnCount() == 0) mNeedResync = true;
            else mRowsSinceCommand = 0;
        }
        // Absolute source UI of Column 0 of the row we're entering — the UI at which a
        // re-anchor/reconfigure done here takes effect on the payload engine (the next
        // tick). Used to key the windowed-decode transport events + checkpoints.
        const std::uint64_t evUi = srcUi + 1;
        // A commit whose NumColumns_Next the capture does not hold waits for the UIs after
        // it (redetect); every other row boundary is taken now.
        if (needsRedetect()) {
            mRedetectPending = true;
            mRedetectEvUi = evUi;
            return;
        }
        rowBoundary(evUi);
    }
}

bool Decoder::needsRedetect() const
{
    return !mSettings.dlv && forcedColumnCount() == 0 && commitColumnsUnheld();
}

bool Decoder::commitColumnsUnheld() const
{
    if (mPendingSspRow < 0 || static_cast<std::int64_t>(mRowCounter) < mPendingSspRow) return false;
    if (!mPendingSspCommit || (mPendingSspGroup & 0x1) == 0 || mPendingSspDevices == 0)
        return false;
    if (forcedColumnsForSection(static_cast<int>(mSegments.size())) != 0) return false;
    const int dev = firstSelectedDevice(mPendingSspDevices);
    return !mRegisters.KnownNext(dev, swi3s::reg::kNumColumns_Next) &&
           !(mWholeCsv && mWholeCsvRegisters.HeldNext(dev, swi3s::reg::kNumColumns_Next));
}

void Decoder::redetect(const std::vector<bool>& levels, std::size_t from, std::uint64_t sample)
{
    // levels[from] is the last UI fed (the NRZS reference); Column 0 of the SSP row is the
    // next, index 1 of the scored window.
    const std::size_t end = std::min(levels.size(), from + 1 + static_cast<std::size_t>(kDetectWindow));
    const std::vector<bool> window(levels.begin() + static_cast<std::ptrdiff_t>(from),
                                   levels.begin() + static_cast<std::ptrdiff_t>(end));
    int best = 0;
    int bestPhases = 0;
    for (int c = swi3s::kMinColumnCount; c <= swi3s::kMaxColumnCount; c += 2) {
        const int n = CColumnDetector::Score(window, c, 1);
        if (n > bestPhases) { best = c; bestPhases = n; }
    }
    const std::string basis = "the commit's NumColumns_Next is not in the capture";
    if (bestPhases >= 2) {
        for (int dev = 0; dev < swi3s::kMaxPeripherals; ++dev) {
            if (!(mPendingSspDevices & (1u << dev))) continue;
            mRegisters.Infer(dev, swi3s::reg::kNumColumns_Next, static_cast<U8>(best - 1));
            mWholeCsvRegisters.Infer(dev, swi3s::reg::kNumColumns_Next, static_cast<U8>(best - 1));
        }
        mGuesses.push_back({"re-detect", sample, basis, std::to_string(best)});
    } else {
        mGuesses.push_back({"re-detect", sample,
                            basis + " and no CRC-valid command after it frames a count",
                            std::to_string(mColumnCount)});
    }
    mRedetectPending = false;
    rowBoundary(mRedetectEvUi);
}

Decoder::Crossing Decoder::feedWindow(std::vector<bool>& levels, std::vector<std::uint64_t>& samples,
                                      std::uint64_t firstUi, Crossing crossing)
{
    for (std::size_t i = 0; i < levels.size(); ++i) {
        feed(levels[i] ? BIT_HIGH : BIT_LOW, samples[i], firstUi + i);
        if (!mRedetectPending) continue;
        const std::size_t ahead = levels.size() - i - 1;
        if (crossing == Crossing::None && !mHalted &&
            ahead < static_cast<std::size_t>(kDetectWindow)) {
            std::vector<bool> more;
            std::vector<std::uint64_t> moreSamples;
            crossing = readWindow(kDetectWindow - static_cast<int>(ahead), more, moreSamples);
            levels.insert(levels.end(), more.begin(), more.end());
            samples.insert(samples.end(), moreSamples.begin(), moreSamples.end());
        }
        redetect(levels, i, i + 1 < samples.size() ? samples[i + 1] : samples[i]);
    }
    return crossing;
}

void Decoder::rowBoundary(std::uint64_t evUi)
{
    // A row ended since a config CSV's port was configured unphased (configureSection): it
    // ran at the decode's phase unless an SSP re-anchored it in the row boundary where it was
    // configured, as a commit's own SSP does.
    if (mSspPhaseCandidate) {
        if (!mSspSeen && !mSspPhaseSample) mSspPhaseSample = mSspPhaseCandidate;
        mSspPhaseCandidate.reset();
    }
    // Manual SSP: re-anchor the payload engine at the chosen row (reduced to the
    // first congruent row near the start). This row becomes row_in_interval == 0.
    if (mSspSyncRow >= 0 && static_cast<std::int64_t>(mRowCounter) == mSspSyncRow) {
        if (mEngine.Enabled()) { mEngine.SyncToSSP(); recordSync(evUi); snapshotCheckpoint(evUi); }
        mSspSyncRow = -1;                 // once (the phase then holds for the capture)
    }
    if (mPendingSspRow >= 0 && static_cast<std::int64_t>(mRowCounter) >= mPendingSspRow) {
        // Where the SSP lands for the ports running when it arrives, before the commit
        // it carries rebuilds them.
        const CPayloadEngine::SspCheck sspAtArrival =
            (mPendingSspSyncPoint && mEngine.Enabled()) ? mEngine.CheckSsp()
                                                        : CPayloadEngine::SspCheck{};
        if (mPendingSspCommit) {
            // A PHY3 commit whose NumColumns_Next is not held keeps the framing it had.
            if (mSettings.dlv && commitColumnsUnheld())
                mUnheldColumnsCommits.insert(
                    (mPendingSspCmdIndex >= 0 &&
                     mPendingSspCmdIndex < static_cast<std::int64_t>(mCommands.size()))
                        ? mCommands[mPendingSspCmdIndex].startSample : mLastFedSample);
            // The commit takes effect at the SSP row, which the command records as its
            // effectiveRow (the UI reads this rather than re-estimating the SSP).
            applyCommit(mPendingSspRow);
            // The frame geometry follows a committed NumColumns, with a config CSV or
            // without, and with or without audio decode; only the payload engine below
            // needs decode_audio. A pin outranks the committed width on the section the commit opens:
            // the index a width change would give it, else the current section.
            const int committed = mRegisters.ColumnCount();
            const bool willOpenSection = (committed >= swi3s::kMinColumnCount &&
                                          committed <= swi3s::kMaxColumnCount &&
                                          committed != mColumnCount);
            const int newCols = committedColumns(
                willOpenSection ? static_cast<int>(mSegments.size())
                                : std::max(0, static_cast<int>(mSegments.size()) - 1)).count;
            const bool colsChanged = newCols != mColumnCount;
            if (colsChanged) {
                // A reconfiguration (e.g. Safe-Lock-2 → 8 columns) changes
                // the bus geometry: anchor a NEW segment at the next
                // Column-0 bit so the grid/timeline see the width-over-time
                // (the old width applied before this commit, the new one
                // after).
                mColumnCount = newCols;
                mSegmentPending = true;
                // DLV: the recovered-clock source subdivides each row by the
                // column count, so push the new count (fires at a row boundary,
                // where mColumn just wrapped). No-op for the forwarded-clock source.
                mSrc.SetColumns(newCols);
            }
            // PHY3: from this row the CDS is read at the committed
            // CDS_HorizontalStart (between Sync1 and Sync0); a move opens a new
            // segment, as a width change does.
            if (mSettings.dlv) {
                const int cds = committedCdsColumn(mColumnCount);
                if (cds != mCdsColumn) {
                    mCdsColumn = cds;
                    mSegmentPending = true;
                }
            }
            updateRowRateFromCapture(mColumnCount);
            // Section index being (re)configured: the pending new segment
            // (width changed) takes the next index; otherwise it's the
            // current segment (a same-width DP-config commit).
            int sectionIndex = mSegmentPending
                ? static_cast<int>(mSegments.size())
                : static_cast<int>(mSegments.size()) - 1;
            if (sectionIndex < 0) sectionIndex = 0;
            // This reconfigure fires at a row boundary (mColumn just wrapped
            // to 0), so the new ports start exactly on Column 0. A DSCR (no SSP,
            // same geometry) preserves surviving ports' phase; anything that
            // re-anchors or changes the column grid does a full (re)build.
            if (mDecodeAudio) {
                mEngine.SetStartColumn(0);
                bool preservePhase = !mPendingSspSyncPoint && !colsChanged;
                if (configureSection(mColumnCount, sectionIndex, preservePhase,
                                     /*force=*/false, /*atCommit=*/true))
                    recordReconfig(evUi, 0, preservePhase);   // new config epoch (windowed decode)
            }
            mPendingImmediateReconfig = false;   // this commit already reconciled
        }
        // Re-anchor the ports' interval timing only for events that generate an SSP
        // (SSCR / SSPA). A DSCR is synced but must NOT reset the SSP, so it skips this.
        if (mEngine.Enabled() && mPendingSspSyncPoint) {
            mEngine.SyncToSSP();
            mSspSeen = true;
            recordSync(evUi);
            // Flag an unexpected SSP on the command that generated it
            // (CommandRec::unexpectedSspError).
            if (sspAtArrival.unexpected() && mPendingSspCmdIndex >= 0 &&
                mPendingSspCmdIndex < static_cast<std::int64_t>(mCommands.size())) {
                CommandRec& rec = mCommands[mPendingSspCmdIndex];
                rec.unexpectedSspError = true;
                rec.unexpectedSspMidInterval = sspAtArrival.midInterval;
            }
        }
        // Checkpoint the post-re-anchor phase so a windowed re-decode can restore it
        // (every commit/SSP gets one, bounding fast-forward regardless of spacing).
        snapshotCheckpoint(evUi);
        mPendingSspRow = -1;
        mPendingSspCommit = false;
        mPendingSspSyncPoint = false;
        mPendingSspCmdIndex = -1;
    }
    // Immediate (single-ranked) config write: reflect it in the engine now, phase-
    // preserving (no SSP re-anchor), so the register state drives the decode however
    // it was set. A commit firing this row already rebuilt and cleared the flag.
    if (mPendingImmediateReconfig) {
        mPendingImmediateReconfig = false;
        updateRowRateFromCapture(mColumnCount);
        if (mDecodeAudio) {
            int sectionIndex = static_cast<int>(mSegments.size()) - 1;
            if (sectionIndex < 0) sectionIndex = 0;
            mEngine.SetStartColumn(0);
            if (configureSection(mColumnCount, sectionIndex, /*preservePhase=*/true)) {
                recordReconfig(evUi, 0, /*preservePhase=*/true);
                snapshotCheckpoint(evUi);
            }
        }
    }
    // Periodic transport-phase checkpoint so a windowed re-decode never fast-forwards
    // more than kCheckpointRows rows even across a long commit/SSP-free stretch. Taken
    // AFTER any re-anchor above so it reflects the post-event phase.
    if (mEngine.Enabled() && (mRowCounter % kCheckpointRows) == 0)
        snapshotCheckpoint(evUi);
}

} // namespace swi3score

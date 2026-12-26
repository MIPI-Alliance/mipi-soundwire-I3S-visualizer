// Audio payload reconstruction engine.
//
// Drives one CDataPort per enabled dataport in lockstep with the bus (ticked
// every UI), reads the physical data line at each data bit's sample point,
// descrambles per channel (when ScramblerEn), and assembles MSB-first samples
// into values. TX_PRESENT bits are passed through the channel descrambler to
// keep its LFSR in step (they are scrambled too) but are not placed into a
// sample. Guard/Tail are not scrambled and carry no audio. A flow-control port's DRQ
// bit is descrambled by the port's own FCP descrambler when FCP_ScramblerEn is set.
//
// A channel's or FCP's scrambler LFSR is seeded when the channel or port is enabled, or
// when its scrambler enable (ScramblerEn, FCP_ScramblerEn) turns on, on every path, and
// runs on across intervals and SSPs; Configure and Reconfigure state which reconfigures
// carry it.

#ifndef SWI3S_CPAYLOADENGINE_H
#define SWI3S_CPAYLOADENGINE_H

#include <map>
#include <deque>
#include <tuple>
#include <vector>
#include <cstdio>
#include <LogicPublicTypes.h>

#include "CDataPort.h"
#include "CFlowControlPort.h"
#include "CDescrambler.h"
#include "CDpConfig.h"

struct AudioSample
{
    int dp = 0;
    int deviceNum = -1;
    int channel = 0;
    U64 value = 0;
    int sampleSize = 0;     // bits in the sample
    U64 index = 0;          // running per-(dp,channel) sample count
    U64 startSample = 0;
    U64 endSample = 0;
    // The bus row at which the interval that carried the sample opened; with
    // SubRowInterval, the sample's own row. In the decode's continuous row count.
    long long transportRow = 0;
    // --- Flow control (ABI 7) -------------------------------------------------
    // The owning port's flow mode (0 NORMAL, 1 TX_CONTROLLED, 2 RX_CONTROLLED,
    // 3 ASYNC). NORMAL samples always transport; in the flow-controlled modes a
    // sample is only emitted when its TX_PRESENT bit read 1 (a used transport
    // opportunity) — so the emitted stream is already the de-jittered audio.
    int flowMode = 0;
    // For RX_CONTROLLED/ASYNC, the capture sample where the DRQ that requested
    // this data was observed on the bus (0 = none / not a DRQ-gated sample).
    // Populated when the FCP is re-driven during decode; lets the UI/tests tie a
    // transported sample back to its handshake.
    U64 drqSample = 0;
};

// A located flow-control (DRQ) bit, for annotation only (value not assembled).
struct DrqEvent
{
    int dp = 0;
    int deviceNum = -1;
    bool isSource = false;  // DRQ direction (true = peripheral/FCP drives the bus)
    U64 sample = 0;
};

// One sampled data bit (diagnostic overlay): where on the wire a data port's bit
// was read, and whether it is the MSB (start of a new sample interval).
struct BitSample
{
    U64 sample = 0;
    int deviceNum = -1;
    int dp = 0;
    int channel = 0;
    bool isStart = false;   // MSB: this bit begins a new sample interval
};

class CPayloadEngine
{
public:
    // Closes the debug dump file (EnableBitDump).
    ~CPayloadEngine() { if (mDumpFile) { std::fclose(mDumpFile); mDumpFile = nullptr; } }
    // The engine owns a FILE* (the debug dump), so it is neither copied nor moved.
    CPayloadEngine() = default;
    CPayloadEngine(const CPayloadEngine&) = delete;
    CPayloadEngine& operator=(const CPayloadEngine&) = delete;

    // Debug dump (env SWI3S_DUMP_PATH, SWI3S_DUMP_DP, SWI3S_DUMP_MAX), for the engine of a
    // decode only: the first call opens SWI3S_DUMP_PATH (truncating it) when it is set, and
    // later calls do nothing. From then on the engine writes one line per assembled data
    // bit, "<sample> <dp> <channel> <bit> <level>", for the port SWI3S_DUMP_DP (every port
    // when unset), up to SWI3S_DUMP_MAX lines (default 200000) over the engine's lifetime,
    // across every Configure and Reconfigure. An engine that never calls it writes nothing.
    void EnableBitDump();

    // Rebuilds and re-Initializes every enabled port. Each surviving (device,dp) channel
    // carries its running sample index, and its descrambler when the channel is enabled
    // with ScramblerEn set both before and after; a surviving FCP carries its descrambler
    // when FCP_ScramblerEn is set both times. The sample being assembled and the interval
    // phase are rebuilt; every other descrambler is seeded.
    //
    // `keepDrqHistory` is set for a commit (an SSCR, or a DSCR that changes the column
    // count), which changes a port's config while the port stays enabled. A surviving port
    // with an FCP before and after then carries its DRQ pipeline (the DRQ history, the
    // TxPresent interval count and the last DRQ's sample): the startup intervals, whose
    // TX_PRESENT takes DRQ 1, are counted from when the Source DP was enabled ({ASW5204},
    // Table 160). The history is carried only when the port is at the start of
    // an interval, where the rebuild leaves the interval numbering unchanged; SyncToSSP
    // keeps it there by the same rule. A port that is (re-)enabled, or whose FlowMode gains
    // the DRQ (FlowMode 0 or 1 has no FCP_DRQ, {ASW5201}), starts with an empty history.
    // Without `keepDrqHistory` every port's DRQ pipeline starts empty.
    void Configure(const SwI3sConfig& cfg, bool keepDrqHistory = false);
    // Phase-preserving reconfigure for a DSCR (a synced commit that changes config but
    // does NOT re-anchor the SSP): drop ports no longer enabled, add newly enabled ones
    // (Initialized fresh), and carry surviving (device,dp) ports over with their interval
    // phase + descrambler state intact, so a mid-stream enable/disable does not glitch the
    // ports that stayed up. A newly enabled channel or FCP is seeded, and so is every
    // channel's descrambler when ScramblerEn turns on, and the FCP's when FCP_ScramblerEn
    // turns on.
    void Reconfigure(const SwI3sConfig& cfg);
    // Set the bus column the next tick lands on (the capture's Column-0 phase, as
    // found from the differential CDS). A truncated/mid-stream capture starts partway
    // into a row; without this the payload ports assume column 0 and sample every port
    // that-many columns early. Re-applied to every port on the next Configure.
    void SetStartColumn(int col) { mStartColumn = col; }
    void Reset();
    bool Enabled() const { return !mDps.empty(); }

    // Diagnostic: collect a per-data-bit sample point for every assembled data bit
    // (off by default). Persists across reconfigurations; the accumulated points
    // are read via bitSamples().
    void SetCollectBits(bool on) { mCollectBits = on; }
    // Only collect bit points at capture sample >= `s` (windowed collection, so the
    // bounded buffer lands where it's viewed instead of filling from sample 0).
    void SetBitSampleStart(U64 s) { mBitSampleStart = s; }
    const std::vector<BitSample>& bitSamples() const { return mBitSamples; }

    // Where an SSP landed relative to the running ports' timing. Either condition is an
    // unexpected SSP, which the peripheral reports as IntStat_UnexpectedSSP.
    struct SspCheck {
        bool midInterval = false;     // a port was at row_in_interval != 0
        bool midSkipPattern = false;  // a SKIPPING port's accumulator was not at 0 (9.1.6.2.1)
        bool unexpected() const { return midInterval || midSkipPattern; }
    };

    // Where an SSP arriving at the current row lands for the running ports, including a
    // port the commit the SSP carries disables. Asked before that commit rebuilds the ports.
    SspCheck CheckSsp() const;

    // Re-anchor all dataports to a Stream Synchronization Point observed on the
    // bus: each port's row counter is set so this row is row_in_interval == 0.
    void SyncToSSP();

    // Phase every port for an SSP `rowsToSsp` rows after the start (Column 0) of the row
    // the next tick lands in: SSPs recur every SSP Interval, the port's Interval + 1 rows,
    // times SkippingDenominator for a skipping port (SwI3sConfig::patternRows), so that row
    // is (-rowsToSsp) mod patternRows rows after an SSP for each port. The port then stands
    // at the start column (StartColumn), its FCP at the port's column and row, and its DRQ
    // pipeline empty; a sample its ports are partway through is not emitted. A port with
    // a negative Interval is left as configured.
    void AnchorBeforeSsp(long long rowsToSsp);

    // The column the next tick lands on (last SetStartColumn), so a checkpoint can
    // record it and a windowed re-decode can rebuild the same port phase.
    int StartColumn() const { return mStartColumn; }

    // Snapshot / restore the transport phase of every port, and with SaveDescramblers
    // each port's channel and FCP descramblers. RestoreState re-Configures for `cfg` from an
    // empty engine (the same enabled-port set, in the order the states were saved), then
    // overwrites each port's phase and, given `descramblers`, its descramblers; without
    // them the descramblers stay seeded. The sample being assembled is not restored.
    std::vector<CDataPort::State> SaveState() const;
    struct PortDescramblers {
        int deviceNum = -1;
        int dpIndex = 0;
        CDescrambler channels[16];
        CDescrambler fcp;
    };
    std::vector<PortDescramblers> SaveDescramblers() const;
    void RestoreState(const SwI3sConfig& cfg, int startColumn,
                      const std::vector<CDataPort::State>& ports,
                      const std::vector<PortDescramblers>* descramblers = nullptr);

    // Advance every dataport by one UI WITHOUT reading a data level, descrambling,
    // or collecting — just the placement schedule. Used to fast-forward a windowed
    // re-decode from a checkpoint to the window start (the schedule is what locates
    // sample points; values are irrelevant there).
    void TickScheduleOnly();

    // Advance every dataport by one UI. 'level' is the physical data-line bit
    // for this UI (true = high). Appends any completed samples to 'out'.
    void Tick(bool level, U64 sampleNumber, std::vector<AudioSample>& out);
    // The bus row of the UIs Tick is given from now on (AudioSample::transportRow).
    void SetBusRow(long long row) { mBusRow = row; }

    // True once a Configure or Reconfigure gave the engine an enabled port with a channel.
    bool ConfiguredPort() const { return mConfiguredPort; }

    // Flow-control handshake validation (SWI3S §14.2.2 {ASW5205}). Accumulated since the
    // last full Configure(), each of which starts the accounting afresh whether or not it
    // carries the DRQ history the check reads: how many transported samples were checked
    // against their Earlier_FCP_DRQ, and how many violated the mode's rule (RX: TxPresent
    // must EQUAL Earlier_DRQ; ASYNC: TxPresent=1 requires Earlier_DRQ=1). 0 fails = a clean
    // handshake. Only RxControlled/Async ports contribute.
    struct FlowControlStats {
        U64 checked = 0;    // transport opportunities validated against a DRQ
        U64 fails = 0;      // {ASW5205} violations (unrequested or held-back data)
        U64 drqBits = 0;    // DRQ bits observed on the bus
    };
    const FlowControlStats& flowControlStats() const { return mFcStats; }

    // Port `dp` of device `device`, just configured, was running before the decode knew its
    // state (a join, or a config imposed on a capture that starts with it running): every
    // scrambled channel's descrambler settles on the wire's bits (ChannelRuntime::settling),
    // and its handshakes are checked from the first interval whose Earlier_FCP_DRQ the
    // capture holds rather than from the startup rule. A port not configured is ignored.
    void MarkJoinedRunning(int device, int dp);

    // The samples emitted while a bit of them was recovered from a settling descrambler
    // (see ChannelRuntime), per (device, dp, channel): their count and the start sample of
    // the first, since the engine was built. Configure does not clear it.
    struct Settling { U64 samples = 0; U64 firstSample = 0; };
    const std::map<std::tuple<int, int, int>, Settling>& settling() const { return mSettling; }

private:
    struct ChannelRuntime {
        CDescrambler descram;
        U64 acc = 0;
        U64 index = 0;
        U64 startSample = 0;
        long long transportRow = 0;      // see AudioSample::transportRow
        // Flow control: validity of the sample currently being assembled, latched
        // from the TX_PRESENT bit that precedes each channel's sample. Defaults
        // true so NORMAL-mode ports (no TX_PRESENT bit) always emit. A sample
        // whose TX_PRESENT read 0 is an unused transport opportunity — assembled
        // (to keep the descrambler in step) but NOT emitted, so audio() carries
        // only the de-jittered used samples.
        bool txpValid = true;
        // The sample being assembled began before the decode's first UI (AnchorBeforeSsp
        // phases a port partway into one): it is not emitted, and the next MSB clears it.
        bool startedEarlier = false;
        // A scrambled channel AnchorBeforeSsp phases, or of a port MarkJoinedRunning names,
        // has a descrambler whose state the wire set before the decode knew it: a bit is
        // recovered from a known state once 9 received bits fill the LFSR and a received bit
        // has differed from the one before (the No-Toggle run is then counted from the
        // wire). A sample with a bit, or a TX_PRESENT, recovered before that is emitted and
        // counted in settling().
        bool settling = false;
        int  settleSeen = 0;
        bool settleToggled = false;
        bool settleLast = false;
        bool txpUnsettled = false;
        bool sampleUnsettled = false;
    };
    struct DpRuntime {
        int dpIndex = 0;
        int deviceNum = -1;
        bool scramblerEn = false;
        SwI3sDpConfig cfg;               // the config this runtime was built from (so a
                                         // mid-stream reconfigure can tell if it changed)
        bool hasFcp = false;             // DRQ active (RxControlled / Async)
        bool isSource = false;           // peripheral drives this port onto the bus
        CDataPort port;
        CFlowControlPort fcp;
        CDescrambler fcpDescram;         // the DRQ bit's LFSR (cfg.FCP_ScramblerEn)
        // One runtime per channel number (0..15). Flat array (not a map) so the
        // per-bit assembly in Tick is an O(1) index, not a red-black-tree lookup in
        // the innermost decode loop. Disabled channels are simply never ticked.
        ChannelRuntime channels[16];
        // DIAGNOSTIC (SWI3S_SRC_SHIFT): delay the level<->bit association for a
        // source port by N UIs, to probe peripheral clock-to-data round-trip skew.
        struct PendingBit { bool has = false; int channel = 0; int bitInChannel = 0;
                            int sampleSize = 0; bool isData = false;
                            long long transportRow = 0; };
        std::deque<PendingBit> pending;
        // Flow control (RxControlled / Async): DRQ bits read at the FCP sample point,
        // indexed by NON-SKIPPED interval number so the handshake lookback is robust
        // to whether the DRQ column falls before or after the data window within an
        // interval. `drqHistory[i - drqBase]` is interval i's DRQ; the window is bounded
        // (only the last d+2 intervals are ever read). `txpInterval` counts validated
        // TxPresent intervals so Earlier_FCP_DRQ = interval (txpInterval - d), with
        // d = FlowControlDelay+1. Startup assumes DRQ=1 for the first d intervals after
        // the Source DP's enable ({ASW5204}, Table 160); Configure, Reconfigure
        // and SyncToSSP state when the history carries.
        std::deque<char> drqHistory;
        U64 drqBase = 0;               // interval index of drqHistory.front()
        U64 drqCount = 0;              // total DRQ intervals seen (next interval index)
        U64 txpInterval = 0;           // validated TxPresent intervals so far
        U64 lastDrqSample = 0;         // capture sample of the most recent DRQ bit
        // The port was running before the decode knew its state (MarkJoinedRunning): an
        // interval whose Earlier_FCP_DRQ the history does not hold is not checked.
        bool joined = false;
    };

    SwI3sConfig mCfg;
    // The transport row of a bit in the UI `rt`'s port is about to tick: the bus row its
    // interval opened at (the row's own with SubRowInterval). Read before the tick, which in
    // a row's last UI advances the port to the next row.
    long long transportRowOf(const DpRuntime& rt) const;
    std::vector<DpRuntime> mDps;
    // Build one runtime for an enabled dataport (Configure + Initialize at mStartColumn),
    // shared by Configure and Reconfigure. `idx` seeds dpIndex only when the config lacks
    // an explicit dpNumber.
    DpRuntime buildRuntime(const SwI3sDpConfig& dc, int idx) const;
    // Source ports are sampled this many UIs later than their register column grid,
    // to compensate the peripheral's clock-to-data round-trip skew (see Configure).
    static const int kDefaultSourceShift = 0;
    int mSourceShift = kDefaultSourceShift;
    // Column the next tick lands on (capture's Column-0 phase; 0 = starts on a row
    // boundary). Applied to every port in Configure so audio shares the CDS origin.
    int mStartColumn = 0;
    // Debug dump (EnableBitDump).
    bool mDumpOpened = false;
    std::FILE* mDumpFile = nullptr;
    std::int64_t mDumpMax = 0, mDumpCount = 0;
    int  mDumpDp = -1;
    // Diagnostic per-bit collection (SetCollectBits): accumulates across the whole
    // run; capped so a pathological capture can't exhaust memory.
    bool mCollectBits = false;
    U64  mBitSampleStart = 0;      // windowed collection: skip bit points before this sample
    std::vector<BitSample> mBitSamples;
    static const std::size_t kMaxBitSamples = 24000000;
    std::map<std::tuple<int, int, int>, Settling> mSettling;
    FlowControlStats mFcStats;     // DRQ<->TxPresent handshake validation accumulators
    bool mConfiguredPort = false;  // see ConfiguredPort()
    long long mBusRow = 0;         // see SetBusRow()
};

#endif // SWI3S_CPAYLOADENGINE_H

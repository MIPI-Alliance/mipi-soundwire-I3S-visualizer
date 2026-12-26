// Streaming SWI3S (PHY1, PHY2, PHY3) decoder over an ISampleSource, with no SDK
// dependency: align to Column 0, measure the UI rate + auto-detect the column count over a
// bounded leading window, then run the NRZS -> 8b/10b -> command transport ->
// register-snoop -> SSP/commit -> payload pipeline, collecting lightweight result records.

#ifndef SWI3SCORE_DECODER_H
#define SWI3SCORE_DECODER_H

#include <atomic>
#include <cstdint>
#include <deque>
#include <map>
#include <optional>
#include <set>
#include <string>
#include <tuple>
#include <utility>
#include <vector>

#include "ISampleSource.h"
#include "CCommandTransportParser.h"
#include "CRegisterModel.h"
#include "CPayloadEngine.h"
#include "CDpConfig.h"
#include "CNrzsDecoder.h"

namespace swi3score {

struct DecoderSettings
{
    int  forcedColumnCount = 0;   // 0 = auto-detect from the bitstream; a value outside
                                  // [kMinColumnCount, kMaxColumnCount] also auto-detects
    bool decodeAudio = true;
    // Whether the bus was at a Cold Start's reset at the capture's first UI (a bring-up, or
    // a generator that writes its stream from the reset); false for a capture that joins a
    // running bus. Required: the binding refuses a run while it is unset. With false, a
    // register the capture neither writes nor reads is unknown (CRegisterModel::Known), not
    // at its reset value: a port first configured without the decode knowing it was
    // stopped is marked as joined running (CPayloadEngine::MarkJoinedRunning), and a port
    // field read at its reset is named (Decoder::guesses).
    std::optional<bool> startsAtColdStart;
    // PHY3 (DLV) mode: the source recovers the clock (mid-UI sampling) and the CDS is a
    // plain-NRZ bit at `cdsHorizontalStart` (no NRZS decode). Column 0 = Sync1 and the
    // last column = Sync0 are framing (no port claims them). forcedColumnCount seeds the
    // Safe-Lock count; snoop drives changes. FBCSE (default) leaves dlv=false.
    bool dlv = false;
    int  cdsHorizontalStart = 0;  // DLV CDS column (CDS_HorizontalStart); outside 1..columns-2
                                  // (0 included) the decode reads at the reset value 2.
                                  // Ignored for FBCSE.
    std::optional<std::string> configText;   // or its text; at most one of the two is set
    // Per-dataport scrambler override: (device, dp, on). Present entries force
    // ScramblerEn for that (device, dp) regardless of the snooped/CSV config;
    // absent entries keep the decoded value. Lets the UI correct a mis-snooped
    // ScramblerEn (descrambling raw data — or not descrambling scrambled data —
    // turns the payload into noise).
    std::vector<std::tuple<int, int, int>> scramblerOverrides;
    // Per-device hub depth (device, depth 0..5): a peripheral behind N hub
    // levels has its response delayed by 2*N frame rows. Absent devices = 0.
    std::vector<std::pair<int, int>> hubDepthOverrides;
    // Diagnostic: collect a per-data-bit sample point (sample, device, dp, channel,
    // is-sample-start) for the Raw Capture overlay. Off by default — it stores one
    // record per assembled data bit, which is sampleSize x the audio-value count.
    bool collectBitSamples = false;
    // Windowed bit-sample collection: only store bit points at capture sample >=
    // this. A dense capture has far more data bits than the kMaxBitSamples cap, so
    // collecting from sample 0 fills the cap before later ports — starting near the
    // region being viewed keeps the (bounded) collection where it's needed. 0 = start.
    std::uint64_t bitSampleStart = 0;
    // What-if register overrides: (section_index, device, address, value). Forced
    // into the register model for the matching config SECTION only, so the SAME
    // override the grid + register map show also drives the audio decode. Section-
    // scoped because a capture can change config (column count) mid-stream; keyed by
    // the section's index in segments() (stable — overrides don't move wire-detected
    // section boundaries). Each override forces only the rank its address names, with no commit
    // (see applyRegisterOverrides).
    std::vector<std::tuple<int, int, std::uint32_t, int>> registerOverrides;
    // Region-scoped forced column count: (section_index, column_count) pairs. Pins ONE
    // config section's bus geometry, overriding both the snooped NumColumns and the blind
    // column detector for that section only. Section index keys segments(), exactly like
    // registerOverrides. Unlike the global forcedColumnCount it leaves the other
    // geometries of a capture that reconfigures mid-stream (a cold start's
    // Safe-Lock-2 -> 8 -> 16) alone. Applied as the section is anchored, so the section
    // RECORDS the forced width and the decode frames at it from there.
    std::vector<std::pair<int, int>> forcedColumnSections;
    // Sections whose payload config is built from their registerOverrides ALONE, not from
    // the snooped registers on top: a config CSV imported into that region (the RegionCsv
    // configuration source, see ConfigSource). The CSV is the
    // region's whole config, so a port the wire enabled and the CSV does not name must
    // not decode there — the CSV writes no registers for a port it leaves out, so folding
    // it over the snoop could not express that. Framing and command parsing still follow
    // the wire (mRegisters is untouched); only the config handed to the payload engine
    // changes. Section index keys segments(), like registerOverrides.
    std::vector<int> importedConfigSections;
    // Later link bring-ups (the first is where the decode starts): (sample, column count,
    // cold, inactive from) per start sequence the Link-Control decoder found after a
    // stopped clock, in any order (sorted on load; points at one sample merge, cold if
    // either is). `sample` is the bring-up's first audio-mode clock edge. From `inactive
    // from` (the first sample after the clock stopped; 0 = none) up to `sample` the Link
    // is not in audio mode: those UIs are not decoded, so the old geometry emits no audio
    // and no commands from the start sequence, and every data port stops there.
    // At `sample` the decode restarts as at the start of the capture: it re-aligns to the
    // next rising clock edge, frames at `column count` (the Safe-Lock count, 2..32; out of
    // range, a Cold Start frames at the cold-start count and a Warm Start keeps the
    // current one) and opens a new segment, its payload engine reconfigured on the new
    // Column-0 phase. A Cold Start (`cold`) resets the bus: the register model returns to
    // its reset values and every port stays stopped until configured again. A Warm Start
    // keeps the registers, so its ports resume on the new phase.
    // The section a restart opens takes its ports from its configuration source
    // (ConfigSource), as every section does. A forcedColumnSections pin on that section
    // outranks its count. With `dlv` the recovered clock locks again at the first Row Sync
    // at or after `sample`, with the nominal UI of `column count`, and is not run through
    // the inactive stretch (ISampleSource::Reacquire); the column count is chosen as for
    // FBCSE.
    std::vector<std::tuple<std::uint64_t, int, bool, std::uint64_t>> restartPoints;
    // Clock pauses with no bring-up after them: the first clock edge after each stop. Audio
    // mode never pauses its clock, so the analyzer lost samples or the capture was joined
    // there, and the bus may or may not carry on in phase. At each the decode checks the
    // Column-0 phase of a fresh window: the window's column count is detected afresh (a
    // section pin outranks it, and a window too short to read keeps the current one) and the phase is checked against it. In phase, the
    // decode goes on through as if nothing happened; out of phase (UIs were lost), it
    // re-frames there, its payload engine reconfigured on the new phase, in a new segment
    // that is no restart. Registers are kept. Any order; a restart point at the same
    // sample wins.
    // FBCSE only: ignored when `dlv`. A DLV pause is a stretch with no row edges, and after
    // it the first rising edge need not open a row, so its row phase would have to be found
    // from the edges with no bring-up to anchor it.
    std::vector<std::uint64_t> resumePoints;
    // Manual SSP: force the payload engine's Stream Sync Point (row_in_interval == 0)
    // to bus row `sspRow`. -1 = off (auto: anchor at decode start / snooped commit).
    // A post-commit capture never carries the SSPA/SSCR that sets the SSP, so ports
    // with interval > 1 decode at an arbitrary phase (1/N rows correct, rest garbled);
    // this lets the user pick the row and re-decode until the audio is clean. Any bus
    // row — the phase (row mod interval) is anchored from the start, so the whole
    // capture (before and after the row) decodes to that SSP.
    std::int64_t sspRow = -1;
};

// Decoded command phase.
struct CommandRec
{
    std::string command;          // CommandName() e.g. "WriteA32", "Ping", "SSCR"
    std::string phase;            // PhaseName()
    bool headerValid = false;     // all six Phase Header tokens read, PhaseID defined
    std::uint16_t deviceMask = 0;
    bool hasManagerPacket = false;
    std::uint8_t packetLength = 0;   // Manager Packet bytes (phase-header field)
    std::uint8_t opcode = 0;
    bool hasAddress = false;
    std::uint32_t address = 0;
    std::vector<std::uint8_t> data;
    bool crcValid = false;
    int peripheralResponse = -1;
    int managerResponse = -1;
    bool isCommit = false;
    bool commitConfirmed = false;
    bool hasSyncPoint = false;        // SSPA/SSCR generate a Stream Sync Point
    std::uint8_t rowDelay = 0;        // SSP Row_Delay (anchors the payload interval)
    std::uint16_t groupMask = 0;
    bool hasPingStatus = false;
    int pingStatus[swi3s::kMaxPeripherals] = {};   // default-initialised
    bool hasReadData = false;
    std::vector<std::uint8_t> readData;
    bool readDataCrcValid = false;
    // ERROR: this WriteA32 targeted an EnableCh _CURR (0xC1/0xD0/0xD1) register address —
    // a direct immediate-effect write to the dual-ranked channel-enable register — while
    // the addressed port's committed Interval != 0 (Interval > 1 Row). Per the SWI3S specification,
    // EnableCh is dual-ranked and normally promoted _NEXT -> _CURR at an SSP; a direct
    // _CURR write bypasses that and is only safe when every row transports (Interval ==
    // 1 Row, i.e. the Interval register == 0) — otherwise it can land mid-interval and
    // desynchronize payload framing. The Interval is read from the register state of the
    // command's section (Decoder::sectionRegisters). See Decoder::feed's EnableCh_CURR check.
    bool enablechCurrError = false;
    // PROGRAMMING ERROR, not a protocol error: this WriteA32 changed a single-ranked
    // data-port control register — SampleSizeGrouping (0x09), PortControl (0x0B:
    // ScramblerEn, PortDirection, PortMode), SkippingNumerator (0x0C-0x0D) or FlowControl
    // (0x0E: FlowMode, FlowControlDelay, the FCP scrambler) — of a port that was running
    // (a channel enabled in the committed rank). These take effect at once, so they are set
    // while a port's channels are disabled. A write of the value already there changes
    // nothing and is not flagged. The port's state is read from the register state of the
    // command's section (Decoder::sectionRegisters). See Decoder::changesRunningPortControl.
    bool runningPortWriteError = false;
    // PROGRAMMING ERROR, not a protocol error: this CRC-valid WriteA32 selected one device
    // and covered a read-only byte (CRegisterModel::IsReadOnly: a register whose fields are
    // all RO, or a CDS _CURR alias). The write leaves that byte unchanged. See
    // Decoder::writesReadOnly.
    bool readOnlyWriteError = false;
    // PROGRAMMING ERROR, not a protocol error: this CRC-valid SSPA, or confirmed SSCR or
    // DSCR, carried a Row_Delay outside kSspRowDelayMin..kSspRowDelayMax (14..15, Section
    // 9.1.13), so it names no SSP row. The decode schedules no SSP for it: it commits
    // nothing and re-anchors no port. See Decoder::feed.
    bool rowDelayError = false;
    // ERROR: this command generated an SSP (SSCR / SSPA) that landed where a running port
    // did not expect one — an unexpected SSP, which the peripheral reports as
    // IntStat_UnexpectedSSP. Two cases, either or both:
    //  - mid interval (unexpectedSspMidInterval): the port was at row_in_interval != 0.
    //    Legal SSP rows are a whole number of Intervals apart.
    //  - mid skip pattern: a Payload Interval Skipping port's accumulated SkippingNumerator
    //    effect was not already 0 (Section 9.1.6.2.1). Legal SSP rows for a skipping port
    //    are Interval x SkippingDenominator Rows apart.
    // The decoder re-anchors the port at the SSP either way and restarts its DRQ history
    // when the SSP was mid interval. See Decoder::feed.
    bool unexpectedSspError = false;
    bool unexpectedSspMidInterval = false;
    std::int64_t busRow = 0;             // SWI3S bus row (Column-0 index) at phase start (SPM); continuous across segments
    // For a confirmed sync-point commit: the bus row where it actually TAKES EFFECT
    // (its SSP = command-end row + 1 + Row_Delay - SyncPointOffset), filled in by the
    // streaming decode when the commit fires. -1 = not a fired sync-point commit. This
    // is the authoritative commit point; the UI uses it instead of re-estimating.
    std::int64_t effectiveRow = -1;
    std::uint64_t startSample = 0;
    std::uint64_t endSample = 0;
};

// One reconstructed audio sample. Identical to the payload engine's AudioSample, so
// it's an alias — the engine appends decoded samples straight into the decoder's
// output vector (no per-sample scratch→record copy across tens of millions of samples).
using AudioRec = AudioSample;

// One cell of the 2D bus grid (for the bus-grid view). 'slot' is the SwI3sSlot
// enum value; 'isCds' marks Column 0 (the Control Data Stream). The grid is
// MULTI-EMIT: a (row,col) carrying both a source transport and a sink transport
// yields two cells (distinguished by 'isSource'), so the renderer can draw the
// source half (top) and sink half (bottom) like the visualizer. 'sample'/'bit'
// are the in-group sample ordinal and the numeric bit weight, for the in-cell
// "S<sample>C<channel>" labels.
struct GridCell
{
    int row = 0;
    int col = 0;
    int dp = -1;
    int device = -1;         // owning peripheral (Device Mask bit), -1 if none
    int channel = -1;
    int slot = 0;            // SwI3sSlot: 0 Empty,1 Data,2 TxPresent,3/4 Guard,5 Tail,6 Drq,
                             // 7 S0, 8 S1 (DLV system cells)
    bool sampleHere = false;
    bool isCds = false;
    bool isSource = false;   // true = source half (top), false = sink half (bottom)
    int sample = 0;          // sample-in-group ordinal (for the S<sample> label)
    int bit = 0;             // numeric bit weight within the sample (MSB..0)
    bool scramblerEn = false;  // owning data port's ScramblerEn (scrambler indicator)
    int portMode = 0;        // owning data port's PortMode (0 Normal, 2 Test0, 3 Test1)
};

// One decoded CDS 8b/10b symbol (for the symbol viewer).
struct SymbolRec
{
    std::uint64_t startSample = 0;
    std::uint64_t endSample = 0;
    std::int64_t row = 0;                // SWI3S bus row (Column-0 index) of the symbol start
    std::uint16_t raw = 0;       // 10-bit codeword (a@bit9 .. j@bit0)
    int kind = 0;                // 0 invalid, 1 comma, 2 robust token, 3 D-code, 4 K-code,
                                 // 5 no response (undriven 0x3FF)
    int value = -1;              // D/K byte, or robust-token number, else -1
    bool aligned = false;
};

// A section's configuration source: where its data ports come from. Each section (one
// segments() entry) has exactly one, resolved from the section's index and column count
// alone (Decoder::sourceOf) when its configuration is resolved, and recorded in
// SegmentRec::configSource:
//   Wire       the capture's own commits: the register snoop, with the section's what-if
//              register overrides folded over it.
//   WholeCsv   the config CSV run() is given, covering the whole capture, in a section framed
//              at its NumColumns. The CSV is the register state the capture starts from:
//              its registers written and committed (modelFromConfig), the capture's writes
//              and confirmed commits applied on top in the order they take effect, later
//              writes winning. A write to a single-ranked register, or to a dual-ranked
//              register's writable _CURR, applies at once; a write to a dual-ranked
//              register's _NEXT applies at the commit that copies _NEXT to _CURR, and not
//              at all without one. The state is reseeded at a Cold Start's
//              bus reset, with the section's what-if overrides folded over it as for Wire.
//              The manager's own ports, which no bus register holds, are the CSV's. The
//              Session's grid, register map and exported config build the same register
//              state, and show no manager port.
//              A CSV places its ports in rows of its NumColumns, so a section of another
//              width is Wire.
//   RegionCsv  a config CSV imported for this section (importedConfigSections): the
//              section's register overrides alone, on an empty register model, so no port
//              the wire enabled shows through.
// Overlap: a region CSV outranks the whole CSV on its section, whatever the section's width.
// The bus holds one configuration at a time and each CSV is a complete one (every port's
// registers), so the two are not merged; the region CSV is the statement made for that span.
// The geometry is the capture's under every source: a bring-up's Safe-Lock count, a committed
// NumColumns and CDS_HorizontalStart, a section pin, the column detector, and each commit's
// SSP row from the device's snooped SyncPointOffset. The whole CSV's NumColumns enters it at
// one point, the leading window of a capture with no pin, forced count or bring-up seed: a
// window holding no CRC-valid command at any count is framed at the CSV's count, and a window
// the detector frames at another count is framed there with a `csv-geometry` guess naming both.
// The source alone decides what follows from a CSV: configureSection builds the ports from it,
// and a CSV source marks the config as a CSV's (markFromConfigCsv), names each flow-controlled
// port it leaves unchecked (`unknown-field`) and records a CSV that itself enables no port
// (`csv-enables-no-port`). After the run, `no-configuration`
// needs every section Wire and no whole CSV, and `csv-columns` a whole CSV and no section
// framed at its NumColumns (a region CSV outranking it on such a section does not unframe it).
enum class ConfigSource { Wire, WholeCsv, RegionCsv };

// One decode "segment": a stretch of the capture decoded at a single column
// count. A reconfiguration (e.g. cold-start 2 columns -> commit -> 8 columns), a
// resync that moves Column 0 or adopts another count, and a later link bring-up
// (DecoderSettings::restartPoints) each start one. Bus rows are continuous across
// segments (rowBase is the cumulative row at the segment's first Column-0 UI),
// so the symbol viewer can window into any segment with matching row numbers.
struct SegmentRec
{
    std::uint64_t startUi = 0;       // absolute source UI of this segment's Column 0, Row `rowBase`
    std::uint64_t startSample = 0;   // sample at that boundary
    int           columnCount = 2;
    std::int64_t rowBase = 0;        // cumulative bus row at the segment start
    bool          restart = false;    // opened by a later link bring-up (restartPoints)
    bool          coldStart = false;  // ...and that bring-up was a Cold Start
    int           cdsColumn = 0;      // the CDS column (startUi is that column's UI): 0 for
                                      // FBCSE; DLV's CDS_HorizontalStart in this segment
    ConfigSource  configSource = ConfigSource::Wire;   // where its data ports come from
};

class Decoder
{
public:
    Decoder(ISampleSource& src, const DecoderSettings& settings)
        : mSrc(src), mSettings(settings) {}

    // Decodes the whole source from its first UI, with `configText` as the config CSV, or
    // with none. The run reads no config from the settings: the binding passes
    // settings.configText once its state claims are taken, and runs
    // it once per Decoder and once per source (Guard.h).
    void run(const std::optional<std::string>& configText);

    mutable Guarded guard;   // the binding's state claim (Guard.h)
    ISampleSource& source() const { return mSrc; }
    const DecoderSettings& settings() const { return mSettings; }

    const std::vector<CommandRec>& commands() const { return mCommands; }
    const std::vector<AudioRec>&   audio() const { return mAudio; }

    // Drop the decoded audio samples and hand their memory back (72 bytes per sample).
    //
    // Call once the Python layer has copied this vector into NumPy columns (once per
    // decode): every consumer past that point — audio store, playback, the plots, PDM
    // decode, WAV export — reads the columns, and a re-decode builds a new Decoder.
    //
    // Irreversible for this Decoder: the binding moves it to State::Released, where
    // audio() / audio_columns() raise rather than answer with an empty set, which would be
    // indistinguishable from a capture that carried no audio.
    void releaseAudio()
    {
        mAudio.clear();
        mAudio.shrink_to_fit();     // clear() alone keeps the capacity
    }
    int columnCount() const { return mColumnCount; }
    double rowRateKHz() const { return mConfig.RowRateKHz; }
    double measuredUiRateHz() const { return mMeasuredUiRateHz; }
    const SwI3sConfig& config() const { return mConfig; }
    const std::vector<SegmentRec>& segments() const { return mSegments; }
    // Row Sync Point samples: the capture sample of every Column-0 UI (each row's
    // opening edge — the CDS Column-0 rising edge in FBCSE, the S0→S1 Sync1 edge in
    // DLV). Recorded from the decoder's OWN framing (mColumn==0), so they are the
    // authoritative, correctly-tracked row boundaries even across resyncs — unlike the
    // DLV sample source's internal row counter, which can diverge after a re-hunt.
    const std::vector<std::uint64_t>& rowSyncSamples() const { return mRowSyncSamples; }
    // A decision the decode took without evidence in the capture, at `sample`: `site`
    // names the decision, `basis` what the capture lacked, `what` what was taken and
    // `values` its quantities as data. This is the list of every site. The framing and
    // clock sites (leading-detect, resume, restart, resync, re-detect, warm-start, dlv-lock)
    // are recorded with or without decodeAudio; every other site is about the data ports,
    // and is recorded only with decodeAudio.
    //   leading-detect,   a window framed at a known column count (forced, pinned, a config
    //   resume, restart   CSV's, a clock pause's detected count, a restart's Safe-Lock
    //                     count) with no CRC-valid command to place Column 0, which is taken
    //                     at the window's first UI (sample: that UI; what: the count). A
    //                     clock pause records one only where it changes the count;
    //   ssp-phase         a config CSV's data port of more than one row per interval ran a
    //                     row before any Stream Sync Point, with no manual SSP row: its
    //                     interval phase until one is the decode's, not the capture's. A port
    //                     configured at a commit whose SSP re-anchors it in the same row ran
    //                     none (sample: where it was configured);
    //   re-detect         a confirmed commit whose NumColumns_Next the capture does not hold:
    //                     the count framing the most CRC-valid commands from its SSP row is
    //                     taken as the value it commits (sample: the SSP row's first UI;
    //                     what: the count; with no such count, the count kept);
    //   leading-detect    also: a capture whose leading window frames no CRC-valid command
    //                     at any count, framed at the cold-start count (basis says so), when
    //                     a CRC-valid command appears later;
    //   resync            the same at a resync's pinned section, or a column count the
    //                     watchdog's blind detector adopted with no commit to set it (sample:
    //                     the first Column-0 UI at the new count; basis names the count
    //                     before; what: the new count; values: before, the count before);
    //                     also, in a capture holding a CRC-valid command and outside the
    //                     stretch a leading-detect guess records, a resync that kept its
    //                     count and phase with no CRC-valid command to place them, when no
    //                     CRC-valid command decodes after it before the watchdog fires
    //                     again or the decode ends (sample: the resync window's first UI;
    //                     what: the count), and the same for a resync the watchdog called
    //                     for that the capture ends before, that a DLV decode at a
    //                     forced count does not run, or that is followed by a move of
    //                     Column 0 to another count or phase (a resync's or a clock
    //                     resume's) or a later bring-up (sample: where it fired);
    //   warm-start        a Warm Start framed at the column count before the stop: the
    //                     capture holds no committed NumColumns (what: the count);
    //   no-configuration  the capture holds a CRC-valid command, every section's source is
    //                     Wire and no whole CSV is given, and the decode configured no data
    //                     port (sample 0);
    //   csv-enables-no-port  a section with a CSV source (ConfigSource) whose CSV enables no
    //                     port (sample 0);
    //   csv-columns       a whole-capture config CSV whose NumColumns frames no section of
    //                     the capture, so none runs its ports (what: its column count);
    //   csv-geometry      the leading window of a capture with no pin, forced count or seed
    //                     is framed by the detector at another count than the whole CSV's
    //                     NumColumns (basis: the CSV's count; what: the count framed);
    //   unknown-field     a configured port reads a field the decode does not hold (what:
    //                     "device <d> DP<n>", or "Manager DP<n>"; basis names the field): a
    //                     flow-controlled port of a config CSV whose FlowControlDelay and
    //                     FCP_ScramblerEn the format cannot carry and the capture does not
    //                     write, whose handshakes are not checked; or, in a Wire section of
    //                     a capture that does not start at a Cold Start, a port that carried
    //                     audio with fields its placement reads that the capture does not
    //                     hold (CRegisterModel::PortFieldReads), decoded with the values read
    //                     (one guess per port; values: each field and its value); or a
    //                     device with data ports whose EnableCh the capture does not hold
    //                     and the decode does not run (what: "device <d>"; basis: the
    //                     ports the decode runs or holds the EnableCh of; values: none; see
    //                     nameUnheldEnables);
    //   dlv-lock          a recovered clock's row phase taken with no CRC-valid command to
    //                     confirm it, outside a bring-up (ISampleSource::LockGuesses;
    //                     sample: the edge the row opens on; basis: no command in the scored
    //                     rows, or no row structure);
    //   settling          the samples of a scrambled channel recovered while its
    //                     descrambler settled on the wire's bits, the port having run before
    //                     the decode knew its state (sample: the first one's start; what:
    //                     "device <d> DP<n> channel <c>"; basis: their count). They are kept;
    //   no-audio          a port a configuration the decode ran enables, of which the decode
    //                     decodes no sample (sample: where the decode first ran it enabled;
    //                     what: "device <d> DP<n>", or "Manager DP<n>"; basis: the cause, the
    //                     PHY3 commit of an unknown column count at or before that sample
    //                     when there is one, else a configuration the capture may not hold);
    //   low-rate          a port of a PHY3 decode whose samples' rows average fewer than
    //                     DlvSampleSource::kSampledUiSamples samples per UI, one per port
    //                     (sample: its first sample's start; what: as no-audio; basis: that
    //                     mean, rounded down to two decimals). Its samples are kept.
    struct Guess {
        std::string site; std::uint64_t sample; std::string basis; std::string what;
        std::map<std::string, long long> values;
    };
    const std::vector<Guess>& guesses() const { return mGuesses; }
    // Per-data-bit sample points (populated only when settings.collectBitSamples).
    const std::vector<BitSample>& bitSamples() const { return mEngine.bitSamples(); }

    // Flow-control DRQ<->TxPresent handshake validation results (SWI3S §14.2.2
    // {ASW5205}), accumulated since the last full Configure() (each SSCR-driven
    // reconfigure restarts the accounting). checked/fails/drqBits; 0 fails = clean.
    const CPayloadEngine::FlowControlStats& flowControlStats() const {
        return mEngine.flowControlStats();
    }

    // The data bits of the full decode whose UI lies in [startUi, endUi], both inclusive,
    // WITHOUT re-decoding the whole capture. The transport schedule (which UI carries
    // each bit's sample point) is fully determined by the config + SSP phase, so this
    // restores the latest transport checkpoint at or before startUi (with none, an idle
    // engine at the first transport event), fast-forwards the schedule to startUi (at most
    // kCheckpointRows enabled rows; an idle engine moves straight to the next event), then
    // ticks the window reading the wire to stamp each sampled bit. No 8b/10b, descramble,
    // or command parse — the Raw Capture overlay needs only the sample POSITIONS. Empty
    // when the source can't seek or the decode configured no port. Requires
    // settings.decodeAudio (else no transport events).
    std::vector<BitSample> bitSamplesInWindow(std::uint64_t startUi, std::uint64_t endUi);

    // Diagnostic: for each transport checkpoint recorded during run(), its UI and the
    // descramblers of the engine a windowed re-decode restores from it, port by port in
    // the engine's order.
    std::vector<std::pair<std::uint64_t, std::vector<CPayloadEngine::PortDescramblers>>>
    checkpointDescramblers() const;

    // The decode authority's final committed register state (device, address, value),
    // for parity-checking the display register model — see CRegisterModel::CommittedSnapshot.
    std::vector<std::tuple<int, std::uint32_t, std::uint8_t>> committedRegisters() const {
        return mRegisters.CommittedSnapshot();
    }

    // Lay out the bus grid for the final (committed) config: tick the placement
    // cascade over `rows` rows and return the slot of each cell. Reuses the one
    // placement engine (CDataPort) rather than reimplementing §14.2.5.
    std::vector<GridCell> gridLayout(int rows) const;

    // Per-enabled-dataport audio sample rate (Hz), via the verified
    // SwI3sConfig::SampleRateHz formula. Tuples of (device, dp index, rate).
    std::vector<std::tuple<int, int, double>> audioSampleRates() const;

    // The decoder's EFFECTIVE config encoded as (device, address, value) register
    // writes (auto-detected column count + snoop + SSP commits) — the config that
    // actually produced the grid, complete even for cold-start-preloaded setups
    // the bus never re-wrote. Used as the baseline for the config comparison.
    std::vector<std::tuple<int, std::uint32_t, int>> configRegisters() const;

    // ---- decode progress (poll from another thread while run() is in flight) ----
    // run() is blocking and typically driven from a worker thread (bindings.cpp releases
    // the GIL across it) so the GUI thread can poll these for a progress dialog. Both are
    // relaxed atomics with one writer (run()'s thread): a store is a plain load, add and
    // store, not an atomic read-modify-write, so the per-UI cost is a plain increment, a
    // concurrent read never sees a torn value, progressUis() is monotonically
    // non-decreasing for the life of one run(), and a stale read only makes the reported
    // percentage briefly lag.
    std::uint64_t progressUis() const { return mProgressUis; }
    // Total UI count for this run, or 0 if the source can't report one (pure streaming)
    // — callers should treat 0 as "unknown", not "100% done". Set from the source's
    // TotalUiCount() before the main feed loop starts, then re-read every 64k UIs and at
    // the end of run(), never below progressUis(). A source with an exact count (a
    // forwarded-clock capture) reports the same value each time; a recovered-clock (DLV)
    // source reports an estimate that follows its current UI period.
    std::uint64_t totalUis() const { return mTotalUis; }
    // Convenience: progressUis()/totalUis() clamped to [0,1], or 0.0 if totalUis() is
    // unknown (0).
    double progress() const
    {
        if (mTotalUis == 0) return 0.0;
        const double f = static_cast<double>(mProgressUis) / static_cast<double>(mTotalUis);
        return (f < 1.0) ? f : 1.0;
    }
    // Ask an in-flight run() to stop, from another thread: it returns with what it decoded
    // so far, and stopped() says so. For a caller watching memory while the decode grows
    // (the audio it produces cannot be predicted before decoding).
    void requestStop() { mStopRequested.store(true, std::memory_order_relaxed); }
    bool stopped() const { return mStopped.load(std::memory_order_relaxed); }

    // Cancel an in-flight run(), from another thread: it returns promptly, and cancelled()
    // says so. What it decoded before returning is incomplete and is for the caller to
    // discard. A cancel made before run() makes run() return before reading the source.
    //
    // Both requests are atomic flags run() polls every kHaltPollUis UIs wherever it reads
    // the source (the alignment hunt, every detect window, an inactive stretch, the
    // stream) and once before it starts, so either one ends the decode within
    // kHaltPollUis UIs of reading plus the window already read (at most one detect
    // window, kDetectWindow UIs, being fed and its column count detected). A request
    // that arrives after the last poll leaves the run complete, and neither flag is set.
    void cancel() { mCancelRequested.store(true, std::memory_order_relaxed); }
    bool cancelled() const { return mCancelled.load(std::memory_order_relaxed); }
    static constexpr std::uint32_t kHaltPollUis = 4096;

private:
    void feed(BitState level, std::uint64_t sampleNumber, std::uint64_t srcUi);
    // Stream the capture remainder after the leading window. Templated on the source
    // type so the concrete TransitionSampleSource de-virtualizes NextUi()/UiIndex()
    // in the per-UI hot loop; defined in Decoder.cpp (both instantiations used there).
    template <class Src> void streamRemainder(Src& src);
    template <class Src> void refreshTotalUis(const Src& src);
    void resync();   // re-hunt the comma after framing loss: hold the count, then re-detect
    // Where a window read or an edge hunt stopped short: at the UI that reached the next
    // restart point (DecoderSettings::restartPoints), a falling or a rising edge, or not
    // at all (the window filled, the edge was found, or the source ended).
    enum class Crossing { None, Falling, Rising };
    // One restart point, normalized on load (see loadRestarts).
    struct Restart {
        std::uint64_t sample = 0;         // the bring-up's first audio-mode clock edge
        int           columns = 0;        // its Safe-Lock count (validated in restartAt)
        bool          cold = false;
        std::uint64_t inactiveFrom = 0;   // <= sample; == sample when there is no stretch
        bool          resume = false;     // a clock pause (resumePoints), not a bring-up
    };
    // The pending restarts from `restartPoints` (and, for FBCSE, `resumePoints`), later
    // than `after` (the first alignment edge): sorted stably by sample, points at one
    // sample merged (cold if either is), each inactive stretch clamped to begin after the
    // previous restart.
    void loadRestarts(std::uint64_t after);
    // The next sample the per-UI loops leave the fast path at: the next restart's
    // inactiveFrom (every UI from there to its sample takes the slow path, a few dozen in
    // a start sequence), or UINT64_MAX when none is pending.
    void updateNextStop();
    // Read the next UI to decode. Returns false at the end of the source (`crossing`
    // None), once a stop or cancel is seen (`crossing` None, mHalted set), or at a UI at or
    // past the next restart point (`crossing` says whether it was a rising edge); that UI
    // is the restart's. UIs in the inactive stretch before it are consumed without being
    // decoded (goInactive). A caller checks mHalted before reading `crossing` None as the
    // end of the source.
    bool readUi(bool& rising, bool& dataHigh, std::uint64_t& sn, Crossing& crossing);
    // The Link stopped at source UI `ui` (the first UI past the next restart's
    // inactiveFrom): from here to the restart nothing is decoded. A recovered clock (DLV)
    // is re-acquired at the restart at once, so the stretch is not read at all.
    void goInactive(std::uint64_t ui);
    // Stop every data port where the Link went inactive: an empty payload config, recorded
    // as a transport event at that UI so a windowed bit-sample replay stops there too.
    // Called as the restart is taken, once every UI before the stretch has been fed (a
    // window read can run past the stretch before its UIs are fed).
    void stopPorts();
    // Read UIs to the next rising clock edge (Column 0 opens on one). `aligned` says
    // whether it was found; if not, the return value says whether a restart point was.
    // `levels` and `samples`, when given, receive every UI read, the rising one included.
    Crossing alignToRising(bool& aligned, std::vector<bool>* levels = nullptr,
                           std::vector<std::uint64_t>* samples = nullptr);
    // A later link bring-up (DecoderSettings::restartPoints): reset the registers on a
    // Cold Start and mark the segment it opens, then re-align, re-frame, reconfigure the
    // payload engine on the new Column-0 phase and feed a fresh window. `rising` is
    // whether the UI that crossed the restart sample is a rising edge. The Cold Start's
    // reset and the segment marks apply even when the window is empty, because the NEXT
    // restart point follows within it; the return value is that one's crossing, if any.
    Crossing restartAt(const Restart& r, bool rising);
    // A frame's column count, and whether it is a guess (the count before a stop, kept for
    // want of a committed NumColumns).
    struct Columns { int count = 0; bool guessed = false; };
    // The column count restart `r` frames at, opening segment `section`: for a Cold Start
    // the bring-up's Safe-Lock count (2..32) or else the cold-start count, under a pin on
    // that section (pinnedColumns). A Warm Start runs no Safe-Lock rows: it frames at
    // committedColumns.
    Columns restartColumns(const Restart& r, int section) const;
    // The column count the committed registers frame at, opening or continuing segment
    // `section`: the committed NumColumns (2..32), else the current count, a guess, under a
    // pin on that section (pinnedColumns).
    Columns committedColumns(int section) const;
    // The one column-count precedence: a pin on segment `section` outranks `wire`, the count
    // the capture gives it.
    Columns pinnedColumns(int section, Columns wire) const;
    // The PHY3 CDS column of a `columns`-wide row: the committed CDS_HorizontalStart where
    // it lies between Sync1 and Sync0 (1..columns-2), else the current column.
    int committedCdsColumn(int columns) const;
    // The one commit path, taken at a pending commit's SSP row and at the stop that pre-empts
    // that SSP: the pending group's registers move to *_CURR (NumColumns,
    // CDS_HorizontalStart, CDS_BitWidth and the rest), the parser takes the committed
    // ShortProtocolSpacer, and the command records `row` as its effectiveRow. The frame then
    // takes committedColumns and committedCdsColumn.
    void applyCommit(std::int64_t row);
    // A clock pause (DecoderSettings::resumePoints): read to the next rising edge and a
    // fresh window, then either feed it all on in the current framing (in phase) or
    // re-frame on the window's Column-0 phase. `rising` is whether the UI that crossed the
    // pause (mCross*) is a rising edge. Returns the next restart point's crossing, if any.
    Crossing resumeAt(bool rising);
    // Take the restart points from `crossing` on, each in turn (one's window can reach the
    // next).
    void takeRestarts(Crossing crossing);
    // Read up to `n` UIs into levels/samples through readUi, stopping at a UI at or past
    // the next restart point, which is the restart's and not the window's. Every window
    // read goes through here: the leading one is 262144 UIs (1024 for DLV), which a short
    // first session fits inside whole. A stop or cancel ends the read early (mHalted set);
    // the partial window is then not fed.
    Crossing readWindow(int n, std::vector<bool>& levels, std::vector<std::uint64_t>& samples);
    // The bit-level framing reset shared by run(), resync() and restartAt(): NRZS phase,
    // comma hunt, Column-0 phase `startColumn`, pending commits, the watchdog count, and a
    // new segment anchored at the next Column-0 CDS bit. Bus rows carry on.
    void resetFraming(int startColumn);
    // Measure the UI rate from a window's UI samples (span / intervals), if it has two.
    void measureUiRate(const std::vector<std::uint64_t>& samples);
    void recordCommand(const SwI3sCommand& cmd);
    // Whether the row boundary just reached fires a pending confirmed commit of Commit Group
    // 0 whose NumColumns_Next neither the capture (CRegisterModel::KnownNext) nor a whole
    // CSV holds, with no forced count or pin to frame by and not on PHY3: the commit then
    // waits for redetect.
    bool needsRedetect() const;
    // Whether the row boundary just reached fires a pending confirmed commit of Commit Group
    // 0 whose NumColumns_Next neither the capture nor a whole CSV holds, with no pin on the
    // section to frame by, on either PHY family.
    bool commitColumnsUnheld() const;
    // The commit re-detect: scores each even count over the UIs after the waiting commit's
    // SSP row (levels[from] the last UI fed, then the window), Column 0 at that row; the
    // count with the most CRC-valid command phases, at least two (ties to the smaller), is
    // stated as NumColumns_Next for the commit's devices (CRegisterModel::Infer), recorded
    // as a `re-detect` guess at `sample` (the SSP row's first UI). The commit then takes
    // effect at its row boundary (rowBoundary) as a written one does.
    void redetect(const std::vector<bool>& levels, std::size_t from, std::uint64_t sample);
    // Feeds a window read through readWindow (first UI `firstUi`, which ended at `crossing`),
    // taking a waiting commit's re-detect where it arises: the window is read on to
    // kDetectWindow UIs past it when it ended short with no restart. Returns the crossing the
    // last read ended at.
    Crossing feedWindow(std::vector<bool>& levels, std::vector<std::uint64_t>& samples,
                        std::uint64_t firstUi, Crossing crossing);
    // The work at the start of a row, Column 0 at source UI `evUi`: the manual SSP, a pending
    // SSP or commit, an immediate reconfigure and the periodic checkpoint.
    void rowBoundary(std::uint64_t evUi);
    // Records a framing guess at `site`: Column 0 of a `columns`-wide window taken at its
    // first UI, `sample`, with no CRC-valid command to place it (see guesses()).
    void guessPhase(const char* site, std::uint64_t sample, int columns);
    void confirmUnevidencedFraming();   // mFramingUnconfirmed into mUnevidencedFramings
    void confirmPingLapse();            // a lapsed mPingWatch into mUnevidencedFramings
    // Puts the register snoop back to its reset values, known to be the bus's when
    // `atColdStart` (CRegisterModel::Known), and a WholeCsv section's register state back to
    // the whole CSV's (ConfigSource). At a Cold Start every port is stopped, so every port's
    // state is known from there (mPortsKnown).
    void resetRegisters(bool atColdStart);
    // With `configuredFrom` (the config the engine ran before it was just configured from
    // `cfg`), marks each port `cfg` enables that `configuredFrom` does not, and whose stopped
    // state the decode does not know, as joined running (CPayloadEngine::MarkJoinedRunning).
    // Then records each port whose state is known from here: every port `cfg` enables, and
    // every port whose EnableCh the snoop holds committed.
    void groundPorts(const SwI3sConfig* configuredFrom, const SwI3sConfig& cfg);
    // Collects, for each enabled port of a Wire section's `cfg`, every field its placement
    // reads (CRegisterModel::PortFieldReads) whose registers the snoop does not all know and
    // no what-if override sets, with the value read (mUnknownFields). run() names the fields
    // of each port that carried audio in one `unknown-field` guess; the samples are decoded
    // with the values read.
    void nameUnknownFields(const SwI3sConfig& cfg);
    // A port's EnableCh is a field the decode reads like any other: where the capture does
    // not hold it (CRegisterModel::EnableKnown), its reset value stands in for one the bus may
    // not have, so the port may run unseen. The decode does not run such a port on a guessed
    // channel mask, and does not report it as stopped: at the end of a Wire stretch of a
    // capture that does not open at a Cold Start (the run's end, a later Cold Start's reset),
    // each device the capture writes a register of or that answers a Ping (mPinged) is named
    // by one `unknown-field` guess when any data port of it has an EnableCh the capture does
    // not hold and is never run: its basis names the other ports, those the decode runs or
    // whose EnableCh the capture holds, as "only DP0 to DP3 are run by the decode or have
    // their EnableCh in the capture; any other port may run unseen and is not decoded", or
    // "no data port is run by the decode or has its EnableCh in the capture; any port ..."
    // when there is none, and its values are empty: the decode holds no evidence of which
    // other port runs. A port whose EnableCh
    // the capture holds is known from there (groundPorts); a section of a CSV source states
    // every port's EnableCh.
    void nameUnheldEnables();
    void nameUnknown(const SwI3sDpConfig& d, const std::string& basis,
                     std::map<std::string, long long> values = {});
    // Rebuild the payload config of section `sectionIndex`, framed at `columnCount`, from its
    // configuration source (sourceOf, see ConfigSource). preservePhase uses the
    // engine's phase-preserving Reconfigure (for a DSCR — keep survivors' timing) instead
    // of a full Configure (which re-Initializes every port, for the SSP-anchored paths).
    // Returns true if the effective (enabled-port) config actually CHANGED and the engine
    // was (re)configured; false if it was unchanged (so the caller skips a spurious config
    // epoch — e.g. a single-ranked write that rewrote a register with the same value).
    // `force` reconfigures an unchanged config too: a restart puts every port on the new
    // Column-0 phase. `atCommit` marks a commit (SSCR or DSCR) on the wire: a full Configure
    // there carries the DRQ history of a port that stays enabled
    // (CPayloadEngine::Configure's keepDrqHistory); every other full Configure starts it
    // afresh. A CSV source names its unchecked flow-controlled ports and records a CSV that
    // enables none (see ConfigSource).
    bool configureSection(int columnCount, int sectionIndex, bool preservePhase = false,
                          bool force = false, bool atCommit = false);
    // The configuration source of section `section` framed at `columns` (ConfigSource): the
    // one place that decides whether a section's ports are a config CSV's.
    ConfigSource sourceOf(int section, int columns) const;
    // The register state a section of `source` builds its ports from: the whole CSV's in a
    // WholeCsv section, the snoop otherwise (a RegionCsv section folds its overrides over an
    // empty model instead, configureSection). sectionRegisters() is the current section's,
    // which the command error checks read.
    const CRegisterModel& registersOf(ConfigSource source) const;
    const CRegisterModel& sectionRegisters() const;
    bool importedSection(int section) const;   // settings.importedConfigSections holds it
    // Names each enabled flow-controlled port of `cfg` whose handshakes go unchecked
    // (fcpUnknown) as an `unknown-field` guess, once per port in a decode.
    void nameUncheckedPorts(const SwI3sConfig& cfg);
    void applyScramblerOverrides();   // force per-(device,dp) ScramblerEn from settings
    // Fold what-if register overrides for config section `sectionIndex` into `regs`
    // as the grid and register map apply them, so the snooped config the audio engine
    // uses matches them for that section. Each override forces only the rank its address
    // names (a _CURR alias or a single-ranked register sets _CURR; a _NEXT base stages
    // _NEXT) and commits nothing, so only a _CURR override changes the decoded config.
    // No-op if none match.
    void applyRegisterOverrides(CRegisterModel& regs, int sectionIndex) const;
    // Region-scoped forced column count for `sectionIndex`, or 0 if none/out of range
    // (see DecoderSettings::forcedColumnSections).
    int forcedColumnsForSection(int sectionIndex) const;
    // DecoderSettings::forcedColumnCount, or 0 (auto-detect) if out of range.
    int forcedColumnCount() const;
    void updateRowRateFromCapture(int columnCount);
    static int firstSelectedDevice(std::uint16_t mask);
    // Does this CRC-valid WriteA32 change a single-ranked control register of a running
    // port on any device it addresses? Read BEFORE the write is applied.
    bool changesRunningPortControl(const SwI3sCommand& cmd) const;
    // Does this WriteA32, selecting one device, cover a read-only byte?
    static bool writesReadOnly(const SwI3sCommand& cmd);

    // ---- windowed bit-sample reconstruction (see bitSamplesInWindow) ----
    // A transport-phase event recorded during run(): a payload-engine (re)Configure or
    // a SyncToSSP re-anchor, keyed by the absolute source UI at which it takes effect
    // (Column 0 of its row). Replaying this exact sequence over the payload engine
    // reproduces the schedule bit-for-bit, so a windowed re-decode can apply events
    // that fall inside its window (a mid-window commit/SSP) instead of re-parsing them.
    struct TransportEvent {
        std::uint64_t ui = 0;
        bool reconfigure = false;   // Configure(mConfigEpochs[epoch]) with startColumn
        bool sync = false;          // SyncToSSP() (after the reconfigure, when both)
        bool preservePhase = false; // reconfigure via phase-preserving Reconfigure (DSCR /
                                    //   immediate write) rather than a full Configure, so the
                                    //   windowed replay matches the live decode's survivor phase
        int  epoch = -1;            // index into mConfigEpochs (reconfigure only)
        int  startColumn = 0;
    };
    // A periodic snapshot of the payload engine's transport phase and descramblers, so a
    // windowed re-decode restores the nearest one <= its window and ticks forward a bounded
    // distance rather than from the capture start.
    struct Checkpoint {
        std::uint64_t ui = 0;
        int epoch = -1;             // config epoch active at the snapshot
        int startColumn = 0;
        std::vector<CDataPort::State> ports;
        std::vector<CPayloadEngine::PortDescramblers> descramblers;
    };
    void recordReconfig(std::uint64_t ui, int startColumn, bool preservePhase = false);
    void recordSync(std::uint64_t ui);                        // SSP re-anchor event
    void snapshotCheckpoint(std::uint64_t ui);                // engine phase snapshot
    static void applyTransportEvent(CPayloadEngine& engine, const TransportEvent& e,
                                    const std::vector<SwI3sConfig>& epochs);

    ISampleSource&  mSrc;
    DecoderSettings mSettings;

    CNrzsDecoder            mNrzs;
    CCommandTransportParser mParser;
    CRegisterModel          mRegisters;
    CPayloadEngine          mEngine;
    SwI3sConfig             mConfig;
    std::optional<SwI3sConfig> mWholeCsv;   // the whole-capture config CSV run() is given
    CRegisterModel          mWholeCsvRegisters;   // a WholeCsv section's register state (ConfigSource)
    // The ports whose running state the decode knows (see groundPorts), or all of them
    // (mAllPortsKnown, from a Cold Start's reset).
    std::set<std::pair<int, int>> mPortsKnown;
    bool mAllPortsKnown = false;
    // (device, dp, field, value read) of each field a port was decoded with unknown.
    std::map<std::pair<int, int>, std::map<std::string, int>> mUnknownFields;
    // (device, dp) of each port a configuration the engine ran enables, and the sample the
    // decode first ran it from (the `no-audio` site).
    std::map<std::pair<int, int>, std::uint64_t> mRanEnabled;
    // The start sample of each PHY3 commit commitColumnsUnheld names: the column count from
    // it is unknown, which a port first run at or after it and decoding no sample is named by.
    std::set<std::uint64_t> mUnheldColumnsCommits;
    // Each device that drove its PingInfo token in a CRC-valid Ping: a device on the bus.
    std::set<int> mPinged;
    bool   mDecodeAudio = true;
    int    mColumnCount = 2;
    // The column the CDS is read at: 0 for FBCSE. DLV: settings.cdsHorizontalStart when it
    // lies in 1..columns-2, else 2 (the register's reset value); a committed
    // CDS_HorizontalStart replaces it, and a DLV Cold Start restores it.
    int    mCdsColumn = 0;
    int    mColumn = 0;
    std::uint64_t mRowCounter = 0;
    std::int64_t mPendingSspRow = -1;
    bool   mPendingSspCommit = false;
    // Whether the pending event generates a Stream Sync Point (SSCR / SSPA re-anchor
    // the ports' interval timing). A DSCR is a synced commit too, but does NOT re-anchor
    // the SSP — so it commits + reconfigures at its row without a SyncToSSP.
    bool   mPendingSspSyncPoint = false;
    std::uint8_t mPendingSspGroup = 0;
    std::uint16_t mPendingSspDevices = 0;   // the pending commit's Device Mask
    // An immediate (single-ranked) config write changed the committed register state with
    // no commit; reconfigure the payload engine at the next row boundary so the audio /
    // samples decode reflects the register state however it was set (not only at commits).
    bool   mPendingImmediateReconfig = false;
    std::int64_t mPendingSspCmdIndex = -1;   // index into mCommands of the pending commit, so
                                       // its effectiveRow can be back-filled when the SSP fires
    // Manual-SSP re-anchor row (settings.sspRow reduced modulo the port-interval LCM,
    // so it anchors near the decode start and phases the whole capture). -1 = off/done.
    std::int64_t mSspSyncRow = -1;
    double mMeasuredUiRateHz = 0.0;

    // Decode progress (see progressUis()/totalUis()/progress()): a counter bumped once per
    // UI in feed() and a total read from the source's TotalUiCount() (0 if the source
    // can't report one) at the start of run() and refreshed as totalUis() describes.
    // Written by run()'s thread only, read by any.
    class RelaxedCounter {
    public:
        RelaxedCounter& operator=(std::uint64_t x) { v.store(x, std::memory_order_relaxed); return *this; }
        RelaxedCounter& operator++() { v.store(v.load(std::memory_order_relaxed) + 1, std::memory_order_relaxed); return *this; }
        std::uint64_t load() const { return v.load(std::memory_order_relaxed); }
        operator std::uint64_t() const { return load(); }
    private:
        std::atomic<std::uint64_t> v{0};
    };
    RelaxedCounter mProgressUis;
    RelaxedCounter mTotalUis;
    std::atomic<bool> mStopRequested{false};
    std::atomic<bool> mCancelRequested{false};
    std::atomic<bool> mStopped{false};     // run() returned early because of requestStop()
    std::atomic<bool> mCancelled{false};   // run() returned early because of cancel()
    // Halt polling (see cancel()): once a poll sees a request, mHalted holds, every source
    // read in run() reports the source ended and the stream loop exits.
    bool mHalted = false;
    std::uint32_t mPollCountdown = kHaltPollUis;
    // True once a stop or cancel has been seen; polls the flags every kHaltPollUis calls.
    bool halted()
    {
        if (mHalted) return true;
        if (--mPollCountdown != 0) return false;
        mPollCountdown = kHaltPollUis;
        return pollHalt();
    }
    // Read both request flags now, recording which one ended the run.
    bool pollHalt();

    // Continuous UI-rate tracking: the forwarded-clock rate can change mid-capture
    // (e.g. a cold-start slow preamble that speeds up 4x to operational rate) WITHOUT
    // a column-count change, so the resync watchdog won't catch it. Sample the UI
    // period over a sliding window and re-derive the rate (and the reported row rate
    // + audio sample rates) when it drifts past a threshold. Decode framing is per
    // clock-edge and unaffected; this only keeps the *reported* rates honest.
    std::uint64_t mRateWinFirstSample = 0;   // first UI sample of the current window
    std::uint64_t mRateWinLastSample = 0;    // most recent UI sample
    std::int64_t mRateWinUiCount = 0;       // UIs accumulated in the window
    void closeUiRateWindow();   // once-per-window rate measurement (fast path inlined in feed)

    // Auto re-sync. Command confidence is lost after 8192 Rows without a CRC-valid
    // command (the spec's confidence limit; the Manager must Ping at least every 4096
    // Rows, {ASW2601}), so only once that many Rows have elapsed command-free does
    // resync() re-hunt the comma: at the current column count first (mResyncHeld then
    // set), and with the blind column-count detector at the next one if no CRC-valid
    // command (which clears mResyncHeld, as a restart does) arrives in between. A leading
    // window that frames no CRC-valid command at any count sets mResyncHeld: its count is
    // not held.
    std::int64_t mRowsSinceCommand = 0;
    bool   mNeedResync = false;
    bool   mResyncHeld = false;
    // A commit waits for its re-detect (needsRedetect) at the row boundary at mRedetectEvUi.
    bool   mRedetectPending = false;
    // The leading window's first sample and the count it was framed at when it framed no
    // CRC-valid command at any count; run() records it as a guess if the capture holds one.
    std::optional<std::pair<std::uint64_t, int>> mLeadWithoutEvidence;
    // A framing a resync kept with no CRC-valid command to place it, or the watchdog found
    // stale, as (sample, column count): a CRC-valid command or a resync that re-places
    // Column 0 where it was clears it, and the watchdog firing again, the decode's end, a
    // resync or a clock resume that moves Column 0 to another count or phase, or a restart
    // confirms it into mUnevidencedFramings, which run() records as `resync` guesses if the
    // capture holds a CRC-valid command. One with no CRC-valid command before it
    // (mCommandDecoded) is dropped there instead when mLeadWithoutEvidence is set.
    std::optional<std::pair<std::uint64_t, int>> mFramingUnconfirmed;
    std::vector<std::pair<std::uint64_t, int>> mUnevidencedFramings;
    bool mCommandDecoded = false;   // a CRC-valid command has decoded in this run()
    // The Ping interval watched from fromRow: the start Row of the last CRC-valid command (a
    // DLV decode at a forced count), or a restart's first Row where a CRC-valid command decoded
    // before it. It lapses at the first Row more than kPingIntervalRows after fromRow, as
    // `framing` (the restart's) or else that Row's (sample, column count); the next CRC-valid
    // command confirms the lapse into mUnevidencedFramings when it starts after the interval
    // and drops it when it started inside it, and a restart or the decode's end confirms it.
    struct PingWatch {
        std::int64_t fromRow = 0;
        std::optional<std::pair<std::uint64_t, int>> framing;
        std::optional<std::pair<std::uint64_t, int>> lapse;
    };
    std::optional<PingWatch> mPingWatch;
    // A Stream Sync Point has re-anchored the ports (an SSCR or SSPA fired); the sample where
    // a config CSV's port of more than one row per interval was configured before one, until
    // the next row boundary; and that sample once a row ran before one.
    bool   mSspSeen = false;
    std::optional<std::uint64_t> mSspPhaseCandidate;
    std::optional<std::uint64_t> mSspPhaseSample;
    std::uint64_t mLastFedSample = 0;   // the sample of the UI feed() last took
    std::uint64_t mRedetectEvUi = 0;

    // Rolling (CDS-bit sample -> bus row) trail, so a completed command can be
    // tagged with the row of its FIRST CDS bit (its SPM comma) rather than the
    // row where the phase finished — the latter is hundreds of rows later and
    // wouldn't line up with the symbol viewer or the command's start_sample.
    std::deque<std::pair<std::uint64_t, std::int64_t>> mCdsBitRows;

    // Every Column-0 UI's sample (row-start / Row Sync Point), from the decoder's own
    // framing — see rowSyncSamples().
    std::vector<std::uint64_t> mRowSyncSamples;
    std::vector<Guess>         mGuesses;                 // see guesses()

    // Decode segments (one per column count or link restart); bus rows are continuous
    // across them.
    std::vector<SegmentRec> mSegments;
    bool mSegmentPending = false;   // anchor the next segment on the next Column-0 CDS bit
    bool mSegmentRestart = false;   // ...and mark it as opened by a later bring-up
    bool mSegmentColdStart = false; // ...a Cold Start
    std::vector<Restart> mRestarts;   // pending, sorted (loadRestarts)
    std::size_t mNextRestart = 0;
    std::uint64_t mNextStop = UINT64_MAX;   // see updateNextStop
    bool mInactive = false;         // between a restart's inactiveFrom and its sample
    std::uint64_t mInactiveUi = 0;  // source UI where that stretch began (stopPorts)
    // The UI that crossed the next restart point, read but not fed (readUi and the hot
    // loop set them): resumeAt feeds it when the bus carried on in phase.
    bool          mCrossHigh = false;
    std::uint64_t mCrossSample = 0;
    std::uint64_t mCrossUi = 0;

    // Windowed-decode reconstruction state, recorded during run() (see the structs
    // above / bitSamplesInWindow). mConfigEpochs holds each distinct payload config the
    // engine was Configure()d with; events + checkpoints reference it by index.
    std::vector<SwI3sConfig>  mConfigEpochs;
    std::vector<TransportEvent> mTransportEvents;
    std::vector<Checkpoint>   mCheckpoints;
    int mCurrentEpoch = -1;

    std::vector<CommandRec> mCommands;
    std::vector<AudioRec>   mAudio;
};

// A decoded 8b/10b symbol's SymbolRec kind and value: the undriven 0x3FF is kind 5, a
// comma kind 1, a (near) Robust Token kind 2 with its token number, a K-code kind 4 and a
// D-code kind 3 with the byte, anything else kind 0. Values without a number are -1.
void classifySymbol(const C8b10bDecoder::Symbol& sym, int& kind, int& value);

// Re-decode the Control Data Stream into classified 8b/10b symbols over a fresh
// source (the symbol viewer's data source). Decodes up to `maxSymbols` (0 =
// unbounded). If `startUi` > 0 and the source is seekable, it jumps there first
// (windowed re-decode); pass a Column-0-aligned UI index (1 + k*columnCount).
//
// Bus-row numbering: by default rows count from this decode's own Column-0
// origin. To make rows match the streaming decoder across a multi-segment
// capture, pass the containing segment's `rowOriginUi` (its Column-0, Row
// `rowBase` UI) and `rowBase`; each symbol's row is then
// rowBase + (symbolUi - rowOriginUi) / columnCount. Leave rowOriginUi at the
// sentinel (default) for the standalone, single-segment behaviour.
//
// `hubDepths` gives Device i's hub depth at index i (absent = 0) for Devices
// 0..kMaxPeripherals-1; a later entry is ignored and a negative depth reads as 0. With any
// of those depths above 0 the symbols are framed by a command parser with them, as the
// decode frames them: the 2*depth gap bits before a delayed device's response token belong
// to no symbol, and the token is framed after them. With none the CDS is framed by a
// free-running 8b/10b decoder that realigns on every comma.
std::vector<SymbolRec> decodeSymbols(ISampleSource& src, int columnCount,
                                     int maxSymbols = 0, std::uint64_t startUi = 0,
                                     std::uint64_t rowOriginUi = ~0ull, std::int64_t rowBase = 0,
                                     std::uint64_t endUi = 0, bool dlv = false,
                                     int cdsColumn = swi3s::kCdsColumn,
                                     const std::vector<int>& hubDepths = {});

// The most rows layoutGrid lays out.
static const int kMaxGridRows = 65536;

// Lay out the 2D bus grid for a config (shared by the live decode and what-if).
// PHY3 (DLV) differs from FBCSE framing: the CDS bit sits at `cdsColumn`
// (CDS_HorizontalStart, e.g. 2 for Safe-Lock-4) instead of Column 0, and every
// row opens with Sync1 (S1, Column 0) and closes with Sync0 (S0, its last `s0Width`
// columns) — pass `dlv=true` to emit those system cells; a port's Tail in a Sync0 column
// is not placed, the Manager driving that UI. FBCSE keeps CDS at Column 0, no S0/S1.
// `rows` is held to kMaxGridRows, `columnCount` to kMinColumnCount..kMaxColumnCount
// (0 or less reads as the cold-start count) and `s0Width` to 1..columns - 2.
std::vector<GridCell> layoutGrid(const SwI3sConfig& cfg, int columnCount, int rows,
                                 bool dlv = false, int cdsColumn = swi3s::kCdsColumn,
                                 int s0Width = 1);

// What-if: lay out the grid from a set of (device, address, value) register
// writes — build a CRegisterModel, commit all groups, BuildConfig, layout.
// forceColumns >= kMinColumnCount overrides the register-derived column count
// (e.g. to draw an earlier cold-start segment's physical width); 0 = derive.
std::vector<GridCell> gridFromRegisters(
    const std::vector<std::tuple<int, std::uint32_t, std::uint8_t>>& writes,
    int fallbackColumns, int rows, int forceColumns = 0,
    bool dlv = false, int cdsColumn = swi3s::kCdsColumn);

// Lay out the grid from a visualizer CSV config (the "expected" config), for the
// config-vs-decoded comparison.
std::vector<GridCell> gridFromCsvText(const std::string& text, int rows);

// One decoded command for an as-of-cursor grid replay: a WriteA32 (isWrite, with
// deviceMask/address/data) or a commit (isCommit, commitConfirmed, groupMask).
// Replaying these in order through gridFromCommands honours dual-ranked _NEXT
// staging — a _NEXT write only takes effect on a confirmed commit of its group —
// unlike gridFromRegisters which force-commits a flat write set.
struct CommandReplay
{
    bool isWrite = false;
    bool isCommit = false;
    bool isRead = false;             // a CRC-valid ReadA32: reveals live register bytes
    bool commitConfirmed = false;
    std::uint16_t deviceMask = 0;
    std::uint32_t address = 0;
    std::vector<std::uint8_t> data;
    std::uint16_t groupMask = 0;
};

// Lay out the as-of-cursor grid by replaying decoded write/commit commands through
// the real register model (faithful _NEXT/_CURR staging + commit-group promotion).
// forceColumns >= kMinColumnCount overrides the derived width; 0 = derive.
// `overrides` are what-if forced writes (device, address, value) folded in after the
// replay, each forcing only the rank its address names with no commit — the SAME
// application the audio decode uses, so
// grid and audio agree. Already filtered to the cursor's config section by the caller.
// `base`, when non-null, is a model built by modelFromCommands: `cmds` replay on a copy of
// it, so a replay prefix that does not change between calls is replayed once.
std::vector<GridCell> gridFromCommands(const std::vector<CommandReplay>& cmds,
                                       int rows, int forceColumns = 0,
                                       const std::vector<std::tuple<int, std::uint32_t, int>>& overrides = {},
                                       bool dlv = false, int cdsColumn = swi3s::kCdsColumn,
                                       const CRegisterModel* base = nullptr);

// The register model after replaying `cmds` (writes and confirmed commits, no overrides),
// as gridFromCommands builds it: the `base` a later gridFromCommands call continues from.
CRegisterModel modelFromCommands(const std::vector<CommandReplay>& cmds);

// The decoded config as-of a command replay (same model build as gridFromCommands,
// without the layout) — the config in effect at the cursor's segment, for exporting the
// bus grid you're viewing as a visualizer CSV rather than always the final config.
SwI3sConfig configFromCommands(const std::vector<CommandReplay>& cmds, int forceColumns = 0,
                               const std::vector<std::tuple<int, std::uint32_t, int>>& overrides = {});

// As-of-cursor register state from the SAME command replay + override fold as
// gridFromCommands, PLUS bus reads overlaid (READ-tagged) — the register map's value
// + provenance source, so register map / grid / audio share one decode authority.
// Each tuple is (device, addr, cur, has_cur, cur_src, next, has_next, next_src) where
// *_src is CRegisterModel::Source (1 written, 2 read). Writes, commits and reads apply in
// command order, then the overrides are forced (an override wins over any read). Reads are
// folded in HERE only (never in gridFromCommands), so they colour the register map without
// perturbing the grid/audio config. `overrides` are (device, address, value), pre-filtered
// to the cursor's config section. `start`, when not empty, is a snapshot this function
// returned for a replay without overrides; the replay continues from that state, so a
// prefix's snapshot plus the rest of the commands gives the whole replay's result.
using RegisterSnapshot = std::vector<std::tuple<int, std::uint32_t, std::uint8_t, bool,
                                                std::uint8_t, std::uint8_t, bool, std::uint8_t>>;
RegisterSnapshot
registersFromCommands(const std::vector<CommandReplay>& cmds,
                      const std::vector<std::tuple<int, std::uint32_t, int>>& overrides = {},
                      const RegisterSnapshot& start = {});

// Encode a config as the per-device register writes that would produce it (the
// inverse of CRegisterModel's decode). Shared by registersFromCsvText and
// Decoder::configRegisters.
std::vector<std::tuple<int, std::uint32_t, int>> registersFromConfig(const SwI3sConfig& cfg);

// The register model after `cfg`'s registers (registersFromConfig) are written, one WriteA32
// each, and then committed in every group on every device written: the state a whole config
// CSV gives (ConfigSource). ConfigCsvImporter.writes_replay is the same replay for the
// Session.
CRegisterModel modelFromConfig(const SwI3sConfig& cfg);

// Encode a visualizer CSV config as the per-device register writes that would
// produce it (the inverse of CRegisterModel's decode). Returns (device, within-
// device address, value) triples — for showing the EXPECTED config in the
// register view (CSV provenance) and for round-trip validation against
// gridFromCsvText via gridFromRegisters.
std::vector<std::tuple<int, std::uint32_t, int>> registersFromCsvText(const std::string& text);

} // namespace swi3score

#endif // SWI3SCORE_DECODER_H

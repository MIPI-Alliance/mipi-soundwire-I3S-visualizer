// Per-dataport and interface configuration for SWI3S audio decoding.
//
// Field names and semantics mirror the companion visualizer's register model
// (and its CSV schema), so a visualizer CSV loads directly and the snoop path
// can populate the same structs. Register values are stored RAW (excess-1
// where the hardware uses it, e.g. SampleSize, Interval, NumColumns).

#ifndef SWI3S_CDPCONFIG_H
#define SWI3S_CDPCONFIG_H

#include <algorithm>
#include <map>
#include <stdexcept>
#include <string>
#include <vector>
#include <LogicPublicTypes.h>

#include "SwI3sProtocolDefs.h"

// Flow modes (matches visualizer FlowMode).
enum SwI3sFlowMode {
    kFlowNormal       = 0,
    kFlowTxControlled = 1,
    kFlowRxControlled = 2,
    kFlowAsync        = 3,
};

struct SwI3sDpConfig
{
    U16  EnableCh = 0;            // 16-bit channel-enable bitmask
    int  ChannelGrouping = 0;
    int  Spacing = 0;
    int  SampleSize = 0;          // excess-1: sample bits = SampleSize + 1
    int  SampleGrouping = 0;
    int  Interval = 0;            // rows per interval - 1
    int  SkippingNumerator = 0;
    int  Offset = 0;              // rows from SSP before the window opens
    int  HorizontalStart = 0;
    int  HorizontalCount = 0;     // last column = HorizontalStart + HorizontalCount
    int  TailWidth = 0;
    int  BitWidth = 0;            // UIs per data bit - 1 (wide bits)
    bool PortDirection = false;   // true = SINK, false = SOURCE
    bool GuardEnable = false;
    bool GuardPolarity = false;
    bool SubRowInterval = false;
    int  FlowMode = kFlowNormal;
    int  FlowControlDelay = 1;    // DRQ->TxPresent pipeline: d = FlowControlDelay + 1
                                  // non-skipped intervals (0->1, 1->2). Reset 1 (0x0E bit7).
    int  PortMode = 0;
    bool ScramblerEn = false;
    bool Enabled = false;
    int  deviceNum = -1;          // owning peripheral (Device Mask bit / DeviceNumber_REG),
                                  // or -1 for a MANAGER data port. DeviceNumber_REG holds
                                  // 0..11 and cannot carry that sentinel, so a config CSV
                                  // encodes the manager as device 0 + ManagerDataport=True;
                                  // LoadCsvText decodes the pair back to -1 (see managerDp).
    int  dpNumber = -1;           // data-port index within the device (0..31)
    bool managerDp = false;       // the CSV's ManagerDataport flag, as read. Only the decoded
                                  // deviceNum == -1 should be tested; this is kept so the
                                  // decode is order-independent of the two CSV rows.
    // The Visualizer's own per-port fields, read and returned (BusConfig) and not decoded.
    bool EnforceHandover = true;
    std::string name;
    std::string displayFields;    // the DisplayFields letters, as written

    // Flow Control Port registers.
    int  FCP_HorizontalStart = 0;
    int  FCP_BitWidth = 0;
    int  FCP_TailWidth = 0;
    int  FCP_Offset = 0;
    bool FCP_GuardEnable = false;
    bool FCP_GuardPolarity = false;
    bool FCP_ScramblerEn = true;  // the DRQ bit is scrambled (0x0E bit 3; FlowMode 2/3). Reset 1.
    // FlowControlDelay and FCP_ScramblerEn are not known (a config CSV cannot carry them):
    // the port's flow-control handshakes are not checked.
    bool fcpUnknown = false;

    // --- Derived (mirror DataPortConfig properties) ---
    int numChannels() const
    {
        int c = 0;
        for (int i = 0; i < 16; ++i) if (EnableCh & (1u << i)) ++c;
        return c;
    }
    // Last window column. 64-bit: both fields arrive unmasked from a config CSV.
    long long horizontalEnd() const
    {
        return static_cast<long long>(HorizontalStart) + HorizontalCount;
    }
    bool isSource() const { return !PortDirection; }
    // TX_PRESENT is present in ALL three flow-controlled modes ({ASW5203}):
    // TX_CONTROLLED/ASYNC carry data-validity, RX_CONTROLLED carries a copy of the
    // FCP_DRQ received 1-2 Intervals earlier. Only NORMAL omits it. Mirrors the
    // visualizer DataPortConfig._txp_enabled.
    bool txpEnabled() const { return FlowMode == kFlowTxControlled
                                  || FlowMode == kFlowRxControlled
                                  || FlowMode == kFlowAsync; }
    bool drqEnabled() const { return FlowMode == kFlowRxControlled || FlowMode == kFlowAsync; }
    int effectiveChannelGrouping() const
    {
        return (ChannelGrouping == 0) ? numChannels() : ChannelGrouping;
    }
    // Channel NUMBER of the index-th enabled channel (-1 if out of range).
    int channelFromIndex(int index) const
    {
        int count = -1;
        for (int i = 0; i < 16; ++i) {
            if (EnableCh & (1u << i)) {
                if (++count == index) return i;
            }
        }
        return -1;
    }

    // Same transport/decode-relevant config? Compares every field the payload engine
    // reads: the data port's placement and sample assembly, and, for a port with a DRQ
    // (drqEnabled), the FCP placement CFlowControlPort reads (FCP_HorizontalStart,
    // FCP_Offset, FCP_BitWidth, FCP_TailWidth, FCP_GuardEnable, FCP_GuardPolarity) and the
    // DRQ descrambling (FCP_ScramblerEn). Used to decide whether a mid-stream reconfigure
    // must re-apply a surviving port or can carry it over untouched.
    bool sameTransport(const SwI3sDpConfig& o) const
    {
        if (drqEnabled() &&
            (FCP_HorizontalStart != o.FCP_HorizontalStart || FCP_Offset != o.FCP_Offset ||
             FCP_BitWidth != o.FCP_BitWidth || FCP_TailWidth != o.FCP_TailWidth ||
             FCP_GuardEnable != o.FCP_GuardEnable || FCP_GuardPolarity != o.FCP_GuardPolarity ||
             FCP_ScramblerEn != o.FCP_ScramblerEn))
            return false;
        return deviceNum == o.deviceNum && dpNumber == o.dpNumber &&
               EnableCh == o.EnableCh && ChannelGrouping == o.ChannelGrouping &&
               Spacing == o.Spacing && SampleSize == o.SampleSize &&
               SampleGrouping == o.SampleGrouping && Interval == o.Interval &&
               SkippingNumerator == o.SkippingNumerator && Offset == o.Offset &&
               HorizontalStart == o.HorizontalStart && HorizontalCount == o.HorizontalCount &&
               TailWidth == o.TailWidth && BitWidth == o.BitWidth &&
               PortDirection == o.PortDirection && GuardEnable == o.GuardEnable &&
               GuardPolarity == o.GuardPolarity && SubRowInterval == o.SubRowInterval &&
               FlowMode == o.FlowMode && PortMode == o.PortMode &&
               FlowControlDelay == o.FlowControlDelay && fcpUnknown == o.fcpUnknown &&
               ScramblerEn == o.ScramblerEn;
    }
};

// One cell of a known row of a config CSV, as LoadCsvText read it. `column` counts the row's
// value cells from 1. `whole` holds a Whole or Flag cell's value read, `decimal` a Decimal one's.
struct ConfigCell
{
    enum Status { AsWritten, Blank, NotNumber, OutOfDomain };
    enum Kind { Whole, Flag, Decimal, Text };
    size_t line = 0;
    std::string key;     // the row's name (an older spelling reads as the name)
    size_t column = 0;
    std::string raw;     // the cell as written, as valid UTF-8 (U+FFFD for a byte that is not)
    Kind kind = Text;
    long long whole = 0;
    double decimal = 0.0;
    Status status = AsWritten;
};

struct SwI3sConfig
{
    int  NumColumns = swi3s::kColdStartColumnCount - 1;  // column count - 1
    int  SkippingDenominator = 1;
    bool PHY3Enabled = false;
    double RowRateKHz = 0.0;          // rows per second, in kHz (CSV "RowRate")
    // PHY3: the CDS column, CDS_HorizontalStart[4:0] (Column 0 is Sync1, the last column
    // Sync0). -1 = not set by this config; cdsColumn() then gives the caller's column.
    // BuildConfig reads the committed register; LoadCsvText derives it as the visualizer does:
    // S1 at Column 0, then its tail (S1TailWidth_REG), its handover (EnforceS1Handover),
    // then the CDS.
    int  CdsHorizontalStart = -1;
    int  S1TailWidth = 0;
    bool S1Handover = true;
    // PHY3: the UIs of the Manager's Sync0 that close each row (the Visualizer's S0Width,
    // 1..8). Read by LoadCsvText for the authored grid; a decoded config keeps 1.
    int  S0Width = 1;
    // The Visualizer's own fields, read and returned (BusConfig) and not decoded.
    int  RowsToDraw = 64;
    bool EnforceCdsHandover = true;
    std::string description;

    // --- Control Data Stream, PER SOURCE ---
    //
    // The CDS is time-multiplexed: each source drives it in its own turn under its own
    // copy of the CDS registers (block 0x1100), so these are lists and not scalars.
    // INDEX 0 IS THE MANAGER, index d+1 is Device d (0..11) — the same convention the
    // authoring model uses (bus_config.cds_src_index).
    //
    // THE MANAGER SLOT HAS NO REGISTER. Only the twelve peripherals are addressable, so
    // registersFromConfig emits entries for indices 1..12 and BuildConfig can only ever
    // fill those; index 0 survives a CSV round trip but is invisible on the wire. A
    // decoded capture therefore leaves it at its default — see the note in
    // registersFromConfig.
    //
    // Defaults match the authoring model: CdsDriveType defaults to 1 (Normal) against
    // its register reset of 0, so a config that never mentions it reads as Normal;
    // CdsEndDriveEarly defaults to 0 (drive to the end of the UI), its reset. See the
    // CDS_* constants in bus_config.py.
    static const int kCdsSources = 13;               // Manager + Device 0..11
    int  CdsBitWidth = 0;                            // excess-1: UIs per CDS bit - 1
    // The guard's two register fields, independent of each other: GuardEnable (0 off,
    // 1 on) and GuardPolarity (0 or 1). A source's polarity is held whether or not its
    // guard is enabled; a guard cell is driven only where the guard is enabled.
    std::vector<int>  CdsGuardEnable;
    std::vector<int>  CdsGuardPolarity;
    std::vector<int>  CdsTailWidth;                  // 0..2 UIs defined; the 2-bit field
                                                     // also holds the Reserved 3
    std::vector<int>  CdsDriveType;                  // 0 Special, 1 Normal
    std::vector<int>  CdsEndDriveEarly;              // 0 full UI, 1 stop early

    SwI3sConfig()
        : CdsGuardEnable(kCdsSources, 0), CdsGuardPolarity(kCdsSources, 0),
          CdsTailWidth(kCdsSources, 0),
          CdsDriveType(kCdsSources, 1), CdsEndDriveEarly(kCdsSources, 0) {}

    std::vector<SwI3sDpConfig> dps;   // positional; a port's number is its dpNumber

    // The rule for a config whose ports a config CSV gives, on every route that takes one
    // (LoadCsvText, and a region CSV's section): the format carries no FlowControlDelay or
    // FCP_ScramblerEn, so each port's flow-control handshakes are left unchecked.
    void markFromConfigCsv()
    {
        for (SwI3sDpConfig& d : dps) d.fcpUnknown = true;
    }

    // The PHY3 CDS column for a `columns`-wide row, always between Sync1 and Sync0
    // (1 .. columns - 2, Column 1 in a narrower row): CdsHorizontalStart when it is set and
    // lies there, else `fallback` when it does, else the register's reset value, clamped.
    int cdsColumn(int columns, int fallback) const
    {
        const int last = std::max(1, columns - 2);
        if (CdsHorizontalStart >= 1 && CdsHorizontalStart <= last) return CdsHorizontalStart;
        if (fallback >= 1 && fallback <= last) return fallback;
        return std::min(swi3s::kDlvCdsColumn, last);
    }

    // Column count (NumColumns + 1), CLAMPED to [kMinColumnCount, kMaxColumnCount]. It is
    // used as a MODULUS and as an array bound, and NumColumns arrives unvalidated from an
    // imported config CSV (any int32 a cell holds); a zero modulus is
    // undefined behaviour. The raw register value stays in NumColumns for reporting and
    // round-trip; everything that computes with the count reads it through here —
    // Decoder::run(), CPayloadEngine::buildRuntime (which hands it to
    // CDataPort/CFlowControlPort::Configure) and sameEnabledConfig.
    int columnCount() const
    {
        const long long c = static_cast<long long>(NumColumns) + 1;
        if (c < swi3s::kMinColumnCount) return swi3s::kMinColumnCount;
        if (c > swi3s::kMaxColumnCount) return swi3s::kMaxColumnCount;
        return static_cast<int>(c);
    }

    // Rows after which a port's transport pattern repeats. Without skipping that is one
    // Interval. With skipping the accumulator has to cycle through SkippingDenominator
    // steps before the SAME intervals transport again, so the pattern is Interval x
    // SkippingDenominator Rows long — which is also the interval the SSP calculation uses
    // (Section 4.2.3.1), and therefore the spacing of the only rows an SSP may legally
    // land on. Mirrors the visualizer's Interface.interval_lcm; a Numerator at or above
    // the Denominator skips everything and has no pattern, so it falls back to Interval.
    long long patternRows(const SwI3sDpConfig& d) const
    {
        long long rows = static_cast<long long>(d.Interval) + 1;
        if (d.SkippingNumerator > 0 && d.SkippingNumerator < SkippingDenominator)
            rows *= SkippingDenominator;
        return rows;
    }

    // The LCM of patternRows over the enabled ports that carry a channel and whose Interval
    // is 0 or more (1 when there is none): the row period after which every port is back
    // at the same point of its transport pattern. An LCM above `cap` (at least 1) returns
    // `cap`, so the fold never overflows; a caller passes a cap above every row it reduces.
    long long patternPeriod(long long cap) const;
    // Audio sample rate (Hz) for a dataport, derived from RowRate + the port's
    // Interval / SampleGrouping / Skipping / SubRowInterval. Mirrors the
    // visualizer's _calculate_sample_rate. Returns 0 if it cannot be computed
    // (no RowRate, or an SRI transport that does not fit).
    double SampleRateHz(const SwI3sDpConfig& d) const;
    bool anyAudioEnabled() const
    {
        for (const auto& dp : dps) {
            if (dp.Enabled && dp.numChannels() > 0) return true;
        }
        return false;
    }

    // What LoadCsvText did not read as written, one line per field and kind: cells that are
    // not a value, outside their field (read by its policy), blank or missing; a port
    // disabled for its DeviceNumber_REG; a Reserved value kept as written (CDS_TailWidth 3,
    // a port's TailWidth, BitWidth, FCP_BitWidth or FCP_TailWidth 3, PortMode 1); values
    // beyond the last column; a key that is not a config field; a row with values and no
    // field name; rows the file lacks; a field given on more than one row. Cleared and
    // filled by every LoadCsvText; empty for a config built any other way.
    std::vector<std::string> warnings;
    // Every cell of every known row LoadCsvText read, in file order.
    std::vector<ConfigCell> cells;

    // Loads a visualizer-format CSV from its text by the grammar and the field table of
    // CDpConfig.cpp. Any content loads: a leading UTF-8 byte-order mark is dropped, a key it
    // does not recognise is ignored and reported, and a field it does not carry reads the
    // table's missing value.
    void LoadCsvText(const std::string& text);


private:
    // Adds to `warnings` the Reserved values the config holds, which read as written.
    void collectReserved();
};

#endif // SWI3S_CDPCONFIG_H

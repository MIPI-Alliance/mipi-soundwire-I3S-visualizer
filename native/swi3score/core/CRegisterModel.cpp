// Register snooping + config reconstruction. See CRegisterModel.h.

#include "CRegisterModel.h"
#include "CCommandTransportParser.h"
#include "SwI3sProtocolDefs.h"

using namespace swi3s;

void CRegisterModel::Reset(bool resetKnown)
{
    mDev.clear();
    mResetKnown = resetKnown;
}

// The per-device blocks with a dual-ranked window: SLC, CDS and the three PHY Control
// blocks. Within each, _NEXT is at 0x80..0xBF and its _CURR alias at 0xC0..0xFF, as in a
// data port block (data/registers.json).
static const U32 kDualRankedBlocks[] = {reg::kSlcBase, reg::kCdsBase, reg::kPhy1Base,
                                        reg::kPhy2Base, reg::kPhy3Base};

// Offset of `addr` within the dual-ranked block holding it, or -1 when no such block does.
static int systemBlockOffset(U32 addr)
{
    for (U32 base : kDualRankedBlocks)
        if (addr >= base && addr < base + 0x100) return static_cast<int>(addr - base);
    return -1;
}

// Normalise a written address to its _NEXT-base form: a write to a _CURR alias maps onto
// its _NEXT base so reads are uniform.
static U32 toBase(U32 addr)
{
    if (systemBlockOffset(addr) >= 0xC0) return addr - reg::kCurrRankOffset;
    // DP dual-ranked: within each 256-byte block, _NEXT 0x80..0xBF, _CURR 0xC0..0xFF.
    if (reg::InDpBlock(addr)) {
        U32 off = reg::DpOffsetOf(addr);
        if (off >= 0xC0) return addr - reg::kCurrRankOffset;
    }
    return addr;
}

static bool isDualRanked(U32 baseAddr)
{
    const int off = systemBlockOffset(baseAddr);
    if (off >= 0x80 && off < 0xC0) return true;
    if (reg::InDpBlock(baseAddr)) {
        const U32 dpOff = reg::DpOffsetOf(baseAddr);
        return dpOff >= 0x80 && dpOff < 0xC0;
    }
    return false;
}

// A CDS register's _CURR alias is read-only (Dual-CURR-is-RO, data/registers.json), unlike a
// data port's (Dual-Curr-is-RW): a write to it has no effect.
static bool isReadOnlyCurr(U32 addr)
{
    return addr >= reg::kCdsBase && addr < reg::kCdsBase + 0x100 && addr - reg::kCdsBase >= 0xC0;
}

bool CRegisterModel::IsReadOnly(U32 addr)
{
    if (isReadOnlyCurr(addr)) return true;
    if (addr >= reg::kSlcBase && addr < reg::kSlcBase + 0x100) {
        const U32 off = addr - reg::kSlcBase;
        // ID0..Class, Reserved 0x23, IntCascade_DFI/Misc/DP, the EC_* error counters.
        return off <= 0x05 || off == 0x23 || (off >= 0x26 && off <= 0x2B) ||
               (off >= 0x60 && off <= 0x69 && off != 0x64);
    }
    if (reg::InDpBlock(addr)) {
        const U32 off = reg::DpOffsetOf(addr);
        // PortStatus, ReadyCh_L/H, EC_TestFailCh<c>, EC_UnexpectedSSP, EC_FlowControlFail,
        // COUNT_ReceivedSSP.
        return (off >= 0x05 && off <= 0x07) || (off >= 0x20 && off <= 0x31) || off == 0x3F;
    }
    return false;
}

U8 CRegisterModel::Rw1cMask(U32 addr)
{
    if (addr >= reg::kSlcBase && addr < reg::kSlcBase + 0x100) {
        const U32 off = addr - reg::kSlcBase;
        if (off == 0x21) return 0x03;                       // DevStat
        if (off == 0x22) return 0xFF;                       // IntStat_Link
        if (off == 0x24) return 0x01;                       // IntStat_PhyCal
        if ((off >= 0x40 && off <= 0x47) || (off >= 0x4C && off <= 0x4F))
            return 0xFF;                                    // IntStat_SDCA, IntStat_ImpDef
        return 0x00;
    }
    if (reg::InDpBlock(addr)) {
        const U32 off = reg::DpOffsetOf(addr);
        if (off == 0x00) return 0xDF;                       // IntStat (bit 5 reserved)
        if (off == 0x04) return 0x01;                       // DevStat
    }
    return 0x00;
}

void CRegisterModel::applyWrite(int dev, U32 addr, U8 value)
{
    // A read-only byte takes no write. An RW1C bit written 1 clears, written 0 keeps its
    // value; the register's other bits take the written value. RW1C registers are
    // single-ranked, so `addr` is their base.
    if (IsReadOnly(addr)) return;
    if (const U8 rw1c = Rw1cMask(addr))
        value = static_cast<U8>((get(dev, addr) & rw1c & ~value) | (value & ~rw1c));
    DeviceRegs& d = mDev[dev];
    U32 base = toBase(addr);
    bool currAlias = (base != addr);        // toBase mapped a _CURR alias down to its base
    if (isDualRanked(base) && !currAlias) {
        d.next[base] = value;           // _NEXT write: stage; needs Commit
        d.nextSrc[base] = SrcWritten;
    } else if (isDualRanked(base)) {
        // Direct write to a dual-ranked, writable _CURR alias (the Current Value Register):
        // takes effect IMMEDIATELY with no Commit, and per spec (Table
        // 165 / {ASW5612}, Dual-Curr-is-RW) the same value is mirrored into the
        // _NEXT register (NVR == CVR). BuildConfig reads _CURR, so this changes the
        // decoded config right away — matching WriteIsImmediate()/ForceOverride(),
        // which already treat a _CURR alias as immediate. (EnableCh_CURR is the
        // canonical example; a bare WriteA32 only actually starts a stream when the
        // port's Interval == 1 Row — see the EnableCh_CURR error rule in Decoder.)
        d.cur[base] = value;
        d.curSrc[base] = SrcWritten;
        d.next[base] = value;
        d.nextSrc[base] = SrcWritten;
    } else {
        d.cur[base] = value;            // single-ranked / direct: immediate
        d.curSrc[base] = SrcWritten;
    }
}

bool CRegisterModel::WriteIsImmediate(U32 addr) const
{
    // Mirrors applyWrite: a write to a dual-ranked _NEXT base stages (needs Commit); a
    // write to a writable _CURR alias, or to a single-ranked register, lands in _CURR the
    // moment it is written. A write to a read-only byte changes nothing.
    if (IsReadOnly(addr)) return false;
    if (toBase(addr) != addr) return true;
    return !isDualRanked(addr);
}

void CRegisterModel::ForceOverride(int dev, U32 addr, U8 value)
{
    // Force ONLY the rank the caller addressed: a _NEXT-base address stages _NEXT, a
    // _CURR alias (or a single-ranked register) sets _CURR. It does NOT touch the other
    // rank and does NOT commit — so editing _NEXT never copies to _CURR (edit _CURR
    // directly for that), and no other register is promoted. BuildConfig reads _CURR, so
    // only a _CURR override changes the decoded config/audio/grid.
    DeviceRegs& d = mDev[dev];
    U32 base = toBase(addr);
    bool currAlias = (base != addr);        // toBase mapped a _CURR alias down to its base
    if (isDualRanked(base) && !currAlias) {
        d.next[base] = value;
        d.nextSrc[base] = SrcWritten;
    } else {
        d.cur[base] = value;
        d.curSrc[base] = SrcWritten;
    }
}

void CRegisterModel::ApplyRead(int dev, U32 addr, U8 value)
{
    // A bus read reveals the peripheral's live value; record it tagged READ, in the
    // bank the register-map display reads from. Rank-aware and mirroring the Python
    // display overlay: a _CURR-alias read updates the committed bank; a _NEXT-base
    // (dual) or single-ranked read updates the live display bank. Reads apply now —
    // they don't wait for a commit. A _CURR-alias or single-ranked read lands in the bank
    // that get() and BuildConfig read, so a model that decodes the bus applies writes
    // only, and reads go to a separate model.
    DeviceRegs& d = mDev[dev];
    U32 base = toBase(addr);
    bool currAlias = (base != addr);    // toBase mapped a _CURR alias down to its base
    if (currAlias) {
        d.cur[base] = value;
        d.curSrc[base] = SrcRead;
    } else if (isDualRanked(base)) {
        d.next[base] = value;           // dual _NEXT read -> live display bank
        d.nextSrc[base] = SrcRead;
    } else {
        d.cur[base] = value;            // single-ranked read -> its one value
        d.curSrc[base] = SrcRead;
    }
}

void CRegisterModel::commitDevice(int dev, U8 groupMask)
{
    auto it = mDev.find(dev);
    if (it == mDev.end()) return;
    DeviceRegs& d = it->second;

    // A data port commits only if its CommitGroupMemb intersects the mask;
    // SLC/geometry registers are Commit Group 0. (Section 9.1.10.4)
    // CommitGroupMemb is single-ranked (offset 0x0A), reset 0b0001 = CG0.
    auto inGroup = [&](U32 baseAddr) -> bool {
        if (reg::InDpBlock(baseAddr)) {
            int n = reg::DpIndexOf(baseAddr);
            auto m = d.cur.find(reg::DpAddr(n, reg::kDpCommitGroupMemb));
            U8 memb = (m != d.cur.end()) ? m->second
                                         : resetOf(reg::DpAddr(n, reg::kDpCommitGroupMemb));
            return (memb & groupMask) != 0;
        }
        // SLC, CDS and PHY Control registers are fixed members of CG0 (Section 9.1.10.4.1).
        return (groupMask & 0x1) != 0;
    };

    // Commit copies _NEXT to _CURR; the _NEXT register keeps its value (it holds what was
    // last written to it), so a later change to _CURR alone leaves _NEXT as it was.
    for (const auto& kv : d.next) {
        if (!inGroup(kv.first)) continue;
        d.cur[kv.first] = kv.second;
        auto s = d.nextSrc.find(kv.first);           // carry provenance across commit
        d.curSrc[kv.first] = (s != d.nextSrc.end()) ? s->second : U8(SrcWritten);
    }
}

void CRegisterModel::OnCommand(const SwI3sCommand& cmd)
{
    // WriteA32 only STAGES values (single-ranked apply immediately inside
    // applyWrite; dual-ranked wait for Commit() at the SSP). A Write must
    // target exactly one device; ignore a malformed multicast write.
    if (cmd.phase == kPhaseWrite && cmd.opcode == kOpWriteA32 && cmd.hasAddress) {
        if (!cmd.DeviceMaskValid()) {
            return;
        }
        U32 addr = cmd.address;
        for (U8 value : cmd.data) {
            for (int dev = 0; dev < kMaxPeripherals; ++dev) {
                if (cmd.deviceMask & (1u << dev)) {
                    applyWrite(dev, addr, value);
                }
            }
            ++addr;
        }
    }
    // NOTE: Commit promotion is deferred to Commit() at the SSP row, called by
    // the Decoder only for a CONFIRM_COMMIT'd SSCR or DSCR.
}

void CRegisterModel::Commit(U8 groupMask, U16 deviceMask)
{
    for (auto& kv : mDev) {
        if (kv.first >= 0 && kv.first < 16 && (deviceMask & (1u << kv.first)))
            commitDevice(kv.first, groupMask);
    }
}

U8 CRegisterModel::resetOf(U32 baseAddr)
{
    // Per-register spec reset for the decode path. The DP-block registers with a
    // non-zero reset (mirrors data/registers.json; verified by
    // test_register_model.py::test_decode_reset_table_matches_spec):
    if (reg::InDpBlock(baseAddr)) {
        switch (reg::DpOffsetOf(baseAddr)) {
            case reg::kDpCommitGroupMemb: return 0x01;  // CommitGroupMemb -> CG0
            case reg::kDpScramDirMode:    return 0x08;  // PortControl.ScramblerEn = 1
            case reg::kDpFlowMode:        return 0x88;  // FlowControl: FlowControlDelay=1, FCP_ScramblerEn=1
            default:                      return 0x00;
        }
    }
    // SLC/CDS/PHY registers the decode reads all reset to 0; the PHY electrical
    // resets are display-only (served from data/registers.json), not read here.
    return 0x00;
}

U8 CRegisterModel::get(int dev, U32 baseAddr) const
{
    auto it = mDev.find(dev);
    if (it == mDev.end()) return resetOf(baseAddr);
    auto r = it->second.cur.find(baseAddr);
    return (r != it->second.cur.end()) ? r->second : resetOf(baseAddr);
}

std::vector<std::tuple<int, U32, U8>> CRegisterModel::CommittedSnapshot() const
{
    std::vector<std::tuple<int, U32, U8>> out;
    for (const auto& dk : mDev)
        for (const auto& rk : dk.second.cur)
            out.emplace_back(dk.first, rk.first, rk.second);
    return out;
}

std::vector<std::tuple<int, U32, U8, bool, U8, U8, bool, U8>> CRegisterModel::Snapshot() const
{
    std::vector<std::tuple<int, U32, U8, bool, U8, U8, bool, U8>> out;
    for (const auto& dk : mDev) {
        const DeviceRegs& d = dk.second;
        // Union of committed + staged addresses (cur/next are sorted maps).
        std::map<U32, char> addrs;   // value unused; a set keyed by address
        for (const auto& rk : d.cur)  addrs[rk.first] = 1;
        for (const auto& rk : d.next) addrs[rk.first] = 1;
        auto srcOf = [](const std::map<U32, U8>& m, U32 a) -> U8 {
            auto it = m.find(a);
            return (it != m.end()) ? it->second : U8(SrcWritten);   // present w/o tag => written
        };
        for (const auto& ak : addrs) {
            U32 a = ak.first;
            auto ci = d.cur.find(a);
            auto ni = d.next.find(a);
            bool hasCur = ci != d.cur.end();
            bool hasNext = ni != d.next.end();
            out.emplace_back(dk.first, a,
                             hasCur ? ci->second : U8(0), hasCur, hasCur ? srcOf(d.curSrc, a) : U8(SrcDefault),
                             hasNext ? ni->second : U8(0), hasNext, hasNext ? srcOf(d.nextSrc, a) : U8(SrcDefault));
        }
    }
    return out;
}

void CRegisterModel::Restore(
    const std::vector<std::tuple<int, U32, U8, bool, U8, U8, bool, U8>>& snap)
{
    mDev.clear();
    for (const auto& t : snap) {
        DeviceRegs& d = mDev[std::get<0>(t)];
        const U32 a = std::get<1>(t);
        if (std::get<3>(t)) {
            d.cur[a] = std::get<2>(t);
            d.curSrc[a] = std::get<4>(t);
        }
        if (std::get<6>(t)) {
            d.next[a] = std::get<5>(t);
            d.nextSrc[a] = std::get<7>(t);
        }
    }
}

bool CRegisterModel::KnownNext(int dev, U32 baseAddr) const
{
    if (mResetKnown) return true;
    auto it = mDev.find(dev);
    return it != mDev.end() && it->second.next.count(baseAddr) != 0;
}

std::optional<U8> CRegisterModel::HeldNext(int dev, U32 baseAddr) const
{
    auto it = mDev.find(dev);
    if (it == mDev.end()) return std::nullopt;
    auto ni = it->second.next.find(baseAddr);
    if (ni == it->second.next.end()) return std::nullopt;
    return ni->second;
}

void CRegisterModel::Infer(int dev, U32 baseAddr, U8 value)
{
    DeviceRegs& d = mDev[dev];
    d.next[baseAddr] = value;
    d.nextSrc[baseAddr] = SrcInferred;
}

bool CRegisterModel::has(int dev, U32 baseAddr) const
{
    auto it = mDev.find(dev);
    if (it == mDev.end()) return false;
    return it->second.cur.find(baseAddr) != it->second.cur.end();
}

int CRegisterModel::SyncPointOffset(int deviceNum) const
{
    if (has(deviceNum, reg::kSyncPointOffset)) {
        return get(deviceNum, reg::kSyncPointOffset) & 0x7;
    }
    return kSspDefaultSyncPointOffset;
}

int CRegisterModel::ColumnCount() const
{
    int rep = representativeDevice();
    if (rep < 0 || !has(rep, reg::kNumColumns_Next)) return 0;
    return (get(rep, reg::kNumColumns_Next) & 0x1F) + 1;
}

int CRegisterModel::CdsHorizontalStart() const
{
    // Bus-wide in effect (every source reads the CDS at one column), per device on the wire;
    // taken from `rep` like CDS_BitWidth. -1 until a committed value exists.
    int rep = representativeDevice();
    if (rep < 0 || !has(rep, reg::kCdsHorizontalStart_N)) return -1;
    return get(rep, reg::kCdsHorizontalStart_N) & 0x1F;
}

bool CRegisterModel::PortRunning(int dev, int dp) const
{
    // Any channel enabled in the committed rank (EnableCh0 in 0x81 bit7, ch1-7, ch8-15).
    return (get(dev, reg::DpAddr(dp, reg::kDpEnableCh0HCount_N)) & 0x80) != 0 ||
           (get(dev, reg::DpAddr(dp, reg::kDpEnableCh1_7_N)) & 0xFE) != 0 ||
           get(dev, reg::DpAddr(dp, reg::kDpEnableCh8_15_N)) != 0;
}

bool CRegisterModel::EnableKnown(int dev, int n) const
{
    return Known(dev, reg::DpAddr(n, reg::kDpEnableCh0HCount_N)) &&
           Known(dev, reg::DpAddr(n, reg::kDpEnableCh1_7_N)) &&
           Known(dev, reg::DpAddr(n, reg::kDpEnableCh8_15_N));
}

int CRegisterModel::CurrentInterval(int dev, int dp) const
{
    U8 oilo = get(dev, reg::DpAddr(dp, reg::kDpOffIntLo_N));
    return (oilo & 0xF) | (get(dev, reg::DpAddr(dp, reg::kDpIntHi_N)) << 4);
}

bool CRegisterModel::ShortProtocolSpacer() const
{
    int rep = representativeDevice();
    if (rep < 0) return false;
    return (get(rep, reg::kShortSpacer_Next) & 1) != 0;
}

SwI3sDpConfig CRegisterModel::decodeDp(int dev, int n, std::vector<FieldRead>* reads) const
{
    SwI3sDpConfig c;
    c.deviceNum = dev;
    c.dpNumber = n;
    const auto read = [&](const char* name, std::initializer_list<U32> offsets, int value) {
        if (!reads) return value;
        FieldRead f{name, dev, {}, value};
        for (U32 o : offsets) f.addrs.push_back(reg::DpAddr(n, o));
        reads->push_back(std::move(f));
        return value;
    };
    const auto at = [&](U32 offset) { return get(dev, reg::DpAddr(n, offset)); };

    const U8 sg_ss = at(reg::kDpSampleSizeGrouping);
    c.SampleSize = read("SampleSize", {reg::kDpSampleSizeGrouping}, sg_ss & 0x1F);
    c.SampleGrouping = read("SampleGrouping", {reg::kDpSampleSizeGrouping}, (sg_ss >> 5) & 0x7);

    // PortControl (ScramDirMode): un-written, ScramblerEn reads its reset (1, see
    // resetOf) so the descrambler runs by default — matching the spec reset.
    const U8 sdm = at(reg::kDpScramDirMode);
    c.ScramblerEn = read("ScramblerEn", {reg::kDpScramDirMode}, (sdm >> 3) & 1);
    c.PortDirection = read("PortDirection", {reg::kDpScramDirMode}, (sdm >> 2) & 1);
    c.PortMode = read("PortMode", {reg::kDpScramDirMode}, sdm & 0x3);

    c.SkippingNumerator = read("SkippingNumerator", {reg::kDpSkipNumLo, reg::kDpSkipNumHi},
                               at(reg::kDpSkipNumLo) | ((at(reg::kDpSkipNumHi) & 0xF) << 8));
    const U8 flow = at(reg::kDpFlowMode);
    c.FlowMode = read("FlowMode", {reg::kDpFlowMode}, flow & 0x3);
    c.FlowControlDelay = read("FlowControlDelay", {reg::kDpFlowMode}, (flow >> 7) & 0x1);
    c.FCP_ScramblerEn = read("FCP_ScramblerEn", {reg::kDpFlowMode}, (flow >> 3) & 0x1);

    const U8 bw_hs = at(reg::kDpBitWidthHStart_N);
    c.BitWidth = read("BitWidth", {reg::kDpBitWidthHStart_N}, (bw_hs >> 6) & 0x3);
    c.HorizontalStart = read("HorizontalStart", {reg::kDpBitWidthHStart_N}, bw_hs & 0x1F);

    const U8 en_hc = at(reg::kDpEnableCh0HCount_N);
    c.HorizontalCount = read("HorizontalCount", {reg::kDpEnableCh0HCount_N}, en_hc & 0x1F);
    const U16 ch0 = static_cast<U16>(read("EnableCh0", {reg::kDpEnableCh0HCount_N},
                                          (en_hc >> 7) & 1));
    const U16 ch1_15 = static_cast<U16>(read(
        "EnableCh", {reg::kDpEnableCh1_7_N, reg::kDpEnableCh8_15_N},
        (((at(reg::kDpEnableCh1_7_N) >> 1) & 0x7F) << 1) | (at(reg::kDpEnableCh8_15_N) << 8)));
    c.EnableCh = static_cast<U16>(ch0 | ch1_15);

    const U8 tsi = at(reg::kDpTailSubSpacing_N);
    c.TailWidth = read("TailWidth", {reg::kDpTailSubSpacing_N}, (tsi >> 6) & 0x3);
    c.SubRowInterval = read("SubRowInterval", {reg::kDpTailSubSpacing_N}, (tsi >> 5) & 1);
    c.Spacing = read("Spacing", {reg::kDpTailSubSpacing_N}, tsi & 0xF);

    const U8 oilo = at(reg::kDpOffIntLo_N);
    c.Interval = read("Interval", {reg::kDpOffIntLo_N, reg::kDpIntHi_N},
                      (oilo & 0xF) | (at(reg::kDpIntHi_N) << 4));
    c.Offset = read("Offset", {reg::kDpOffIntLo_N, reg::kDpOffHi_N},
                    ((oilo >> 4) & 0xF) | (at(reg::kDpOffHi_N) << 4));

    c.ChannelGrouping = read("ChannelGrouping", {reg::kDpChannelGrouping_N},
                             at(reg::kDpChannelGrouping_N) & 0xF);

    const U8 guard = at(reg::kDpGuard_N);
    c.GuardEnable = read("GuardEnable", {reg::kDpGuard_N}, (guard >> 1) & 1);
    c.GuardPolarity = read("GuardPolarity", {reg::kDpGuard_N}, guard & 1);

    const U8 fbw = at(reg::kDpFcpBwHStart_N);
    c.FCP_BitWidth = read("FCP_BitWidth", {reg::kDpFcpBwHStart_N}, (fbw >> 6) & 0x3);
    c.FCP_HorizontalStart = read("FCP_HorizontalStart", {reg::kDpFcpBwHStart_N}, fbw & 0x1F);
    c.FCP_TailWidth = read("FCP_TailWidth", {reg::kDpFcpTail_N},
                           (at(reg::kDpFcpTail_N) >> 6) & 0x3);
    c.FCP_Offset = read("FCP_Offset", {reg::kDpFcpOffLo_N, reg::kDpFcpOffHi_N},
                        ((at(reg::kDpFcpOffLo_N) >> 4) & 0xF) | (at(reg::kDpFcpOffHi_N) << 4));
    const U8 fg = at(reg::kDpFcpGuard_N);
    c.FCP_GuardEnable = read("FCP_GuardEnable", {reg::kDpFcpGuard_N}, (fg >> 1) & 1);
    c.FCP_GuardPolarity = read("FCP_GuardPolarity", {reg::kDpFcpGuard_N}, fg & 1);

    // A dataport is considered enabled once any channel is enabled.
    c.Enabled = (c.EnableCh != 0);
    return c;
}

int CRegisterModel::skippingDenominatorOf(int rep, int unheld) const
{
    if (!has(rep, reg::kSkippingDenomLo) && !has(rep, reg::kSkippingDenomHi)) return unheld;
    const int d = get(rep, reg::kSkippingDenomLo) | ((get(rep, reg::kSkippingDenomHi) & 0xF) << 8);
    return d == 0 ? 1 : d;
}

std::vector<CRegisterModel::FieldRead> CRegisterModel::PortFieldReads(int dev, int n) const
{
    std::vector<FieldRead> all;
    const SwI3sDpConfig c = decodeDp(dev, n, &all);
    // The payload engine reads the flow-control fields only for a port with a FlowMode, and
    // a polarity only where its guard is enabled.
    std::vector<FieldRead> reads;
    for (FieldRead& f : all) {
        const bool fcp = f.name.rfind("FCP_", 0) == 0 || f.name == "FlowControlDelay";
        if ((fcp && c.FlowMode == 0) || (f.name == "GuardPolarity" && !c.GuardEnable) ||
            (f.name == "FCP_GuardPolarity" && !c.FCP_GuardEnable))
            continue;
        reads.push_back(std::move(f));
    }
    const int rep = representativeDevice();
    if (c.SkippingNumerator != 0 && rep >= 0)
        reads.push_back({"SkippingDenominator", rep, {reg::kSkippingDenomLo, reg::kSkippingDenomHi},
                         skippingDenominatorOf(rep, SwI3sConfig{}.SkippingDenominator)});
    return reads;
}

int CRegisterModel::representativeDevice() const
{
    // Pick the device that has programmed bus geometry (NumColumns), else the
    // first device we have any state for.
    for (const auto& kv : mDev) {
        if (kv.second.cur.count(reg::kNumColumns_Next)) return kv.first;
    }
    return mDev.empty() ? -1 : mDev.begin()->first;
}

bool CRegisterModel::BuildConfig(SwI3sConfig& out) const
{
    int rep = representativeDevice();
    if (rep < 0) return false;

    // Bus geometry (per-device but identical across the link; read from rep).
    if (has(rep, reg::kNumColumns_Next)) {
        out.NumColumns = get(rep, reg::kNumColumns_Next) & 0x1F;
    }
    out.SkippingDenominator = skippingDenominatorOf(rep, out.SkippingDenominator);

    // --- Control Data Stream, recovered PER DEVICE ---
    //
    // The CDS is time-multiplexed and each source drives it under its own copy of the
    // registers, so this reads every device that has been written to and files the value
    // in that device's own per-source slot (device d -> slot d+1).
    //
    // THE MANAGER'S SLOT (0) STAYS AT ITS DEFAULT and cannot be recovered: only
    // peripherals have an addressable register block, so nothing on the wire says how the
    // Manager drives the CDS. It is not inferred from a peripheral's value.
    //
    // CDS_BitWidth is bus-wide in the config but per-device on the wire; taken from `rep`
    // like the geometry above, for the same reason (identical across the link).
    if (has(rep, reg::kCdsBitWidthGuardTail_N)) {
        out.CdsBitWidth = (get(rep, reg::kCdsBitWidthGuardTail_N) >> 5) & 0x7;
    }
    out.CdsHorizontalStart = CdsHorizontalStart();
    for (const auto& kv : mDev) {
        const int dev = kv.first;
        if (dev < 0 || dev + 1 >= SwI3sConfig::kCdsSources) continue;
        const int src = dev + 1;
        if (has(dev, reg::kCdsDriveType_N)) {
            out.CdsDriveType[src] = (get(dev, reg::kCdsDriveType_N) >> 7) & 0x1;
        }
        if (has(dev, reg::kCdsBitWidthGuardTail_N)) {
            const U8 b = get(dev, reg::kCdsBitWidthGuardTail_N);
            out.CdsEndDriveEarly[src] = (b >> 4) & 0x1;
            out.CdsGuardEnable[src] = (b >> 3) & 0x1;
            out.CdsGuardPolarity[src] = (b >> 2) & 0x1;
            out.CdsTailWidth[src] = b & 0x3;
        }
    }

    // Every enabled dataport across every device. Start empty and append only the
    // enabled ports — no disabled placeholders, which would pad config_dataports()
    // with phantom entries and skew the positional fallback index.
    out.dps.clear();
    bool any = false;
    for (const auto& kv : mDev) {
        int dev = kv.first;
        for (int n = 0; n < reg::kMaxDataPorts; ++n) {
            SwI3sDpConfig c = decodeDp(dev, n);
            if (c.Enabled && c.numChannels() > 0) {
                out.dps.push_back(c);   // appended; index is positional only
                any = true;
            }
        }
    }
    return any;
}

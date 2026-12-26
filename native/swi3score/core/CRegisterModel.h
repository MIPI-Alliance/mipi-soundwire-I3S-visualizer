// Snoops decoded WriteA32 / Commit commands and reconstructs per-device
// register state, so the analyzer can learn bus geometry and per-dataport audio
// layout by observation when a capture includes configuration traffic.
//
// Addressing (Section 15.1/15.2): the target device is the Phase Header Device
// Mask; the 32-bit address is an offset within that peripheral's identical
// register space. Dual-ranked registers stage at _NEXT and are promoted to
// _CURR (= _NEXT + 0x40) by a Commit (SSCR/DSCR); single-ranked and direct
// _CURR writes apply immediately. We normalise every value to the _NEXT-base
// address so reads are uniform.

#ifndef SWI3S_CREGISTERMODEL_H
#define SWI3S_CREGISTERMODEL_H

#include <map>
#include <string>
#include <tuple>
#include <optional>
#include <vector>
#include <LogicPublicTypes.h>

#include "CDpConfig.h"

struct SwI3sCommand;

class CRegisterModel
{
public:
    CRegisterModel() = default;

    // Clears every value. `resetKnown` says whether the reset values are the bus's state
    // (the capture starts at, or has reached, a Cold Start's bus reset): see Known().
    void Reset(bool resetKnown = false);

    // Whether the committed value at `baseAddr` (the normalised _NEXT-base address) on `dev`
    // is the bus's: a write, a commit or a read set it, or the reset values are known
    // (Reset). Otherwise the value get() returns is the reset value standing in for one
    // the capture does not hold.
    bool Known(int dev, U32 baseAddr) const { return mResetKnown || has(dev, baseAddr); }
    // Whether a write, a commit or a read set the committed value at `baseAddr` on `dev`.
    bool Written(int dev, U32 baseAddr) const { return has(dev, baseAddr); }
    // Whether the _NEXT value at `baseAddr` on `dev` is the bus's: a write or a read set it,
    // Infer stated it, or the reset values are known (Reset).
    bool KnownNext(int dev, U32 baseAddr) const;
    // The _NEXT value a write, a read or Infer set at `baseAddr` on `dev`; none when only
    // the reset value stands for it.
    std::optional<U8> HeldNext(int dev, U32 baseAddr) const;
    // States the _NEXT value at `baseAddr` on `dev` from evidence other than a write (the
    // decode inferred it), tagged SrcInferred; a later Commit copies it as it copies a write.
    void Infer(int dev, U32 baseAddr, U8 value);

    // Feed a completed command. WriteA32 stages register bytes for the selected
    // device. Commit promotion is NOT done here -- it happens at the SSP row via
    // Commit(), to match hardware's dual-ranked _NEXT->_CURR at the SSP.
    void OnCommand(const SwI3sCommand& cmd);

    // Promote staged (_NEXT) values to live (_CURR) for the commit groups in
    // 'groupMask'. SLC/geometry registers are Commit Group 0; each data port
    // commits iff (its CommitGroupMemb & groupMask) != 0 (Section 9.1.10.4).
    // Only the devices selected in 'deviceMask' (bit n = Device n) commit; a zero mask
    // selects none (Section 8.1.1.5.1, the "Commit Phase for SSCR and DSCR Commands"
    // table). Call this at the SSP row for a CONFIRM_COMMIT'd SSCR or DSCR.
    void Commit(U8 groupMask, U16 deviceMask);

    // Debug what-if: force `value` into the register at `addr` for `dev`, exactly
    // like a WriteA32 (stages at _NEXT for dual-ranked, immediate otherwise). The
    // caller then Commit()s to promote staged values to _CURR. Used to fold UI
    // register overrides into the SAME model the grid + audio decode read from.
    void ForceWrite(int dev, U32 addr, U8 value) { applyWrite(dev, addr, value); }

    // What-if override: force ONLY the rank the address names — a _NEXT-base address
    // stages _NEXT, a _CURR alias (or a single-ranked register) sets _CURR. It never
    // touches the other rank and never commits, so editing _NEXT doesn't copy to _CURR
    // (nor promote any other staged register). BuildConfig reads _CURR, so only a _CURR
    // override changes the decoded config.
    void ForceOverride(int dev, U32 addr, U8 value);

    // Apply a bus READ's revealed byte: the peripheral reported its live value for
    // `addr` on `dev`. Rank-aware, mirroring the register-map display — a _CURR-alias
    // read updates the committed bank; a _NEXT-base/single read updates the live
    // display bank — and tagged READ (distinct from a manager WRITTEN). Reads apply
    // IMMEDIATELY (never wait for a commit). A _CURR-alias or single-ranked read lands in
    // the banks get() and BuildConfig read, so a read is applied only to a separate model
    // (the register-map snapshot, registersFromCommands), never the one the grid/audio
    // decode from: a read reveals peripheral state, it is not a configuration write.
    void ApplyRead(int dev, U32 addr, U8 value);

    // Reconstruct a config from observed register state: bus geometry plus every
    // enabled dataport across all devices. Returns false if nothing usable was
    // learned (no enabled dataport seen). Existing 'out' geometry is overwritten.
    bool BuildConfig(SwI3sConfig& out) const;

    // A field the placement of a data port reads: its data/registers.json name, the device
    // and registers (normalised _NEXT-base addresses) it spans, and the value read.
    struct FieldRead { std::string name; int dev; std::vector<U32> addrs; int value; };
    // Every field the decode reads to place data port `n` on `dev`: decodeDp's reads that the
    // payload engine uses with the values read (the flow-control fields with a FlowMode, a
    // guard's polarity with its guard enabled), and the bus-wide SkippingDenominator when the
    // port's SkippingNumerator is not 0.
    std::vector<FieldRead> PortFieldReads(int dev, int n) const;

    // SyncPointOffset (SLC 0x1014) for a device, default if unseen.
    int SyncPointOffset(int deviceNum) const;

    // Committed column count from NumColumns_CURR, or 0 if never observed.
    int ColumnCount() const;

    // Committed (_CURR) Interval for data port `dp` on device `dev` — rows per
    // interval minus 1 (0 == every row transports, i.e. "Interval == 1 Row" in the
    // spec's row-count sense). Reads OffIntLo_N/IntHi_N via the same committed-state
    // get() as decodeDp, so it reflects whatever the port's Interval last committed
    // to, regardless of what the current command is writing. Unseen -> reset (0).
    int CurrentInterval(int dev, int dp) const;

    // The committed CDS_HorizontalStart[4:0], or -1 before one is committed.
    int CdsHorizontalStart() const;

    // True when data port `dp` of device `dev` has a channel enabled in the committed rank.
    bool PortRunning(int dev, int dp) const;

    // The value a read of `addr` on `dev` returns now: committed, else its reset value.
    U8 Current(int dev, U32 addr) const { return get(dev, addr); }

    // ShortProtocolSpacer (SLC 0x1083 _CURR), default false.
    bool ShortProtocolSpacer() const;

    bool AnyConfig() const { return !mDev.empty(); }
    // Whether the model holds a value of any register of `dev`, in either rank.
    bool AnyRegister(int dev) const { return mDev.count(dev) != 0; }
    // Whether every register data port `n`'s EnableCh0 and EnableCh read is Known on `dev`.
    bool EnableKnown(int dev, int n) const;

    // True if a WriteA32 to `addr` takes committed effect at once: a single-ranked register
    // or a writable _CURR alias (dual-ranked _NEXT writes stage and wait for a Commit; a
    // read-only byte, IsReadOnly, takes no write). The streaming decode uses this to
    // reconfigure the payload engine right after such a write, so the audio/samples decode
    // reflects the register state however it was set, not only at a commit. See applyWrite /
    // isDualRanked.
    bool WriteIsImmediate(U32 addr) const;

    // Every committed (_CURR) register value observed, as (device, base_addr, value)
    // tuples. This is the decode authority's register state — used to parity-check
    // the display register model (Python DeviceRegisterFile) so the two can never
    // silently disagree on how the bus decoded.
    std::vector<std::tuple<int, U32, U8>> CommittedSnapshot() const;

    // Full per-register snapshot for driving the display register model from this
    // one authority: (device, base_addr, cur, has_cur, cur_src, next, has_next,
    // next_src). `cur` is the committed value (has_cur = a commit/immediate write or
    // a _CURR read set it); `next` is the value of the _NEXT register (has_next): what
    // was last written or read there, which a Commit leaves in place. Each `*_src` is the value's provenance: 1 = written (bus WriteA32 /
    // what-if force), 2 = read (revealed by a bus ReadA32). For a dual-ranked
    // register the display's NEXT column is next (the reset value while !has_next) and its
    // CURR column is cur; a single-ranked register's one value is cur. Every
    // touched address (in either bank) is emitted once.
    std::vector<std::tuple<int, U32, U8, bool, U8, U8, bool, U8>> Snapshot() const;

    // Replace the whole register state with `snap`, a Snapshot() of another model: each
    // entry sets the committed value when has_cur and the staged value when has_next, each
    // with its provenance. Snapshot() lists every value the model holds, so the restored
    // model behaves as the one snapshotted for every later write, commit, read and override.
    void Restore(const std::vector<std::tuple<int, U32, U8, bool, U8, U8, bool, U8>>& snap);

    // Provenance tags for a register value in a Snapshot (parallel to the display
    // model's Provenance): distinguish a manager write from a peripheral-revealed read.
    enum Source : U8 { SrcDefault = 0, SrcWritten = 1, SrcRead = 2, SrcInferred = 3 };

    // True if a WriteA32 to `addr` changes nothing because the byte is read-only: a register
    // whose fields are all RO, or a read-only _CURR alias (CDS, Dual-CURR-RO). The decode
    // flags such a write as a programming error (CommandRec::readOnlyWriteError). Mirrors
    // data/registers.json, cross-checked by test_register_model.py.
    static bool IsReadOnly(U32 addr);

    // The write-1-to-clear (RW1C) bits of the register at `addr`, 0 when it has none: a 1
    // written to such a bit clears it, a 0 leaves it as it was. Mirrors data/registers.json,
    // cross-checked by test_register_model.py.
    static U8 Rw1cMask(U32 addr);

    // Spec-defined reset byte for the register at `baseAddr` (the value an
    // un-written register reads as). This is the SINGLE place per-register resets
    // live for the decode path — get() falls back to it, so no decode site
    // hardcodes a reset. Cross-checked against data/registers.json by a test
    // (test_register_model.py). Address is the normalised _NEXT-base form.
    static U8 resetOf(U32 baseAddr);

private:
    struct DeviceRegs {
        std::map<U32, U8> cur;   // committed values, keyed by _NEXT-base address
        std::map<U32, U8> next;  // _NEXT register values; a Commit copies them to cur and keeps them
        // Parallel provenance for cur/next (Source). Only the write/read entry points
        // stamp these and only Snapshot() reads them, so the decode/config maps above
        // stay plain U8.
        std::map<U32, U8> curSrc;
        std::map<U32, U8> nextSrc;
    };

    void applyWrite(int dev, U32 addr, U8 value);
    void commitDevice(int dev, U8 groupMask);
    // Committed value of a register, or its spec reset (resetOf) if never written.
    U8   get(int dev, U32 baseAddr) const;
    bool has(int dev, U32 baseAddr) const;
    // Data port `n` of `dev` from the committed registers; with `reads`, each field read is
    // appended to it as it is read.
    SwI3sDpConfig decodeDp(int dev, int n, std::vector<FieldRead>* reads = nullptr) const;
    // SkippingDenominator as BuildConfig reads it from `rep`'s registers (0 reads as 1), or
    // `unheld` when the capture holds neither.
    int skippingDenominatorOf(int rep, int unheld) const;
    int representativeDevice() const;

    std::map<int, DeviceRegs> mDev;  // by device number (0..11)
    bool mResetKnown = false;        // see Reset()
};

#endif // SWI3S_CREGISTERMODEL_H

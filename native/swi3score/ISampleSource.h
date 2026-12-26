// Abstract source of decoded UIs for the SWI3S decode core.
//
// The decode pipeline is driven from an ISampleSource. Each NextUi() delivers one UI: its
// data level, the absolute sample number it is read at, and whether it is the UI's
// "rising" mark. Returns false at end of capture. The sources are:
//   - forwarded-clock captures (transition lists from CSV, binary and VCD readers): one
//     UI per forwarded-clock edge, rising = a rising clock edge, the data level read at
//     the edge;
//   - a recovered-clock capture (DlvSampleSource): one UI per recovered column, read at
//     its middle, rising = Column 0 of a row;
//   - MemorySampleSource: an in-memory level plan for tests and the synthetic demo.

#ifndef SWI3SCORE_ISAMPLESOURCE_H
#define SWI3SCORE_ISAMPLESOURCE_H

#include <cstdint>
#include <string>
#include <utility>
#include <vector>

#include "Guard.h"

namespace swi3score {

class ISampleSource
{
public:
    virtual ~ISampleSource() = default;

    mutable Guarded guard;   // the binding's state claim (Guard.h)

    // Fixes the values a decode recovered (a recovered clock's row syncs and UI) once the
    // decode has finished; later window reads leave them unchanged.
    virtual void Freeze() {}

    // Advance one UI. 'rising' = the mark that bounds this UI is rising (a forwarded-clock
    // rising edge; for a recovered clock, Column 0); 'dataHigh' = data-line level for this
    // UI; 'sampleNumber' = absolute sample.
    virtual bool NextUi(bool& rising, bool& dataHigh, std::uint64_t& sampleNumber) = 0;

    // Capture sample rate (Hz), used to derive UI / row rate.
    virtual std::uint64_t SampleRateHz() const = 0;

    // Optional random access: a seekable source can jump to absolute UI index
    // `uiIndex` so the next NextUi() returns that UI. Enables windowed re-decode
    // (e.g. the symbol viewer) without scanning from the start.
    virtual bool CanSeek() const { return false; }
    virtual void Seek(std::uint64_t /*uiIndex*/) {}

    // The decoder pushes a snooped column-count change here (committed NumColumns). A
    // forwarded-clock source ignores it (the decoder round-robins columns itself); a
    // recovered-clock source (DLV) needs it to subdivide each row into the right UI count.
    virtual void SetColumns(int /*columnCount*/) {}
    // The column count a recovered-clock source subdivides its rows by (its seed until the
    // decoder pushes one); 0 for a forwarded-clock source, which has none.
    virtual int Columns() const { return 0; }
    // The CDS column a recovered-clock source scores a row phase by (DlvSampleSource);
    // ignored by a forwarded-clock source. Set before the first NextUi().
    virtual void SetCdsColumn(int /*column*/) {}
    // Decisions the source took without evidence: (sample, basis) of each row phase a
    // recovered clock locked to with no CRC-valid command to confirm it.
    virtual std::vector<std::pair<std::uint64_t, std::string>> LockGuesses() const { return {}; }

    // A later link bring-up (DecoderSettings::restartPoints): a recovered-clock source
    // (DLV) re-acquires its clock at the first row edge at or after `sample`, framing
    // `columns` UIs a row, and reads nothing before it; the next NextUi() is that row's
    // alignment UI. A forwarded-clock source ignores it: every UI is a clock edge, which
    // the decoder reads through itself.
    virtual void Reacquire(std::uint64_t /*sample*/, int /*columns*/) {}

    // Absolute index of the UI that the NEXT NextUi() will return (i.e. the count
    // of UIs already consumed). Lets the decoder stamp segment boundaries with an
    // absolute UI so windowed re-decodes (the symbol viewer) align row numbering.
    virtual std::uint64_t UiIndex() const { return 0; }

    // Total UI count for the whole source: exact for a forwarded-clock capture (it knows
    // its size), an estimate for a recovered-clock source (the decoder re-reads it as the
    // decode runs), or 0 if unknown (pure streaming). Used only to report decode
    // PROGRESS (Decoder::totalUis/progress) to a polling UI thread — never for decode
    // correctness, so an under/overestimate here has no effect beyond a wrong percentage.
    virtual std::uint64_t TotalUiCount() const { return 0; }
};

// In-memory source for tests and the synthetic demo: replays an absolute
// per-UI data-level plan. It emits one leading rising "alignment" UI (data low)
// so that, after the decoder aligns to the first rising edge, plan element 0 is
// Column 0 of Row 0.
class MemorySampleSource : public ISampleSource
{
public:
    MemorySampleSource(std::vector<bool> levels, std::uint64_t sampleRateHz,
                       std::uint32_t samplesPerUi = 4)
        : mLevels(std::move(levels)), mRate(sampleRateHz), mSpu(samplesPerUi) {}

    bool NextUi(bool& rising, bool& dataHigh, std::uint64_t& sampleNumber) override
    {
        if (mIdx > mLevels.size()) return false;   // 1 leading UI + N plan levels
        mSample += mSpu;
        rising = (mIdx % 2 == 0);                   // DDR: alternate; UI 0 rising
        dataHigh = (mIdx == 0) ? false : mLevels[mIdx - 1];
        sampleNumber = mSample;
        ++mIdx;
        return true;
    }

    std::uint64_t SampleRateHz() const override { return mRate; }

    std::uint64_t UiIndex() const override { return mIdx; }

    // 1 leading alignment UI + N plan levels (see NextUi's bounds check above).
    std::uint64_t TotalUiCount() const override { return mLevels.size() + 1; }

private:
    std::vector<bool> mLevels;
    std::uint64_t mRate;
    std::uint32_t mSpu;
    std::size_t mIdx = 0;
    std::uint64_t mSample = 0;
};

} // namespace swi3score

#endif // SWI3SCORE_ISAMPLESOURCE_H

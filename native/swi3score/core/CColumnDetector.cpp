// Column-count auto-detection. See CColumnDetector.h.

#include "CColumnDetector.h"
#include "CCommandTransportParser.h"
#include "SwI3sProtocolDefs.h"

#include <algorithm>

std::vector<size_t> CColumnDetector::ValidEnds(const std::vector<bool>& levels,
                                               int columnCount, int offset)
{
    std::vector<size_t> ends;
    if (columnCount < 2 || offset < 0 || offset >= columnCount ||
        static_cast<int>(levels.size()) < columnCount * 4) {
        return ends;
    }
    CCommandTransportParser parser;

    // Column 0 of each row sits at indices i where (i - offset) % columnCount == 0.
    // The CDS bit there is NRZS-decoded against the immediately-preceding UI, so i must
    // be >= 1. Stride directly across those Column-0 indices: the first is `offset`
    // itself, except offset 0 (index 0 has no preceding UI) starts at the next row's
    // Column 0, columnCount.
    size_t start = (offset >= 1) ? static_cast<size_t>(offset)
                                 : static_cast<size_t>(columnCount);
    for (size_t i = start; i < levels.size(); i += static_cast<size_t>(columnCount)) {
        bool cdsBit = (levels[i] == levels[i - 1]);  // NRZS: same -> 1, toggle -> 0
        if (parser.PushCdsBit(cdsBit, i)) {
            const SwI3sCommand& c = parser.Command();
            if (c.headerValid && c.hasManagerPacket && c.crcValid) ends.push_back(i);
        }
    }
    return ends;
}

int CColumnDetector::Score(const std::vector<bool>& levels, int columnCount,
                           int offset)
{
    return static_cast<int>(ValidEnds(levels, columnCount, offset).size());
}

int CColumnDetector::Detect(const std::vector<bool>& levels, int* offset,
                            int minValidPhases)
{
    struct Candidate { int count, offset; std::vector<size_t> ends; };
    std::vector<Candidate> candidates;
    for (int c = swi3s::kMinColumnCount; c <= swi3s::kMaxColumnCount; c += 2) {
        // Column 0 begins on a rising clock edge. The window starts on a rising
        // edge (index 0), and edges alternate, so Column 0 falls on an even
        // index -> only even offsets are candidates.
        for (int off = 0; off < c; off += 2)
            candidates.push_back({c, off, ValidEnds(levels, c, off)});
    }
    // The most valid phases; the first candidate of equal score wins.
    const Candidate* best = nullptr;
    for (const Candidate& k : candidates)
        if (!k.ends.empty() && (!best || k.ends.size() > best->ends.size())) best = &k;
    if (!best || static_cast<int>(best->ends.size()) < minValidPhases) {
        if (offset) *offset = 0;
        return 0;
    }
    // The window's start: the candidate with the most valid phases completed before the
    // winner's first, when it has at least minValidPhases of them.
    const Candidate* lead = nullptr;
    size_t leadCount = 0;
    for (const Candidate& k : candidates) {
        const size_t n = static_cast<size_t>(
            std::lower_bound(k.ends.begin(), k.ends.end(), best->ends.front()) - k.ends.begin());
        if (static_cast<int>(n) >= minValidPhases && n > leadCount) {
            lead = &k;
            leadCount = n;
        }
    }
    if (lead) best = lead;
    if (offset) *offset = best->offset;
    return best->count;
}

int CColumnDetector::BestOffset(const std::vector<bool>& levels, int columnCount,
                                int minValidPhases, bool* found)
{
    if (found) *found = false;
    if (columnCount < swi3s::kMinColumnCount) return 0;
    int bestOff = 0, bestScore = 0;
    // Column 0 begins on a rising clock edge (index 0 is rising, edges alternate),
    // so only even offsets are candidates — same as Detect.
    for (int off = 0; off < columnCount; off += 2) {
        int s = Score(levels, columnCount, off);
        if (s > bestScore) { bestScore = s; bestOff = off; }
    }
    if (bestScore < minValidPhases) return 0;
    if (found) *found = true;
    return bestOff;
}

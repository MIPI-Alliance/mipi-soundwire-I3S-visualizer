// Visualizer-format CSV loader for audio configuration. See CDpConfig.h.
//
// CSV layout (one field per line): interface fields are "Name,value"; per-source CDS fields
// "Name,v0,...,v12" (Manager, then Device 0..11); per-dataport fields "Name,v0,...,v11" (one
// column per dataport). Rows are read as Python's csv reader with newline='' reads them: a
// line ends at LF, CR LF or a lone CR outside a quoted cell, and a cell opening with '"' is
// quoted, may span lines and holds ',' and doubled '""' as literals.
//
// Every row is a row of kConfigFields, the one list of the rows a config CSV carries; a key
// that is none of them is ignored and reported, and a row with values and no key is reported.
// Every cell is read by one grammar:
// - trim: the code points Python's str.isspace() accepts (kSpaceCodePoints), at both ends;
// - whole number: a full match of [+-]?(0[xX][0-9a-fA-F]+|0[bB][01]+|[0-9]+), read exactly;
// - decimal: a full match of [+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?;
// - flag: true/false/yes/no/1/0, any case.
// A cell that is none of its kind reads as a blank cell of that field reads, apart from
// DeviceNumber_REG: a blank cell there keeps its port enabled, and one that is no number
// disables it. A number outside its field's domain reads by the field's OutOfDomain policy.
// Every cell not read as written is reported, one warning per field and kind.

#include "CDpConfig.h"

#include <cmath>
#include <cstdlib>
#include <cfloat>
#include <climits>
#include <fstream>
#include <iomanip>
#include <locale>
#include <map>
#include <numeric>
#include <set>
#include <sstream>
#include <unordered_set>
#include <algorithm>
#include <cstdio>
#include <system_error>

namespace {

// The CSV RowRate field's range, in kHz.
constexpr double kMinRowRateKHz = 1.0;
constexpr double kMaxRowRateKHz = 48000.0;

// The most characters (UTF-8 code points) of a cell a warning quotes.
constexpr size_t kQuotedChars = 60;

// The length of the well-formed UTF-8 sequence at `text[i]`, with its code point in `cp`;
// 0 when the bytes there are not one.
size_t decodeUtf8(const std::string& text, size_t i, char32_t& cp)
{
    const size_t n = text.size();
    const unsigned char b = static_cast<unsigned char>(text[i]);
    size_t len = 0;
    unsigned char lo = 0x80, hi = 0xBF;     // the range of the second byte
    if (b < 0x80) len = 1;
    else if (b >= 0xC2 && b <= 0xDF) len = 2;
    else if (b >= 0xE0 && b <= 0xEF) {
        len = 3;
        if (b == 0xE0) lo = 0xA0;
        if (b == 0xED) hi = 0x9F;
    } else if (b >= 0xF0 && b <= 0xF4) {
        len = 4;
        if (b == 0xF0) lo = 0x90;
        if (b == 0xF4) hi = 0x8F;
    }
    if (len == 0 || i + len > n) return 0;
    cp = len == 1 ? b : (b & (0x7F >> len));
    for (size_t k = 1; k < len; ++k) {
        const unsigned char c = static_cast<unsigned char>(text[i + k]);
        if (c < (k == 1 ? lo : 0x80) || c > (k == 1 ? hi : 0xBF)) return 0;
        cp = (cp << 6) | (c & 0x3F);
    }
    return len;
}

// `text` with each byte that is not part of a well-formed UTF-8 sequence replaced by
// U+FFFD, so a warning that echoes file text converts to a Python str whatever the file holds.
std::string validUtf8(const std::string& text)
{
    std::string out;
    out.reserve(text.size());
    size_t i = 0;
    char32_t cp = 0;
    while (i < text.size()) {
        const size_t len = decodeUtf8(text, i, cp);
        if (len) {
            out.append(text, i, len);
            i += len;
        } else {
            out += "\xEF\xBF\xBD";
            ++i;
        }
    }
    return out;
}

// `text` as valid UTF-8, whole when it has at most kQuotedChars code points, else its first
// kQuotedChars - 1 code points and an ellipsis. The cut falls on a code-point boundary.
std::string clipQuoted(const std::string& raw)
{
    const std::string text = validUtf8(raw);
    size_t points = 0;
    size_t cut = text.size();
    for (size_t i = 0; i < text.size(); ++i) {
        if ((static_cast<unsigned char>(text[i]) & 0xC0) == 0x80) continue;
        if (points == kQuotedChars - 1) cut = i;
        if (++points > kQuotedChars) return text.substr(0, cut) + "\xE2\x80\xA6";
    }
    return text;
}

// Whether `s` is a decimal number, a full match of
// [+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?, read in the classic locale whatever the
// process LC_NUMERIC into `value`. A number too large for a double reads as infinity, one
// too small for a normal double as its nearest subnormal or 0, as Python's float() reads
// them.
bool readDecimal(const std::string& s, double& value)
{
    auto isDigit = [](char c) { return c >= '0' && c <= '9'; };
    size_t i = 0;
    const bool negative = i < s.size() && s[i] == '-';
    if (i < s.size() && (s[i] == '+' || s[i] == '-')) ++i;
    size_t mantissa = 0;
    long long lead = 0;          // decimal exponent of the first non-zero mantissa digit + 1
    bool nonZero = false;
    while (i < s.size() && isDigit(s[i])) {
        if (nonZero || s[i] != '0') { nonZero = true; ++lead; }
        ++i; ++mantissa;
    }
    if (i < s.size() && s[i] == '.') {
        ++i;
        while (i < s.size() && isDigit(s[i])) {
            if (!nonZero && s[i] != '0') nonZero = true;
            else if (!nonZero) --lead;
            ++i; ++mantissa;
        }
    }
    if (mantissa == 0) return false;
    long long exponent = 0;
    if (i < s.size() && (s[i] == 'e' || s[i] == 'E')) {
        size_t j = i + 1;
        const bool down = j < s.size() && s[j] == '-';
        if (j < s.size() && (s[j] == '+' || s[j] == '-')) ++j;
        if (j == s.size() || !isDigit(s[j])) return false;
        for (; j < s.size() && isDigit(s[j]); ++j) {
            if (exponent < 100000) exponent = exponent * 10 + (s[j] - '0');
        }
        if (down) exponent = -exponent;
        i = j;
    }
    if (i != s.size()) return false;
    std::istringstream in(s);
    in.imbue(std::locale::classic());
    double v = 0.0;
    in >> v;
    // A number out of a double's range fails the read. One too large reads as infinity; one
    // too small keeps the subnormal the read stored (its nearest double), else 0.
    if (in.fail()) {
        if (lead + exponent > 0) v = HUGE_VAL;
        else if (!(std::fabs(v) > 0.0 && std::fabs(v) < DBL_MIN)) v = 0.0;
        else v = std::fabs(v);
        if (negative) v = -v;
    }
    value = v;
    return true;
}

// A finite `value` from 0 to below 1e16 as Python's repr writes it: the fewest decimals
// that read back as the same double, and ".0" for a whole number ("1.0", "2822.4"). Written
// in the classic locale.
std::string formatDecimal(double value)
{
    std::string text;
    for (int decimals = 0; decimals <= 17; ++decimals) {
        std::ostringstream out;
        out.imbue(std::locale::classic());
        out << std::fixed << std::setprecision(decimals) << value;
        text = out.str();
        std::istringstream back(text);
        back.imbue(std::locale::classic());
        double read = 0.0;
        back >> read;
        if (read == value) break;
    }
    if (text.find('.') == std::string::npos) text += ".0";
    return text;
}

// `value` as printf's %g writes it in the classic locale (six significant digits), as
// Python's format(value, "g") does: "0.5", "1e+12", "48000.5".
std::string formatGeneral(double value)
{
    std::ostringstream out;
    out.imbue(std::locale::classic());
    out << std::setprecision(6) << value;
    return out.str();
}

// The code points Python's str.isspace() accepts: a cell is trimmed of these at both ends.
constexpr char32_t kSpaceCodePoints[] = {
    0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x1C, 0x1D, 0x1E, 0x1F, 0x20, 0x85, 0xA0, 0x1680,
    0x2000, 0x2001, 0x2002, 0x2003, 0x2004, 0x2005, 0x2006, 0x2007, 0x2008, 0x2009, 0x200A,
    0x2028, 0x2029, 0x202F, 0x205F, 0x3000,
};

bool isSpace(char32_t cp)
{
    return std::find(std::begin(kSpaceCodePoints), std::end(kSpaceCodePoints), cp) !=
           std::end(kSpaceCodePoints);
}

// `s` without the white space (kSpaceCodePoints) at either end. Bytes that are not
// well-formed UTF-8 are not white space.
std::string trim(const std::string& s)
{
    char32_t cp = 0;
    size_t a = 0;
    while (a < s.size()) {
        const size_t len = decodeUtf8(s, a, cp);
        if (len == 0 || !isSpace(cp)) break;
        a += len;
    }
    size_t b = s.size();
    while (b > a) {
        size_t k = b - 1;
        while (k > a && b - k < 4 && (static_cast<unsigned char>(s[k]) & 0xC0) == 0x80) --k;
        if (decodeUtf8(s, k, cp) != b - k || !isSpace(cp)) break;
        b = k;
    }
    return s.substr(a, b - a);
}

// A whole-number cell, a full match of [+-]?(0[xX][0-9a-fA-F]+|0[bB][01]+|[0-9]+). Its
// magnitude is held as its exact low 64 bits and whether it is larger, so the low bits of
// any value are exact and no value wraps into another.
struct Whole
{
    bool number = false;
    bool negative = false;
    unsigned long long low = 0;
    bool overflow = false;

    // The value, when it lies in lo..hi.
    bool within(long long lo, long long hi, long long& v) const
    {
        if (overflow) return false;
        if (!negative) {
            if (low > static_cast<unsigned long long>(LLONG_MAX)) return false;
            v = static_cast<long long>(low);
        } else {
            if (low > static_cast<unsigned long long>(LLONG_MAX) + 1) return false;
            v = static_cast<long long>(0 - low);
        }
        return v >= lo && v <= hi;
    }
    // The low `bits` (1..31) of the value in two's complement.
    long long lowBits(int bits) const
    {
        const unsigned long long u = negative ? 0 - low : low;
        return static_cast<long long>(u & ((1ULL << bits) - 1));
    }
};

Whole readWhole(const std::string& t)
{
    Whole w;
    size_t i = 0;
    if (i < t.size() && (t[i] == '+' || t[i] == '-')) w.negative = t[i++] == '-';
    unsigned base = 10;
    if (i + 1 < t.size() && t[i] == '0' && (t[i + 1] | 0x20) == 'x') { base = 16; i += 2; }
    else if (i + 1 < t.size() && t[i] == '0' && (t[i + 1] | 0x20) == 'b') { base = 2; i += 2; }
    if (i == t.size()) return Whole{};
    for (; i < t.size(); ++i) {
        const char c = t[i];
        unsigned d = 99;
        if (c >= '0' && c <= '9') d = static_cast<unsigned>(c - '0');
        else if ((c | 0x20) >= 'a' && (c | 0x20) <= 'f') d = static_cast<unsigned>((c | 0x20) - 'a' + 10);
        if (d >= base) return Whole{};
        if (w.low > (ULLONG_MAX - d) / base) w.overflow = true;
        w.low = w.low * base + d;
    }
    w.number = true;
    return w;
}

// A flag cell: true/1/yes or false/0/no, any case. Returns false when it is neither.
bool readFlag(const std::string& t, bool& value)
{
    std::string s = t;
    std::transform(s.begin(), s.end(), s.begin(), [](char c) {
        return (c >= 'A' && c <= 'Z') ? static_cast<char>(c - 'A' + 'a') : c;
    });
    if (s == "true" || s == "1" || s == "yes") { value = true; return true; }
    if (s == "false" || s == "0" || s == "no") { value = false; return true; }
    return false;
}

// The most items a warning lists; the rest are counted.
constexpr size_t kListedItems = 3;
// The Reserved CDS_TailWidth value (0..2 UI are defined).
constexpr int kCdsTailReserved = 3;

// The first `listed` of `items` comma-joined, then "and N more" for the rest.
std::string joinList(const std::vector<std::string>& items, size_t listed = kListedItems)
{
    std::string out;
    const size_t shown = std::min(items.size(), listed);
    for (size_t i = 0; i < shown; ++i) {
        if (i) out += ", ";
        out += items[i];
    }
    if (items.size() > shown) out += " and " + std::to_string(items.size() - shown) + " more";
    return out;
}

// "low bit" for a 1-bit field, else "low N bits".
std::string lowBits(int bits)
{
    return bits == 1 ? std::string("low bit") : "low " + std::to_string(bits) + " bits";
}

std::string dpLabel(size_t column) { return "DP" + std::to_string(column); }

std::string cdsSourceLabel(int index)
{
    return index == 0 ? std::string("Manager") : "Device " + std::to_string(index - 1);
}


// Quote state of a CSV row read as Python's csv reader reads it: a cell is quoted only when
// its first character is '"', and a quoted cell ends at a '"' that is not doubled (a doubled
// '"' is a literal quote). A '"' anywhere else is literal. Feed the row's text in pieces, in
// order; each character is scanned once, so a row that spans many lines reads in linear time.
struct CsvQuoteScan
{
    bool quoted = false;
    bool atCellStart = true;
    bool pendingQuote = false;   // a '"' inside a quoted cell, ending the piece before it

    void feed(const std::string& text)
    {
        for (const char c : text) {
            if (pendingQuote) {
                pendingQuote = false;
                if (c == '"') continue;          // doubled: a literal quote, still quoted
                quoted = false;                  // the '"' closed the cell
                atCellStart = false;
            }
            if (quoted) {
                if (c == '"') pendingQuote = true;
            } else if (c == '"' && atCellStart) {
                quoted = true;
            } else {
                atCellStart = (c == ',' || c == '\n');
            }
        }
    }
    // True when the text fed so far ends inside a quoted cell.
    bool open() const { return quoted && !pendingQuote; }
};

// The cells of one CSV row as written, read with CsvQuoteScan's rules: a cell whose first
// character is '"' is quoted, its enclosing quotes are dropped and a doubled '""' inside
// reads as one '"'; characters after its closing quote join the cell. A ',' or line break
// inside a quoted cell is part of it. A row ending in ',' has an empty last cell.
std::vector<std::string> splitCsv(const std::string& line)
{
    std::vector<std::string> out;
    std::string cell;
    bool quoted = false, atCellStart = true;
    for (size_t i = 0; i < line.size(); ++i) {
        const char c = line[i];
        if (quoted) {
            if (c != '"') {
                cell += c;
            } else if (i + 1 < line.size() && line[i + 1] == '"') {
                cell += '"';
                ++i;
            } else {
                quoted = false;
            }
        } else if (c == '"' && atCellStart) {
            quoted = true;
            atCellStart = false;
        } else if (c == ',') {
            out.push_back(cell);
            cell.clear();
            atCellStart = true;
        } else {
            cell += c;
            atCellStart = false;
        }
    }
    if (!line.empty()) out.push_back(cell);
    return out;
}

// Reads one line of `in` into `line` and its ending into `eol`. A line ends at LF, CR LF
// or a lone CR, as Python's csv reader with newline='' splits them; `eol` is empty for a
// last line with no ending. Returns false at the end of the input with nothing read.
bool readCsvLine(std::istream& in, std::string& line, std::string& eol)
{
    using Traits = std::istream::traits_type;
    line.clear();
    eol.clear();
    bool any = false;
    for (Traits::int_type c = in.get(); !Traits::eq_int_type(c, Traits::eof()); c = in.get()) {
        any = true;
        if (c == '\n') { eol = "\n"; return true; }
        if (c == '\r') {
            if (in.peek() == '\n') { in.get(); eol = "\r\n"; }
            else eol = "\r";
            return true;
        }
        line += Traits::to_char_type(c);
    }
    return any;
}


// ---- The field table ----

// What one cell of a known row reads as, after its field's kind and policy.
struct CellRead
{
    ConfigCell::Status status = ConfigCell::AsWritten;
    long long whole = 0;        // Whole: the value read; Flag: 0 or 1
    double decimal = 0.0;       // Decimal: the value read
    std::string text;           // the cell read (trimmed, a text cell as written)
};

// The state one LoadCsvText call builds while it reads rows, beyond the config itself.
struct LoadState
{
    explicit LoadState(SwI3sConfig& c)
        : cfg(c), deviceCell(swi3s::kMaxPeripherals),
          deviceBad(swi3s::kMaxPeripherals, false) {}
    SwI3sConfig& cfg;
    std::vector<std::string> deviceCell;   // each port's DeviceNumber_REG cell
    std::vector<bool> deviceBad;           // ... when it is no number in 0..11
    int legacyGuardEn = -1, legacyGuardPol = -1, legacyTail = -1, legacyDrive = -1;
    bool zeroRowRate = false;
    std::string outOfRangeRowRate;   // a RowRate outside the field's range (formatGeneral)
};

enum class Scope { Iface, CdsSource, Port };
enum class Kind { Whole, Flag, Decimal, Text };
// How a number outside the field's domain reads.
enum class OutOfDomain {
    Keep,      // its low `bits`: what the register holds
    Clamp,     // the nearest end of the domain
    Disable,   // the port is disabled; the cell's value is the number as written when it
               // fits in 64 bits, else `missing`
    Unset,     // not set: RowRate 0 (the decode measures it), DataPortNumber the column's
};

using Setter = void (*)(LoadState&, size_t index, const CellRead&);

// One row a config CSV carries. An absent row, a short row's missing cell, a blank cell and
// a cell that is not a number all read `missing`: for an interface or CDS row the value the
// Visualizer gives a file without the row, for a data-port row its register's reset
// (data/registers.json), or where that is ImpDef the value stated here. A `required` row
// the file does not carry under its name, its `older` spelling or the legacy scalar row
// that `standsFor` it is reported missing; a legacy scalar row is applied only when present.
struct ConfigField
{
    const char* name;
    Scope scope;
    Kind kind;
    long long lo, hi;        // the domain
    int bits;                // Keep: the register field's width
    OutOfDomain policy;
    long long missing;       // what a missing cell reads
    bool required;
    const char* older;       // an older spelling of the row, or nullptr
    const char* standsFor;   // the row this legacy scalar row stands in for, or nullptr
    Setter set;              // nullptr: the row is read and not stored
};

#define DP_INT(field) [](LoadState& s, size_t i, const CellRead& r) { s.cfg.dps[i].field = static_cast<int>(r.whole); }
#define DP_FLAG(field) [](LoadState& s, size_t i, const CellRead& r) { s.cfg.dps[i].field = r.whole != 0; }
#define PORT_REG(name, bits, field) \
    {name, Scope::Port, Kind::Whole, 0, (1LL << (bits)) - 1, bits, OutOfDomain::Keep, 0, true, nullptr, nullptr, DP_INT(field)}
#define PORT_FLAG(name, missing, field) \
    {name, Scope::Port, Kind::Flag, 0, 1, 1, OutOfDomain::Keep, missing, true, nullptr, nullptr, DP_FLAG(field)}
#define CDS_REG(name, bits, missing, older, field) \
    {name, Scope::CdsSource, Kind::Whole, 0, (1LL << (bits)) - 1, bits, OutOfDomain::Keep, missing, true, older, nullptr, \
     [](LoadState& s, size_t i, const CellRead& r) { s.cfg.field[i] = static_cast<int>(r.whole); }}
#define CDS_FLAG(name, older, field) \
    {name, Scope::CdsSource, Kind::Flag, 0, 1, 1, OutOfDomain::Keep, 0, true, older, nullptr, \
     [](LoadState& s, size_t i, const CellRead& r) { s.cfg.field[i] = static_cast<int>(r.whole); }}
#define TEXT_ROW(name, scope) \
    {name, scope, Kind::Text, 0, 0, 0, OutOfDomain::Keep, 0, false, nullptr, nullptr, nullptr}

const ConfigField kConfigFields[] = {
    // Interface fields: the Visualizer's ranges (InterfaceRanges), held by Clamp.
    {"NumColumns_REG", Scope::Iface, Kind::Whole, 1, 31, 5, OutOfDomain::Clamp, 15, true, nullptr, nullptr,
     [](LoadState& s, size_t, const CellRead& r) { s.cfg.NumColumns = static_cast<int>(r.whole); }},
    {"SkippingDenominator_REG", Scope::Iface, Kind::Whole, 1, 4095, 12, OutOfDomain::Clamp, 1, true, nullptr, nullptr,
     [](LoadState& s, size_t, const CellRead& r) { s.cfg.SkippingDenominator = static_cast<int>(r.whole); }},
    {"PHY3Enabled", Scope::Iface, Kind::Flag, 0, 1, 1, OutOfDomain::Keep, 0, true, nullptr, nullptr,
     [](LoadState& s, size_t, const CellRead& r) { s.cfg.PHY3Enabled = r.whole != 0; }},
    {"S0Width", Scope::Iface, Kind::Whole, 1, 8, 3, OutOfDomain::Clamp, 1, false, nullptr, nullptr,
     [](LoadState& s, size_t, const CellRead& r) { s.cfg.S0Width = static_cast<int>(r.whole); }},
    {"S1TailWidth_REG", Scope::Iface, Kind::Whole, 0, 2, 2, OutOfDomain::Clamp, 0, true, nullptr, nullptr,
     [](LoadState& s, size_t, const CellRead& r) { s.cfg.S1TailWidth = static_cast<int>(r.whole); }},
    {"EnforceS1Handover", Scope::Iface, Kind::Flag, 0, 1, 1, OutOfDomain::Keep, 1, true, nullptr, nullptr,
     [](LoadState& s, size_t, const CellRead& r) { s.cfg.S1Handover = r.whole != 0; }},
    // Each row sets the rate, so a repeated row's last one is used. A cell reading exactly
    // 0, and one outside the domain, set 0: the decode takes the row rate it measures.
    {"RowRate", Scope::Iface, Kind::Decimal, static_cast<long long>(kMinRowRateKHz),
     static_cast<long long>(kMaxRowRateKHz), 0, OutOfDomain::Unset, 0, true, nullptr, nullptr,
     [](LoadState& s, size_t, const CellRead& r) {
         s.cfg.RowRateKHz = r.decimal;
         s.zeroRowRate = r.status == ConfigCell::AsWritten && r.decimal == 0.0;
         s.outOfRangeRowRate.clear();
         if (r.status == ConfigCell::OutOfDomain) {
             double rate = 0.0;
             readDecimal(r.text, rate);
             s.outOfRangeRowRate = formatGeneral(rate);
         }
     }},
    {"RowsToDraw", Scope::Iface, Kind::Whole, 1, 10240, 14, OutOfDomain::Clamp, 64, false, nullptr, nullptr,
     [](LoadState& s, size_t, const CellRead& r) { s.cfg.RowsToDraw = static_cast<int>(r.whole); }},
    {"EnforceCDSHandover", Scope::Iface, Kind::Flag, 0, 1, 1, OutOfDomain::Keep, 1, false, nullptr, nullptr,
     [](LoadState& s, size_t, const CellRead& r) { s.cfg.EnforceCdsHandover = r.whole != 0; }},
    {"Description", Scope::Iface, Kind::Text, 0, 0, 0, OutOfDomain::Keep, 0, false, nullptr, nullptr,
     [](LoadState& s, size_t, const CellRead& r) { s.cfg.description = r.text; }},
    // Control Data Stream. CDS_BitWidth is bus-wide; the rest are per source (index 0 the
    // Manager, i Device i-1), because each register lives in that source's own CDS block.
    // CDS_DriveType reads Normal (1) when missing, as the Visualizer gives it.
    {"CDS_BitWidth_REG", Scope::Iface, Kind::Whole, 0, 7, 3, OutOfDomain::Clamp, 0, true, nullptr, nullptr,
     [](LoadState& s, size_t, const CellRead& r) { s.cfg.CdsBitWidth = static_cast<int>(r.whole); }},
    CDS_FLAG("CDS_GuardEnable_REG_PerSource", "CDS_GuardEnabledPerSource", CdsGuardEnable),
    CDS_FLAG("CDS_GuardPolarity_REG_PerSource", "CDS_GuardPolarityPerSource", CdsGuardPolarity),
    CDS_REG("CDS_TailWidth_REG_PerSource", 2, 0, "CDS_TailWidthPerSource", CdsTailWidth),
    CDS_REG("CDS_DriveType_REG_PerSource", 1, 1, "CDS_DriveTypePerSource", CdsDriveType),
    CDS_REG("CDS_EndDriveEarly_REG_PerSource", 1, 0, "CDS_EndDriveEarlyPerSource", CdsEndDriveEarly),
    // Legacy scalars from a pre-per-source file, read as their per-source row reads a cell
    // and broadcast to every source when the per-source row is absent.
    {"CDS_GuardEnabled_REG", Scope::Iface, Kind::Flag, 0, 1, 1, OutOfDomain::Keep, 0, false, nullptr,
     "CDS_GuardEnable_REG_PerSource",
     [](LoadState& s, size_t, const CellRead& r) { s.legacyGuardEn = static_cast<int>(r.whole); }},
    {"CDS_GuardPolarity_REG", Scope::Iface, Kind::Flag, 0, 1, 1, OutOfDomain::Keep, 0, false, nullptr,
     "CDS_GuardPolarity_REG_PerSource",
     [](LoadState& s, size_t, const CellRead& r) { s.legacyGuardPol = static_cast<int>(r.whole); }},
    {"CDS_TailWidth_REG", Scope::Iface, Kind::Whole, 0, 3, 2, OutOfDomain::Keep, 0, false, nullptr,
     "CDS_TailWidth_REG_PerSource",
     [](LoadState& s, size_t, const CellRead& r) { s.legacyTail = static_cast<int>(r.whole); }},
    {"CDS_DriveType", Scope::Iface, Kind::Whole, 0, 1, 1, OutOfDomain::Keep, 1, false, nullptr,
     "CDS_DriveType_REG_PerSource",
     [](LoadState& s, size_t, const CellRead& r) { s.legacyDrive = static_cast<int>(r.whole); }},
    // Per data port, one column each.
    PORT_FLAG("Enabled", 0, Enabled),
    // A port whose DeviceNumber_REG names no device is disabled after the loop, where the
    // ManagerDataport flag of the same port is known whatever the row order. A missing cell
    // reads Device 0.
    {"DeviceNumber_REG", Scope::Port, Kind::Whole, 0, swi3s::kMaxPeripherals - 1, 0, OutOfDomain::Disable, 0, true,
     nullptr, nullptr,
     [](LoadState& s, size_t i, const CellRead& r) {
         s.deviceCell[i] = r.text;
         s.deviceBad[i] = r.status == ConfigCell::NotNumber || r.status == ConfigCell::OutOfDomain;
         s.cfg.dps[i].deviceNum = s.deviceBad[i] ? 0 : static_cast<int>(r.whole);
     }},
    PORT_FLAG("PortDirection_REG", 0, PortDirection),
    PORT_REG("EnableCh_REG", 16, EnableCh),
    PORT_REG("SampleSize_REG", 5, SampleSize),
    PORT_REG("SampleGrouping_REG", 3, SampleGrouping),
    PORT_REG("ChannelGrouping_REG", 4, ChannelGrouping),
    PORT_REG("Spacing_REG", 4, Spacing),
    PORT_REG("Interval_REG", 12, Interval),
    PORT_REG("Offset_REG", 12, Offset),
    PORT_REG("HorizontalStart_REG", 5, HorizontalStart),
    PORT_REG("HorizontalCount_REG", 5, HorizontalCount),
    PORT_REG("BitWidth_REG", 2, BitWidth),
    PORT_REG("TailWidth_REG", 2, TailWidth),
    PORT_REG("SkippingNumerator_REG", 12, SkippingNumerator),
    PORT_FLAG("SubRowInterval_REG", 0, SubRowInterval),
    PORT_REG("FlowMode_REG", 2, FlowMode),
    PORT_REG("PortMode_REG", 2, PortMode),
    PORT_FLAG("ScramblerEn_REG", 1, ScramblerEn),
    PORT_FLAG("GuardEnable_REG", 0, GuardEnable),
    PORT_FLAG("GuardPolarity_REG", 0, GuardPolarity),
    PORT_REG("FCP_HorizontalStart_REG", 5, FCP_HorizontalStart),
    PORT_REG("FCP_BitWidth_REG", 2, FCP_BitWidth),
    PORT_REG("FCP_TailWidth_REG", 2, FCP_TailWidth),
    PORT_REG("FCP_Offset_REG", 12, FCP_Offset),
    PORT_FLAG("FCP_GuardEnable_REG", 0, FCP_GuardEnable),
    PORT_FLAG("FCP_GuardPolarity_REG", 0, FCP_GuardPolarity),
    // The logical DP number 0-31; one missing or outside it is the column's number.
    {"DataPortNumber", Scope::Port, Kind::Whole, 0, 31, 5, OutOfDomain::Unset, 0, true, nullptr, nullptr,
     [](LoadState& s, size_t i, const CellRead& r) {
         s.cfg.dps[i].dpNumber = r.status == ConfigCell::AsWritten ? static_cast<int>(r.whole)
                                                                     : static_cast<int>(i);
     }},
    // A MANAGER data port: DeviceNumber_REG and ManagerDataport are two rows of one
    // encoding, combined after the loop.
    PORT_FLAG("ManagerDataport", 0, managerDp),
    {"EnforceHandover", Scope::Port, Kind::Flag, 0, 1, 1, OutOfDomain::Keep, 1, false, nullptr, nullptr,
     DP_FLAG(EnforceHandover)},
    {"Name", Scope::Port, Kind::Text, 0, 0, 0, OutOfDomain::Keep, 0, false, nullptr, nullptr,
     [](LoadState& s, size_t i, const CellRead& r) { s.cfg.dps[i].name = r.text; }},
    {"DisplayFields", Scope::Port, Kind::Text, 0, 0, 0, OutOfDomain::Keep, 0, false, nullptr, nullptr,
     [](LoadState& s, size_t i, const CellRead& r) { s.cfg.dps[i].displayFields = r.text; }},
    TEXT_ROW("AppVersion", Scope::Iface),
    TEXT_ROW("Save file using excess one", Scope::Iface),
};

#undef DP_INT
#undef DP_FLAG
#undef PORT_REG
#undef PORT_FLAG
#undef CDS_REG
#undef CDS_FLAG
#undef TEXT_ROW

// The row of `key`, under its name or its older spelling, or nullptr.
const ConfigField* findField(const std::string& key)
{
    for (const ConfigField& f : kConfigFields)
        if (key == f.name || (f.older && key == f.older)) return &f;
    return nullptr;
}

size_t cellsOf(Scope scope)
{
    switch (scope) {
    case Scope::Iface: return 1;
    case Scope::CdsSource: return SwI3sConfig::kCdsSources;
    case Scope::Port: return swi3s::kMaxPeripherals;
    }
    return 1;
}

std::string cellLabel(Scope scope, size_t index)
{
    switch (scope) {
    case Scope::Iface: return "";
    case Scope::CdsSource: return cdsSourceLabel(static_cast<int>(index));
    case Scope::Port: return dpLabel(index);
    }
    return "";
}

// A missing cell of `f`: blank, reading the field's missing value.
CellRead missingCell(const ConfigField& f)
{
    CellRead r;
    r.status = ConfigCell::Blank;
    r.whole = f.missing;
    r.decimal = static_cast<double>(f.missing);
    return r;
}

// Reads the cell `t` (trimmed, a text cell as written) by `f`'s kind and policy (the grammar
// at the top of the file).
CellRead readCell(const ConfigField& f, const std::string& t)
{
    if (t.empty() && f.kind != Kind::Text) return missingCell(f);
    CellRead r;
    r.text = t;
    CellRead notNumber = missingCell(f);
    notNumber.status = ConfigCell::NotNumber;
    notNumber.text = t;
    switch (f.kind) {
    case Kind::Text:
        return r;
    case Kind::Flag: {
        bool v = false;
        if (!readFlag(t, v)) return notNumber;
        r.whole = v ? 1 : 0;
        return r;
    }
    case Kind::Decimal: {
        double v = 0.0;
        if (!readDecimal(t, v) || !std::isfinite(v) || v < 0.0) return notNumber;
        if (v != 0.0 && (v < static_cast<double>(f.lo) || v > static_cast<double>(f.hi))) {
            r.status = ConfigCell::OutOfDomain;
        } else {
            r.decimal = v;
        }
        return r;
    }
    case Kind::Whole:
        break;
    }
    const Whole w = readWhole(t);
    if (!w.number) return notNumber;
    long long v = 0;
    if (w.within(f.lo, f.hi, v)) {
        r.whole = v;
        return r;
    }
    r.status = ConfigCell::OutOfDomain;
    switch (f.policy) {
    case OutOfDomain::Keep: r.whole = w.lowBits(f.bits); break;
    case OutOfDomain::Clamp: {
        long long any = 0;
        const bool below = w.within(LLONG_MIN, LLONG_MAX, any) ? any < f.lo : w.negative;
        r.whole = below ? f.lo : f.hi;
        break;
    }
    case OutOfDomain::Disable: {
        long long any = 0;
        r.whole = w.within(LLONG_MIN, LLONG_MAX, any) ? any : f.missing;
        break;
    }
    case OutOfDomain::Unset: r.whole = f.missing; break;
    }
    return r;
}

// How a cell read as `r` of `f` is shown in a note: "read as <value>".
std::string readAs(const ConfigField& f, const CellRead& r)
{
    if (f.policy == OutOfDomain::Unset && f.kind == Kind::Whole) return "read as the column's number";
    if (f.kind == Kind::Flag) return std::string("read as ") + (r.whole ? "true" : "false");
    if (f.kind == Kind::Decimal) return "read as " + formatDecimal(r.decimal);
    return "read as " + std::to_string(r.whole);
}

} // namespace


void SwI3sConfig::LoadCsvText(const std::string& text)
{
    warnings.clear();
    cells.clear();
    std::istringstream in(text);

    // The cells each field did not read as written, by field and status, in the form
    // "<where> '<cell>' read as <v>".
    using Listed = std::map<std::string, std::vector<std::string>>;
    Listed badCells, blankCells, keptCells, clampedCells, unsetCells, extraCells;
    std::vector<std::string> fieldOrder;
    std::unordered_set<std::string> seenFields;      // the keys of fieldOrder
    std::map<std::string, int> fieldCount;
    std::vector<std::string> unknownFields;          // in file order, each once
    std::unordered_set<std::string> unknownSeen;
    std::vector<std::string> unnamedRows;            // the line numbers of rows with values
                                                     // and no field name
    struct FieldRow
    {
        size_t line;
        const ConfigField* field;
        std::vector<std::string> cells;      // trimmed
        std::vector<std::string> written;    // as written
    };
    std::vector<FieldRow> rows;                      // each row of a known field, in file order
    std::map<std::string, size_t> lastRowOf;         // field -> index in rows of its last row

    dps.assign(swi3s::kMaxPeripherals, SwI3sDpConfig());
    markFromConfigCsv();
    LoadState st(*this);
    // Every field starts at what a missing cell reads, so an absent row reads it too.
    for (const ConfigField& f : kConfigFields) {
        if (!f.set || f.standsFor) continue;
        for (size_t i = 0; i < cellsOf(f.scope); ++i) f.set(st, i, missingCell(f));
    }

    std::string line, eol;
    bool firstLine = true;
    size_t lineNo = 0;
    while (readCsvLine(in, line, eol)) {
        ++lineNo;
        // A UTF-8 byte-order mark before the first key is not part of it.
        if (firstLine && line.compare(0, 3, "\xEF\xBB\xBF") == 0) line.erase(0, 3);
        firstLine = false;
        // A quoted cell may span lines (a multi-line Description): the row continues
        // until the cell closes, and the cell keeps each line ending as written. One still
        // open at the end of the file takes the rest of the file, as Python's csv reader
        // reads it, and is reported.
        const size_t rowLine = lineNo;
        CsvQuoteScan quotes;
        quotes.feed(line);
        std::string more, moreEol;
        while (quotes.open() && readCsvLine(in, more, moreEol)) {
            line += eol;
            line += more;
            quotes.feed(eol);
            quotes.feed(more);
            eol = moreEol;
            ++lineNo;
        }
        if (quotes.open()) {
            warnings.push_back("Line " + std::to_string(rowLine) + " opens a quoted cell that "
                               "is not closed; the rest of the file is read as that cell.");
        }
        // The row splits as written, so a quote after white space is a character of its
        // cell, as Python's csv reader reads it. A key and a number or flag cell are trimmed
        // after the split; a text cell reads as written.
        if (trim(line).empty()) continue;

        const std::vector<std::string> written = splitCsv(line);
        std::vector<std::string> v;
        v.reserve(written.size());
        for (const std::string& c : written) v.push_back(trim(c));
        if (v.empty()) continue;
        if (v[0].empty()) {
            // No field name: silent when the row is blank, reported when it holds values.
            if (std::any_of(v.begin() + 1, v.end(), [](const std::string& c) { return !c.empty(); }))
                unnamedRows.push_back(std::to_string(rowLine));
            continue;
        }
        const ConfigField* f = findField(v[0]);
        if (f == nullptr) {
            if (unknownSeen.insert(v[0]).second) unknownFields.push_back(clipQuoted(v[0]));
            continue;
        }
        const std::string key = f->name;
        if (seenFields.insert(key).second) fieldOrder.push_back(key);
        ++fieldCount[key];
        lastRowOf[key] = rows.size();
        rows.push_back({rowLine, f, v, written});
    }

    // A field given on more than one row takes its last row whole: an earlier copy supplies
    // no cell, no value and no note, so a short last row's missing cells read as missing.
    for (size_t r = 0; r < rows.size(); ++r) {
        const ConfigField* f = rows[r].field;
        const std::string key = f->name;
        if (lastRowOf[key] != r) continue;
        const size_t rowLine = rows[r].line;
        const std::vector<std::string>& v = rows[r].cells;
        const std::vector<std::string>& written = rows[r].written;
        const size_t width = cellsOf(f->scope);
        for (size_t i = 0; i < width; ++i) {
            const size_t col = i + 1;
            const std::string asWritten = col < v.size() ? written[col] : std::string();
            const std::string cell = f->kind == Kind::Text ? asWritten
                                     : col < v.size() ? v[col] : std::string();
            const CellRead r = readCell(*f, cell);
            // A short row's missing cells read as blank cells and are not cells of the file.
            if (col < v.size()) {
                ConfigCell rec;
                rec.line = rowLine;
                rec.key = key;
                rec.column = col;
                rec.raw = validUtf8(asWritten);
                rec.kind = static_cast<ConfigCell::Kind>(f->kind);
                rec.whole = r.whole;
                rec.decimal = r.decimal;
                rec.status = r.status;
                cells.push_back(rec);
            }
            if (f->set) f->set(st, i, r);
            if (f->kind == Kind::Text) continue;
            const std::string where = f->scope == Scope::Iface ? "" : cellLabel(f->scope, i) + " ";
            const std::string quoted = where + "'" + clipQuoted(cell) + "' " + readAs(*f, r);
            switch (r.status) {
            case ConfigCell::AsWritten: break;
            case ConfigCell::Blank: blankCells[key].push_back(where + readAs(*f, r)); break;
            case ConfigCell::NotNumber:
                // A field that disables its port reports a cell naming nothing once, in the
                // note on the disabled ports, whatever the cell holds.
                if (f->policy != OutOfDomain::Disable) badCells[key].push_back(quoted);
                break;
            case ConfigCell::OutOfDomain:
                switch (f->policy) {
                case OutOfDomain::Keep: keptCells[key].push_back(quoted); break;
                case OutOfDomain::Clamp: clampedCells[key].push_back(quoted); break;
                case OutOfDomain::Unset:
                    if (f->kind == Kind::Whole) unsetCells[key].push_back(quoted);
                    break;
                case OutOfDomain::Disable: break;
                }
                break;
            }
        }
        if (f->scope != Scope::Iface) {
            for (size_t i = width + 1; i < v.size(); ++i) {
                if (!v[i].empty()) extraCells[key].push_back("'" + clipQuoted(v[i]) + "'");
            }
        }
    }

    // The guard's enable comes from the per-source row, else from the scalar
    // CDS_GuardEnabled_REG broadcast to every source; its polarity, independently, from the
    // per-source row, else from the scalar CDS_GuardPolarity_REG, whatever the enables.
    if (!seenFields.count("CDS_GuardEnable_REG_PerSource") && st.legacyGuardEn >= 0)
        CdsGuardEnable.assign(SwI3sConfig::kCdsSources, st.legacyGuardEn);
    if (!seenFields.count("CDS_GuardPolarity_REG_PerSource") && st.legacyGuardPol >= 0)
        CdsGuardPolarity.assign(SwI3sConfig::kCdsSources, st.legacyGuardPol);
    if (!seenFields.count("CDS_DriveType_REG_PerSource") && st.legacyDrive >= 0)
        CdsDriveType.assign(SwI3sConfig::kCdsSources, st.legacyDrive);
    if (!seenFields.count("CDS_TailWidth_REG_PerSource") && st.legacyTail >= 0)
        CdsTailWidth.assign(SwI3sConfig::kCdsSources, st.legacyTail);

    // Decode the manager sentinel. DeviceNumber_REG is a 0..11 register and cannot hold -1,
    // so a config CSV writes the manager as device 0 plus ManagerDataport=True; recombine
    // them here, since 0 is a REAL peripheral address. registersFromConfig skips
    // deviceNum < 0: a manager data port is not addressable as a peripheral register write.
    // A peripheral port whose DeviceNumber_REG cell is not a number in 0..kMaxPeripherals-1
    // names no device on the bus, so it is disabled: the audio decode, the grid and the
    // register map all leave it out.
    std::vector<std::string> noDevice;
    for (size_t k = 0; k < dps.size(); ++k) {
        SwI3sDpConfig& d = dps[k];
        if (d.managerDp) {
            d.deviceNum = -1;
        } else if (st.deviceBad[k]) {
            if (d.Enabled && d.numChannels() > 0) {
                noDevice.push_back(dpLabel(k) + " (" + clipQuoted(st.deviceCell[k]) + ")");
            }
            d.Enabled = false;
        }
    }
    // The PHY3 CDS column: S1 at Column 0, then its tail, its handover, then the CDS.
    if (PHY3Enabled) CdsHorizontalStart = 1 + S1TailWidth + (S1Handover ? 1 : 0);

    auto noteCells = [&](const Listed& by, const std::string& what) {
        for (const std::string& f : fieldOrder) {
            auto it = by.find(f);
            if (it == by.end()) continue;
            const size_t n = it->second.size();
            const ConfigField* field = findField(f);
            std::string kind = what;
            if (&by == &keptCells) {
                const long long max = (1LL << field->bits) - 1;
                kind = "outside its " + std::to_string(field->bits) + "-bit register field (0.." +
                       std::to_string(max) + "), each read as its " + lowBits(field->bits);
            } else if (&by == &clampedCells || &by == &unsetCells) {
                kind = "outside " + std::to_string(field->lo) + ".." + std::to_string(field->hi);
            }
            warnings.push_back(f + ": " + std::to_string(n) + (n == 1 ? " cell is " : " cells are ") +
                               kind + ": " + joinList(it->second) + ".");
        }
    };
    noteCells(badCells, "not a valid value");
    noteCells(keptCells, "");
    noteCells(clampedCells, "");
    noteCells(unsetCells, "");
    noteCells(blankCells, "blank or missing");
    for (const std::string& f : fieldOrder) {
        auto it = extraCells.find(f);
        if (it == extraCells.end()) continue;
        const bool cds = f.find("PerSource") != std::string::npos;
        warnings.push_back(f + ": values past the last " +
                           (cds ? std::string("CDS source (13 columns)")
                                : "data port column (" + std::to_string(dps.size()) + ")") +
                           " are ignored: " + joinList(it->second) + ".");
    }
    if (!noDevice.empty()) {
        warnings.push_back("DeviceNumber_REG names no device on the bus (0.." +
                           std::to_string(swi3s::kMaxPeripherals - 1) + ") for " +
                           joinList(noDevice) + "; " +
                           (noDevice.size() == 1 ? "that port is" : "those ports are") +
                           " disabled and left out of the audio, the grid and the registers.");
    }
    collectReserved();
    if (st.zeroRowRate) {
        warnings.push_back("RowRate is 0; the decode uses the row rate it measures.");
    }
    if (!st.outOfRangeRowRate.empty()) {
        warnings.push_back("RowRate " + st.outOfRangeRowRate + " kHz is outside " +
                           std::to_string(static_cast<int>(kMinRowRateKHz)) + ".." +
                           std::to_string(static_cast<int>(kMaxRowRateKHz)) +
                           " kHz; the decode uses the row rate it measures.");
    }
    std::vector<std::string> missingRows;
    for (const ConfigField& f : kConfigFields) {
        if (!f.required || seenFields.count(f.name)) continue;
        const bool stoodIn = std::any_of(std::begin(kConfigFields), std::end(kConfigFields),
            [&](const ConfigField& g) { return g.standsFor && f.name == std::string(g.standsFor) &&
                                               seenFields.count(g.name); });
        if (!stoodIn) missingRows.push_back(f.name);
    }
    if (!missingRows.empty()) {
        const bool one = missingRows.size() == 1;
        warnings.push_back(std::to_string(missingRows.size()) +
                           (one ? " row is missing and takes its default: "
                                : " rows are missing and take their defaults: ") +
                           joinList(missingRows) + ".");
    }
    if (!unknownFields.empty()) {
        warnings.push_back(std::string(unknownFields.size() == 1 ? "Field " : "Fields ") +
                           joinList(unknownFields) + (unknownFields.size() == 1 ? " is" : " are") +
                           " not a config field and " +
                           (unknownFields.size() == 1 ? "is" : "are") + " ignored.");
    }
    if (!unnamedRows.empty()) {
        const bool one = unnamedRows.size() == 1;
        warnings.push_back((one ? "Line " : "Lines ") + joinList(unnamedRows) +
                           (one ? " has values but no field name; it is ignored."
                                : " have values but no field name; they are ignored."));
    }
    // A field given on more than one row takes the last row.
    for (const std::string& f : fieldOrder) {
        auto it = fieldCount.find(f);
        if (it != fieldCount.end() && it->second > 1) {
            warnings.push_back(f + " appears " + std::to_string(it->second) +
                               " times; the last row is used.");
        }
    }
}

void SwI3sConfig::collectReserved()
{
    // A CDS_TailWidth of 3 fits its field but is Reserved: the value is kept and reported.
    std::vector<std::string> reservedTail;
    for (int i = 0; i < kCdsSources && i < static_cast<int>(CdsTailWidth.size()); ++i) {
        if (CdsTailWidth[i] == kCdsTailReserved)
            reservedTail.push_back(cdsSourceLabel(i) + " = " + std::to_string(kCdsTailReserved));
    }
    if (!reservedTail.empty()) {
        const std::string r = std::to_string(kCdsTailReserved);
        warnings.push_back("CDS_TailWidth_REG_PerSource: CDS_TailWidth " + r + " is Reserved (0..2 UI "
                           "are defined) for " + joinList(reservedTail) +
                           "; the value is kept as written, the grid draws a " + r +
                           "-UI tail and the expected registers carry " + r + ".");
    }

    // A per-port field holding its Reserved encoding fits the field: the value is kept and
    // reported once per field, on the ports that carry audio.
    struct DpReserved {
        const char* row; const char* field; int (*get)(const SwI3sDpConfig&); int value;
        const char* defined; const char* effect;
    };
    const DpReserved kDpReserved[] = {
        {"TailWidth_REG", "TailWidth", [](const SwI3sDpConfig& d) { return d.TailWidth; }, 3,
         "0..2 UI are defined", "tails are 3 UI"},
        {"BitWidth_REG", "BitWidth", [](const SwI3sDpConfig& d) { return d.BitWidth; }, 3,
         "0..2, 1 to 3 UI, are defined", "data bits are 4 UI"},
        {"PortMode_REG", "PortMode", [](const SwI3sDpConfig& d) { return d.PortMode; }, 1,
         "0 Normal, 2 Test0 and 3 Test1 are defined", "the port is drawn as Normal"},
        {"FCP_BitWidth_REG", "FCP_BitWidth", [](const SwI3sDpConfig& d) { return d.FCP_BitWidth; }, 3,
         "0..2, 1 to 3 UI, are defined", "DRQ bits are 4 UI"},
        {"FCP_TailWidth_REG", "FCP_TailWidth", [](const SwI3sDpConfig& d) { return d.FCP_TailWidth; }, 3,
         "0..2 UI are defined", "FCP tails are 3 UI"},
    };
    for (const DpReserved& f : kDpReserved) {
        std::vector<std::string> ports;
        for (size_t k = 0; k < dps.size(); ++k) {
            const SwI3sDpConfig& d = dps[k];
            if (d.Enabled && d.numChannels() > 0 && f.get(d) == f.value)
                ports.push_back(dpLabel(k) + " = " + std::to_string(f.value));
        }
        if (ports.empty()) continue;
        const std::string v = std::to_string(f.value);
        warnings.push_back(std::string(f.row) + ": " + f.field + " " + v + " is Reserved (" +
                           f.defined + ") for " + joinList(ports) + "; the value is kept as "
                           "written, " + f.effect + " and the expected registers carry " + v + ".");
    }
}

long long SwI3sConfig::patternPeriod(long long cap) const
{
    if (cap < 1) cap = 1;
    long long period = 1;
    for (const SwI3sDpConfig& d : dps) {
        if (!d.Enabled || d.numChannels() <= 0 || d.Interval < 0) continue;
        const long long rows = patternRows(d);
        if (rows < 1) continue;
        const long long step = period / std::gcd(period, rows);
        if (step > cap / rows) return cap;
        period = step * rows;
    }
    return period > cap ? cap : period;
}

double SwI3sConfig::SampleRateHz(const SwI3sDpConfig& d) const
{
    // RowRate is in kHz (e.g. 3072 -> 3.072 MHz rows/s). The fields are as the config
    // wrote them, so all arithmetic is in double: no field value overflows it, and a
    // result that is not a positive finite rate reads as 0.
    double rowRate = RowRateKHz * 1000.0;
    if (!(rowRate > 0.0) || !std::isfinite(rowRate)) {
        return 0.0;
    }
    auto rate = [](double hz) { return (hz > 0.0 && std::isfinite(hz)) ? hz : 0.0; };

    if (!d.SubRowInterval) {
        if (d.Interval < 0) return 0.0;   // no such interval: no rate
        // One sample group per Interval. Each group carries SampleGrouping+1
        // samples. Skipping drops a fraction of intervals.
        double base = (d.SampleGrouping + 1.0) * rowRate / (d.Interval + 1.0);
        if (d.SkippingNumerator == 0 || SkippingDenominator == 0) {
            return rate(base);
        }
        // A numerator >= denominator would skip every (or more than every) interval,
        // yielding a zero/negative rate; clamp to 0 rather than report a bogus value.
        if (d.SkippingNumerator >= SkippingDenominator) {
            return 0.0;
        }
        const double denom = SkippingDenominator;
        return rate(base * (denom - d.SkippingNumerator) / denom);
    }

    // SRI: one or more transports repeat within the horizontal window each row.
    const double txpSlot = d.txpEnabled() ? 1.0 : 0.0;
    const double transportWidth = d.numChannels() * (d.SampleSize + 1.0 + txpSlot)
                                * (d.SampleGrouping + 1.0) * (d.BitWidth + 1.0);
    const double availableCols = d.HorizontalCount + 1.0;

    double groupsPerRow;
    if (!(transportWidth > 0.0) || availableCols < transportWidth) {
        groupsPerRow = 0.0;
    } else if (d.Spacing == 0) {
        groupsPerRow = 1.0;   // Spacing 0 pauses until next row
    } else {
        const double gap = d.Spacing - 1.0;
        const double cadence = transportWidth + gap;
        groupsPerRow = (cadence > 0.0) ? std::floor((availableCols + gap) / cadence) : 0.0;
    }
    if (!(groupsPerRow > 0.0)) {
        return 0.0;
    }
    return rate(groupsPerRow * (d.SampleGrouping + 1.0) * rowRate);
}
